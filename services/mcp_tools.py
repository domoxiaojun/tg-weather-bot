"""Read-only MCP tools. HTTP and MCP share the same backends and query budget."""
import asyncio
import base64
import json
from collections.abc import Awaitable, Callable
from datetime import date as CalendarDate
from functools import wraps
from typing import Annotated, Literal

from loguru import logger
from mcp.server import MCPServer
from mcp.types import CallToolResult, ImageContent, TextContent, ToolAnnotations
from pydantic import Field, StringConstraints
from pydantic_core import to_jsonable_python

from adapters.qweather import WeatherProfile
from core.config import settings
from domain.locations import parse_coordinates
from domain.models import TideStation, TropicalStorm
from services.chart_cache import (
    CHART_PROFILES,
    render_chart_bytes_async,
    render_tide_chart_async,
    render_typhoon_chart_async,
)
from services.external_api import ExternalWeatherApi, QueryCapacityError, parse_compare_cities, parse_weather_query
from services.fusion import WeatherFusionService

Location = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Limit = Annotated[int, Field(ge=1, le=10)]
Longitude = Annotated[float, Field(ge=-180, le=180, allow_inf_nan=False)]
Latitude = Annotated[float, Field(ge=-90, le=90, allow_inf_nan=False)]
Year = Annotated[str, Field(pattern=r"^(19|20)[0-9]{2}$")]
Basin = Literal["NP"]


def _validate_station(station: TideStation) -> TideStation:
    station_id = station.id.strip()
    station_name = station.name.strip()
    if not station_id or len(station_id) > 64 or any(c.isspace() for c in station_id):
        raise InvalidQuery("invalid_station_id")
    if not station_name or len(station_name) > 80 or any(ord(c) < 32 for c in station_name):
        raise InvalidQuery("invalid_station_name")
    return station


def _validate_tide_date(target: CalendarDate | None) -> CalendarDate | None:
    if target is not None and not (CalendarDate(2000, 1, 1) <= target <= CalendarDate(2100, 12, 31)):
        raise InvalidQuery("invalid_date")
    return target


def text_result(text: str, status: int = 200) -> CallToolResult:
    result = CallToolResult(content=[TextContent(type="text", text=text)], is_error=status >= 400)
    result.meta = {"domoweather/status": status}
    return result


def json_result(value: object, status: int = 200) -> CallToolResult:
    return text_result(json.dumps(to_jsonable_python(value), ensure_ascii=False, separators=(",", ":")), status)


def failure(code: str, status: int = 400) -> CallToolResult:
    return json_result({"ok": False, "error": code}, status)


def png_result(data: bytes | None) -> CallToolResult:
    if not data:
        return failure("chart_unavailable", 404)
    return CallToolResult(content=[ImageContent(type="image", data=base64.b64encode(data).decode("ascii"), mime_type="image/png")])


class InvalidQuery(ValueError):
    pass


def weather_query(city: str | None, location: str | None, include: str = "") -> tuple[str, set[str]]:
    try:
        return parse_weather_query(city, location, include)
    except ValueError as error:
        raise InvalidQuery(str(error)) from error


def require_feature(enabled: bool) -> None:
    if not enabled:
        raise InvalidQuery("feature_disabled")


