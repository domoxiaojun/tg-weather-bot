import datetime
import re
from dataclasses import dataclass
from typing import Literal, TypedDict
from collections.abc import Awaitable, Mapping, MutableMapping
from core.contexts import BotContext
from domain.payloads import as_list, as_object, text_value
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


RECENT_LOCATIONS_LIMIT = 5


def recent_locations(
    data: Mapping[str, object] | None,
    user_data: Mapping[str, object] | None = None,
    *,
    limit: int = RECENT_LOCATIONS_LIMIT,
) -> list[LastLocation]:
    """Return deduplicated recent locations (most recent first), falling back to last_location."""
    results: list[LastLocation] = []
    seen: set[str] = set()
    for source in (user_data, data):
        if source is None:
            continue
        raw_items = as_list(source.get("recent_locations"))
        for raw in raw_items:
            item = as_object(raw)
            name = text_value(item.get("name"))
            coords = text_value(item.get("coords"))
            key = (coords or name).strip().casefold()
            if not key or key in seen:
                continue
            seen.add(key)
            results.append(LastLocation(name=name, coords=coords))
            if len(results) >= limit:
                return results
    if not results:
        last = last_location(data, user_data)
        if last["name"] or last["coords"]:
            results.append(last)
    return results[:limit]


def remember_location(
    chat_data: MutableMapping[str, object] | None,
    user_data: MutableMapping[str, object] | None,
    name: str,
    coords: str,
    *,
    limit: int = RECENT_LOCATIONS_LIMIT,
) -> None:
    """Persist last_location and keep a bounded MRU list of recent cities."""
    entry: dict[str, str] = {"coords": coords, "name": name}
    key = (coords or name).strip().casefold()
    for target in (chat_data, user_data):
        if target is None:
            continue
        target["last_location"] = dict(entry)
        existing = as_list(target.get("recent_locations"))
        updated: list[dict[str, str]] = [dict(entry)]
        for raw in existing:
            item = as_object(raw)
            r_name = text_value(item.get("name"))
            r_coords = text_value(item.get("coords"))
            r_key = (r_coords or r_name).strip().casefold()
            if not r_key or r_key == key:
                continue
            updated.append({"coords": r_coords, "name": r_name})
            if len(updated) >= limit:
                break
        target["recent_locations"] = updated


def clear_recent_locations(
    chat_data: MutableMapping[str, object] | None,
    user_data: MutableMapping[str, object] | None,
) -> None:
    """Clear recent query history while keeping subscriptions intact."""
    for target in (chat_data, user_data):
        if target is not None:
            _ = target.pop("recent_locations", None)


@dataclass(frozen=True, slots=True)
class NaturalQuery:
    """Parsed intent from conversational Chinese/mixed private messages."""

    kind: Literal["weather", "card", "chart", "report", "compare", "typhoon", "tide", "cities"]
    location: str = ""
    locations: tuple[str, ...] = ()
    view_type: str = "default"
    start_day: int = 0
    limit: int | None = None
    chart_type: str = "temp"


_LEADING_POLITE_RE = re.compile(
    r"^(?:请帮我|帮我|麻烦|请问|我想看|想看|查一下|查询一下|查一查|查查|查询|看看|看一下)\s*"
)
_LEADING_GO_RE = re.compile(
    r"^去(?=\S{2,}?(?:要带伞|带伞|会下雨|下不下雨|下雨|有雨|穿什么|怎么穿|穿衣|天气|冷不冷|热不热|会更冷|会更热|降温|升温))"
)
_LEADING_TIME_RE = re.compile(
    r"^(今天|今日|明天|明日|后天|后日|大后天|本周末|这周末|周末|未来一周|未来7天|未来七天|这一周|这周|一周)\s*(?:去|的)?\s*"
)
_TEMP_OR_TREND_Q_RE = re.compile(
    r"(?:会不会更冷|会不会更热|会不会降温|会不会升温|会不会变冷|会不会变热|会不会冷|会不会热|"
    + r"会更冷|会更热|会降温|会升温|会变冷|会变热|会冷|会热|"
    + r"更冷|更热|变冷|变热|降温|升温|暖和|凉快|冷不冷|热不热|冷|热|温差|温度|气温|"
    + r"风大不大|刮不刮风|风大|有风|空气质量|空气好不好|空气好|空气)"
    + r"(?:一点|些|了)?[吗呢呀啊吧？?！!]*$"
)
_TRAILING_FILLER_RE = re.compile(
    r"(?:的天气怎么样|天气怎么样|怎么样|的天气情况|天气情况|的天气预报|天气预报|的天气|天气)?[吗呢呀啊吧？?！!。]*$"
)


