"""Jiter-backed JSON encoding and decoding for Guillotina's transport and storage."""

import re
from dataclasses import fields, is_dataclass
from datetime import datetime, timedelta
from enum import Enum
from json import JSONDecodeError
from math import isfinite
from typing import Any, Callable, Optional, Union

import jiter


_ERROR_LOCATION = re.compile(r" at line (\d+) column (\d+)$")
# Skip complete strings; only numeric tokens with a decimal point or exponent can overflow.
_NUMBER_TOKENS = re.compile(rb'"[^"\\]*+(?:\\.[^"\\]*+)*+"|-?\d++(\.\d++(?:[eE][+-]?\d++)?|[eE][+-]?\d++)?')


def _preserve_utc_offset(value: Any, depth: int = 0) -> Any:
    # Let Jiter report excessive nesting or circular references with its usual error.
    if depth > 200:
        return value
    if isinstance(value, datetime) and value.utcoffset() == timedelta(0):
        return datetime.isoformat(value)
    if isinstance(value, dict):
        return {key: _preserve_utc_offset(item, depth + 1) for key, item in dict.items(value)}
    if isinstance(value, (list, tuple)):
        return [_preserve_utc_offset(item, depth + 1) for item in value]
    if isinstance(value, Enum):
        return _preserve_utc_offset(value.value, depth + 1)
    if not isinstance(value, type) and is_dataclass(value):
        return {
            field.name: _preserve_utc_offset(getattr(value, field.name), depth + 1) for field in fields(value)
        }
    return value


def dumps(value: Any, *, default: Optional[Callable[[Any], Any]] = None) -> bytes:
    """Return compact UTF-8 bytes, retaining the existing UTC datetime format."""
    normalized = _preserve_utc_offset(value)
    if default is None:
        return jiter.to_json(normalized, allow_inf_nan=False)

    def fallback(item: Any) -> Any:
        return _preserve_utc_offset(default(item))

    return jiter.to_json(normalized, fallback=fallback, allow_inf_nan=False)


def loads(data: Union[bytes, str, bytearray, memoryview]) -> Any:
    """Decode JSON and retain the standard decode exception used by HTTP handlers."""
    try:
        if isinstance(data, str):
            data = data.encode("utf-8")
        elif isinstance(data, (bytearray, memoryview)):
            data = bytes(data)
        elif not isinstance(data, bytes):
            raise ValueError("JSON input must be bytes, str, bytearray, or memoryview")
    except ValueError as exc:
        doc = data if isinstance(data, str) else ""
        raise JSONDecodeError(str(exc), doc, getattr(exc, "start", 0)) from exc

    try:
        value = jiter.from_json(data, allow_inf_nan=False)
    except ValueError as exc:
        message = str(exc)
        location = _ERROR_LOCATION.search(message)
        doc = data.decode("utf-8", errors="replace")
        pos = 0
        if location:
            line, column = map(int, location.groups())
            lines = data.split(b"\n", line)
            if message.startswith("EOF "):
                pos = len(doc)
            elif line <= len(lines):
                # Jiter reports a one-based byte column; JSONDecodeError counts characters.
                offset = sum(len(part) + 1 for part in lines[: line - 1]) + max(column - 1, 0)
                pos = len(data[:offset].decode("utf-8", errors="replace"))
            message = message[: location.start()]
        raise JSONDecodeError(message, doc, pos) from exc

    # Check tokens before duplicate keys can hide an overflowing value in the decoded object.
    for match in _NUMBER_TOKENS.finditer(data):
        if match[1] is not None and not isfinite(float(match[0])):
            pos = len(data[: match.start()].decode("utf-8"))
            raise JSONDecodeError("Number is outside the floating-point range", data.decode("utf-8"), pos)
    return value
