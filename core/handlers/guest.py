from core.handlers.common import parse_weather_request
from adapters.qweather import profile_for_view
from core.contexts import BotContext
from typing import cast, final, TypedDict
from collections.abc import Sequence
import asyncio
import re
from uuid import uuid4

from loguru import logger
from telegram import InlineKeyboardMarkup, InlineQueryResultArticle, InputTextMessageContent, InputMessageContent, Message, Update
from telegram.constants import ParseMode

from core.handlers.common import BotDependencies, parse_location_and_view, parse_natural_query
from domain.models import WeatherData
from domain.payloads import as_object, as_list
from core.handlers.special_queries import (
    extract_special_query,
    resolve_tide,
    resolve_typhoon,
)
from services.telegram_rich import RichBlock, input_rich_message_content, rich
from utils.formatter import format_compare_response, format_weather_response, get_weather_keyboard
from utils.rich_formatter import build_compare_blocks, build_weather_blocks


def _quoted_rich_text(value: object, depth: int = 0) -> str:
    """Read text only from 10.4 quote nodes; never treat IDs/URLs as a city."""
    if depth > 12:
        return ""
    if isinstance(value, str):
        return value[:81]
    if isinstance(value, (list, tuple)):
        parts: list[str] = []
        length = 0
        for item in as_list(cast(object, value)):
            part = _quoted_rich_text(item, depth + 1)
            parts.append(part)
            length += len(part)
            if length > 80:
                break
        return "".join(parts)[:81]
    return _quoted_rich_text(as_object(value).get("text", ""), depth + 1)


def extract_guest_request(message: Message, bot_username: str | None) -> str:
    """Extract the weather query after ``@botname`` from a guest summon."""
    text = ((message.text or message.caption or "").strip())
    if bot_username:
        username = bot_username.lstrip("@")
        text = re.sub(rf"(?<!\w)@{re.escape(username)}\b", " ", text, count=1, flags=re.IGNORECASE)
    text = text.strip(" \t\n，,:：")
    if text.lower().startswith("/tq"):
        text = text[3:].strip()
    if text:
        return text

    # In 10.4, quotes selected from Rich messages can have an empty .text.
    # PTB keeps the newer rich_texts field in api_kwargs until it is typed.
    if message.quote is not None:
        quote = message.quote
        rich_texts = cast(object, quote.api_kwargs.get("rich_texts"))
        quoted = ("\n".join(_quoted_rich_text(item) for item in as_list(rich_texts)[:81])
                  if rich_texts else quote.text).strip()
        if quoted:
            return quoted if len(quoted) <= 80 else ""

    # Mentioning the bot while replying to "珠海 明天" is a natural Guest
    # Mode interaction. Telegram supplies only that replied message, not chat
    # history, so it is safe and bounded context rather than ambient scraping.
    replied = message.reply_to_message
    replied_text = (
        replied.text or replied.caption or ""
        if replied is not None
        else ""
    )
    return replied_text.strip() if len(replied_text.strip()) <= 80 else ""


class GuestArticleOptions(TypedDict):
    id: str
    title: str
    reply_markup: InlineKeyboardMarkup | None


