from core.handlers.common import parse_weather_request
from domain.locations import parse_coordinates
from domain.models import WeatherData
from core.handlers.common import last_location
from adapters.qweather import profile_for_view
from core.contexts import BotContext
from typing import final
import io
from datetime import datetime, timezone
from html import escape

from loguru import logger
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputFile,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.constants import ChatAction, ChatType, ParseMode

from core.config import settings
from core.handlers.common import (
    BotDependencies,
    fire_and_forget,
    join_location_args,
    parse_chart_request,
    parse_location_and_view,
)
from core.handlers.messages import send_photo, send_text, send_weather_view, topic_id
from services.chart_cache import (
    ChartType,
    PreparedChart,
    CHART_PROFILES,
    get_cached_chart_file_id,
    get_chart_caption,
    normalize_chart_type,
    prepare_chart,
    remember_chart_file_id,
    render_chart_bytes_async,
)
from services.telegram_rich import FEATURE_SEND, rich
from services.visualizer import Visualizer
from core.handlers.guide import GUIDE_DEFAULT_PAGE
from utils.formatter import (
    callback_location_token,
    get_weather_keyboard,
    styled_button,
)


def _looks_like_coords(text: str) -> bool:
    parts = text.split(",")
    if len(parts) != 2:
        return False
    try:
        _ = float(parts[0])
        _ = float(parts[1])
    except ValueError:
        return False
    return True


def select_auto_chart_type(data: WeatherData, view_type: str) -> str | None:
    """Choose the chart that best answers the current weather view.

    The default card carries no chart on purpose: a picture makes the message
    heavy and slow for everyone, while only some people want it. 温度图 /
    降水图 / 逐日图 are one tap away on the keyboard. A chart is auto-attached
    only when the user has already asked for that specific subject by
    switching the view.
    """
    _ = data  # The chosen view determines which forecast chart to show.
    if not settings.enable_weather_plots:
        return None
    if view_type in ("default", "hourly", "indices"):
        return None
    if view_type == "daily":
        return "daily"
    if view_type == "rain":
        return "rain"
    return None


