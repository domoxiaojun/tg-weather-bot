from core.contexts import BotContext, BotApplication
import asyncio
import io
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from typing import TypedDict
from copy import deepcopy
import hashlib
from functools import partial
from html import escape

from zoneinfo import ZoneInfo

from loguru import logger
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile
from telegram.constants import ParseMode
from telegram.error import Forbidden

from core.config import settings
from services.chart_cache import (
    get_cached_chart_file_id,
    remember_chart_file_id,
    render_chart_bytes_async,
)
from services.contracts import WeatherRouter, ReportService
from services.health import HealthMonitor, job_progress
from domain.models import WeatherData, HourlyForecast, TropicalStorm, WarningAlert, normalize_warning_level
from domain.locations import parse_coordinates
from domain.subscriptions import (
    BriefDelivery, Subscription, ChatData, RainLevel, list_subscriptions, get_subscription,
    prune_brief_history, remove_subscription,
)
from services.telegram_rich import FEATURE_SEND, RichBlock, photo_block, rich
from services.typhoon import assess_storms, format_threat_summary
from services.weather_warnings import active_weather_warnings
from utils.formatter import callback_location_token, format_weather_response
from utils.rich_formatter import (
    build_report_blocks,
    build_alert_push_blocks,
    build_event_push_blocks,
    build_rain_alert_blocks,
    build_typhoon_push_blocks,
)
from utils.schedule_times import is_within_quiet_hours, parse_brief_time, parse_quiet_hours
from utils.weather_icons import ui_icon_html

__all__ = [
    "DEFAULT_DAILY_BRIEF_TIME",
    "RainSignal",
    "evaluate_rain",
    "RAIN_LEVELS",
    "DEFAULT_RAIN_LEVEL",
    "parse_rain_level",
    "rain_level_label",
    "rain_level_hint",
    "rain_level_thresholds",
    "rate_mm_per_hour",
    "check_rain_alerts",
    "check_weather_alerts",
    "dispatch_daily_briefs",
    "parse_brief_time",
    "setup_scheduler",
    "will_rain_soon",
]


def _utc_dt(value: datetime, tz_name: str | None = None) -> datetime:
    if value.tzinfo is None:
        value = value.replace(tzinfo=zone_for(tz_name))
    return value.astimezone(timezone.utc)


# Chinese short-duration rain classes, in mm/h. Used only for labelling.
RAIN_RATE_LABELS = ((16.0, "暴雨"), (8.0, "大雨"), (2.5, "中雨"), (0.0, "小雨"))

# Per-subscription sensitivity. Named by intent rather than by mm/h: the owner
# of this bot could not read the raw rates either, so the numbers stay an
# implementation detail and only surface in help text.
#   key -> (label, min rate mm/h or None to use the global setting,
#           whether a high probability alone may trigger, one-line explanation)
RAIN_LEVELS: dict[str, tuple[str, float | None, bool, str]] = {
    "all": ("全部降雨", 0.0, True, "任何降水都提醒，适合晒衣服/骑车"),
    "normal": ("一般降雨", None, True, "忽略毛毛雨（默认）"),
    "heavy": ("仅大雨", 8.0, False, "只在雨大到影响出行时提醒"),
}
DEFAULT_RAIN_LEVEL = "normal"

# What users may type. Kept generous because nobody remembers exact wording.
RAIN_LEVEL_ALIASES: dict[str, RainLevel] = {
    "all": "all", "全部": "all", "所有": "all", "全部降雨": "all", "任何": "all",
    "小雨": "all", "毛毛雨": "all", "灵敏": "all", "1": "all",
    "normal": "normal", "一般": "normal", "标准": "normal", "默认": "normal",
    "一般降雨": "normal", "中雨": "normal", "2": "normal",
    "heavy": "heavy", "大雨": "heavy", "仅大雨": "heavy", "只看大雨": "heavy",
    "暴雨": "heavy", "3": "heavy",
}


def parse_rain_level(raw: object) -> RainLevel | None:
    """Map user input to a level key, or None when it is not a level word."""
    if not raw:
        return None
    return RAIN_LEVEL_ALIASES.get(str(raw).strip().lower())


def rain_level_label(level: str | None) -> str:
    return RAIN_LEVELS.get(level or DEFAULT_RAIN_LEVEL, RAIN_LEVELS[DEFAULT_RAIN_LEVEL])[0]


def rain_level_hint(level: str | None) -> str:
    return RAIN_LEVELS.get(level or DEFAULT_RAIN_LEVEL, RAIN_LEVELS[DEFAULT_RAIN_LEVEL])[3]


def rain_level_thresholds(level: str | None) -> tuple[float, bool]:
    """(min rate mm/h, allow probability-only trigger) for a level."""
    _label, rate, allow_pop, _hint = RAIN_LEVELS.get(
        level or DEFAULT_RAIN_LEVEL, RAIN_LEVELS[DEFAULT_RAIN_LEVEL]
    )
    return (settings.rain_alert_min_rate_mm_h if rate is None else rate), allow_pop