@final
class GuestHandlers:
    def __init__(self, deps: BotDependencies):
        self.deps = deps

    @staticmethod
    def _result(
        *,
        title: str,
        blocks: Sequence[RichBlock],
        fallback_text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
        parse_mode: str | None = None,
    ) -> tuple[InlineQueryResultArticle, InlineQueryResultArticle]:
        common: GuestArticleOptions = {
            "id": str(uuid4()),
            "title": title,
            "reply_markup": reply_markup,
        }
        return (
            InlineQueryResultArticle(
                **common,
                input_message_content=InputMessageContent(api_kwargs=input_rich_message_content(blocks=blocks)),
            ),
            InlineQueryResultArticle(
                **common,
                input_message_content=InputTextMessageContent(
                    fallback_text,
                    parse_mode=parse_mode,
                ),
            ),
        )

    @staticmethod
    async def _answer(context: BotContext, message: Message, rich_result: InlineQueryResultArticle, plain_result: InlineQueryResultArticle) -> None:
        guest_query_id = message.guest_query_id
        if guest_query_id is None:
            return
        if await rich.answer_guest_query(context.bot, guest_query_id, rich_result):
            return
        _ = await context.bot.answer_guest_query(guest_query_id, plain_result)

    async def _answer_notice(
        self,
        context: BotContext,
        message: Message,
        *,
        title: str,
        detail: str,
    ) -> None:
        from services.telegram_rich import heading, paragraph

        rich_result, plain_result = self._result(
            title=title,
            blocks=[heading(title, size=4), paragraph(detail)],
            fallback_text=f"{title}\n{detail}",
        )
        await self._answer(context, message, rich_result, plain_result)

    async def handle_guest_message(self, update: Update, context: BotContext):
        """Reply once to a Guest Mode mention without joining the target chat."""
        message = update.guest_message
        if message is None or not message.guest_query_id:
            return

        request = extract_guest_request(message, context.bot.username)
        if not request:
            await self._answer_notice(
                context,
                message,
                title="🌤️ DomoWeather 天气查询",
                detail=(
                    "在 @机器人名 后输入城市，例如：@机器人名 珠海 明天\n"
                    + "也可：台风 / 台风 珠海 · 潮汐 青岛"
                ),
            )
            return

        try:
            parts = request.split()
            special_mode, special_location = extract_special_query(parts)
            natural = parse_natural_query(request) if special_mode is None else None
            if natural is not None and natural.kind == "compare":
                fetched = await asyncio.wait_for(
                    asyncio.gather(
                        *(
                            self.deps.weather_service.get_fused_weather(loc, profile="card")
                            for loc in natural.locations[:4]
                        ),
                        return_exceptions=True,
                    ),
                    timeout=8.0,
                )
                weathers: list[WeatherData] = []
                seen_coords: set[str] = set()
                for item in fetched:
                    if isinstance(item, WeatherData) and item.coords not in seen_coords:
                        seen_coords.add(item.coords)
                        weathers.append(item)
                if len(weathers) >= 2:
                    rich_res, plain_res = self._result(
                        title="⚔️ 多城天气对比",
                        blocks=build_compare_blocks(weathers),
                        fallback_text=format_compare_response(weathers),
                        parse_mode=ParseMode.MARKDOWN_V2,
                    )
                    await self._answer(context, message, rich_res, plain_res)
                    return
                await self._answer_notice(
                    context,
                    message,
                    title="⚠️ 多城对比失败",
                    detail="至少需要成功识别 2 个不同城市，例如：@机器人名 北京 vs 上海",
                )
                return
            if natural is not None and natural.kind in {"typhoon", "tide"}:
                special_mode = natural.kind
                special_location = natural.location or None

            if special_mode in {"typhoon", "tide"}:
                if special_mode == "tide" and not special_location:
                    await self._answer_notice(
                        context,
                        message,
                        title="🌊 需要沿海城市",
                        detail="请写：@机器人名 潮汐 青岛",
                    )
                    return
                if special_mode == "typhoon":
                    payload = await asyncio.wait_for(
                        resolve_typhoon(self.deps, special_location),
                        timeout=10.0,
                    )
                else:
                    payload = await asyncio.wait_for(
                        resolve_tide(self.deps, special_location or ""),
                        timeout=10.0,
                    )
                from services.telegram_rich import heading, paragraph

                blocks = payload.blocks
                if not blocks:
                    plain_detail = (
                        payload.fallback_text.replace("<b>", "")
                        .replace("</b>", "")
                        .replace("• ", "")
                    )
                    blocks = [
                        heading(payload.title, size=3),
                        paragraph(plain_detail[:500]),
                    ]
                rich_result, plain_result = self._result(
                    title=payload.title,
                    blocks=blocks,
                    fallback_text=payload.fallback_text,
                    parse_mode=ParseMode.HTML,
                )
                await self._answer(context, message, rich_result, plain_result)
                return

            if natural is not None and natural.kind == "weather" and natural.location:
                location = natural.location
                view_type = natural.view_type
                start_day = natural.start_day
                days = natural.limit
            else:
                location, view_type, start_day, days = parse_location_and_view(parts)
            if not location:
                await self._answer_notice(
                    context,
                    message,
                    title="⚠️ 缺少城市",
                    detail=(
                        "请在提及后输入城市，例如：@机器人名 北京 24h\n"
                        + "也可：@机器人名 台风 珠海 · @机器人名 潮汐 青岛"
                    ),
                )
                return

            profile = profile_for_view(view_type)
            data = await asyncio.wait_for(
                self.deps.weather_service.get_fused_weather(location, profile=profile),
                timeout=8.0,
            )
            if not data:
                await self._answer_notice(
                    context,
                    message,
                    title="❌ 未找到天气数据",
                    detail=f"请检查城市名称：{location}",
                )
                return

            if natural is not None and natural.kind == "weather" and natural.location:
                local_natural = parse_natural_query(request, data.local_today)
                if local_natural is not None and local_natural.kind == "weather":
                    view_type = local_natural.view_type
                    start_day = local_natural.start_day + (
                        (data.local_today - data.local_update_date).days if view_type == "daily" else 0
                    )
                    days = local_natural.limit
            else:
                _, view_type, start_day, days = parse_weather_request(parts, data)
            keyboard = get_weather_keyboard(
                data.location_name,
                show_charts=True,
                coords=data.coords,
                view_type=view_type,
            )
            rich_result, plain_result = self._result(
                title=f"🌤️ {data.location_name} 天气",
                blocks=build_weather_blocks(
                    data,
                    view_type=view_type,
                    days=days,
                    start_day=start_day,
                ),
                fallback_text=format_weather_response(
                    data,
                    view_type=view_type,
                    days=days,
                    start_day=start_day,
                ),
                reply_markup=keyboard,
                parse_mode=ParseMode.MARKDOWN_V2,
            )
            await self._answer(context, message, rich_result, plain_result)
        except asyncio.TimeoutError:
            await self._answer_notice(
                context,
                message,
                title="⏱️ 查询超时",
                detail="天气服务响应较慢，请稍后重新提及我。",
            )
        except Exception as error:
            logger.error(f"Guest weather query failed: {error}")
            try:
                await self._answer_notice(
                    context,
                    message,
                    title="⚠️ 查询失败",
                    detail="系统繁忙，请稍后重新提及我。",
                )
            except Exception as reply_error:
                logger.error(f"Guest error reply failed: {reply_error}")