def strip_bot_mention(text: str, bot_username: str | None) -> tuple[str, bool]:
    """Strip an explicit ``@bot_username`` mention from ``text`` and report if present."""
    raw = text.strip()
    if not raw or not bot_username:
        return raw, False
    username = bot_username.lstrip("@")
    if not username:
        return raw, False
    pattern = re.compile(rf"(?<!\w)@{re.escape(username)}\b", flags=re.IGNORECASE)
    if not pattern.search(raw):
        return raw, False
    cleaned = pattern.sub(" ", raw).strip(" \t\n，,:：")
    return " ".join(cleaned.split()), True
_COMPARE_SPLIT_RE = re.compile(r"\s+(?:vs\.?|pk|对比|比较)\s+|(?:vs\.?|pk|对比)", re.IGNORECASE)
_COMPARE_PREFIX_RE = re.compile(r"^(?:对比|比较)\s*")


def _weekend_window(today: datetime.date) -> tuple[int, int]:
    """Return (start_day_offset, days_count) targeting this upcoming weekend."""
    wd = today.weekday()  # Mon=0 .. Sat=5, Sun=6
    if wd == 6:
        return 0, 1
    if wd == 5:
        return 0, 2
    return 5 - wd, 2


def parse_natural_query(
    text: str,
    reference_date: datetime.date | None = None,
) -> NaturalQuery | None:
    """Interpret natural conversational weather requests without hurting city names.

    Returns ``None`` when the input should follow standard city/param parsing.
    """
    raw = " ".join(text.strip().split())
    if not raw or len(raw) > 48:
        return None
    if raw in {"我的城市", "常用城市", "切换城市", "城市列表", "最近城市"}:
        return NaturalQuery(kind="cities")
    if raw in {"对比常用城市", "对比我的城市", "比较常用城市", "比较我的城市", "对比最近城市", "比较最近城市"}:
        return NaturalQuery(kind="compare", locations=())
    today = reference_date or datetime.date.today()

    # 1. Multi-city comparison: "北京 vs 上海", "对比 北京 上海 深圳", "比较北京和上海"
    if _COMPARE_PREFIX_RE.match(raw):
        body = _COMPARE_PREFIX_RE.sub("", raw).strip()
        body = _TRAILING_FILLER_RE.sub("", body).strip()
        parts = [p.strip(" ，,、") for p in re.split(r"[\s,，、]+|(?:和|与|跟|vs\.?|pk)", body, flags=re.IGNORECASE) if p.strip(" ，,、")]
        if 2 <= len(parts) <= 4:
            return NaturalQuery(kind="compare", locations=tuple(parts))

    if re.search(r"(?:\bvs\.?\b|\bpk\b|对比)", raw, flags=re.IGNORECASE):
        cleaned = _LEADING_POLITE_RE.sub("", raw).strip()
        cleaned = _TRAILING_FILLER_RE.sub("", cleaned).strip()
        chunks = [p.strip(" ，,、") for p in _COMPARE_SPLIT_RE.split(cleaned) if p.strip(" ，,、")]
        parts: list[str] = []
        for chunk in chunks:
            if chunk.isascii():
                parts.extend(sub.strip(" ,") for sub in re.split(r"[,，、]+", chunk) if sub.strip(" ,"))
            else:
                parts.extend(sub.strip(" ，,、") for sub in re.split(r"[\s,，、]+", chunk) if sub.strip(" ，,、"))
        if 2 <= len(parts) <= 4:
            return NaturalQuery(kind="compare", locations=tuple(parts))

    # Strip polite leading phrases carefully (never erase the entire text).
    stripped = _LEADING_POLITE_RE.sub("", raw).strip()
    if len(stripped) < 2:
        stripped = raw
    stripped = _LEADING_GO_RE.sub("", stripped).strip() or stripped

    # 1b. Time-first conversational order: "明天北京会下雨吗" / "周末杭州天气" / "明天深圳穿什么"
    lead_time = _LEADING_TIME_RE.match(stripped)
    if lead_time is not None:
        time_word = lead_time.group(1)
        rest = stripped[lead_time.end() :].strip(" 的")
        if len(rest) >= 2:
            if time_word in {"今天", "今日"}:
                t_start, t_limit, is_today = 0, 1, True
            elif time_word in {"明天", "明日"}:
                t_start, t_limit, is_today = 1, 1, False
            elif time_word in {"后天", "后日"}:
                t_start, t_limit, is_today = 2, 1, False
            elif time_word == "大后天":
                t_start, t_limit, is_today = 3, 1, False
            elif time_word in {"本周末", "这周末", "周末"}:
                t_start, t_limit = _weekend_window(today)
                is_today = False
            else:
                t_start, t_limit, is_today = 0, 7, False

            rain_m = re.search(r"(?:会下雨|下不下雨|下雨|有雨|要带伞|带伞)[吗呢呀？?！!]*$", rest)
            if rain_m is not None:
                city = rest[: rain_m.start()].strip(" 的")
                if len(city) >= 2:
                    if is_today:
                        return NaturalQuery(kind="weather", location=city, view_type="rain")
                    return NaturalQuery(kind="weather", location=city, view_type="daily", start_day=t_start, limit=t_limit)

            ind_m = re.search(r"(?:穿什么|怎么穿|穿衣|适合洗车|洗车|要防晒|防晒|紫外线)[吗呢呀？?！!]*$", rest)
            if ind_m is not None:
                city = rest[: ind_m.start()].strip(" 的")
                if len(city) >= 2:
                    return NaturalQuery(kind="weather", location=city, view_type="indices")

            tq_m = _TEMP_OR_TREND_Q_RE.search(rest)
            city = rest[: tq_m.start()].strip(" 的") if tq_m else _TRAILING_FILLER_RE.sub("", rest).strip(" 的")
            if len(city) >= 2:
                if is_today:
                    return NaturalQuery(kind="weather", location=city, view_type="default")
                return NaturalQuery(kind="weather", location=city, view_type="daily", start_day=t_start, limit=t_limit)

    # 2. Direct chart / card / report / typhoon / tide intents
    chart_suffixes: tuple[tuple[str, str], ...] = (
        ("分钟降水图", "minutely"),
        ("分钟图", "minutely"),
        ("降水图", "rain"),
        ("降雨图", "rain"),
        ("温度图", "temp"),
        ("气温图", "temp"),
        ("逐日图", "daily"),
        ("趋势图", "daily"),
    )
    for suffix, chart_kind in chart_suffixes:
        if stripped.endswith(suffix):
            city = stripped[: -len(suffix)].rstrip(" 的")
            if len(city) >= 2:
                return NaturalQuery(kind="chart", location=city, chart_type=chart_kind)

    for suffix in ("天气卡片", "天气卡", "卡片"):
        if stripped.endswith(suffix):
            city = stripped[: -len(suffix)].rstrip(" 的")
            if len(city) >= 2:
                return NaturalQuery(kind="card", location=city)

    for suffix in ("ai天气日报", "AI天气日报", "天气日报", "ai日报", "AI日报", "日报", "天气总结"):
        if stripped.endswith(suffix):
            city = stripped[: -len(suffix)].rstrip(" 的")
            if len(city) >= 2:
                return NaturalQuery(kind="report", location=city)

    # Typhoon & tide conversational phrasing
    if re.search(r"(?:有台风|台风)", stripped):
        city = re.sub(r"(?:有没有|有|最近|现在)?台风[吗呢？?！!]*$", "", stripped).strip(" 的")
        city = re.sub(r"^台风\s*", "", city).strip(" 的")
        return NaturalQuery(kind="typhoon", location=city)

    if re.search(r"(?:潮汐|潮位|涨潮|退潮)", stripped):
        city = re.sub(r"(?:什么时候|几点)?(?:潮汐|潮位|涨潮|退潮)[吗呢？?！!]*$", "", stripped).strip(" 的")
        city = re.sub(r"^(?:潮汐|潮位)\s*", "", city).strip(" 的")
        if len(city) >= 2:
            return NaturalQuery(kind="tide", location=city)

    # 3. Conversational weather questions (rain / clothing / weekend / hourly / temp)
    rain_match = re.search(r"(?:会下雨|下不下雨|下雨|有雨|要带伞|带伞)[吗呢呀？?！!]*$", stripped)
    if rain_match:
        prefix = stripped[: rain_match.start()].strip(" 的")
        if len(prefix) >= 2:
            # Check whether a relative day precedes the rain question (e.g. "北京明天会下雨吗")
            loc, view, start_day, limit = parse_location_and_view(prefix.split(), today)
            if loc and view == "daily":
                return NaturalQuery(kind="weather", location=loc, view_type="daily", start_day=start_day, limit=limit)
            return NaturalQuery(kind="weather", location=prefix, view_type="rain")

    indices_match = re.search(r"(?:穿什么|怎么穿|穿衣|适合洗车|洗车|要防晒|防晒|紫外线)[吗呢呀？?！!]*$", stripped)
    if indices_match:
        city = stripped[: indices_match.start()].strip(" 的")
        for day_word in ("今天", "今日", "明天", "明日"):
            if city.endswith(day_word) and len(city) - len(day_word) >= 2:
                city = city[: -len(day_word)].strip()
                break
        if len(city) >= 2:
            return NaturalQuery(kind="weather", location=city, view_type="indices")

    hourly_match = re.search(r"(?:几点下雨|每小时|逐小时)[吗呢呀？?！!]*$", stripped)
    if hourly_match:
        city = stripped[: hourly_match.start()].strip(" 的")
        if len(city) >= 2:
            return NaturalQuery(kind="weather", location=city, view_type="hourly", limit=24)

    weekend_match = re.search(r"(?:本周末|这周末|周末)(?:的?天气)?[怎么样吗呢？?！!]*$", stripped)
    if weekend_match:
        city = stripped[: weekend_match.start()].strip(" 的")
        if len(city) >= 2:
            start_day, limit = _weekend_window(today)
            return NaturalQuery(kind="weather", location=city, view_type="daily", start_day=start_day, limit=limit)

    week_match = re.search(r"(?:未来一周|未来7天|未来七天|这一周|这周|一周)(?:的?天气)?[怎么样吗呢？?！!]*$", stripped)
    if week_match:
        city = stripped[: week_match.start()].strip(" 的")
        if len(city) >= 2:
            return NaturalQuery(kind="weather", location=city, view_type="daily", start_day=0, limit=7)

    # 4. General conversational weather question: "北京明天冷吗" / "潮安明天会更冷吗" / "上海天气怎么样" / "查一下杭州"
    temp_q = _TEMP_OR_TREND_Q_RE.search(stripped)
    candidate = stripped[: temp_q.start()].strip(" 的") if temp_q else _TRAILING_FILLER_RE.sub("", stripped).strip(" 的")
    if candidate and candidate != raw and len(candidate) >= 2:
        loc, view, start_day, limit = parse_location_and_view(candidate.split(), today)
        if loc and len(loc) >= 2:
            if view == "daily" and start_day == 0 and limit == 1:
                view, limit = "default", None
            return NaturalQuery(
                kind="weather",
                location=loc,
                view_type=view,
                start_day=start_day,
                limit=limit,
            )

    return None


def parse_weather_request(args: list[str], weather: WeatherData) -> tuple[str | None, str, int, int | None]:
    today = weather.local_today
    location, view, offset, limit = parse_location_and_view(args, today)
    if view == "daily":
        offset += (today - weather.local_update_date).days
    return location, view, offset, limit