def rate_mm_per_hour(precip: float | None, kind: str | None = None, interval_minutes: float | None = None) -> float | None:
    """Normalise a precipitation value to mm/h.

    The three sources use three different units and mixing them up is a silent
    12x error: minutely values are millimetres accumulated over
    ``interval_minutes`` (5 by default), hourly ``amount`` is millimetres over
    that hour, and ``intensity`` (Caiyun) is already mm/h.
    """
    if precip is None:
        return None
    if kind == "intensity":
        return float(precip)
    if interval_minutes:
        return float(precip) * 60.0 / float(interval_minutes)
    return float(precip)


def rain_rate_label(rate: float | None) -> str:
    if rate is None:
        return ""
    for threshold, label in RAIN_RATE_LABELS:
        if rate >= threshold:
            return label
    return ""


@dataclass
class RainSignal:
    """Whether rain is imminent, and how hard, for one location."""
    will_rain: bool
    rate_mm_h: (float) | None = None
    pop: (float) | None = None
    at: (datetime) | None = None
    reason: str = ""

    @property
    def label(self) -> str:
        return rain_rate_label(self.rate_mm_h)


def evaluate_rain(weather: WeatherData, minutes: int = 30, min_rate: float | None = None, min_pop: float | None = None, allow_pop: bool = True) -> RainSignal:
    """Rain signal for the next ``minutes``, honouring the alert thresholds.

    Trace precipitation used to fire an alert exactly like a downpour; the rate
    floor filters that out. ``is_raining`` no longer short-circuits, otherwise
    the floor could never apply.
    """
    min_rate = settings.rain_alert_min_rate_mm_h if min_rate is None else min_rate
    min_pop = settings.rain_alert_min_pop_pct if min_pop is None else min_pop

    now = datetime.now(timezone.utc)
    deadline = now + timedelta(minutes=minutes)

    rates: list[tuple[float, datetime, str]] = []
    peak_pop: float | None = None

    def consider_rate(value: float | None, moment: datetime, source: str) -> None:
        if value is not None:
            rates.append((value, moment, source))

    # Observed rain right now counts as being in the window.
    consider_rate(
        rate_mm_per_hour(weather.now_precip, weather.now_precip_kind), now, "实况"
    )

    has_usable_minutely = False
    for item in weather.minutely:
        item_time = _utc_dt(item.time, weather.timezone)
        if item_time < now or item_time >= deadline:
            continue
        has_usable_minutely = True
        consider_rate(
            rate_mm_per_hour(item.precip, item.precip_kind, item.interval_minutes),
            item_time,
            "分钟级降水",
        )
        if item.probability is not None:
            probability = item.probability * 100 if item.probability <= 1 else item.probability
            peak_pop = probability if peak_pop is None else max(peak_pop, probability)

    if not has_usable_minutely:
        for hour in weather.hourly:
            hour_time = _utc_dt(hour.time, weather.timezone)
            # Provider hourly amounts describe the hour beginning at fxTime.
            # Include the current overlapping hour, never a past or distant one.
            if hour_time >= deadline or (
                hour_time + timedelta(hours=1) <= now if hour.precip_kind == "amount" else hour_time < now
            ):
                continue
            consider_rate(
                rate_mm_per_hour(hour.precip, hour.precip_kind), hour_time, "逐小时预报"
            )
            if hour.pop is not None:
                peak_pop = hour.pop if peak_pop is None else max(peak_pop, hour.pop)

    peak_rate, peak_at, reason = max(rates, key=lambda item: item[0]) if rates else (None, None, "")
    if peak_rate is not None and peak_rate > 0 and peak_rate >= min_rate:
        return RainSignal(True, peak_rate, peak_pop, peak_at, reason)
    # "仅大雨" must not fire on a high chance of light rain, so that level
    # switches the probability-only channel off entirely.
    if allow_pop and peak_pop is not None and peak_pop >= min_pop:
        return RainSignal(True, peak_rate, peak_pop, peak_at, "降水概率")
    return RainSignal(False, peak_rate, peak_pop, peak_at, "")


def will_rain_soon(weather: WeatherData, minutes: int = 30) -> bool:
    """Boolean form of :func:`evaluate_rain`."""
    return evaluate_rain(weather, minutes=minutes).will_rain


# Per-location ceilings so one stuck upstream call cannot stall a whole job
# round (max_instances=1 would then skip the following runs entirely).
LOCATION_WEATHER_TIMEOUT = 30.0
LOCATION_REPORT_TIMEOUT = 90.0
# Locations are processed concurrently but bounded, so one job round is
# paced by the slowest location instead of the sum of all of them.
LOCATION_CONCURRENCY = 5

DEFAULT_DAILY_BRIEF_TIME = "08:00"
WEEKDAYS_CN = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

