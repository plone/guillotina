"""Jiter-backed JSON encoding and decoding for Guillotina's transport and storage."""

from json import JSONDecodeError
from typing import Any, Callable, Optional, Union

import jiter


def dumps(value: Any, *, default: Optional[Callable[[Any], Any]] = None) -> bytes:
    """Return compact UTF-8 bytes and reject non-finite numeric values."""
    return jiter.to_json(value, fallback=default, allow_inf_nan=False)


def loads(data: Union[bytes, str, bytearray, memoryview]) -> Any:
    """Decode JSON and retain the standard decode exception used by HTTP handlers."""
    try:
        if isinstance(data, str):
            data = data.encode("utf-8")
        elif isinstance(data, (bytearray, memoryview)):
            data = bytes(data)
        elif not isinstance(data, bytes):
            raise ValueError("JSON input must be bytes, str, bytearray, or memoryview")
        return jiter.from_json(data, allow_inf_nan=False)
    except ValueError as exc:
        # Jiter includes its own line and column in the error message when available.
        raise JSONDecodeError(str(exc), "", 0) from exc
