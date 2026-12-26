import datetime
from dataclasses import dataclass
from typing import TypedDict
from collections.abc import Awaitable, Mapping
from core.contexts import BotContext
from domain.payloads import as_object, text_value
from domain.models import WeatherData

from services.contracts import WeatherRouter, ReportService


@dataclass(slots=True)
class BotDependencies:
    weather_service: WeatherRouter
    llm_service: ReportService


class LastLocation(TypedDict):
    name: str
    coords: str


def last_location(
    data: Mapping[str, object] | None,
    user_data: Mapping[str, object] | None = None,
) -> LastLocation:
    for source in (user_data, data):
        raw = as_object(source.get("last_location") if source is not None else None)
        name = text_value(raw.get("name"))
        coords = text_value(raw.get("coords"))
        if name or coords:
            return LastLocation(name=name, coords=coords)
    return LastLocation(name="", coords="")


DAILY_WORDS = {"daily", "day", "days", "forecast", "预报", "未来"}
HOURLY_WORDS = {"hourly", "hour", "hours", "逐小时", "小时"}
CHART_TYPES = {"daily", "hourly", "rain", "temp", "minutely", "minute", "分钟", "card", "卡片", "天气卡片", "天气卡"}
RELATIVE_DAY_WORDS = {
    "今天": 0,
    "今日": 0,
    "today": 0,
    "明天": 1,
    "明日": 1,
    "tomorrow": 1,
    "后天": 2,
    "大后天": 3,
}


def fire_and_forget(context: BotContext, coro: Awaitable[object]) -> None:
    """Feedback failures never interrupt the user's weather request."""
    async def runner() -> None:
        try:
            _ = await coro
        except Exception:
            pass
    _ = context.application.create_task(runner())


def join_location_args(args: list[str]) -> str:
    return " ".join(args).strip()


def parse_chart_request(args: list[str]) -> tuple[str, str]:
    """Parse a multi-word chart location and optional trailing chart type."""
    if len(args) > 1 and args[-1].strip().lower() in CHART_TYPES:
        return join_location_args(args[:-1]), args[-1].strip().lower()
    return join_location_args(args), "temp"


def parse_query_param(param: str, reference_date: datetime.date | None = None) -> tuple[str, int, (int) | None]:
    """
    Parse a weather query suffix.

    Returns: (view_type, start_day, limit)
    """
    param = param.strip().lower()
    today = reference_date or datetime.date.today()

    if not param:
        return "default", 0, None

    if param in ["降水", "rain", "雨"]:
        return "rain", 0, None
    if param in ["指数", "index", "indices", "life"]:
        return "indices", 0, None
    if param in RELATIVE_DAY_WORDS:
        return "daily", RELATIVE_DAY_WORDS[param], 1
    if param in DAILY_WORDS:
        return "daily", 0, 7
    if param in HOURLY_WORDS:
        return "hourly", 0, 24

    if param.isdigit():
        return "daily", 0, min(int(param), 15)

    if param.endswith("h") and param[:-1].isdigit():
        hours = int(param[:-1])
        return "hourly", 0, min(hours, 72)

    if "-" in param:
        parts = param.split("-")
        if len(parts) == 3:
            try:
                target = datetime.date.fromisoformat(param)
            except ValueError:
                pass
            else:
                return "daily", (target - today).days, 1
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            p1, p2 = int(parts[0]), int(parts[1])

            try:
                target_date = datetime.date(today.year, p1, p2)
                if target_date < today:
                    target_date = target_date.replace(year=today.year + 1)

                diff = (target_date - today).days
                if 0 <= diff <= 15:
                    return "daily", diff, 1
            except ValueError:
                pass

            start_idx = p1 - 1
            end_idx = p2 - 1
            if 0 <= start_idx < end_idx <= 15:
                return "daily", start_idx, end_idx - start_idx + 1

    return "default", 0, None


# Suffixes people glue onto a city without a space: 北京明天 / 上海降水.
# Pure table lookup — longest match first, and the remainder must keep >=2
# chars so 大后天 alone or 朝阳 are never mis-split.
_GLUED_SUFFIXES = sorted(
    [
        *RELATIVE_DAY_WORDS,
        "降水",
        "降雨",
        "指数",
        "预报",
        "台风",
        "潮汐",
        "潮位",
        "typhoon",
        "tide",
    ],
    key=len,
    reverse=True,
)


def split_glued_query(token: str) -> list[str]:
    """Split "北京明天" into ["北京", "明天"]; return [token] when not glued."""
    for suffix in _GLUED_SUFFIXES:
        if (
            token.endswith(suffix)
            and len(token) - len(suffix) >= 2
            and not token[: -len(suffix)].isascii()
        ):
            return [token[: -len(suffix)], suffix]
    return [token]


def parse_location_and_view(args: list[str], reference_date: datetime.date | None = None) -> tuple[(str) | None, str, int, (int) | None]:
    """Parse command or inline text parts into location and view arguments."""
    if not args:
        return None, "default", 0, None

    if len(args) == 1:
        # 中文输入法里打空格麻烦：单 token 先尝试拆黏连后缀。
        args = split_glued_query(args[0].strip())

    if len(args) >= 3:
        prev = args[-2].strip().lower()
        tail = args[-1].strip().lower()
        if prev in DAILY_WORDS and tail.isdigit():
            return " ".join(args[:-2]), "daily", 0, min(int(tail), 15)
        if prev in HOURLY_WORDS and tail.isdigit():
            return " ".join(args[:-2]), "hourly", 0, min(int(tail), 72)

    view_type, start_day, limit = parse_query_param(args[-1], reference_date)
    if view_type != "default" and len(args) >= 2:
        return " ".join(args[:-1]), view_type, start_day, limit

    return " ".join(args), "default", 0, None


def parse_weather_request(args: list[str], weather: WeatherData) -> tuple[str | None, str, int, int | None]:
    today = weather.local_today
    location, view, offset, limit = parse_location_and_view(args, today)
    if view == "daily":
        offset += (today - weather.local_update_date).days
    return location, view, offset, limit
