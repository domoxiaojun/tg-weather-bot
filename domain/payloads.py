"""Validate untyped JSON/SDK boundaries before consuming provider fields."""

import json
from collections.abc import Mapping, Sequence
from typing import TypeGuard, cast

type ObjectMap = dict[str, object]


def is_object(value: object) -> TypeGuard[ObjectMap]:
    return isinstance(value, dict) and all(isinstance(key, str) for key in cast(dict[object, object], value))


def is_list(value: object) -> TypeGuard[list[object]]:
    return isinstance(value, list)


def as_object(value: object) -> ObjectMap:
    if not isinstance(value, Mapping):
        return {}
    return {key: item for key, item in cast(Mapping[object, object], value).items() if isinstance(key, str)}


def as_list(value: object) -> list[object]:
    if isinstance(value, (list, tuple)):
        return list(cast(Sequence[object], value))
    return []


def as_objects(value: object) -> list[ObjectMap]:
    return [record for item in as_list(value) if (record := as_object(item))]


def optional_text(value: object) -> str | None:
    return text_value(value) if value is not None else None


def text_value(value: object, default: str = "") -> str:
    if value is None:
        return default
    return str(value)


def decode_json(value: str | bytes | bytearray) -> object:
    return cast(object, json.loads(value))