@final
class WeatherHandlers:
    def __init__(self, deps: BotDependencies):
        self.deps = deps

    async def prepare_auto_chart(self, data: WeatherData, view_type: str) -> PreparedChart | None:
        """Prepare the chart embedded in the same rich weather message."""
        if not rich.supports(FEATURE_SEND):
            return None
        chart_type = select_auto_chart_type(data, view_type)
        if chart_type is None:
            return None
        try:
            return await prepare_chart(data, chart_type)
        except Exception as error:
            logger.warning(f"Auto chart preparation failed, continuing with text weather: {error}")
            return None

    async def start(self, update: Update, context: BotContext):
        if update.effective_chat is None:
            return
        """/start - 三行欢迎 + 快速开始按钮卡，不再是命令墙。"""
        from services.telegram_rich import FEATURE_SEND, bold, code, heading, paragraph, rich

        chat = update.effective_chat
        thread = topic_id(update)
        last = last_location(context.chat_data, context.user_data)

        # Quick-start card: the things a new user actually does next.
        if last.get("name"):
            token = callback_location_token(last["name"], last.get("coords"))
            subscribe_row = [
                styled_button(
                    f"🔔 订阅{last['name']}降雨", style="success", callback_data=f"sub|{token}"
                ),
                styled_button(f"📅 订阅{last['name']}简报", callback_data=f"dsub|{token}"),
            ]
        else:
            subscribe_row = [
                styled_button("🔔 降雨提醒", style="success", callback_data="submy|rain"),
                styled_button("📅 早安简报", callback_data="submy|daily"),
            ]
        quick_keyboard = InlineKeyboardMarkup([
            subscribe_row,
            [styled_button("📖 使用指南", callback_data=f"help|{GUIDE_DEFAULT_PAGE}")],
        ])

        if chat and chat.type == ChatType.PRIVATE:
            # Message 1: how to query. (A reply keyboard cannot share a message
            # with inline buttons, hence the two-message split.)
            location_keyboard = ReplyKeyboardMarkup(
                [[KeyboardButton("📍 发送我的位置", request_location=True)]],
                resize_keyboard=True,
                one_time_keyboard=True,
                input_field_placeholder="直接发城市名，如：北京 明天",
            )
            intro_sent = None
            if rich.supports(FEATURE_SEND):
                intro_sent = await rich.send_rich(
                    context.bot,
                    chat.id,
                    blocks=[
                        heading(["👋 你好，我是 ", bold("DomoWeather")], size=3),
                        paragraph(["查天气：直接发城市名，例如 ", code("北京"), " 或 ", code("北京明天")]),
                        paragraph("也可以点下面的按钮发送位置 📍"),
                    ],
                    message_thread_id=thread,
                    reply_markup=location_keyboard,
                )
            if intro_sent is None:
                _ = await send_text(
                    update,
                    context,
                    "👋 你好，我是 <b>DomoWeather</b>。\n\n"
                    + "查天气：<b>直接发城市名</b>就行，比如 <code>北京</code> 或 <code>北京明天</code>；\n"
                    + "也可以点下面的按钮发送位置📍",
                    parse_mode=ParseMode.HTML,
                    reply_markup=location_keyboard,
                )

            quick_sent = None
            if rich.supports(FEATURE_SEND):
                quick_sent = await rich.send_rich(
                    context.bot,
                    chat.id,
                    blocks=[paragraph("下雨提前叫我、每天早上一份 AI 简报——点这里开启：")],
                    message_thread_id=thread,
                    reply_markup=quick_keyboard,
                )
            if quick_sent is None:
                _ = await send_text(
                    update,
                    context,
                    "下雨提前叫我、每天早上一份 AI 简报——点这里开启：",
                    reply_markup=quick_keyboard,
                )
            return

        group_sent = None
        if rich.supports(FEATURE_SEND):
            group_sent = await rich.send_rich(
                context.bot,
                chat.id,
                blocks=[
                    heading(["👋 大家好，我是 ", bold("DomoWeather")], size=4),
                    paragraph(["查天气：", code("/tq 城市名")]),
                    paragraph("订阅降雨提醒/早安简报请点下面按钮（群共享）。"),
                ],
                message_thread_id=thread,
                reply_markup=quick_keyboard,
            )
        if group_sent is None:
            _ = await send_text(
                update,
                context,
                "👋 大家好，我是 <b>DomoWeather</b>。\n"
                + "查天气：<code>/tq 城市名</code>；订阅降雨提醒/早安简报点下面的按钮（群共享）。",
                parse_mode=ParseMode.HTML,
                reply_markup=quick_keyboard,
            )

    async def handle_unknown_command(self, update: Update, context: BotContext):
        """私聊里打错的命令给出一条活路，而不是已读不回。"""
        message = update.effective_message
        text = (message.text or "").strip() if message else ""
        # /tq北京 —— 命令和参数黏在一起的常见手误
        if text.startswith("/tq") and len(text) > 3 and not text[3].isspace():
            context.args = text[3:].split()
            await self.handle_weather_request(update, context)
            return
        _ = await send_text(
            update,
            context,
            "🤔 不认识这个命令。查天气可以<b>直接发城市名</b>（如 北京）；全部玩法见 /help",
            parse_mode=ParseMode.HTML,
        )

    async def _send_chart_for_location(
        self,
        update: Update,
        context: BotContext,
        location: str,
        chart_type: ChartType,
    ) -> None:
        if update.effective_chat is None:
            return
        fire_and_forget(
            context,
            context.bot.send_chat_action(
                chat_id=update.effective_chat.id, message_thread_id=topic_id(update), action=ChatAction.UPLOAD_PHOTO
            ),
        )

        profile = CHART_PROFILES[chart_type]

        try:
            data = await self.deps.weather_service.get_fused_weather(location, profile=profile)
        except Exception as e:
            logger.error(f"获取天气数据失败: {e}")
            _ = await send_text(update, context, "❌ 系统繁忙，请稍后再试")
            return

        if not data:
            _ = await send_text(update, context, "⚠️ 未获取到天气数据，请检查城市名称")
            return

        caption = get_chart_caption(data, chart_type)
        # Snapshot warning validity for both the artwork and its Telegram file ID.
        as_of = datetime.now(timezone.utc) if chart_type == "card" else None
        file_id = await get_cached_chart_file_id(data, chart_type, as_of=as_of)
        if file_id:
            _ = await context.bot.send_photo(
                chat_id=update.effective_chat.id,
                photo=file_id,
                message_thread_id=topic_id(update),
                caption=caption,
                reply_markup=get_weather_keyboard(location, mode="chart", coords=data.coords),
            )
            return

        img_bytes = await render_chart_bytes_async(data, chart_type, as_of=as_of)
        if not img_bytes:
            _ = await send_text(
                update,
                context,
                f"⚠️ 暂无{caption.split(' ', 1)[-1]}数据。试试其他图表：",
                reply_markup=get_weather_keyboard(location, mode="chart", coords=data.coords),
            )
            return

        sent = await send_photo(
            update,
            context,
            photo=InputFile(io.BytesIO(img_bytes), filename=f"{location}_{chart_type}.png"),
            caption=caption,
            reply_markup=get_weather_keyboard(location, mode="chart", coords=data.coords),
        )
        if sent is not None:
            await remember_chart_file_id(data, chart_type, sent, as_of=as_of)

    async def card(self, update: Update, context: BotContext):
        """/card [城市] -> 生成 PNG 天气卡片"""
        if update.effective_chat is None:
            return
        args = list(context.args) if context.args else []
        if args:
            location = join_location_args(args)
        else:
            last = last_location(context.chat_data, context.user_data)
            if last and last.get("coords"):
                location = last["coords"]
            else:
                _ = await send_text(
                    update,
                    context,
                    "⚠️ 用法：/card [城市]\n\n"
                    + "示例：\n"
                    + "• <code>/card 北京</code> - 生成北京天气卡片\n"
                    + "• 先查一次天气后可直接发 <code>/card</code>",
                    parse_mode=ParseMode.HTML,
                )
                return

        await self._send_chart_for_location(update, context, location, "card")

    async def chart(self, update: Update, context: BotContext):
        if update.effective_chat is None:
            return
        """/chart [城市] [daily|hourly|rain|card] -> 发送趋势图或天气卡片"""
        args = context.args
        if not args:
            # Same convention as bare /tq: fall back to the last queried city.
            last = last_location(context.chat_data, context.user_data)
            if last and last.get("coords"):
                args = [last["coords"]]
            else:
                _ = await send_text(
                    update,
                    context,
                    "⚠️ 用法：/chart 城市 [daily|hourly|rain|card]\n\n"
                    + "示例：\n"
                    + "• <code>/chart 北京</code> - 逐小时温度图\n"
                    + "• <code>/chart 上海 daily</code> - 逐日温度图\n"
                    + "• <code>/chart 广州 rain</code> - 逐小时降水概率\n"
                    + "• <code>/chart 潮安 card</code> - 天气卡片",
                    parse_mode=ParseMode.HTML,
                )
                return

        location, requested_chart_type = parse_chart_request(list(args))
        chart_type = normalize_chart_type(requested_chart_type)
        await self._send_chart_for_location(update, context, location, chart_type)

    async def handle_weather_request(self, update: Update, context: BotContext):
        """Handle /tq and location weather requests."""
        message = update.effective_message
        if message is None:
            return

        location_query = None
        view_type = "default"
        start_day = 0
        limit = None

        if message.location:
            location_query = f"{message.location.longitude},{message.location.latitude}"
        elif context.args:
            location_query, view_type, start_day, limit = parse_location_and_view(list(context.args))
        else:
            # 无参数时回落到上次查询的城市，新用户才给用法提示。
            last = last_location(context.chat_data, context.user_data)
            if last["coords"]:
                location_query = last["coords"]
            else:
                location_keyboard = None
                chat = update.effective_chat
                if chat and chat.type == ChatType.PRIVATE:
                    location_keyboard = ReplyKeyboardMarkup(
                        [[KeyboardButton("📍 发送我的位置", request_location=True)]],
                        resize_keyboard=True,
                        one_time_keyboard=True,
                        input_field_placeholder="直接发城市名，如：北京",
                    )
                _ = await send_text(
                    update,
                    context,
                    "想查哪里？直接发城市名（如 北京），或点按钮发送位置📍",
                    reply_markup=location_keyboard,
                )
                return

        if not location_query:
            _ = await send_text(update, context, "请提供城市名称或定位，例如：/tq 北京（也可以直接发送城市名）")
            return

        # Feedback rides in the background — it must not delay the fetch.
        fire_and_forget(context, message.set_reaction("👀"))

        # 同名城市（如"朝阳"）静默取第一个匹配容易查错地方；
        # 有多个精确同名候选时让用户点选。
        if message.location is None and not _looks_like_coords(location_query):
            if await self._offer_geo_choices(update, context, location_query, view_type, start_day, limit):
                return

        await self.send_weather(update, context, location_query, view_type, start_day, limit)

    async def typhoon(self, update: Update, context: BotContext):
        """/typhoon [城市] - 当前活跃台风，并判断对该地点的影响"""
        from services.telegram_rich import FEATURE_SEND, rich
        from services.typhoon import assess_storms, format_threat_summary
        from utils.rich_formatter import build_active_typhoon_blocks, build_typhoon_push_blocks

        if not settings.enable_typhoon_alerts:
            _ = await send_text(update, context, "⚠️ 台风功能已关闭（ENABLE_TYPHOON_ALERTS=false）。")
            return

        if update.effective_chat is None:
            return
        fire_and_forget(
            context,
            context.bot.send_chat_action(chat_id=update.effective_chat.id, message_thread_id=topic_id(update), action=ChatAction.TYPING),
        )
        try:
            storms = await self.deps.weather_service.qweather.get_active_storms(settings.typhoon_basin)
        except Exception as e:
            logger.error(f"Typhoon lookup failed: {e}")
            _ = await send_text(update, context, "❌ 台风数据获取失败，请稍后再试。")
            return

        if not storms:
            _ = await send_text(
                update,
                context,
                f"🌀 当前 {settings.typhoon_basin} 洋盆没有活跃台风。\n"
                + "（和风天气目前仅提供西北太平洋 NP 洋盆数据）",
            )
            return

        # With a location we can say whether it actually reaches the user.
        location = join_location_args(list(context.args)) if context.args else None
        if not location and context.chat_data:
            last = last_location(context.chat_data)
            location = last["coords"] or None

        threats = []
        location_name = ""
        if location:
            try:
                data = await self.deps.weather_service.get_fused_weather(location, profile="rain")
            except Exception as e:
                logger.debug(f"Typhoon location lookup failed: {e}")
                data = None
            if data is not None:
                location_name = data.location_name
                coords = parse_coordinates(data.coords)
                if coords is not None:
                    threats = assess_storms(storms, coords[0], coords[1])

        if threats:
            for threat in threats[:2]:
                blocks = build_typhoon_push_blocks(threat, location_name)
                if rich.supports(FEATURE_SEND):
                    sent = await rich.send_rich(
                        context.bot, update.effective_chat.id, message_thread_id=topic_id(update), blocks=blocks
                    )
                    if sent is not None:
                        continue
                _ = await send_text(
                    update,
                    context,
                    f"🌀 <b>{escape(format_threat_summary(threat))}</b>\n"
                    + f"{escape(location_name)} · 距中心约 {threat.distance_km:.0f}km",
                    parse_mode=ParseMode.HTML,
                )
            return

        lines = ["🌀 <b>当前活跃台风</b>"]
        for storm in storms:
            bits = [f"• <b>{escape(storm.display_name)}</b>"]
            if storm.now is not None:
                from services.typhoon import storm_type_label

                bits.append(storm_type_label(storm.now.type))
                bits.append(f"{storm.now.lat:.1f}°N {storm.now.lon:.1f}°E")
            lines.append(" · ".join(bits))
        if location_name:
            lines.append(
                f"\n对 {escape(location_name)} 暂无明显影响。"
                + "订阅了降雨提醒的城市，台风逼近时会自动推送，无需手动查。"
            )
        else:
            lines.append("\n发送 /typhoon 城市 可判断对该地点的影响。")
        if rich.supports(FEATURE_SEND):
            sent = await rich.send_rich(
                context.bot,
                update.effective_chat.id,
                blocks=build_active_typhoon_blocks(storms, location_name),
                message_thread_id=topic_id(update),
            )
            if sent is not None:
                return
        _ = await send_text(update, context, "\n".join(lines), parse_mode=ParseMode.HTML)

    async def tide(self, update: Update, context: BotContext):
        """/tide [城市] - 最近潮汐站的当日高低潮"""
        from services.chart_cache import run_chart_render
        from services.telegram_rich import FEATURE_SEND, photo_block, rich
        from utils.rich_formatter import build_tide_blocks

        if not settings.enable_tide:
            _ = await send_text(update, context, "⚠️ 潮汐功能已关闭（ENABLE_TIDE=false）。")
            return

        location = join_location_args(list(context.args)) if context.args else None
        if not location and context.chat_data:
            last = last_location(context.chat_data)
            location = last["coords"] or None
        if not location:
            _ = await send_text(update, context, "请提供城市或位置，例如：/tide 青岛")
            return

        if update.effective_chat is None:
            return
        fire_and_forget(
            context,
            context.bot.send_chat_action(chat_id=update.effective_chat.id, message_thread_id=topic_id(update), action=ChatAction.TYPING),
        )
        qweather = self.deps.weather_service.qweather
        try:
            loc_info = await qweather.get_geo_location(location)
            if not loc_info:
                _ = await send_text(update, context, f"❌ 找不到地点：{location}")
                return
            lon = float(loc_info["lon"])
            lat = float(loc_info["lat"])
            stations = await qweather.get_tide_stations(lon, lat)
        except Exception as e:
            logger.error(f"Tide station lookup failed: {e}")
            _ = await send_text(update, context, "❌ 潮汐站查询失败，请稍后再试。")
            return

        if not stations:
            name = loc_info.get("name", location)
            token = callback_location_token(name, f"{lon},{lat}")
            _ = await send_text(
                update,
                context,
                f"🌊 {name} 附近没有可用的潮汐站（数据只覆盖沿海主要港口）。",
                reply_markup=InlineKeyboardMarkup([[
                    styled_button("🌤 查看该地天气", callback_data=f"tq|{token}|default|0|0")
                ]]),
            )
            return

        forecast = None
        for station in stations:
            try:
                forecast = await qweather.get_tide(station)
            except Exception as e:
                logger.debug(f"Tide fetch failed for {station.id}: {e}")
                continue
            if forecast is not None:
                break

        if forecast is None:
            _ = await send_text(update, context, "🌊 最近的潮汐站暂无当日数据，请稍后再试。")
            return

        blocks = build_tide_blocks(forecast)
        chart = None
        if settings.enable_weather_plots:
            chart = await run_chart_render(Visualizer.draw_tide_chart, forecast)

        if rich.supports(FEATURE_SEND):
            attachments: dict[str, InputFile] | None = None
            send_blocks = list(blocks)
            if chart:
                send_blocks.insert(2, photo_block("attach://tide_chart", "潮位曲线"))
                attachments = {"tide_chart": InputFile(io.BytesIO(chart), filename="tide.png")}
            if (
                await rich.send_rich(
                    context.bot,
                    update.effective_chat.id,
                    blocks=send_blocks,
                    message_thread_id=topic_id(update),
                    attachments=attachments,
                )
                is not None
            ):
                return

        lines = [f"🌊 <b>{escape(forecast.station.name)} 潮汐</b> · {forecast.date.strftime('%m-%d')}"]
        for item in forecast.extremes:
            label = "🔺 高潮" if item.is_high else "🔻 低潮"
            lines.append(f"{item.time.strftime('%H:%M')} {label} {item.height:.2f} m")
        if not forecast.extremes:
            lines.append("该站当日没有高低潮数据")
        _ = await send_text(update, context, "\n".join(lines), parse_mode=ParseMode.HTML)
        if chart:
            _ = await send_photo(
                update,
                context,
                photo=InputFile(io.BytesIO(chart), filename="tide.png"),
                caption=f"🌊 {forecast.station.name} 潮位曲线",
            )

    async def handle_private_text(self, update: Update, context: BotContext):
        """私聊里直接发城市名即可查天气（支持"北京 明天"等参数写法）。"""
        message = update.effective_message
        if message is None or not message.text:
            return
        text = message.text.strip()
        # 太长/多行/明显闲聊句子安静忽略，放宽到 48 字符以覆盖完整中文区县与英文城市名。
        if not text or len(text) > 48 or "\n" in text or any(ch in text for ch in "。！？!?"):
            return
        context.args = text.split()
        await self.handle_weather_request(update, context)

    async def handle_write_access_allowed(self, update: Update, context: BotContext) -> None:
        """Welcome users invited via Bot API 10.5 ``https://t.me/botinvite/...`` links."""
        message = update.effective_message
        if message is None or message.write_access_allowed is None:
            return
        if message.write_access_allowed.api_kwargs.get("inviter") is None:
            return
        await self.start(update, context)

    async def diag(self, update: Update, context: BotContext) -> None:
        """/diag - 管理员脱敏运行状态自检（仅 SUPER_ADMIN_ID 可用）."""
        user = update.effective_user
        if not settings.super_admin_id or user is None or user.id != settings.super_admin_id:
            return
        from domain.payloads import as_object
        from services.health import get_monitor
        from utils.cache import cache

        monitor = get_monitor(context.application)
        snapshot: dict[str, object] = monitor.snapshot() if monitor is not None else {"status": "unknown", "jobs": {}}
        unsupported = sorted(rich.unsupported_features) or ["无（全部可用）"]
        provider_obj = self.deps.llm_service.provider
        llm_label = f"{settings.llm_provider}/{getattr(provider_obj, 'model', 'none')}" if provider_obj else "disabled"
        cache_stats = cache.stats()
        lines = [
            "🩺 <b>DomoWeather 诊断摘要</b>",
            f"• 总体状态：<code>{escape(str(snapshot.get('status', 'unknown')))}</code>",
            f"• 缓存后端：<code>{escape(str(cache_stats['backend']))}</code>（命中 {cache_stats['hits']} / 未命中 {cache_stats['misses']}）",
            f"• LLM：{escape(llm_label)}",
            f"• 彩云融合：<code>{'ON' if settings.enable_caiyun_api and settings.caiyun_api_token else 'OFF'}</code>",
            f"• Bot API 降级能力：{escape(', '.join(unsupported))}",
            f"• 订阅总会话数：<code>{len(context.application.chat_data)}</code>",
        ]
        jobs = as_object(snapshot.get("jobs"))
        if jobs:
            lines.append("• 定时任务：")
            for name, raw_job in jobs.items():
                job_obj = as_object(raw_job)
                if job_obj:
                    err = str(job_obj.get("error") or "ok")
                    lines.append(f"  - <code>{escape(name)}</code>: {escape(err)}")
        _ = await send_text(update, context, "\n".join(lines), parse_mode=ParseMode.HTML)

    async def _offer_geo_choices(
        self,
        update: Update,
        context: BotContext,
        location_query: str,
        view_type: str,
        start_day: int,
        limit: int | None,
    ) -> bool:
        try:
            candidates = await self.deps.weather_service.qweather.get_geo_candidates(location_query)
        except Exception as e:
            logger.debug(f"Geo candidates lookup failed: {e}")
            return False

        query_text = location_query.strip()
        exact = [c for c in candidates if (c.get("name") or "") == query_text]
        if len(exact) < 2:
            return False

        buttons: list[list[InlineKeyboardButton]] = []
        for candidate in exact[:4]:
            name = candidate.get("name") or query_text
            adm2 = candidate.get("adm2") or ""
            adm1 = candidate.get("adm1") or ""
            region = "·".join(part for part in (adm2, adm1) if part and part != name)
            label = f"{name}（{region}）" if region else name
            try:
                coords = f"{float(candidate['lon']):.6f},{float(candidate['lat']):.6f}"
            except (KeyError, TypeError, ValueError):
                continue
            buttons.append(
                [
                    InlineKeyboardButton(
                        label,
                        callback_data=f"tq|{coords}|{view_type}|{start_day}|{limit or 0}",
                    )
                ]
            )
        if len(buttons) < 2:
            return False

        _ = await send_text(
            update,
            context,
            f"🔎 找到多个「{query_text}」，请选择：",
            reply_markup=InlineKeyboardMarkup(buttons),
        )
        return True

    async def send_weather(
        self,
        update: Update,
        context: BotContext,
        location_query: str,
        view_type: str = "default",
        start_day: int = 0,
        limit: int | None = None,
    ):
        if update.effective_chat is None:
            return
        fire_and_forget(
            context,
            context.bot.send_chat_action(chat_id=update.effective_chat.id, message_thread_id=topic_id(update), action=ChatAction.TYPING),
        )

        try:
            profile = profile_for_view(view_type)
            data = await self.deps.weather_service.get_fused_weather(
                location_query,
                profile=profile,
            )
        except Exception as e:
            logger.error(f"Error fetching weather: {e}")
            _ = await send_text(update, context, "❌ 系统繁忙，请稍后再试。")
            return

        if not data:
            last = last_location(context.chat_data, context.user_data)
            not_found_keyboard = None
            if last.get("name"):
                token = callback_location_token(last["name"], last.get("coords"))
                not_found_keyboard = InlineKeyboardMarkup([[
                    styled_button(
                        f"🌤 查{last['name']}", callback_data=f"tq|{token}|default|0|0"
                    )
                ]])
            _ = await send_text(
                update,
                context,
                f"❌ 未找到「{location_query}」。\n试试完整城市名或加上省份，如：辽宁 朝阳",
                reply_markup=not_found_keyboard,
            )
            return

        saved_loc = {
            "coords": data.coords,
            "name": data.location_name,
        }
        if context.chat_data is not None:
            context.chat_data["last_location"] = saved_loc
        if context.user_data is not None:
            context.user_data["last_location"] = dict(saved_loc)

        if context.args and view_type == "daily":
            _, local_view, local_start, local_limit = parse_weather_request(list(context.args), data)
            if local_view == "daily":
                start_day, limit = local_start, local_limit

        keyboard = get_weather_keyboard(location_query, coords=data.coords, view_type=view_type)

        try:
            chart = await self.prepare_auto_chart(data, view_type)

            # Rich blocks when the server supports them; MarkdownV2 otherwise.
            _ = await send_weather_view(
                context,
                update.effective_chat.id,
                data,
                view_type=view_type,
                days=limit,
                start_day=start_day,
                message_thread_id=topic_id(update),
                reply_markup=keyboard,
                chart=chart,
            )
        except Exception as e:
            logger.error(f"Reply failed: {e}")
            try:
                token = callback_location_token(location_query, data.coords if data else None)
                _ = await send_text(
                    update,
                    context,
                    "❌ 发送失败。",
                    reply_markup=InlineKeyboardMarkup([[
                        styled_button(
                            "🔄 重试",
                            callback_data=f"tq|{token}|{view_type}|{start_day}|{limit or 0}",
                        )
                    ]]),
                )
            except Exception as fallback_error:
                logger.error(f"Fallback send failed: {fallback_error}")