def push_keyboard(location: str, coords: str | None, kind: str) -> InlineKeyboardMarkup:
    """Buttons on push messages — a push must be actionable, not a dead end.

    kind: 'rain' (rain alerts, warnings, typhoon — they share the rain
    subscription list) or 'daily'. ``submy|kind`` opens the subscription card.
    """
    token = callback_location_token(location, coords)
    manage_label = "⚙️ 管理提醒" if kind == "rain" else "⚙️ 管理简报"
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("📊 查看完整天气", callback_data=f"tq|{token}|default|0|0"),
        InlineKeyboardButton(manage_label, callback_data=f"submy|{kind}"),
    ]])


def zone_for(tz_name: str | None) -> tzinfo:
    """Subscription timezone with a graceful fall back to the global default."""
    for candidate in (tz_name, settings.timezone):
        if not candidate:
            continue
        try:
            return ZoneInfo(str(candidate))
        except Exception:
            logger.debug(f"Unknown subscription timezone: {candidate}")
    return timezone.utc


def _rain_lookahead_minutes() -> int:
    """Look slightly past the next check so rain cannot start inside the gap."""
    return max(30, settings.rain_check_interval_minutes + 10)


class DailyBatch(TypedDict):
    query: str
    subscribers: list[tuple[int, ChatData, Subscription, str]]


class RainBatch(TypedDict):
    location: str
    query: str
    key: str
    subscribers: list[tuple[int, ChatData, str, tzinfo, RainLevel, Subscription]]


class AlertBatch(TypedDict):
    location: str
    query: str
    subscribers: list[tuple[int, ChatData, str, tzinfo, Subscription]]


async def _persist_chat_data(app: BotApplication, chat_ids: set[int]) -> bool:
    """Await durable storage; PTB's periodic update hides persistence exceptions."""
    if not chat_ids or app.persistence is None:
        return True
    try:
        for chat_id in chat_ids:
            app.mark_data_for_update_persistence(chat_ids=chat_id)
            await app.persistence.update_chat_data(chat_id, deepcopy(app.chat_data[chat_id]))
        await app.persistence.flush()
        return True
    except Exception as error:
        logger.error("Job persistence failed: {}", type(error).__name__)
        return False


async def _bounded_gather[T](entries: Sequence[T], worker: Callable[[T], Awaitable[None]]) -> None:
    semaphore = asyncio.Semaphore(LOCATION_CONCURRENCY)

    async def run(entry: T) -> None:
        async with semaphore:
            await worker(entry)

    if entries:
        _ = await asyncio.gather(*(run(entry) for entry in entries))


