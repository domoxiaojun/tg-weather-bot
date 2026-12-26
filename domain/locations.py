"""A single effective location shared by all weather providers."""

from dataclasses import dataclass
from math import asin, cos, isfinite, radians, sin, sqrt
from typing import NotRequired, TypedDict

from domain.payloads import as_object, text_value


class GeoLocation(TypedDict):
    id: str
    lon: str
    lat: str
    name: NotRequired[str]
    adm1: NotRequired[str]
    adm2: NotRequired[str]
    tz: NotRequired[str]


def parse_geo_location(value: object) -> GeoLocation | None:
    raw = as_object(value)
    identity = text_value(raw.get("id"))
    lon, lat = text_value(raw.get("lon")), text_value(raw.get("lat"))
    if not identity or parse_coordinates(f"{lon},{lat}") is None:
        return None
    return GeoLocation(
        id=identity, lon=lon, lat=lat, name=text_value(raw.get("name")),
        adm1=text_value(raw.get("adm1")), adm2=text_value(raw.get("adm2")),
        tz=text_value(raw.get("tz")),
    )


def parse_coordinates(value: str) -> tuple[float, float] | None:
    try:
        left, right = value.split(",")
        lon, lat = float(left), float(right)
    except ValueError:
        return None
    if isfinite(lon) and isfinite(lat) and -180 <= lon <= 180 and -90 <= lat <= 90:
        return lon, lat
    return None


@dataclass(frozen=True, slots=True)
class ResolvedLocation:
    query: str
    geo: GeoLocation
    coords: str
    name: str
    timezone: str
    grid: bool


EARTH_RADIUS_KM = 6371.0


def haversine_distance_km(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    """Great-circle distance between two (lon, lat) points, in kilometres."""
    rlon1, rlat1, rlon2, rlat2 = map(radians, (lon1, lat1, lon2, lat2))
    h = sin((rlat2 - rlat1) / 2) ** 2 + cos(rlat1) * cos(rlat2) * sin((rlon2 - rlon1) / 2) ** 2
    return 2.0 * EARTH_RADIUS_KM * asin(min(1.0, sqrt(h)))


def resolve_effective_location(
    query: str, geo: GeoLocation, *, grid_distance_km: float, default_timezone: str
) -> ResolvedLocation:
    city = float(geo["lon"]), float(geo["lat"])
    requested = parse_coordinates(query)
    grid = False
    if requested is not None:
        grid = haversine_distance_km(*requested, *city) > grid_distance_km
    effective = requested if grid and requested is not None else city
    name = geo.get("name") or query
    if grid:
        name += " 附近"
    elif (province := geo.get("adm1")) and province != name:
        name += f", {province}"
    return ResolvedLocation(
        query=query,
        geo=geo,
        coords=f"{effective[0]:.6f},{effective[1]:.6f}",
        name=name,
        timezone=geo.get("tz") or default_timezone,
        grid=grid,
    )
