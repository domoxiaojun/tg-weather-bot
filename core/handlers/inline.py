from core.handlers.common import parse_weather_request
from core.contexts import BotContext
from typing import final, TypedDict
from collections.abc import Sequence
import asyncio
from uuid import uuid4
from time import monotonic

from loguru import logger
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputTextMessageContent, InputMessageContent, InlineQueryResult,
    Update,
)
from telegram.constants import ParseMode

from core.config import settings
from core.handlers.common import BotDependencies, parse_location_and_view, parse_natural_query
from core.handlers.special_queries import (
    SpecialQueryResult, extract_special_query,
    resolve_tide,
    resolve_typhoon,
)
from services.telegram_rich import (
    RichBlock, bold,
    bullet_list,
    heading,
    input_rich_message_content,
    paragraph,
    rich,
)
from utils.formatter import format_compare_response, format_weather_response, get_weather_keyboard
from utils.rich_formatter import build_compare_blocks, build_weather_blocks
from utils.weather_icons import weather_icon_rich


class ArticleOptions(TypedDict):
    id: str
    title: str
    description: str
    reply_markup: InlineKeyboardMarkup | None


def _article_variants(
    *,
    result_id: str,
    title: str,
    description: str,
    blocks: Sequence[RichBlock],
    fallback_text: str,
    fallback_parse_mode: str | None = None,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> tuple[InlineQueryResultArticle, InlineQueryResultArticle]:
    """Build matching rich/plain articles with the same stable result id."""
    common: ArticleOptions = {
        "id": result_id,
        "title": title,
        "description": description,
        "reply_markup": reply_markup,
    }
    rich_result = InlineQueryResultArticle(
        **common,
        # PTB 22.8 has no typed InputRichMessageContent yet, but accepts and
        # serializes the Bot API dictionary without altering it.
        input_message_content=InputMessageContent(api_kwargs=input_rich_message_content(blocks=blocks)),
    )
    plain_result = InlineQueryResultArticle(
        **common,
        input_message_content=InputTextMessageContent(
            fallback_text,
            parse_mode=fallback_parse_mode,
        ),
    )
    return rich_result, plain_result


@final
class InlineHandlers:
    def __init__(self, deps: BotDependencies):
        self.deps = deps
        # Only explicit lookups populate this small per-process preview cache.
        self._special_previews: dict[tuple[str, str], tuple[float, SpecialQueryResult]] = {}

    def _remember_preview(self, mode: str, location: str | None, payload: SpecialQueryResult, ttl: int) -> None:
        if not location:
            return
        key = (mode, location.strip().casefold())
        _ = self._special_previews.pop(key, None)
        if payload.blocks:
            if len(self._special_previews) >= 256:
                del self._special_previews[next(iter(self._special_previews))]
            self._special_previews[key] = (monotonic() + ttl, payload)

    @staticmethod
    async def _answer(
        update: Update,
        context: BotContext,
        rich_results: Sequence[InlineQueryResult],
        plain_results: Sequence[InlineQueryResult],
        *,
        cache_time: int,
    ) -> None:
        """Prefer rich inline content, retry the same query with plain results."""
        inline_query = update.inline_query
        if inline_query is None:
            return
        if await rich.answer_inline_query(
            context.bot,
            inline_query.id,
            rich_results,
            cache_time=cache_time,
            is_personal=True,
        ):
            return
        _ = await inline_query.answer(plain_results, cache_time=cache_time, is_personal=True)

    async def _answer_special(
        self,
        update: Update,
        context: BotContext,
        payload: SpecialQueryResult,
        *,
        cache_time: int,
    ) -> None:
        """Answer with a single typhoon/tide article (rich preferred)."""
        from services.telegram_rich import heading, paragraph

        blocks = payload.blocks
        if not blocks:
            blocks = [
                heading(payload.title, size=3),
                paragraph(payload.fallback_text.replace("<b>", "").replace("</b>", "")),
            ]
        rich_result, plain_result = _article_variants(
            result_id=str(uuid4()),
            title=payload.title,
            description=payload.description,
            blocks=blocks,
            fallback_text=payload.fallback_text,
            fallback_parse_mode=ParseMode.HTML,
        )
        await self._answer(
            update,
            context,
            [rich_result],
            [plain_result],
            cache_time=cache_time,
        )

    async def _answer_notice(
        self,
        update: Update,
        context: BotContext,
        *,
        title: str,
        description: str,
        heading_text: str,
        detail: str,
        cache_time: int,
    ) -> None:
        rich_result, plain_result = _article_variants(
            result_id=str(uuid4()),
            title=title,
            description=description,
            blocks=[heading(heading_text, size=4), paragraph(detail)],
            fallback_text=f"{heading_text}\n{detail}",
        )
        await self._answer(
            update,
            context,
            [rich_result],
            [plain_result],
            cache_time=cache_time,
        )

    async def handle_inline_query(self, update: Update, context: BotContext):
        """Handle ``@bot 城市`` queries with rich result content and fallback."""
        if update.inline_query is None:
            return
        query = update.inline_query.query.strip()

        location_query = None
        if update.inline_query.location:
            lon = update.inline_query.location.longitude
            lat = update.inline_query.location.latitude
            location_query = f"{lon},{lat}"
            logger.info(f"Inline查询收到用户位置: {location_query}")
            if not query:
                query = None

        if not location_query and not query:
            help_blocks = [
                heading([weather_icon_rich("101"), " DomoWeather 使用方法"], size=3),
                paragraph([bold("📍 位置查询"), "：开启位置权限，直接回车"]),
                paragraph([bold("✍️ 文本查询")]),
                bullet_list([
                    "北京 — 今日天气",
                    "上海 3 — 未来3天",
                    "广州 24h — 逐小时",
                    "深圳 降水 — 降水预报",
                    "杭州 指数 — 生活指数",
                    "北京 vs 上海 — 多城实时天气对比",
                    "AI 日报 — 选择日报结果，或点天气卡片上的 AI日报按钮",
                    "台风 / 台风 珠海 — 活跃台风与影响",
                    "潮汐 青岛 — 当日高低潮",
                ]),
            ]
            fallback = (
                "🌤️ <b>DomoWeather 使用方法</b>\n\n"
                + "📍 <b>方式1：位置查询</b>\n"
                + "   开启位置权限，直接回车即可\n\n"
                + "✍️ <b>方式2：文本查询</b>\n"
                + "   • <code>北京</code> - 今日天气\n"
                + "   • <code>上海 3</code> - 未来3天\n"
                + "   • <code>广州 24h</code> - 逐小时\n"
                + "   • <code>深圳 降水</code> - 降水预报\n"
                + "   • <code>杭州 指数</code> - 生活指数\n"
                + "   • <code>北京 vs 上海</code> - 多城天气对比\n"
                + "   • AI 日报 - 选择日报结果，或点天气卡片上的 AI日报按钮\n"
                + "   • <code>台风</code> / <code>台风 珠海</code> - 活跃台风\n"
                + "   • <code>潮汐 青岛</code> - 当日高低潮"
            )
            rich_result, plain_result = _article_variants(
                result_id=str(uuid4()),
                title="💡 使用说明",
                description="输入城市名或开启位置权限",
                blocks=help_blocks,
                fallback_text=fallback,
                fallback_parse_mode=ParseMode.HTML,
            )
            await self._answer(
                update,
                context,
                [rich_result],
                [plain_result],
                cache_time=300,
            )
            return

        try:
            view_type = "default"
            days = None
            start_day = 0
            special_mode = None
            special_location = None

            if query is not None:
                # Skip noisy single-ASCII-letter keystrokes (e.g. "m", "c" while typing pinyin)
                # that always return 400 from QWeather GeoAPI.
                if len(query) == 1 and query.isascii() and not location_query:
                    await self._answer_notice(
                        update,
                        context,
                        title="⌨️ 请继续输入完整城市名",
                        description="例如：北京、潮安明天会更冷吗、北京 vs 上海",
                        heading_text="🌤️ DomoWeather 快捷查询",
                        detail="请继续输入完整城市名，例如：潮安、上海 3、北京 vs 上海",
                        cache_time=60,
                    )
                    return
                parts = query.split()
                special_mode, special_location = extract_special_query(parts)
                if special_mode is None:
                    natural = parse_natural_query(query)
                    if natural is not None and natural.kind == "compare":
                        from domain.models import WeatherData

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
                            warmest = max(weathers, key=lambda w: w.now_temp)
                            coolest = min(weathers, key=lambda w: w.now_temp)
                            spread = round(warmest.now_temp - coolest.now_temp, 1)
                            names = " vs ".join(w.location_name.split(",")[0].strip() for w in weathers)
                            cmp_rich, cmp_plain = _article_variants(
                                result_id=str(uuid4()),
                                title=f"⚔️ {names} · 多城对比",
                                description=(
                                    f"最暖 {warmest.location_name.split(',')[0]} {warmest.now_temp:g}° · "
                                    + f"最凉 {coolest.location_name.split(',')[0]} {coolest.now_temp:g}° · "
                                    + f"温差 {spread:g}°"
                                ),
                                blocks=build_compare_blocks(weathers),
                                fallback_text=format_compare_response(weathers),
                                fallback_parse_mode=ParseMode.MARKDOWN_V2,
                            )
                            await self._answer(update, context, [cmp_rich], [cmp_plain], cache_time=15)
                            return
                        await self._answer_notice(
                            update,
                            context,
                            title="⚠️ 多城对比数据不足",
                            description="至少需要 2 个有效城市名称",
                            heading_text="⚠️ 无法完成多城对比",
                            detail="请检查城市名后重试，例如：北京 vs 上海",
                            cache_time=10,
                        )
                        return
                    if natural is not None and natural.kind in {"typhoon", "tide"}:
                        special_mode = natural.kind
                        special_location = natural.location or None
                        if special_location:
                            location_query = special_location
                    elif natural is not None and natural.kind == "weather" and natural.location:
                        location_query = natural.location
                        view_type = natural.view_type
                        start_day = natural.start_day
                        days = natural.limit
                    elif natural is not None and natural.kind in {"card", "chart", "report"} and natural.location:
                        location_query = natural.location
                    else:
                        parsed_location, view_type, start_day, days = parse_location_and_view(parts)
                        if parsed_location:
                            location_query = parsed_location
                elif special_location:
                    location_query = special_location

            # Dedicated typhoon / tide results (keyword path).
            if special_mode == "typhoon":
                payload = await asyncio.wait_for(
                    resolve_typhoon(self.deps, location_query),
                    timeout=10.0,
                )
                self._remember_preview("typhoon", location_query, payload, 30)
                await self._answer_special(update, context, payload, cache_time=30)
                return
            if special_mode == "tide":
                if not location_query:
                    await self._answer_notice(
                        update,
                        context,
                        title="🌊 需要沿海城市",
                        description="例如：潮汐 青岛",
                        heading_text="🌊 潮汐查询",
                        detail="请加上城市，例如：潮汐 青岛 / 厦门潮汐",
                        cache_time=60,
                    )
                    return
                payload = await asyncio.wait_for(
                    resolve_tide(self.deps, location_query),
                    timeout=10.0,
                )
                self._remember_preview("tide", location_query, payload, 60)
                await self._answer_special(update, context, payload, cache_time=60)
                return

            if not location_query:
                return
            data = await asyncio.wait_for(
                self.deps.weather_service.get_fused_weather(location_query, profile="full"),
                timeout=8.0,
            )

            if not data:
                await self._answer_notice(
                    update,
                    context,
                    title="❌ 未找到数据",
                    description="请检查城市名称或网络连接",
                    heading_text="⚠️ 无法获取天气数据",
                    detail="请检查输入或稍后重试",
                    cache_time=10,
                )
                return

            summary_short = data.summary.split("\n")[0] if data.summary else ""
            if query:
                natural_local = parse_natural_query(query, data.local_today)
                if natural_local is not None and natural_local.kind == "weather" and natural_local.location:
                    view_type = natural_local.view_type
                    start_day = natural_local.start_day + (
                        (data.local_today - data.local_update_date).days if view_type == "daily" else 0
                    )
                    days = natural_local.limit
                else:
                    _parsed_location, view_type, start_day, days = parse_weather_request(query.split(), data)

            desc_bits = [f"{data.now_text} {data.now_temp:g}°C"]
            if data.now_feels_like is not None:
                desc_bits[0] += f"（体感 {data.now_feels_like:g}°）"
            if data.now_humidity is not None:
                desc_bits.append(f"湿{data.now_humidity}%")
            if data.air_quality and data.air_quality.display_value:
                desc_bits.append(f"AQI {data.air_quality.display_value}")
            if data.alerts:
                desc_bits.append(f"⚠️{data.alerts[0].level or ''}预警")
            elif summary_short:
                desc_bits.append(summary_short[:22])
            rich_desc = " · ".join(desc_bits)

            specs: list[tuple[str, str, str, str, int | None]] = [
                ("default", f"🌤️ {data.location_name} · 实时", rich_desc, "default", None),
                ("daily3", f"📅 {data.location_name} · 未来3天", "详细逐日预报", "daily", 3),
                ("daily7", f"📅 {data.location_name} · 未来7天", "一周天气趋势", "daily", 7),
                ("hourly12", f"⏰ {data.location_name} · 未来12小时", "逐小时预报", "hourly", 12),
                ("hourly24", f"⏰ {data.location_name} · 未来24小时", "全天逐小时预报", "hourly", 24),
            ]
            if data.minutely:
                specs.append(("rain", f"☔️ {data.location_name} · 降水预报", "分钟级降水趋势", "rain", None))
            if data.indices:
                specs.append(("indices", f"💡 {data.location_name} · 生活指数", "穿衣、洗车、运动等建议", "indices", None))

            rich_results: list[InlineQueryResultArticle] = []
            plain_results: list[InlineQueryResultArticle] = []
            tags: list[str] = []
            if view_type != "default":
                exact_blocks = build_weather_blocks(data, view_type=view_type, days=days, start_day=start_day)
                exact_text = format_weather_response(data, view_type=view_type, days=days, start_day=start_day)
                label = {"daily": "指定日期预报", "hourly": f"未来 {days or 24} 小时", "rain": "降水预报", "indices": "生活指数"}.get(view_type, "天气预报")
                exact_rich, exact_plain = _article_variants(
                    result_id=str(uuid4()), title=f"🌤️ {data.location_name} · {label}",
                    description="按你指定的日期和数量查询", blocks=exact_blocks,
                    fallback_text=exact_text, fallback_parse_mode=ParseMode.MARKDOWN_V2,
                    reply_markup=get_weather_keyboard(data.location_name, coords=data.coords, view_type=view_type),
                )
                tags.append("requested")
                rich_results.append(exact_rich)
                plain_results.append(exact_plain)
            for tag, title, description, result_view, result_days in specs:
                result_id = str(uuid4())
                keyboard = get_weather_keyboard(
                    data.location_name,
                    show_charts=True,
                    coords=data.coords,
                    view_type=result_view,
                )
                rich_result, plain_result = _article_variants(
                    result_id=result_id,
                    title=title,
                    description=description,
                    blocks=build_weather_blocks(data, view_type=result_view, days=result_days),
                    fallback_text=format_weather_response(data, view_type=result_view, days=result_days),
                    fallback_parse_mode=ParseMode.MARKDOWN_V2,
                    reply_markup=keyboard,
                )
                tags.append(tag)
                rich_results.append(rich_result)
                plain_results.append(plain_result)

            # Honor the requested view by promoting the matching result.
            preferred = None
            if view_type == "daily":
                preferred = "daily7" if (days or 0) >= 7 else "daily3"
            elif view_type == "hourly":
                preferred = "hourly24" if (days or 24) >= 24 else "hourly12"
            elif view_type in {"rain", "indices"}:
                preferred = view_type
            if preferred is not None and preferred in tags and "requested" not in tags:
                index = tags.index(preferred)
                if index > 0:
                    tags.insert(0, tags.pop(index))
                    rich_results.insert(0, rich_results.pop(index))
                    plain_results.insert(0, plain_results.pop(index))

            if self.deps.llm_service.provider:
                ai_rich, ai_plain = _article_variants(
                    result_id=f"ai_report:{data.coords}",
                    title=f"🤖 {data.location_name} · AI 天气日报",
                    description="发送后生成日报；未自动开始时可点消息按钮",
                    blocks=[
                        heading([weather_icon_rich(data.now_icon), f" {data.location_name} · AI 天气日报"], size=4),
                        paragraph("⏳ 日报准备中，通常需要 10-30 秒…"),
                        paragraph("若未自动开始，请点击下方「生成日报」。"),
                    ],
                    fallback_text=(
                        f"⏳ 正在为 {data.location_name} 准备 AI 天气日报…\n"
                        + "通常需要 10-30 秒；若未自动开始，请点击下方「生成日报」。"
                    ),
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("🤖 生成日报", callback_data=f"report|{data.coords}"),
                    ]]),
                )
                rich_results.insert(1, ai_rich)
                plain_results.insert(1, ai_plain)

            # Normal city queries must never wait for optional upstream lookups.
            for mode, enabled in (("typhoon", settings.enable_typhoon_alerts), ("tide", settings.enable_tide)):
                if not enabled:
                    continue
                cached = self._special_previews.get((mode, location_query.strip().casefold()))
                if cached is None or cached[0] <= monotonic():
                    continue
                extra = cached[1]
                extra_rich, extra_plain = _article_variants(
                    result_id=str(uuid4()), title=extra.title, description=extra.description,
                    blocks=extra.blocks, fallback_text=extra.fallback_text, fallback_parse_mode=extra.fallback_parse_mode,
                )
                rich_results.append(extra_rich)
                plain_results.append(extra_plain)

            await self._answer(
                update,
                context,
                rich_results,
                plain_results,
                cache_time=15,
            )

        except asyncio.TimeoutError:
            logger.error("Inline查询超时")
            await self._answer_notice(
                update,
                context,
                title="⏱️ 查询超时",
                description="服务器响应过慢，请重试",
                heading_text="⚠️ 查询超时",
                detail="请稍后重试",
                cache_time=10,
            )
        except Exception as error:
            logger.error(f"Inline Query Error: {error}")
            await self._answer_notice(
                update,
                context,
                title="⚠️ 系统错误",
                description="请稍后重试",
                heading_text="⚠️ 系统繁忙",
                detail="请稍后重试",
                cache_time=10,
            )