async def dispatch_daily_briefs(
    context: BotContext, *, weather_service: WeatherRouter,
    llm_service: ReportService,
):
    """Persist a prepared success/failure message before attempting delivery."""
    app = context.application
    now = datetime.now(timezone.utc)
    window = timedelta(seconds=max(90.0, settings.daily_brief_catchup_hours * 3600))
    grouped: dict[tuple[str, str, str], DailyBatch] = {}
    for chat_id, data in app.chat_data.items():
        for record in list_subscriptions(data, "daily"):
            zone = zone_for(record["timezone"])
            hour, minute = parse_brief_time(record["daily_time"]) or (8, 0)
            base = now.astimezone(zone).replace(hour=hour, minute=minute, second=0, microsecond=0)
            target = next((candidate for candidate in (base, base - timedelta(days=1)) if now - window < candidate.astimezone(timezone.utc) <= now), None)
            if target is None:
                continue
            day = target.strftime("%Y-%m-%d")
            delivery = record["briefs"].get(day)
            if delivery and delivery["status"] in {"sent", "failed_reported"}:
                continue
            entry = grouped.setdefault((record["query"], day, record["timezone"]), {"query": record["query"], "subscribers": []})
            entry["subscribers"].append((chat_id, data, record, day))

    async def process(entry: DailyBatch) -> None:
        needing_generation = [item for item in entry["subscribers"] if item[3] not in item[2]["briefs"]]
        job_progress(app, "daily-brief")
        weather = None
        report_text = ""
        stage, reason = "天气数据", "天气服务暂时不可用"
        if needing_generation:
            try:
                weather = await asyncio.wait_for(weather_service.get_fused_weather(entry["query"], profile="full"), timeout=LOCATION_WEATHER_TIMEOUT)
                if weather is not None:
                    stage, reason = "AI 生成", "AI 服务暂时不可用"
                    result = await asyncio.wait_for(llm_service.generate_weather_report_result(weather, target_date=date.fromisoformat(needing_generation[0][3])), timeout=LOCATION_REPORT_TIMEOUT)
                    if result.available and result.text:
                        report_text = result.text
                    else:
                        reason = {
                            "report_unavailable": "AI 服务尚未配置",
                            "report_timeout": "AI 响应超时",
                            "report_empty": "AI 未返回有效正文",
                            "report_incomplete": "AI 输出未完成",
                        }.get(result.error or "", "AI 服务暂时不可用")
            except asyncio.TimeoutError:
                reason = "请求超时"
            except Exception as error:
                logger.warning("Daily brief generation failed: {}", type(error).__name__)
            for chat_id, data, record, day in needing_generation:
                if get_subscription(data, "daily", record["id"]) is None:
                    continue
                title = f"☀️ <b>{escape(record['location'])} 早安简报</b> · {day}"
                if report_text:
                    delivery = BriefDelivery(status="pending", outcome="sent", text=f"{title}\n\n{report_text}")
                else:
                    job_progress(app, "daily-brief", "generation_failed")
                    text = (
                        f"❌ <b>早安简报失败汇报</b>\n地点：{escape(record['location'])}"
                        + f"\n日期：{day}\n阶段：{stage}\n原因：{reason}"
                        + "\n\n本日推送已结束，不再自动生成或补发。"
                    )
                    delivery = BriefDelivery(status="pending", outcome="failed_reported", text=text)
                record["briefs"][day] = delivery
            # Persist the outcome, including failures, before the send. A later
            # tick/restart only retries the prepared message, never generation.

        # Retry persisting a prepared message before any delivery attempt, including
        # retries on later ticks after a disk error. Never regenerate that message.
        if not await _persist_chat_data(app, {item[0] for item in entry["subscribers"]}):
            job_progress(app, "daily-brief", "persistence_failed")
            return

        dirty: set[int] = set()
        for chat_id, data, record, day in entry["subscribers"]:
            job_progress(app, "daily-brief")
            if get_subscription(data, "daily", record["id"]) is None:
                continue
            delivery = record["briefs"].get(day)
            if delivery is None or delivery["status"] != "pending":
                continue
            try:
                sent = None
                keyboard = push_keyboard(record["location"], record["query"], "daily")
                if delivery["outcome"] == "sent":
                    sent = await rich.send_rich(
                        context.bot, chat_id,
                        blocks=build_report_blocks(delivery["text"], weather=weather, collapse_tail=True),
                        message_thread_id=record["thread_id"],
                        reply_markup=keyboard,
                    )
                if sent is None:
                    _ = await context.bot.send_message(
                        chat_id=chat_id, text=delivery["text"], parse_mode=ParseMode.HTML,
                        message_thread_id=record["thread_id"],
                        reply_markup=keyboard,
                    )
                delivery["status"] = delivery["outcome"]
                delivery["text"] = ""  # retain the outcome, not duplicated report bodies
                _ = prune_brief_history(record, keep_days=14)
                dirty.add(chat_id)
            except Forbidden:
                _ = remove_subscription(data, "daily", record["id"])
                dirty.add(chat_id)
            except Exception as error:
                job_progress(app, "daily-brief", "delivery_failed")
                logger.warning("Daily brief delivery pending: {}", type(error).__name__)
        _ = await _persist_chat_data(app, dirty)

    await _bounded_gather(list(grouped.values()), process)



