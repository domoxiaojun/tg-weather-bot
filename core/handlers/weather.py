from core.handlers.common import (
    BotDependencies,
    fire_and_forget,
    join_location_args,
    last_location,
    parse_chart_request,
    parse_location_and_view,
    parse_natural_query,
    parse_weather_request,
    recent_locations,
    remember_location,
    strip_bot_mention,
)
from domain.locations import parse_coordinates
from domain.models import TropicalStorm, WeatherData
from adapters.qweather import profile_for_view
from core.contexts import BotContext
from typing import TYPE_CHECKING, cast, final
import asyncio
import hashlib
import io
import re
from datetime import datetime, timezone
from html import escape

if TYPE_CHECKING:
    from core.handlers.report import ReportHandlers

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
from core.handlers.messages import send_photo, send_text, send_weather_view, topic_id
from services.chart_cache import (
    ChartType,
    PreparedChart,
    CHART_PROFILES,
    chart_render_stats,
    compare_card_cache_key,
    get_cached_chart_file_id,
    get_cached_media_file_id,
    get_chart_caption,
    normalize_chart_type,
    prepare_chart,
    remember_chart_file_id,
    remember_media_file_id,
    render_chart_bytes_async,
    render_compare_card_async,
    render_tide_chart_async,
    render_typhoon_chart_async,
    tide_chart_cache_key,
    typhoon_chart_cache_key,
    warm_chart_bytes,
)
from services.telegram_rich import FEATURE_SEND, RichBlock, bold, heading, paragraph, photo_block, rich
from core.handlers.guide import GUIDE_DEFAULT_PAGE
from utils.formatter import (
    callback_location_token,
    format_compare_response,
    get_compare_keyboard,
    get_weather_keyboard,
    styled_button,
)
from utils.rich_formatter import build_compare_blocks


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
    def __init__(self, deps: BotDependencies, report_handlers: "ReportHandlers | None" = None):
        self.deps = deps
        self.report_handlers = report_handlers
        self._compare_tokens: dict[str, tuple[str, ...]] = {}

    def register_compare_locations(self, locations: list[str]) -> str:
        cleaned = tuple(loc.strip() for loc in locations if loc.strip())[:4]
        digest = hashlib.sha256("|".join(cleaned).encode("utf-8")).hexdigest()[:10]
        if digest not in self._compare_tokens and len(self._compare_tokens) >= 128:
            _ = self._compare_tokens.pop(next(iter(self._compare_tokens)), None)
        self._compare_tokens[digest] = cleaned
        return digest

    def resolve_compare_locations(self, token: str) -> tuple[str, ...]:
        return self._compare_tokens.get(token, ())

    async def prepare_auto_chart(
        self,
        data: WeatherData,
        view_type: str,
        *,
        start_day: int = 0,
    ) -> PreparedChart | None:
        """Prepare the chart embedded in the same rich weather message."""
        if not rich.supports(FEATURE_SEND):
            return None
        chart_type = select_auto_chart_type(data, view_type)
        if chart_type is None:
            return None
        highlight_day = max(0, start_day) if chart_type == "daily" else 0
        try:
            if highlight_day > 0:
                return await prepare_chart(data, chart_type, highlight_day=highlight_day)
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
        recents = recent_locations(context.chat_data, context.user_data, limit=4)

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
        quick_rows: list[list[InlineKeyboardButton]] = [subscribe_row]
        if len(recents) >= 2:
            city_row = [
                InlineKeyboardButton(
                    f"🌤 {item['name'].split(',')[0][:6]}",
                    callback_data=f"tq|{callback_location_token(item['name'], item['coords'])}|default|0|0",
                )
                for item in recents[:3]
                if item.get("name")
            ]
            if city_row:
                quick_rows.append(city_row)
            quick_rows.append([
                styled_button("⚔️ 一键对比常用城", style="primary", callback_data="cmpauto"),
                styled_button("📖 使用指南", callback_data=f"help|{GUIDE_DEFAULT_PAGE}"),
            ])
        else:
            quick_rows.append([styled_button("📖 使用指南", callback_data=f"help|{GUIDE_DEFAULT_PAGE}")])
        quick_keyboard = InlineKeyboardMarkup(quick_rows)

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

    @staticmethod
    async def _send_rich_with_optional_media(
        update: Update,
        context: BotContext,
        *,
        blocks: list[RichBlock],
        fallback_html: str,
        media_key: str = "",
        cached_file_id: str | None = None,
        png_bytes: bytes | None = None,
        attach_name: str = "chart",
        filename: str = "chart.png",
        rich_caption: str = "",
        fallback_caption: str = "",
        insert_index: int = 2,
    ) -> None:
        """Send a Rich message with an optional embedded photo (file_id or multipart), with HTML+photo fallback."""
        if update.effective_chat is None:
            return
        if rich.supports(FEATURE_SEND):
            send_blocks = list(blocks)
            attachments: dict[str, InputFile] | None = None
            idx = min(insert_index, len(send_blocks))
            if cached_file_id:
                send_blocks.insert(idx, photo_block(cached_file_id, rich_caption))
            elif png_bytes:
                send_blocks.insert(idx, photo_block(f"attach://{attach_name}", rich_caption))
                attachments = {attach_name: InputFile(io.BytesIO(png_bytes), filename=filename)}
            sent = await rich.send_rich(
                context.bot,
                update.effective_chat.id,
                blocks=send_blocks,
                message_thread_id=topic_id(update),
                attachments=attachments,
            )
            if sent is not None:
                if png_bytes and not cached_file_id and media_key:
                    await remember_media_file_id(media_key, sent)
                return

        _ = await send_text(update, context, fallback_html, parse_mode=ParseMode.HTML)
        if cached_file_id or png_bytes:
            photo_payload: str | InputFile = (
                cached_file_id if cached_file_id else InputFile(io.BytesIO(png_bytes or b""), filename=filename)
            )
            sent_photo = await send_photo(
                update,
                context,
                photo=photo_payload,
                caption=fallback_caption or rich_caption,
            )
            if sent_photo is not None and png_bytes and not cached_file_id and media_key:
                await remember_media_file_id(media_key, sent_photo)

    async def typhoon(self, update: Update, context: BotContext):
        """/typhoon [城市] - 并行查询当前活跃台风与地点影响，并在 Rich 消息中单消息嵌入路径图。"""
        from services.typhoon import assess_storms, format_threat_summary, storm_type_label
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

        # Resolve target location upfront so storm list and location weather can fetch in parallel.
        location = join_location_args(list(context.args)) if context.args else None
        if not location and context.chat_data:
            last = last_location(context.chat_data, context.user_data)
            location = last["coords"] or None

        async def _fetch_location_weather() -> WeatherData | None:
            if not location:
                return None
            try:
                return await self.deps.weather_service.get_fused_weather(location, profile="rain")
            except Exception as e:
                logger.debug(f"Typhoon location lookup failed: {e}")
                return None

        storms_task = asyncio.create_task(
            self.deps.weather_service.qweather.get_active_storms(settings.typhoon_basin)
        )
        loc_task = asyncio.create_task(_fetch_location_weather())
        try:
            storms = await storms_task
        except Exception as e:
            if not loc_task.done():
                _ = loc_task.cancel()
                _ = await asyncio.gather(loc_task, return_exceptions=True)
            logger.error(f"Typhoon lookup failed: {e}")
            _ = await send_text(update, context, "❌ 台风数据获取失败，请稍后再试。")
            return

        if not storms:
            if not loc_task.done():
                _ = loc_task.cancel()
                _ = await asyncio.gather(loc_task, return_exceptions=True)
            _ = await send_text(
                update,
                context,
                f"🌀 当前 {settings.typhoon_basin} 洋盆没有活跃台风。\n"
                + "（和风天气目前仅提供西北太平洋 NP 洋盆数据）",
            )
            return

        data = await loc_task
        threats = []
        location_name = ""
        user_lon: float | None = None
        user_lat: float | None = None
        if data is not None:
            location_name = data.location_name
            coords = parse_coordinates(data.coords)
            if coords is not None:
                user_lon, user_lat = coords
                threats = assess_storms(storms, user_lon, user_lat)

        async def _prepare_storm_media(storm: TropicalStorm) -> tuple[str, str | None, bytes | None]:
            key = typhoon_chart_cache_key(storm, user_lon, user_lat)
            if not settings.enable_weather_plots:
                return key, None, None
            cached_fid = await get_cached_media_file_id(key)
            if cached_fid:
                return key, cached_fid, None
            png = await render_typhoon_chart_async(storm, user_lon, user_lat)
            return key, None, png

        if threats:
            for threat in threats[:2]:
                ty_key, cached_fid, ty_png = await _prepare_storm_media(threat.storm)
                await self._send_rich_with_optional_media(
                    update,
                    context,
                    blocks=build_typhoon_push_blocks(threat, location_name),
                    fallback_html=(
                        f"🌀 <b>{escape(format_threat_summary(threat))}</b>\n"
                        + f"{escape(location_name)} · 距中心约 {threat.distance_km:.0f}km"
                    ),
                    media_key=ty_key,
                    cached_file_id=cached_fid,
                    png_bytes=ty_png,
                    attach_name="typhoon_chart",
                    filename="typhoon.png",
                    rich_caption=f"{threat.storm.display_name} 路径图",
                    fallback_caption=f"🌀 {threat.storm.display_name} 路径图",
                )
            return

        lines = ["🌀 <b>当前活跃台风</b>"]
        for storm in storms:
            bits = [f"• <b>{escape(storm.display_name)}</b>"]
            if storm.now is not None:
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

        lead_storm = next((s for s in storms if s.now is not None or s.track or s.forecast), None)
        lead_key = ""
        lead_fid: str | None = None
        lead_png: bytes | None = None
        if lead_storm is not None:
            lead_key, lead_fid, lead_png = await _prepare_storm_media(lead_storm)

        await self._send_rich_with_optional_media(
            update,
            context,
            blocks=build_active_typhoon_blocks(storms, location_name),
            fallback_html="\n".join(lines),
            media_key=lead_key,
            cached_file_id=lead_fid,
            png_bytes=lead_png,
            attach_name="typhoon_chart",
            filename="typhoon.png",
            rich_caption=f"{lead_storm.display_name} 路径图" if lead_storm is not None else "",
            fallback_caption=f"🌀 {lead_storm.display_name} 路径图" if lead_storm is not None else "",
        )

    async def tide(self, update: Update, context: BotContext):
        """/tide [城市] - 最近潮汐站的当日高低潮"""
        from utils.rich_formatter import build_tide_blocks

        if not settings.enable_tide:
            _ = await send_text(update, context, "⚠️ 潮汐功能已关闭（ENABLE_TIDE=false）。")
            return

        location = join_location_args(list(context.args)) if context.args else None
        if not location and context.chat_data:
            last = last_location(context.chat_data, context.user_data)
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

        tide_key = tide_chart_cache_key(forecast)
        cached_fid: str | None = None
        chart: bytes | None = None
        if settings.enable_weather_plots:
            cached_fid = await get_cached_media_file_id(tide_key)
            if not cached_fid:
                chart = await render_tide_chart_async(forecast)

        lines = [f"🌊 <b>{escape(forecast.station.name)} 潮汐</b> · {forecast.date.strftime('%m-%d')}"]
        for item in forecast.extremes:
            label = "🔺 高潮" if item.is_high else "🔻 低潮"
            lines.append(f"{item.time.strftime('%H:%M')} {label} {item.height:.2f} m")
        if not forecast.extremes:
            lines.append("该站当日没有高低潮数据")

        await self._send_rich_with_optional_media(
            update,
            context,
            blocks=build_tide_blocks(forecast),
            fallback_html="\n".join(lines),
            media_key=tide_key,
            cached_file_id=cached_fid,
            png_bytes=chart,
            attach_name="tide_chart",
            filename="tide.png",
            rich_caption="潮位曲线",
            fallback_caption=f"🌊 {forecast.station.name} 潮位曲线",
        )

    async def _dispatch_text_query(
        self,
        update: Update,
        context: BotContext,
        text: str,
        *,
        from_mention: bool = False,
    ) -> None:
        """Route conversational Chinese/mixed weather text (shared by private chat & group @mentions)."""
        message = update.effective_message
        if message is None:
            return
        cleaned = text.strip()
        if not cleaned or len(cleaned) > 64 or "\n" in cleaned or any(ch in cleaned for ch in "。！!"):
            return

        natural = parse_natural_query(cleaned)
        if natural is not None:
            if natural.kind == "cities":
                await self.cities(update, context)
                return
            if natural.kind == "compare":
                if natural.locations:
                    fire_and_forget(context, message.set_reaction("👀"))
                    _ = await self.send_compare(update, context, list(natural.locations))
                else:
                    context.args = []
                    await self.compare(update, context)
                return
            if natural.kind == "card":
                fire_and_forget(context, message.set_reaction("👀"))
                await self._send_chart_for_location(update, context, natural.location, "card")
                return
            if natural.kind == "chart":
                fire_and_forget(context, message.set_reaction("👀"))
                await self._send_chart_for_location(
                    update, context, natural.location, normalize_chart_type(natural.chart_type)
                )
                return
            if natural.kind == "report" and self.report_handlers is not None:
                context.args = [natural.location]
                await self.report_handlers.report(update, context)
                return
            if natural.kind == "typhoon":
                context.args = [natural.location] if natural.location else []
                await self.typhoon(update, context)
                return
            if natural.kind == "tide":
                context.args = [natural.location]
                await self.tide(update, context)
                return
            if natural.kind == "weather" and natural.location:
                fire_and_forget(context, message.set_reaction("👀"))
                if not _looks_like_coords(natural.location):
                    if await self._offer_geo_choices(
                        update, context, natural.location, natural.view_type, natural.start_day, natural.limit
                    ):
                        return
                await self.send_weather(
                    update,
                    context,
                    natural.location,
                    view_type=natural.view_type,
                    start_day=natural.start_day,
                    limit=natural.limit,
                )
                return

        if any(ch in cleaned for ch in "？?"):
            if from_mention:
                _ = await send_text(
                    update,
                    context,
                    "没太听懂这句天气提问 😅\n可以试试：<code>潮安明天会更冷吗</code>、<code>北京 vs 上海</code>、<code>深圳天气卡片</code>",
                    parse_mode=ParseMode.HTML,
                )
            return
        context.args = cleaned.split()
        await self.handle_weather_request(update, context)

    async def handle_private_text(self, update: Update, context: BotContext):
        """私聊里直接发城市名、@机器人 或自然口语即可直达天气、卡片、图表、日报与多城对比。"""
        message = update.effective_message
        if message is None or not message.text:
            return
        cleaned, mentioned = strip_bot_mention(message.text, context.bot.username)
        if not cleaned:
            if mentioned:
                _ = await send_text(
                    update,
                    context,
                    "直接发城市名或自然提问即可，例如：<code>潮安明天会更冷吗</code>、<code>北京 vs 上海</code>",
                    parse_mode=ParseMode.HTML,
                )
            return
        await self._dispatch_text_query(update, context, cleaned, from_mention=mentioned)

    async def handle_group_mention(self, update: Update, context: BotContext):
        """群聊中被显式 @机器人 提及时响应城市查询与自然口语，普通群聊消息零打扰。"""
        message = update.effective_message
        if message is None or not message.text:
            return
        cleaned, mentioned = strip_bot_mention(message.text, context.bot.username)
        if not mentioned:
            return
        if not cleaned and message.reply_to_message is not None:
            replied_text = (message.reply_to_message.text or message.reply_to_message.caption or "").strip()
            if replied_text and len(replied_text) <= 48:
                cleaned = replied_text
        if not cleaned:
            _ = await send_text(
                update,
                context,
                "🌤️ 在 @我 后直接输入城市或提问即可，例如：\n"
                + "• <code>潮安明天会更冷吗</code>\n"
                + "• <code>北京 vs 上海</code>\n"
                + "• <code>深圳天气卡片</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        await self._dispatch_text_query(update, context, cleaned, from_mention=True)

    async def cities(self, update: Update, context: BotContext) -> None:
        """/cities - 常用城市与已订阅城市一键切换和对比面板。"""
        if update.effective_chat is None:
            return
        from domain.subscriptions import list_subscriptions

        merged: list[tuple[str, str, bool]] = []
        seen: set[str] = set()
        subscribed_keys: set[str] = set()
        if context.chat_data is not None:
            for kind in ("rain", "daily"):
                for rec in list_subscriptions(context.chat_data, kind):
                    q_key = (rec["query"] or rec["location"]).strip().casefold()
                    if q_key:
                        subscribed_keys.add(q_key)
                    if q_key and q_key not in seen:
                        seen.add(q_key)
                        merged.append((rec["location"], rec["query"], True))

        recents = recent_locations(context.chat_data, context.user_data, limit=5)
        for item in recents:
            key = (item["coords"] or item["name"]).strip().casefold()
            if not key or key in seen:
                continue
            seen.add(key)
            merged.append((item["name"] or item["coords"], item["coords"] or item["name"], key in subscribed_keys))

        merged = merged[:6]
        if not merged:
            _ = await send_text(
                update,
                context,
                "📍 还没有常用城市记录。\n直接发送城市名（如 <code>北京</code>）查一次天气，系统会自动帮你记住。",
                parse_mode=ParseMode.HTML,
            )
            return

        rows: list[list[InlineKeyboardButton]] = []
        city_btns: list[InlineKeyboardButton] = []
        for name, query_val, is_sub in merged:
            short = name.split(",")[0].strip()[:8] or name[:8]
            prefix = "🔔 " if is_sub else "🌤 "
            token = callback_location_token(short, query_val)
            city_btns.append(InlineKeyboardButton(f"{prefix}{short}", callback_data=f"tq|{token}|default|0|0"))
        for idx in range(0, len(city_btns), 2):
            rows.append(city_btns[idx : idx + 2])

        footer_row: list[InlineKeyboardButton] = []
        if len(merged) >= 2:
            cmp_token = self.register_compare_locations([q for _, q, _ in merged[:4]])
            footer_row.append(styled_button("⚔️ 对比前几城", style="primary", callback_data=f"cmpref_new|{cmp_token}"))
        if recents:
            footer_row.append(InlineKeyboardButton("🧹 清空历史", callback_data="clearcities"))
        if footer_row:
            rows.append(footer_row)

        keyboard = InlineKeyboardMarkup(rows)
        if rich.supports(FEATURE_SEND):
            desc = " · ".join(f"{'🔔' if is_sub else '📍'}{name.split(',')[0]}" for name, _, is_sub in merged)
            sent = await rich.send_rich(
                context.bot,
                update.effective_chat.id,
                blocks=[
                    heading([bold("📍 常用城市快捷面板")], size=3),
                    paragraph(desc),
                    paragraph("点击任意城市一键查天气，或直接横向对比。"),
                ],
                message_thread_id=topic_id(update),
                reply_markup=keyboard,
            )
            if sent is not None:
                return
        names_html = " · ".join(escape(name.split(",")[0]) for name, _, _ in merged)
        _ = await send_text(
            update,
            context,
            f"📍 <b>常用城市快捷面板</b>\n{names_html}\n\n点击下方按钮一键查天气或对比：",
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard,
        )

    async def compare(self, update: Update, context: BotContext) -> None:
        """/compare 城市1 城市2 [城市3] [城市4] -> 并行对比多城天气与温标长图。"""
        if update.effective_chat is None:
            return
        raw_args = list(context.args) if context.args else []
        locations: list[str] = []
        if raw_args:
            joined = " ".join(raw_args)
            locations = [
                part.strip(" ，,、")
                for part in re.split(r"[\s,，、]+|\bvs\.?\b|对比", joined, flags=re.IGNORECASE)
                if part.strip(" ，,、")
            ]
        else:
            recents = recent_locations(context.chat_data, context.user_data, limit=4)
            locations = [item["coords"] or item["name"] for item in recents if item.get("coords") or item.get("name")]

        if len(locations) < 2:
            _ = await send_text(
                update,
                context,
                "⚠️ 请提供 2–4 个城市进行对比。\n\n"
                + "示例：\n"
                + "• <code>/compare 北京 上海 深圳</code>\n"
                + "• 私聊可直接发：<code>北京 vs 上海</code>\n"
                + "• 查过 2 个以上城市后可直接发 <code>/compare</code> 对比常用城",
                parse_mode=ParseMode.HTML,
            )
            return

        message = update.effective_message
        if message:
            fire_and_forget(context, message.set_reaction("👀"))
        _ = await self.send_compare(update, context, locations[:4])

    async def send_compare(
        self,
        update: Update,
        context: BotContext,
        locations: list[str],
        *,
        refresh_qweather: bool = False,
    ) -> list[WeatherData]:
        """Fetch 2–4 cities in parallel and render a unified comparison card."""
        if update.effective_chat is None:
            return []
        targets = [loc.strip() for loc in locations if loc.strip()][:4]
        if len(targets) < 2:
            return []
        fire_and_forget(
            context,
            context.bot.send_chat_action(
                chat_id=update.effective_chat.id, message_thread_id=topic_id(update), action=ChatAction.TYPING
            ),
        )
        results = await asyncio.gather(
            *(
                self.deps.weather_service.get_fused_weather(
                    loc, profile="card", refresh_qweather=refresh_qweather
                )
                for loc in targets
            ),
            return_exceptions=True,
        )
        weathers: list[WeatherData] = []
        seen_coords: set[str] = set()
        for item in results:
            if isinstance(item, WeatherData) and item.coords not in seen_coords:
                seen_coords.add(item.coords)
                weathers.append(item)
        if len(weathers) < 2:
            _ = await send_text(
                update,
                context,
                "⚠️ 至少需要成功获取到 2 个不同城市的天气才能对比，请检查城市名后重试。",
            )
            return weathers

        token = self.register_compare_locations([w.coords for w in weathers])
        keyboard = get_compare_keyboard(weathers, token)
        if rich.supports(FEATURE_SEND):
            sent = await rich.send_rich(
                context.bot,
                update.effective_chat.id,
                blocks=build_compare_blocks(weathers),
                message_thread_id=topic_id(update),
                reply_markup=keyboard,
            )
            if sent is not None:
                if settings.enable_weather_plots:
                    fire_and_forget(context, render_compare_card_async(weathers))
                return weathers
        _ = await send_text(
            update,
            context,
            format_compare_response(weathers),
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=keyboard,
        )
        if settings.enable_weather_plots:
            fire_and_forget(context, render_compare_card_async(weathers))
        return weathers

    async def send_compare_card_image(
        self,
        update: Update,
        context: BotContext,
        locations: list[str],
    ) -> bool:
        """Render and send a dark frosted-glass multi-city comparison PNG (with PNG + file_id cache)."""
        if update.effective_chat is None:
            return False
        targets = [loc.strip() for loc in locations if loc.strip()][:4]
        if len(targets) < 2:
            return False
        results = await asyncio.gather(
            *(self.deps.weather_service.get_fused_weather(loc, profile="card") for loc in targets),
            return_exceptions=True,
        )
        weathers = [item for item in results if isinstance(item, WeatherData)]
        if len(weathers) < 2:
            return False
        token = self.register_compare_locations([w.coords for w in weathers])
        keyboard = get_compare_keyboard(weathers, token)
        cmp_key = compare_card_cache_key(weathers)
        cached_fid = await get_cached_media_file_id(cmp_key)
        if cached_fid:
            sent = await send_photo(
                update,
                context,
                photo=cached_fid,
                caption="🪪 多城天气对比卡片",
                reply_markup=keyboard,
            )
            if sent is not None:
                return True
        png_bytes = await render_compare_card_async(weathers)
        if not png_bytes:
            return False
        sent = await send_photo(
            update,
            context,
            photo=InputFile(io.BytesIO(png_bytes), filename="compare_weather.png"),
            caption="🪪 多城天气对比卡片",
            reply_markup=keyboard,
        )
        if sent is not None:
            await remember_media_file_id(cmp_key, sent)
            return True
        return False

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
        render_stats = chart_render_stats()
        fused_metrics_fn = cast(object, getattr(self.deps.weather_service, "metrics", None))
        fused_metrics = as_object(fused_metrics_fn()) if callable(fused_metrics_fn) else {}
        qw_metrics_fn = cast(object, getattr(self.deps.weather_service.qweather, "metrics", None))
        qw_metrics = as_object(qw_metrics_fn()) if callable(qw_metrics_fn) else {}
        lines = [
            "🩺 <b>DomoWeather 诊断摘要</b>",
            f"• 总体状态：<code>{escape(str(snapshot.get('status', 'unknown')))}</code>",
            (
                f"• 数据缓存：<code>{escape(str(cache_stats['backend']))}</code>"
                + f"（命中率 {cache_stats['hit_rate_pct']}% · {cache_stats['hits']}/{cache_stats['misses']} · 单飞合并 {cache_stats['single_flight_joins']}）"
            ),
            (
                f"• 渲染引擎：<code>{render_stats['workers']} workers</code>"
                + f"（PNG 缓存 {render_stats['png_cache_items']} 项 / {render_stats['png_cache_kb']}KB · "
                + f"命中率 {render_stats['png_hit_rate_pct']}% · 均耗 {render_stats['avg_render_ms']}ms）"
            ),
            f"• LLM：{escape(llm_label)}",
            f"• 彩云策略：<code>{escape(f'ON ({settings.caiyun_mode})' if settings.enable_caiyun_api and settings.caiyun_api_token else 'OFF')}</code>",
            f"• Bot API 降级能力：{escape(', '.join(unsupported))}",
            f"• 订阅总会话数：<code>{len(context.application.chat_data)}</code>",
        ]
        if fused_metrics:
            lines.insert(
                3,
                f"• 融合热缓存：<code>{fused_metrics.get('items', 0)} 项</code>"
                + f"（命中率 {fused_metrics.get('hit_rate_pct', 0.0)}% · 超集复用 {fused_metrics.get('superset_hits', 0)} 次）",
            )
        if qw_metrics:
            lines.insert(
                4,
                f"• QWeather 上游 ({escape(settings.qweather_api_version)})：<code>{qw_metrics.get('success', 0)}/{qw_metrics.get('requests', 0)}</code>"
                + f"（平均延迟 {qw_metrics.get('avg_ms', 0.0)}ms）",
            )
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

        remember_location(context.chat_data, context.user_data, data.location_name, data.coords)

        if context.args and view_type == "daily":
            _, local_view, local_start, local_limit = parse_weather_request(list(context.args), data)
            if local_view == "daily":
                start_day, limit = local_start, local_limit

        keyboard = get_weather_keyboard(
            location_query,
            coords=data.coords,
            view_type=view_type,
            start_day=start_day,
            limit=limit,
        )

        try:
            chart = await self.prepare_auto_chart(data, view_type, start_day=start_day)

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
            # Zero-cost speculative PNG warmup in background while the user
            # reads the text card: tapping 「🪪 天气卡片」 renders in ~0 ms.
            if view_type == "default" and settings.enable_weather_plots and context.application.running:
                fire_and_forget(context, warm_chart_bytes(data, "card"))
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
