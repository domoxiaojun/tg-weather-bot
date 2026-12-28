from adapters.qweather import profile_for_view
from core.contexts import BotContext
from typing import final, TYPE_CHECKING
from domain.subscriptions import SubscriptionKind

if TYPE_CHECKING:
    from core.handlers.weather import WeatherHandlers
    from core.handlers.report import ReportHandlers
    from core.handlers.subscriptions import SubscriptionHandlers
import asyncio
import io
from datetime import datetime, timezone

from loguru import logger
from telegram import InputFile, InputMediaPhoto, Update, CallbackQuery, Message
from telegram.constants import ParseMode

from core.handlers.common import BotDependencies
from core.handlers.messages import edit_weather_view, send_text, topic_id
from domain.models import WeatherData
from domain.subscriptions import get_subscription
from services.chart_cache import (
    CHART_PROFILES,
    PreparedChart,
    get_cached_chart_file_id,
    get_chart_caption,
    get_or_create_chart_file_id,
    normalize_chart_type,
    remember_chart_file_id,
    render_chart_bytes_async,
)
from services.telegram_rich import FEATURE_EDIT, rich
from utils.formatter import format_compare_response, format_weather_response, get_compare_keyboard, get_weather_keyboard
from utils.rich_formatter import build_compare_blocks