async def check_rain_alerts(
    context: BotContext,
    *,
    weather_service: WeatherRouter,
):
    """Fetch each unique location once, then fan out rain notifications.

    Alerts are episode-based per (chat, location): a subscriber is notified once
    when rain becomes imminent and stays quiet until that episode ends. Quiet
    hours are evaluated in each subscription's own timezone and suppress the
    send *without* recording the episode, so the alert still lands once the
    window closes.
    """
    app = context.application
    if not hasattr(app, "chat_data") or not app.chat_data:
        return

    quiet_window = parse_quiet_hours(settings.rain_alert_quiet_hours)

    grouped: dict[str, RainBatch] = {}
    for chat_id, data in app.chat_data.items():
        for record in list_subscriptions(data, "rain"):
            location = record["location"]
            key = record["query"]
            entry = grouped.setdefault(key, {"location": location, "query": key, "key": key, "subscribers": []})
            entry["subscribers"].append((
                chat_id, data, location, zone_for(record["timezone"]),
                record["rain_level"], record,
            ))

    dirty_chats: set[int] = set()
    cooldown = timedelta(hours=settings.rain_alert_cooldown_hours)
    logger.debug(f"Running rain check for {len(grouped)} unique locations")

    async def process(entry: RainBatch) -> None:
        location = entry["location"]
        job_progress(app, "rain-alerts")
        try:
            weather = await asyncio.wait_for(
                weather_service.get_fused_weather(entry["query"], profile="rain"),
                timeout=LOCATION_WEATHER_TIMEOUT,
            )
            if not weather:
                # Fetch failure: keep the previous state rather than guessing.
                job_progress(app, "rain-alerts", "weather_unavailable")
                return

            # Sensitivity is per subscription, so evaluate once per distinct
            # level instead of once per location.
            lookahead = _rain_lookahead_minutes()
            signals: dict[RainLevel, RainSignal] = {}
            levels: set[RainLevel] = {sub[4] for sub in entry["subscribers"]}
            for level in levels:
                min_rate, allow_pop = rain_level_thresholds(level)
                signals[level] = evaluate_rain(
                    weather, minutes=lookahead, min_rate=min_rate, allow_pop=allow_pop
                )
            if not any(sig.will_rain for sig in signals.values()):
                # Episode over for everyone: reset so the next rain alerts.
                for chat_id, chat_data, subscribed_location, _zone, _level, record in entry["subscribers"]:
                    if record["rain_episode"]:
                        record["rain_episode"] = False
                        dirty_chats.add(chat_id)
                return

            signal = max(signals.values(), key=lambda sig: sig.rate_mm_h or 0.0)
            headline = "🚨 *自动降雨提醒*"
            if signal.rate_mm_h is not None:
                from utils.formatter import escape_v2
                headline += escape_v2(f" · {signal.label} 约 {signal.rate_mm_h:.1f}mm/h")
            elif signal.pop is not None:
                headline += f" · 降水概率 {signal.pop:.0f}%"
            alert_text = headline + "\n\n" + format_weather_response(
                weather,
                view_type="rain",
            )
            chart_type = "minutely" if weather.minutely else "rain"
            chart_file_id = None
            chart_bytes = None
            if settings.enable_weather_plots:
                chart_file_id = await get_cached_chart_file_id(weather, chart_type)
                if not chart_file_id:
                    chart_bytes = await render_chart_bytes_async(weather, chart_type)

            keyboard = push_keyboard(location, weather.coords, "rain")

            async def deliver(chat_id: int, thread_id: int | None = None) -> None:
                nonlocal chart_file_id, chart_bytes
                chart_sent = False
                # Prefer one rich alert. Cached Telegram media can be embedded
                # directly; a first-time byte upload is sent as a visual lead,
                # followed by the same rich alert card instead of degrading the
                # whole notification to a photo caption.
                if rich.supports(FEATURE_SEND):
                    embed_file_id = chart_file_id
                    if embed_file_id is None and chart_bytes:
                        try:
                            chart_message = await context.bot.send_photo(
                                chat_id=chat_id,
                                photo=InputFile(io.BytesIO(chart_bytes or b""), filename="rain.png"),
                                message_thread_id=thread_id,
                            )
                            await remember_chart_file_id(weather, chart_type, chart_message)
                            photos = chart_message.photo
                            if photos:
                                chart_file_id = photos[-1].file_id
                                chart_bytes = None
                            chart_sent = True
                        except Exception as error:
                            logger.warning(f"Rich rain chart lead failed; sending alert card only: {error}")

                    blocks = build_rain_alert_blocks(weather)
                    if embed_file_id:
                        caption = "未来 2 小时分钟级降水" if chart_type == "minutely" else "逐小时降水"
                        blocks.insert(2, photo_block(embed_file_id, caption))
                    if await rich.send_rich(
                        context.bot,
                        chat_id,
                        blocks=blocks,
                        message_thread_id=thread_id,
                        reply_markup=keyboard,
                    ) is not None:
                        return
                    if chart_sent:
                        _ = await context.bot.send_message(
                            chat_id=chat_id,
                            text=alert_text,
                            parse_mode=ParseMode.MARKDOWN_V2,
                            message_thread_id=thread_id,
                            reply_markup=keyboard,
                        )
                        return

                caption_fits = len(alert_text) <= 1000
                if chart_file_id or chart_bytes:
                    photo = chart_file_id or InputFile(io.BytesIO(chart_bytes or b""), filename="rain.png")
                    message = await context.bot.send_photo(
                        chat_id=chat_id,
                        photo=photo,
                        caption=alert_text if caption_fits else None,
                        parse_mode=ParseMode.MARKDOWN_V2 if caption_fits else None,
                        message_thread_id=thread_id,
                        # Overflow text follows below; buttons ride on the last message.
                        reply_markup=keyboard if caption_fits else None,
                    )
                    if chart_file_id is None:
                        # Reuse Telegram's upload for the remaining subscribers.
                        await remember_chart_file_id(weather, chart_type, message)
                        photos = message.photo
                        if photos:
                            chart_file_id = photos[-1].file_id
                            chart_bytes = None
                    if not caption_fits:
                        _ = await context.bot.send_message(
                            chat_id=chat_id,
                            text=alert_text,
                            parse_mode=ParseMode.MARKDOWN_V2,
                            message_thread_id=thread_id,
                            reply_markup=keyboard,
                        )
                else:
                    _ = await context.bot.send_message(
                        chat_id=chat_id,
                        text=alert_text,
                        parse_mode=ParseMode.MARKDOWN_V2,
                        message_thread_id=thread_id,
                        reply_markup=keyboard,
                    )

            for chat_id, chat_data, subscribed_location, zone, level, record in entry["subscribers"]:
                job_progress(app, "rain-alerts")
                if get_subscription(chat_data, "rain", record["id"]) is None:
                    continue
                if not signals[level].will_rain:
                    # Below this subscriber's threshold: clear their episode so a
                    # heavier burst later still reaches them.
                    if record["rain_episode"]:
                        record["rain_episode"] = False
                        dirty_chats.add(chat_id)
                    continue
                if record["rain_episode"]:
                    # Ongoing episode — this subscriber was already notified.
                    continue
                if quiet_window is not None and is_within_quiet_hours(
                    datetime.now(zone).time(), quiet_window
                ):
                    # Suppress without recording, so it fires after the window.
                    logger.debug(f"Rain alert held for quiet hours: {chat_id}/{subscribed_location}")
                    continue

                last_time = record["last_rain_alert"]
                if last_time and (datetime.now(timezone.utc) - _utc_dt(last_time)) < cooldown:
                    continue
                try:
                    await deliver(chat_id, record["thread_id"])
                    record["last_rain_alert"] = datetime.now(timezone.utc)
                    record["rain_episode"] = True
                    dirty_chats.add(chat_id)
                    logger.info(f"Sent rain alert to {chat_id} for {subscribed_location}")
                except Forbidden:
                    _ = remove_subscription(chat_data, "rain", record["id"])
                    dirty_chats.add(chat_id)
                    logger.info(
                        f"Removed rain subscription for blocked chat {chat_id}/{subscribed_location}"
                    )
                except Exception as error:
                    job_progress(app, "rain-alerts", "delivery_failed")
                    logger.error(
                        f"Rain alert delivery failed for {chat_id}/{subscribed_location}: {error}"
                    )
        except asyncio.TimeoutError:
            job_progress(app, "rain-alerts", "weather_timeout")
            logger.error(f"Rain check timed out for {location}")
        except Exception as error:
            job_progress(app, "rain-alerts", "check_failed")
            logger.error(f"Rain check failed for {location}: {error}")

    await _bounded_gather(list(grouped.values()), process)
    _ = await _persist_chat_data(app, dirty_chats)