def build_mcp(api: ExternalWeatherApi, weather: WeatherFusionService) -> MCPServer[None]:
    server = MCPServer[None]("DomoWeather", log_level="WARNING", instructions="只读天气查询；坐标文本顺序为经度,纬度。")
    annotation = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=True)

    def register[**P](fn: Callable[P, Awaitable[CallToolResult]]) -> Callable[P, Awaitable[CallToolResult]]:
        @wraps(fn)
        async def bounded(*args: P.args, **kwargs: P.kwargs) -> CallToolResult:
            try:
                async with api.query_slot(), asyncio.timeout(settings.weather_api_timeout_seconds):
                    result = await fn(*args, **kwargs)
                    size = sum(len(block.text.encode()) if isinstance(block, TextContent) else len(block.data)
                               for block in result.content if isinstance(block, (TextContent, ImageContent)))
                    if size > settings.weather_mcp_max_content_bytes:
                        return failure("result_too_large", 413)
                    return result
            except InvalidQuery as error:
                return failure(str(error))
            except QueryCapacityError:
                return failure("too_many_requests", 429)
            except TimeoutError:
                return failure("request_timeout", 408)
            except Exception as error:
                logger.error("MCP tool {} failed: {}", fn.__name__, type(error).__name__)
                return failure("internal_error", 500)
        server.add_tool(bounded, annotations=annotation, structured_output=False)
        return fn

    @register
    async def weather_health() -> CallToolResult:
        """查询健康状态、心跳及调度器总体状态。"""
        status, payload = await asyncio.to_thread(api.health_payload)
        return json_result(payload, status)

    @register
    async def weather_get(city: str | None = None, location: str | None = None, include: str = "") -> CallToolResult:
        """返回完整天气 JSON。city 或 location 传城市或坐标，include 可选 report,image。"""
        name, parts = weather_query(city, location, include)
        status, payload = await api.weather_payload(name, parts)
        return json_result(payload, status)

    @register
    async def weather_report(city: str | None = None, location: str | None = None) -> CallToolResult:
        """返回天气和原 AI 日报。先检查 report.available。"""
        return await weather_get(city, location, "report")

    @register
    async def weather_card_png(city: str | None = None, location: str | None = None) -> CallToolResult:
        """返回指定地点的综合天气卡 PNG。"""
        name, _ = weather_query(city, location)
        status, body, _ = await api.card_image(name)
        return failure(body.decode("utf-8", errors="replace"), status) if status >= 400 else png_result(body)

    @register
    async def weather_compare(cities: Location) -> CallToolResult:
        """并行对比 2–4 个城市的实时天气，cities 用逗号分隔（如 '北京,上海,深圳'）。"""
        try:
            parsed_cities = parse_compare_cities(cities)
        except ValueError as error:
            raise InvalidQuery(str(error)) from error
        status, payload = await api.compare_payload(parsed_cities)
        return json_result(payload, status)

    @register
    async def weather_compare_png(cities: Location) -> CallToolResult:
        """输出 2–4 个城市的同温标暗色毛玻璃天气对比长图 PNG，cities 用逗号分隔。"""
        require_feature(settings.enable_weather_plots)
        try:
            parsed_cities = parse_compare_cities(cities)
        except ValueError as error:
            raise InvalidQuery(str(error)) from error
        status, body, _ = await api.compare_image(parsed_cities)
        return failure(body.decode("utf-8", errors="replace"), status) if status >= 400 else png_result(body)

    @register
    async def weather_data(location: Location, source: Literal["fusion", "qweather", "caiyun"] = "fusion",
                           profile: WeatherProfile = "full", refresh_qweather: bool = False) -> CallToolResult:
        """返回融合或单源 WeatherData。彩云仅支持坐标、full 和原缓存。"""
        if refresh_qweather and not settings.weather_mcp_allow_refresh:
            return failure("refresh_not_allowed", 403)
        if source == "caiyun":
            require_feature(weather.caiyun_enabled)
            if profile != "full" or refresh_qweather or parse_coordinates(location) is None:
                return failure("invalid_caiyun_query")
            return json_result(await weather.caiyun.get_weather(location))
        if source == "qweather":
            return json_result(await weather.qweather.get_weather(location, profile=profile, refresh_qweather=refresh_qweather))
        return json_result(await weather.get_fused_weather(location, profile=profile, refresh_qweather=refresh_qweather))

    @register
    async def location_lookup(location: Location) -> CallToolResult:
        """按名称或坐标返回首个地点，无结果时返回 null。"""
        return json_result(await weather.qweather.get_geo_location(location))

    @register
    async def location_search(location: Location, limit: Limit = 4) -> CallToolResult:
        """搜索同名地点，返回最多 10 个候选项。"""
        return json_result(await weather.qweather.get_geo_candidates(location, limit))

    @register
    async def storm_list(basin: Basin = "NP", year: Year | None = None) -> CallToolResult:
        """按年份查询西北太平洋台风目录。"""
        require_feature(settings.enable_typhoon_alerts)
        return json_result(await weather.qweather.get_storm_list(basin, year))

    @register
    async def storm_active(basin: Basin = "NP") -> CallToolResult:
        """返回当前活跃台风及可用轨迹。"""
        require_feature(settings.enable_typhoon_alerts)
        return json_result(await weather.qweather.get_active_storms(basin))

    async def find_storm(storm_id: str, basin: Basin, year: str | None) -> TropicalStorm | None:
        require_feature(settings.enable_typhoon_alerts)
        metas = await weather.qweather.get_storm_list(basin, year)
        meta = next((item for item in metas if item["id"] == storm_id), None)
        return await weather.qweather.get_storm_detail(meta) if meta else None

    @register
    async def storm_detail(storm_id: Location, basin: Basin = "NP", year: Year | None = None) -> CallToolResult:
        """使用目录中的台风 ID 和对应年份取详情。"""
        return json_result(await find_storm(storm_id, basin, year))

    @register
    async def tide_stations(lon: Longitude, lat: Latitude, limit: Limit = 5) -> CallToolResult:
        """按经纬度查附近潮汐站，按距离排序。"""
        require_feature(settings.enable_tide)
        return json_result(await weather.qweather.get_tide_stations(lon, lat, limit))

    @register
    async def tide_forecast(station: TideStation, date: CalendarDate | None = None) -> CallToolResult:
        """传入 tide_stations 的站点记录与可选 YYYY-MM-DD 日期，返回潮位预报。"""
        require_feature(settings.enable_tide)
        return json_result(await weather.qweather.get_tide(_validate_station(station), _validate_tide_date(date)))

    @register
    async def weather_chart_png(location: Location, kind: Literal["temp", "rain", "daily", "minutely"]) -> CallToolResult:
        """输出逐小时温度/降水、逐日温度或分钟降水图。"""
        require_feature(settings.enable_weather_plots)
        data = await weather.get_fused_weather(location, profile=CHART_PROFILES[kind])
        return png_result(await render_chart_bytes_async(data, kind) if data else None)

    @register
    async def tide_chart_png(station: TideStation, date: CalendarDate | None = None) -> CallToolResult:
        """输出指定潮汐站和日期的潮位曲线图。"""
        require_feature(settings.enable_tide and settings.enable_weather_plots)
        forecast = await weather.qweather.get_tide(_validate_station(station), _validate_tide_date(date))
        return png_result(await render_tide_chart_async(forecast) if forecast else None)

    @register
    async def storm_track_png(storm_id: Location, basin: Basin = "NP", year: Year | None = None,
                              user_lon: Longitude | None = None, user_lat: Latitude | None = None) -> CallToolResult:
        """输出台风路径图；可选参考点经纬度须成对提供。"""
        require_feature(settings.enable_weather_plots)
        if (user_lon is None) != (user_lat is None):
            return failure("incomplete_coordinates")
        storm = await find_storm(storm_id, basin, year)
        return png_result(await render_typhoon_chart_async(storm, user_lon, user_lat) if storm else None)

    return server