@final
class CallbackHandlers:
    def __init__(
        self,
        deps: BotDependencies,
        weather_handlers: "WeatherHandlers | None" = None,
        report_handlers: "ReportHandlers | None" = None,
        subscription_handlers: "SubscriptionHandlers | None" = None,
    ):
        self.deps = deps
        self.weather_handlers = weather_handlers
        self.report_handlers = report_handlers
        self.subscription_handlers = subscription_handlers

    @staticmethod
    def _ephemeral_message_id(query: CallbackQuery) -> int | None:
        message = query.message
        if message is None:
            return None
        raw = message.api_kwargs.get("ephemeral_message_id")
        return raw if isinstance(raw, int) else None

    @staticmethod
    async def _safe_answer(query: CallbackQuery | None, text: str | None = None, show_alert: bool = False) -> bool:
        if query is None:
            return False
        try:
            _ = await query.answer(text=text, show_alert=show_alert)
            return True
        except Exception:
            return False

    async def _notify(self, update: Update, context: BotContext, text: str):
        """Alert via callback answer; fall back to a chat message once answered."""
        query = update.callback_query
        if query is None:
            return
        if query.inline_message_id:
            if await rich.send_callback_ephemeral(context.bot, query.id, text):
                _ = await self._safe_answer(query)
                return
        if await self._safe_answer(query, text, show_alert=True):
            return
        chat = update.effective_chat
        if chat:
            try:
                _ = await send_text(update, context, text)
            except Exception as e:
                logger.debug(f"Callback fallback notify failed: {e}")

    async def handle_callback(self, update: Update, context: BotContext):
        """Handle inline keyboard callbacks."""
        query = update.callback_query
        if query is None:
            return
        if not query:
            return

        if not isinstance(query.data, str):
            return
        data_parts = query.data.split("|")
        action = data_parts[0]

        if action in {"unsub", "lvl", "dtime"}:
            # Legacy callbacks contain a moving list index, not an identity.
            kind = "daily" if action == "dtime" or (action == "unsub" and len(data_parts) > 1 and data_parts[1] == "daily") else "rain"
            _ = await self._safe_answer(query, "旧订阅按钮已失效，请使用刷新后的列表")
            if context.chat_data is not None:
                await self._refresh_subscription_list(query, context, kind)
            return

        if action == "noop":
            # The only noop button is the inline AI-report placeholder.
            _ = await self._safe_answer(query, "⏳ 日报生成中，请稍候…")
            return

        if action == "chart":
            # Ack immediately: fetching + rendering can take seconds and the
            # button would keep spinning until the query expires.
            target_type = normalize_chart_type(data_parts[2] if len(data_parts) > 2 else "temp")
            ack_text = "⏳ 正在生成天气卡片..." if target_type == "card" else "⏳ 正在生成图表..."
            _ = await self._safe_answer(query, ack_text)
            await self._handle_chart(update, context, data_parts)
            return

        location = data_parts[1] if len(data_parts) > 1 else None

        if action == "refresh" and location:
            _ = await self._safe_answer(query, "⏳ 正在刷新...")
            await self._handle_refresh(update, context, data_parts)
            return

        if action == "view" and location:
            await self._handle_view_switch(update, context, data_parts)
            return

        if action == "sub" and location:
            await self._handle_subscribe(update, context, location)
            return

        if action == "tq" and location:
            await self._handle_weather_choice(update, context, data_parts)
            return

        if action == "report" and location:
            await self._handle_report(update, context, location)
            return

        if action == "unsub2" and len(data_parts) >= 3:
            await self._handle_unsubscribe(update, context, data_parts)
            return

        if action == "lvl2" and len(data_parts) >= 3:
            await self._handle_rain_level(update, context, data_parts)
            return

        if action == "dsub" and location:
            await self._handle_subscribe(update, context, location, kind="daily")
            return

        if action == "dtime2" and len(data_parts) >= 3:
            await self._handle_daily_time(update, context, data_parts)
            return

        if action == "subview" and len(data_parts) >= 2 and data_parts[1] in {"daily", "rain"}:
            _ = await self._safe_answer(query)
            await self._refresh_subscription_list(query, context, "daily" if data_parts[1] == "daily" else "rain")
            return

        if action == "help" and len(data_parts) >= 2:
            from core.handlers.guide import build_guide, build_guide_blocks
            from services.telegram_rich import FEATURE_EDIT, rich

            _ = await self._safe_answer(query)
            text, keyboard = build_guide(data_parts[1])
            message = query.message
            chat = message.chat if message is not None else None
            ephemeral_id = self._ephemeral_message_id(query)
            if (
                ephemeral_id is not None
                and chat is not None
                and await rich.edit_ephemeral(
                    context.bot,
                    chat_id=chat.id,
                    receiver_user_id=query.from_user.id,
                    ephemeral_message_id=ephemeral_id,
                    text=text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=keyboard,
                )
            ):
                return
            if (
                message is not None
                and chat is not None and chat.type == "private"
                and rich.supports(FEATURE_EDIT)
                and await rich.edit_rich(
                    context.bot,
                    chat_id=chat.id,
                    message_id=message.message_id,
                    blocks=build_guide_blocks(data_parts[1]),
                    reply_markup=keyboard,
                )
            ):
                return
            try:
                _ = await query.edit_message_text(
                    text, parse_mode=ParseMode.HTML, reply_markup=keyboard
                )
            except Exception as e:
                if "Message is not modified" not in str(e):
                    # /start 快速开始卡等非指南消息：另发一条指南
                    from core.handlers.messages import send_personal_text

                    _ = await send_personal_text(
                        update, context, text, parse_mode=ParseMode.HTML, reply_markup=keyboard
                    )
            return

        if action == "submy" and len(data_parts) >= 2 and data_parts[1] in {"daily", "rain"}:
            # ⚙️ button on push messages: open the subscription card without
            # touching the push itself (there is nothing to edit in place).
            _ = await self._safe_answer(query)
            from core.handlers.subscriptions import send_subscription_card

            _ = await send_subscription_card(update, context, "daily" if data_parts[1] == "daily" else "rain")
            return

        if action == "clearcities":
            from core.handlers.common import clear_recent_locations

            clear_recent_locations(context.chat_data, context.user_data)
            _ = await self._safe_answer(query, "✅ 已清空最近查询城市记录")
            return

        if action == "cmpref_new" and location:
            _ = await self._safe_answer(query, "⚔️ 正在对比城市...")
            if self.weather_handlers is not None:
                locs = list(self.weather_handlers.resolve_compare_locations(location))
                if locs:
                    _ = await self.weather_handlers.send_compare(update, context, locs)
                    return
            await self._notify(update, context, "⚠️ 该对比会话已过期，请使用 /compare 城市1 城市2")
            return

        if action == "cmpauto":
            _ = await self._safe_answer(query, "⚔️ 正在对比常用城市...")
            if self.weather_handlers is not None:
                from core.handlers.common import recent_locations

                recents = recent_locations(context.chat_data, context.user_data, limit=4)
                locs = [item["coords"] or item["name"] for item in recents if item.get("coords") or item.get("name")]
                if len(locs) >= 2:
                    _ = await self.weather_handlers.send_compare(update, context, locs)
                    return
            await self._notify(update, context, "⚠️ 请先查询至少 2 个城市，或使用 /compare 北京 上海")
            return

        if action == "cmpcard" and location:
            _ = await self._safe_answer(query, "🪪 正在生成对比长图...")
            if self.weather_handlers is not None:
                locs = list(self.weather_handlers.resolve_compare_locations(location))
                if locs and await self.weather_handlers.send_compare_card_image(update, context, locs):
                    return
            await self._notify(update, context, "⚠️ 该对比会话已过期，请重新发送 /compare 城市1 城市2")
            return

        if action == "cmpref" and location:
            _ = await self._safe_answer(query, "🔄 正在刷新对比...")
            if self.weather_handlers is not None:
                locs = list(self.weather_handlers.resolve_compare_locations(location))
                if locs:
                    await self._handle_compare_refresh(update, context, locs, location)
                    return
            await self._notify(update, context, "⚠️ 该对比会话已过期，请重新发送 /compare 城市1 城市2")
            return

        _ = await query.answer()

    async def _handle_compare_refresh(
        self,
        update: Update,
        context: BotContext,
        locations: list[str],
        token: str,
    ) -> None:
        query = update.callback_query
        if query is None:
            return
        results = await asyncio.gather(
            *(
                self.deps.weather_service.get_fused_weather(loc, profile="card", refresh_qweather=True)
                for loc in locations[:4]
            ),
            return_exceptions=True,
        )
        weathers = [item for item in results if isinstance(item, WeatherData)]
        if len(weathers) < 2:
            await self._notify(update, context, "⚠️ 刷新失败，请稍后重试")
            return
        keyboard = get_compare_keyboard(weathers, token)
        message = query.message
        if (
            message is not None
            and rich.supports(FEATURE_EDIT)
            and await rich.edit_rich(
                context.bot,
                chat_id=message.chat.id,
                message_id=message.message_id,
                blocks=build_compare_blocks(weathers),
                reply_markup=keyboard,
            )
        ):
            return
        try:
            _ = await query.edit_message_text(
                format_compare_response(weathers),
                parse_mode=ParseMode.MARKDOWN_V2,
                reply_markup=keyboard,
            )
        except Exception as e:
            if "Message is not modified" not in str(e):
                logger.debug(f"Compare refresh failed: {e}")

    async def _handle_weather_choice(
        self,
        update: Update,
        context: BotContext,
        data_parts: list[str],
    ):
        """City choice / text-weather button: tq|{coords}|{view}|{start_day}|{limit}"""
        query = update.callback_query
        if query is None:
            return
        coords = data_parts[1]
        view_type = data_parts[2] if len(data_parts) > 2 else "default"
        try:
            start_day = int(data_parts[3]) if len(data_parts) > 3 else 0
        except ValueError:
            start_day = 0
        try:
            limit = int(data_parts[4]) if len(data_parts) > 4 else 0
        except ValueError:
            limit = 0

        if query.inline_message_id:
            # Inline has no chat to send into, so edit the message in place
            # back to a chart-free weather view. Defer answering on error so
            # Telegram actually renders the alert instead of rejecting a 2nd answer.
            try:
                weather_data = await self.deps.weather_service.get_fused_weather(
                    coords, profile=profile_for_view(view_type)
                )
            except Exception as e:
                logger.error(f"Inline text-weather fetch failed: {e}")
                weather_data = None
            if not weather_data:
                await self._notify(update, context, "未获取到天气数据")
                return
            if await edit_weather_view(
                context,
                weather_data,
                inline_message_id=query.inline_message_id,
                view_type=view_type,
                days=limit or None,
                start_day=start_day,
                reply_markup=get_weather_keyboard(
                    coords,
                    show_charts=True,
                    coords=weather_data.coords,
                    view_type=view_type,
                ),
            ):
                _ = await self._safe_answer(query)
                return
            await self._notify(
                update,
                context,
                "⚠️ 这条消息里无法切回文字天气，请在聊天中发送 /tq 城市。",
            )
            return
        _ = await self._safe_answer(query, "⏳ 查询中...")
        if self.weather_handlers is None:
            await self._notify(update, context, "❌ 功能暂不可用")
            return
        await self.weather_handlers.send_weather(
            update,
            context,
            coords,
            view_type=view_type,
            start_day=start_day,
            limit=limit or None,
        )
        # Retire chooser buttons so the list cannot be tapped repeatedly —
        # but only on pure choosers. Push messages and chart cards carry a
        # tq| button next to others that must stay usable.
        markup = query.message.reply_markup if isinstance(query.message, Message) else None
        rows = markup.inline_keyboard if markup else ()
        only_tq = bool(rows) and all(
            isinstance(button.callback_data, str) and button.callback_data.startswith("tq|") for row in rows for button in row
        )
        if only_tq:
            try:
                _ = await query.edit_message_reply_markup(reply_markup=None)
            except Exception:
                pass

    async def _handle_report(self, update: Update, context: BotContext, location: str):
        query = update.callback_query
        if query is None:
            return
        if self.report_handlers is None or not self.deps.llm_service.provider:
            await self._notify(update, context, "⚠️ AI 日报功能未配置。")
            return

        _ = await self._safe_answer(query, "🤖 正在生成 AI 日报...")
        if query.inline_message_id:
            await self.report_handlers.send_inline_report(context, location, query.inline_message_id)
            return
        try:
            weather_data = await self.deps.weather_service.get_fused_weather(location, profile="full")
            if not weather_data:
                await self._notify(update, context, "未获取到天气数据")
                return
            await self.report_handlers.send_report_for_weather(update, context, weather_data)
        except Exception as e:
            logger.error(f"Report button failed: {e}")
            await self._notify(update, context, "❌ 生成日报失败，请稍后重试。")

    async def _handle_rain_level(
        self,
        update: Update,
        context: BotContext,
        data_parts: list[str],
    ):
        """Change a rain subscription's sensitivity from /rain_my: lvl|{index}|{level}"""
        from core.handlers.subscriptions import can_manage_group_subscription, set_rain_level
        from core.scheduler import rain_level_hint, rain_level_label

        query = update.callback_query
        if query is None:
            return
        if context.chat_data is None:
            _ = await self._safe_answer(query)
            return
        record = get_subscription(context.chat_data, "rain", data_parts[1])
        if record is not None and not await can_manage_group_subscription(update, context, record):
            _ = await self._safe_answer(query, "⚠️ 仅群管理员或创建者可修改本群订阅", show_alert=True)
            return
        level = data_parts[2]

        location = set_rain_level(context.chat_data, data_parts[1], level)
        if location is None:
            _ = await self._safe_answer(query, "列表已变化，已刷新")
        else:
            _ = await self._safe_answer(
                query, f"✅ {location}：{rain_level_label(level)}——{rain_level_hint(level)}"
            )
        await self._refresh_subscription_list(query, context, "rain")

    async def _handle_daily_time(
        self,
        update: Update,
        context: BotContext,
        data_parts: list[str],
    ):
        """Change a daily brief's push time from /daily_my: dtime|{index}|{HH:MM}"""
        from core.handlers.subscriptions import can_manage_group_subscription, set_daily_time

        query = update.callback_query
        if query is None:
            return
        if context.chat_data is None:
            _ = await self._safe_answer(query)
            return
        record = get_subscription(context.chat_data, "daily", data_parts[1])
        if record is not None and not await can_manage_group_subscription(update, context, record):
            _ = await self._safe_answer(query, "⚠️ 仅群管理员或创建者可修改本群订阅", show_alert=True)
            return

        location = set_daily_time(context.chat_data, data_parts[1], data_parts[2])
        if location is None:
            _ = await self._safe_answer(query, "列表已变化，已刷新")
        else:
            _ = await self._safe_answer(query, f"✅ {location}：每天 {data_parts[2]} 推送")
        await self._refresh_subscription_list(query, context, "daily")

    async def _refresh_subscription_list(self, query: CallbackQuery, context: BotContext, kind: SubscriptionKind) -> None:
        """Re-render the card in place so the message always matches stored state."""
        from core.handlers.subscriptions import (
            build_empty_subscription_blocks,
            build_subscription_blocks,
            render_empty_card,
            render_subscription_list,
        )
        from services.telegram_rich import FEATURE_EDIT, rich

        if context.chat_data is None:
            return
        message = query.message
        chat = message.chat if message is not None else None
        ephemeral_id = self._ephemeral_message_id(query)
        text, keyboard = render_subscription_list(context.chat_data, kind)
        if text is None:
            # Empty state still offers a way forward (➕ last city / flip card).
            text, keyboard = render_empty_card(context.chat_data, kind)
            if (
                ephemeral_id is not None
                and chat is not None
                and await rich.edit_ephemeral(
                    context.bot,
                    chat_id=chat.id,
                    receiver_user_id=query.from_user.id,
                    ephemeral_message_id=ephemeral_id,
                    text=text,
                    reply_markup=keyboard,
                )
            ):
                return
            if (
                message is not None
                and chat is not None and chat.type == "private"
                and rich.supports(FEATURE_EDIT)
                and await rich.edit_rich(
                    context.bot,
                    chat_id=chat.id,
                    message_id=message.message_id,
                    blocks=build_empty_subscription_blocks(kind),
                    reply_markup=keyboard,
                )
            ):
                return
            try:
                _ = await query.edit_message_text(text, reply_markup=keyboard)
            except Exception as e:
                if "Message is not modified" not in str(e):
                    logger.debug(f"Subscription list refresh failed: {e}")
            return

        if (
            ephemeral_id is not None
            and chat is not None
            and await rich.edit_ephemeral(
                context.bot,
                chat_id=chat.id,
                receiver_user_id=query.from_user.id,
                ephemeral_message_id=ephemeral_id,
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard,
            )
        ):
            return

        # Rich edit only in private chats: group cards are ephemeral fallbacks,
        # and a failing edit there must not strike out FEATURE_EDIT globally.
        if (
            message is not None
            and chat is not None and chat.type == "private"
            and rich.supports(FEATURE_EDIT)
        ):
            edited = await rich.edit_rich(
                context.bot,
                chat_id=chat.id,
                message_id=message.message_id,
                blocks=build_subscription_blocks(context.chat_data, kind),
                reply_markup=keyboard,
            )
            if edited:
                return
        try:
            _ = await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=keyboard)
        except Exception as e:
            if "Message is not modified" not in str(e):
                logger.debug(f"Subscription list refresh failed: {e}")

    async def _handle_unsubscribe(
        self,
        update: Update,
        context: BotContext,
        data_parts: list[str],
    ):
        """One-tap unsubscribe from the /rain_my and /daily_my lists."""
        from core.handlers.subscriptions import can_manage_group_subscription, remove_subscription_entry

        query = update.callback_query
        if query is None:
            return
        kind = data_parts[1]
        if context.chat_data is None:
            _ = await self._safe_answer(query)
            return
        if kind not in {"daily", "rain"}:
            _ = await query.answer()
            return

        selected_kind: SubscriptionKind = "daily" if kind == "daily" else "rain"
        record = get_subscription(context.chat_data, selected_kind, data_parts[2])
        if record is not None and not await can_manage_group_subscription(update, context, record):
            _ = await self._safe_answer(query, "⚠️ 仅群管理员或创建者可取消本群订阅", show_alert=True)
            return
        removed = remove_subscription_entry(context.chat_data, selected_kind, data_parts[2])
        if removed is None:
            # List changed since the message was rendered; refresh it below.
            _ = await self._safe_answer(query, "列表已变化，已刷新")
        else:
            _ = await self._safe_answer(query, f"✅ 已取消 {removed}")

        await self._refresh_subscription_list(query, context, selected_kind)

    async def _handle_chart(self, update: Update, context: BotContext, data_parts: list[str]):
        query = update.callback_query
        if query is None:
            return
        location = data_parts[1] if len(data_parts) > 1 else "北京"
        chart_type = normalize_chart_type(data_parts[2] if len(data_parts) > 2 else "temp")
        profile = CHART_PROFILES[chart_type]

        try:
            weather_data = await self.deps.weather_service.get_fused_weather(location, profile=profile)
        except Exception as e:
            logger.error(f"Chart data fetch error: {e}")
            await self._notify(update, context, "图表数据获取失败")
            return

        if not weather_data:
            await self._notify(update, context, "未获取到天气数据")
            return

        caption = get_chart_caption(weather_data, chart_type)
        is_inline = query.inline_message_id is not None

        # Snapshot warning validity for both the artwork and its Telegram file ID.
        as_of = datetime.now(timezone.utc) if chart_type == "card" else None
        file_id = await get_cached_chart_file_id(weather_data, chart_type, as_of=as_of)
        if is_inline and not file_id:
            file_id = await get_or_create_chart_file_id(context.bot, weather_data, chart_type, as_of=as_of)

        if file_id and is_inline:
            # Embed the chart INSIDE the rich weather message instead of
            # turning the message into a photo. editMessageMedia would make
            # it a media message, and Bot API cannot edit media back to
            # text — the 「📝 文字天气」 button would dead-end (and captions
            # cap at 1024 chars, too short for most views anyway).
            keyboard = get_weather_keyboard(
                location, mode="chart", coords=weather_data.coords
            )
            if await edit_weather_view(
                context,
                weather_data,
                inline_message_id=query.inline_message_id,
                chart=PreparedChart(
                    chart_type=chart_type, caption=caption, file_id=file_id
                ),
                reply_markup=keyboard,
            ):
                return
            try:
                _ = await query.edit_message_media(
                    media=InputMediaPhoto(media=file_id, caption=caption),
                    reply_markup=keyboard,
                )
            except Exception as e:
                logger.error(f"Inline chart edit failed: {e}")
                await self._notify(update, context, "❌ 更新图表失败")
            return

        img_bytes: bytes | None = None
        if not file_id:
            img_bytes = await render_chart_bytes_async(weather_data, chart_type, as_of=as_of)
            if not img_bytes:
                await self._notify(update, context, "⚠️ 暂无图表数据")
                return

        if is_inline:
            if chart_type == "card":
                await self._notify(update, context, "⚠️ 这条消息里暂时无法生成天气卡片，请私聊 Bot 发送「/card 城市」查看。")
            else:
                await self._notify(update, context, "⚠️ 这条消息里暂时无法生成图表，请私聊 Bot 发送「/chart 城市」查看。")
            return

        keyboard = get_weather_keyboard(location, mode="chart", coords=weather_data.coords)

        def make_media() -> str | InputFile:
            if file_id:
                return file_id
            assert img_bytes is not None
            return InputFile(io.BytesIO(img_bytes), filename=f"{chart_type}.png")

        if isinstance(query.message, Message) and query.message.photo:
            try:
                edited = await query.edit_message_media(
                    media=InputMediaPhoto(media=make_media(), caption=caption),
                    reply_markup=keyboard,
                )
                if not file_id and isinstance(edited, Message):
                    await remember_chart_file_id(weather_data, chart_type, edited, as_of=as_of)
                return
            except Exception as e:
                if "message is not modified" in str(e).lower():
                    return
                logger.debug(f"Edit photo message failed, falling back to send_photo: {e}")

        sent = await context.bot.send_photo(
            chat_id=query.message.chat.id if query.message is not None else query.from_user.id,
            message_thread_id=topic_id(update),
            photo=make_media(),
            caption=caption,
            reply_markup=keyboard,
        )
        if not file_id:
            await remember_chart_file_id(weather_data, chart_type, sent, as_of=as_of)

    @staticmethod
    def _parse_view_parts(data_parts: list[str]) -> tuple[str, int, int]:
        view = data_parts[2] if len(data_parts) > 2 else "default"
        try:
            start_day = int(data_parts[3]) if len(data_parts) > 3 else 0
        except ValueError:
            start_day = 0
        try:
            limit = int(data_parts[4]) if len(data_parts) > 4 else 0
        except ValueError:
            limit = 0
        return view, start_day, limit

    async def _handle_view_switch(
        self,
        update: Update,
        context: BotContext,
        data_parts: list[str],
    ):
        """Edit the weather message in place to another view — no re-send spam."""
        query = update.callback_query
        if query is None:
            return
        location = data_parts[1]
        view, start_day, limit = self._parse_view_parts(data_parts)

        photo_message = isinstance(query.message, Message) and query.message.caption is not None
        # Photo captions cannot hold the longer views reliably — send the view
        # as a fresh message instead of dead-ending with an alert.
        _ = await self._safe_answer(query, "已用新消息发送" if photo_message else "⏳ 切换中...")
        try:
            weather_data = await self.deps.weather_service.get_fused_weather(
                location,
                profile=profile_for_view(view),
            )
            if not weather_data:
                await self._notify(update, context, "未获取到天气数据")
                return

            keyboard = get_weather_keyboard(
                location,
                show_charts=True,
                coords=weather_data.coords,
                view_type=view,
                start_day=start_day,
                limit=limit or None,
            )
            chat_id = query.message.chat.id if query.message is not None else None
            chart = None
            if (
                query.inline_message_id is None
                and chat_id is not None
                and self.weather_handlers is not None
            ):
                chart = (
                    await self.weather_handlers.prepare_auto_chart(
                        weather_data, view, start_day=start_day
                    )
                    if view == "daily" and start_day > 0
                    else await self.weather_handlers.prepare_auto_chart(weather_data, view)
                )
            if photo_message and query.message is not None:
                from core.handlers.messages import send_weather_view

                _ = await send_weather_view(
                    context,
                    query.message.chat.id,
                    weather_data,
                    view_type=view,
                    days=limit or None,
                    start_day=start_day,
                    message_thread_id=topic_id(update),
                    reply_markup=keyboard,
                    chart=chart,
                )
                return
            if await edit_weather_view(
                context,
                weather_data,
                chat_id=query.message.chat.id if query.message else None,
                message_id=query.message.message_id if query.message else None,
                inline_message_id=query.inline_message_id,
                view_type=view,
                days=limit or None,
                start_day=start_day,
                reply_markup=keyboard,
                chart=chart,
            ):
                return

            text = format_weather_response(
                weather_data, view_type=view, days=limit or None, start_day=start_day
            )
            try:
                _ = await query.edit_message_text(
                    text=text,
                    parse_mode=ParseMode.MARKDOWN_V2,
                    reply_markup=keyboard,
                )
            except Exception as e:
                if "Message is not modified" in str(e):
                    _ = await self._safe_answer(query, "已是当前内容")
                    return
                raise
        except Exception as e:
            logger.error(f"View switch failed: {e}")
            await self._notify(update, context, "切换失败，请稍后重试")

    async def _handle_refresh(self, update: Update, context: BotContext, data_parts: list[str]):
        query = update.callback_query
        if query is None:
            return
        location = data_parts[1]
        view, start_day, limit = self._parse_view_parts(data_parts)
        try:
            weather_data = await self.deps.weather_service.get_fused_weather(
                location,
                profile=profile_for_view(view),
                refresh_qweather=True,
            )
            if not weather_data:
                await self._notify(update, context, "未获取到天气数据")
                return

            is_inline = query.inline_message_id is not None
            keyboard = get_weather_keyboard(
                location,
                show_charts=True,
                coords=weather_data.coords,
                view_type=view,
                start_day=start_day,
                limit=limit or None,
            )

            chart = None
            chart_chat_id = query.message.chat.id if query.message is not None else None
            if (
                query.inline_message_id is None
                and chart_chat_id is not None
                and self.weather_handlers is not None
            ):
                chart = (
                    await self.weather_handlers.prepare_auto_chart(
                        weather_data, view, start_day=start_day
                    )
                    if view == "daily" and start_day > 0
                    else await self.weather_handlers.prepare_auto_chart(weather_data, view)
                )

            is_caption = isinstance(query.message, Message) and bool(query.message.caption)
            if not is_caption and await edit_weather_view(
                context,
                weather_data,
                chat_id=query.message.chat.id if query.message else None,
                message_id=query.message.message_id if query.message else None,
                inline_message_id=query.inline_message_id,
                view_type=view,
                days=limit or None,
                start_day=start_day,
                reply_markup=keyboard,
                chart=chart,
            ):
                return

            text = format_weather_response(
                weather_data, view_type=view, days=limit or None, start_day=start_day
            )
            try:
                if is_caption:
                    _ = await query.edit_message_caption(
                        caption=text,
                        parse_mode=ParseMode.MARKDOWN_V2,
                        reply_markup=keyboard,
                    )
                else:
                    _ = await query.edit_message_text(
                        text=text,
                        parse_mode=ParseMode.MARKDOWN_V2,
                        reply_markup=keyboard,
                    )
            except Exception as e:
                if "Message is not modified" in str(e):
                    return
                if is_inline:
                    try:
                        _ = await query.edit_message_caption(
                            caption=text,
                            parse_mode=ParseMode.MARKDOWN_V2,
                            reply_markup=keyboard,
                        )
                        return
                    except Exception:
                        pass
                logger.error(f"Refresh edit failed: {e}")
                await self._notify(update, context, "刷新失败")
        except Exception as e:
            logger.error(f"Refresh failed: {e}")
            await self._notify(update, context, "刷新出错")

    async def _handle_subscribe(
        self, update: Update, context: BotContext,
        location: str, kind: SubscriptionKind = "rain",
    ):
        query = update.callback_query
        if query is None:
            return
        if query.inline_message_id:
            await self._notify(update, context, "请在与 Bot 的私聊或群组中订阅。")
            return
        _ = await self._safe_answer(query, "正在处理订阅…")
        handler = self.subscription_handlers
        if handler is None:
            from core.handlers.subscriptions import SubscriptionHandlers
            handler = SubscriptionHandlers(self.deps)
        await handler.subscribe_location(
            update, context, location, "daily" if kind == "daily" else "rain",
        )