def _alert_episode_key(alert: WarningAlert) -> str:
    """Identify one warning revision: a re-issued warning must alert again."""
    identity = alert.alert_id or alert.title
    issued = alert.pub_time.isoformat() if alert.pub_time else ""
    content = "\0".join((normalize_warning_level(alert.level), alert.title, alert.text, str(alert.expire_time)))
    digest = hashlib.sha256(content.encode()).hexdigest()[:16]
    return f"{identity}@{issued}@{digest}"


def derived_events(weather: WeatherData) -> list[tuple[str, str, str, str]]:
    """Threshold events the official feed does not cover.

    Returns (key, title, detail) tuples; the key must be stable for the day so
    an ongoing condition alerts once rather than every check.
    """
    if not settings.enable_derived_event_alerts:
        return []

    events: list[tuple[str, str, str, str]] = []
    day_stamp = weather.update_time.strftime("%Y-%m-%d")

    air = weather.air_quality
    if air is not None and air.aqi is not None and air.aqi >= settings.aqi_alert_threshold:
        events.append((
            f"aqi:{day_stamp}",
            "pollution",
            f"空气质量转差（AQI {air.aqi}{'·' + air.category if air.category else ''}）",
            f"主要污染物 {air.primary}" if air.primary else "建议减少户外活动、关窗并佩戴口罩",
        ))

    today = weather.get_current_daily_forecast()
    if today is not None:
        if today.temp_max >= settings.high_temp_alert_threshold:
            events.append((
                f"heat:{day_stamp}",
                "heat",
                f"高温提示（最高 {today.temp_max:.0f}°C）",
                "注意防暑降温、及时补水，避免正午户外活动",
            ))
        if today.temp_min <= settings.low_temp_alert_threshold:
            events.append((
                f"cold:{day_stamp}",
                "chill",
                f"低温提示（最低 {today.temp_min:.0f}°C）",
                "注意保暖防寒，留意道路结冰",
            ))

    scales: list[tuple[int, HourlyForecast]] = []
    for hour in weather.hourly[:12]:
        try:
            scales.append((int(str(hour.wind_scale).split("-")[-1]), hour))
        except (TypeError, ValueError):
            continue
    if scales:
        peak_scale, peak_hour = max(scales, key=lambda item: item[0])
        if peak_scale >= settings.wind_alert_scale_threshold:
            events.append((
                f"wind:{day_stamp}",
                "wind",
                f"大风提示（{peak_hour.time.strftime('%H:%M')} 起约 {peak_scale} 级）",
                "注意高空坠物与出行安全",
            ))
    return events


async def check_weather_alerts(
    context: BotContext,
    *,
    weather_service: WeatherRouter,
):
    """Push official warnings (and threshold events) to rain-alert subscribers.

    Official warnings are the only life-safety data this bot has, so they get
    their own faster cadence and configurable levels bypass quiet hours. Reuses
    the rain subscription list — "watching this city" is one intent, not two.
    """
    app = context.application
    if not hasattr(app, "chat_data") or not app.chat_data:
        return

    quiet_window = parse_quiet_hours(settings.rain_alert_quiet_hours)
    exempt_levels = settings.alert_exempt_levels

    grouped: dict[str, AlertBatch] = {}
    for chat_id, data in app.chat_data.items():
        for record in list_subscriptions(data, "rain"):
            location = record["location"]
            key = record["query"]
            entry = grouped.setdefault(key, {"location": location, "query": key, "subscribers": []})
            entry["subscribers"].append((chat_id, data, location, zone_for(record["timezone"]), record))

    if not grouped:
        return

    # Active storms are basin-wide, so fetch once per round and reuse for every
    # location instead of per-subscriber.
    storms: list[TropicalStorm] = []
    if settings.enable_typhoon_alerts:
        try:
            storms = await asyncio.wait_for(
                weather_service.qweather.get_active_storms(settings.typhoon_basin),
                timeout=LOCATION_WEATHER_TIMEOUT,
            )
            if storms:
                logger.info(f"Active tropical cyclones: {[s.display_name for s in storms]}")
        except asyncio.TimeoutError:
            logger.error("Tropical cyclone lookup timed out")
        except Exception as error:
            logger.error(f"Tropical cyclone lookup failed: {error}")

    dirty_chats: set[int] = set()
    logger.debug(f"Running alert check for {len(grouped)} unique locations")

    async def process(entry: AlertBatch) -> None:
        location = entry["location"]
        job_progress(app, "weather-alerts")
        try:
            weather = await asyncio.wait_for(
                weather_service.get_fused_weather(entry["query"], profile="full"),
                timeout=LOCATION_WEATHER_TIMEOUT,
            )
            if not weather:
                job_progress(app, "weather-alerts", "weather_unavailable")
                return

            # (key, level, blocks-or-None, html) per pending notification.
            pending: list[tuple[str, str, list[RichBlock], str]] = []
            warning_prefix = "cywarn:" if weather.source == "caiyun" or weather.field_sources.get("alerts") == "caiyun" else "warn:"
            for alert in active_weather_warnings(weather, as_of=datetime.now(timezone.utc)):
                level = normalize_warning_level(alert.level)
                pending.append((
                    f"{warning_prefix}{_alert_episode_key(alert)}",
                    level,
                    build_alert_push_blocks(weather, alert),
                    _alert_fallback_text(weather, [alert]),
                ))
            for key, icon_key, title, detail in derived_events(weather):
                pending.append((
                    key,
                    "",
                    build_event_push_blocks(weather, title, detail, icon_key=icon_key),
                    f"{ui_icon_html(icon_key)} <b>{escape(title)}</b>\n{escape(detail)}"
                    + f"\n\n{escape(weather.location_name)}",
                ))

            # Tropical cyclones: wind-circle membership decides severity, so a
            # storm that actually reaches the user bypasses quiet hours.
            if storms:
                coords = parse_coordinates(weather.coords)
                if coords is not None:
                    for threat in assess_storms(storms, coords[0], coords[1]):
                        pending.append((
                            threat.key,
                            threat.level,
                            build_typhoon_push_blocks(threat, weather.location_name),
                            f"{ui_icon_html('typhoon')} "
                            + f"<b>{escape(format_threat_summary(threat))}</b>\n"
                            + f"{escape(weather.location_name)} · 距中心约 {threat.distance_km:.0f}km",
                        ))

            active_keys = {key for key, _level, _blocks, _html in pending}
            alert_keyboard = push_keyboard(location, weather.coords, "rain")
            for chat_id, chat_data, subscribed_location, zone, record in entry["subscribers"]:
                job_progress(app, "weather-alerts")
                if get_subscription(chat_data, "rain", record["id"]) is None:
                    continue
                seen = set(record["alert_seen"])
                in_quiet = quiet_window is not None and is_within_quiet_hours(
                    datetime.now(zone).time(), quiet_window
                )
                thread_id = record["thread_id"]
                delivered: set[str] = set()

                for key, level, blocks, html in pending:
                    if key in seen:
                        continue
                    # An identical revision can arrive via either provider. Old
                    # snapshots also recorded every provider with the warn: prefix.
                    if key.startswith(("warn:", "cywarn:")):
                        alias = "cy" + key if key.startswith("warn:") else key.removeprefix("cy")
                        if alias in seen:
                            delivered.add(key)
                            continue
                    if in_quiet and level not in exempt_levels:
                        # Held, not dropped: it fires when the window closes.
                        continue
                    try:
                        sent = await rich.send_rich(
                            context.bot,
                            chat_id,
                            blocks=blocks,
                            message_thread_id=thread_id,
                            reply_markup=alert_keyboard,
                        )
                        if sent is None:
                            _ = await context.bot.send_message(
                                chat_id=chat_id,
                                text=html or "",
                                parse_mode=ParseMode.HTML,
                                message_thread_id=thread_id,
                                reply_markup=alert_keyboard,
                            )
                        delivered.add(key)
                        logger.info(f"Sent weather alert to {chat_id} for {subscribed_location}: {key}")
                    except Forbidden:
                        _ = remove_subscription(chat_data, "rain", record["id"])
                        dirty_chats.add(chat_id)
                        logger.info(f"Removed subscription for blocked chat {chat_id}")
                        break
                    except Exception as error:
                        job_progress(app, "weather-alerts", "delivery_failed")
                        logger.error(f"Alert delivery failed for {chat_id}/{subscribed_location}: {error}")

                # Keep only still-active keys so expired warnings do not pile up.
                updated = (seen | delivered) & active_keys
                for feed, prefix in (("qweather", "warn:"), ("caiyun", "cywarn:")):
                    if feed not in weather.observed_warning_feeds:
                        updated.update(key for key in seen if key.startswith(prefix))
                if updated != seen:
                    record["alert_seen"] = sorted(updated)
                    dirty_chats.add(chat_id)
        except asyncio.TimeoutError:
            job_progress(app, "weather-alerts", "weather_timeout")
            logger.error(f"Alert check timed out for {location}")
        except Exception as error:
            job_progress(app, "weather-alerts", "check_failed")
            logger.error(f"Alert check failed for {location}: {error}")

    await _bounded_gather(list(grouped.values()), process)
    _ = await _persist_chat_data(app, dirty_chats)


def _alert_fallback_text(weather: WeatherData, alerts: Sequence[WarningAlert]) -> str:
    """Plain-HTML rendering used when rich messages are unavailable."""
    lines = [f"⚠️ <b>{escape(weather.location_name)} 天气预警</b>"]
    for alert in alerts:
        level = normalize_warning_level(alert.level)
        title = alert.title if not level or level in alert.title else f"{alert.title}（{level}）"
        lines.append(f"\n<b>{escape(title)}</b>")
        text = (alert.text or "").strip()
        if text:
            lines.append(escape(text[:400]))
    return "\n".join(lines)


def setup_scheduler(
    app: BotApplication,
    weather_service: WeatherRouter,
    llm_service: ReportService,
    *,
    health: HealthMonitor | None = None,
):
    """Initialize scheduled jobs with the app's shared service instances."""
    job_queue = app.job_queue
    if not job_queue:
        logger.warning("JobQueue is not available!")
        return

    rain_status = "OFF"
    daily_status = "OFF"
    alert_status = "OFF"

    def tracked(callback: Callable[[BotContext], Awaitable[None]], name: str, interval: float) -> Callable[[BotContext], Coroutine[object, object, None]]:
        if health is not None:
            health.register(name, interval)

        async def run(context: BotContext) -> None:
            if health is not None:
                health.begin(name)
            try:
                await callback(context)
            except Exception:
                if health is not None:
                    health.progress(name, "job_failed")
                raise
            finally:
                if health is not None:
                    health.finish(name)
        return run

    if settings.enable_alert_push:
        _ = job_queue.run_repeating(
            tracked(partial(check_weather_alerts, weather_service=weather_service), "weather-alerts", settings.alert_check_interval_minutes * 60),
            interval=settings.alert_check_interval_minutes * 60,
            first=20,
            name="weather-alerts",
        )
        alert_status = f"ON ({settings.alert_check_interval_minutes}min)"

    if settings.enable_rain_alerts:
        _ = job_queue.run_repeating(
            tracked(partial(check_rain_alerts, weather_service=weather_service), "rain-alerts", settings.rain_check_interval_minutes * 60),
            interval=settings.rain_check_interval_minutes * 60,
            first=10,
            name="rain-alerts",
        )
        rain_status = f"ON ({settings.rain_check_interval_minutes}min)"

    if settings.enable_daily_brief:
        # Minute-level dispatcher so each subscription can pick its own HH:MM.
        _ = job_queue.run_repeating(
            tracked(partial(
                dispatch_daily_briefs,
                weather_service=weather_service,
                llm_service=llm_service,
            ), "daily-brief", 60),
            interval=60,
            first=15,
            name="daily-brief",
        )
        daily_status = "ON"

    if settings.persistence_backup_count > 0 and settings.persistence_backup_interval_hours > 0:
        from utils.persistence_backup import DEFAULT_PERSISTENCE_PATH, rotate_persistence_backups

        backup_interval = max(300.0, settings.persistence_backup_interval_hours * 3600.0)

        async def _periodic_backup(_context: BotContext) -> None:
            await asyncio.to_thread(
                rotate_persistence_backups,
                DEFAULT_PERSISTENCE_PATH,
                settings.persistence_backup_count,
            )

        _ = job_queue.run_repeating(
            tracked(_periodic_backup, "persistence-backup", backup_interval),
            interval=backup_interval,
            first=backup_interval,
            name="persistence-backup",
        )

    logger.info(
        "Scheduler initialized: Rain Alerts [{}], Daily Brief [{}], Warning Push [{}]",
        rain_status,
        daily_status,
        alert_status,
    )
