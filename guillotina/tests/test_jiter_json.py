import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from guillotina.i18n import Message
from guillotina.renderers import RendererJson, RendererPlain
from guillotina.request import WebSocketJsonDecodeError, WebSocketMsg
from guillotina.testing import ADMIN_TOKEN
from guillotina.tests.utils import make_mocked_request


@pytest.mark.parametrize(
    "value,expected",
    [
        ({"data": b"\x00\xff", "name": Message("Cafè")}, b'{"data":[0,255],"name":"Caf\xc3\xa8"}'),
        ({"time": datetime(2026, 1, 20, tzinfo=timezone.utc)}, b'{"time":"2026-01-20T00:00:00+00:00"}'),
        ({"amount": Decimal("12.340")}, b'{"amount":12.340}'),
        ({"id": 2**64}, b'{"id":18446744073709551616}'),
    ],
)
def test_json_renderer_jiter_wire_format(value, expected):
    assert RendererJson(None, None).get_body(value) == expected


def test_json_renderer_preserves_datetime_offsets_without_rewriting_strings():
    @dataclass
    class Entry:
        time: datetime

    utc = datetime(2026, 1, 20, microsecond=123456, tzinfo=timezone.utc)
    offset = utc.astimezone(timezone(timedelta(hours=2)))
    value = {"items": (Entry(utc), offset, "2026-01-20T00:00:00Z")}
    assert RendererJson(None, None).get_body(value) == (
        b'{"items":[{"time":"2026-01-20T00:00:00.123456+00:00"},'
        b'"2026-01-20T02:00:00.123456+02:00","2026-01-20T00:00:00Z"]}'
    )


@pytest.mark.parametrize("value", (float("nan"), float("inf"), -float("inf")))
def test_json_renderer_rejects_nonfinite_values(value):
    with pytest.raises(ValueError, match="not JSON compliant"):
        RendererJson(None, None).get_body({"value": value})


def test_plain_renderer_preserves_non_json_fast_paths():
    renderer = RendererPlain(None, None)
    assert renderer.get_body(b"data") == b"data"
    assert renderer.get_body("Cafè") == "Cafè".encode()
    assert renderer.get_body({"value": [1, 2]}) == b'{"value":[1,2]}'
    assert renderer.get_body(datetime(2026, 1, 20, tzinfo=timezone.utc)) == b'"2026-01-20T00:00:00+00:00"'


@pytest.mark.asyncio
async def test_http_request_decodes_exact_large_integer_and_keeps_custom_loader():
    body = b'{"id":18446744073709551617}'
    request = make_mocked_request("POST", "/", payload=body)
    result = await request.json()
    assert result == {"id": 2**64 + 1}
    assert type(result["id"]) is int
    assert await request.json(loads=lambda raw: raw) == body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    (b'{"a":}', b'{"a":NaN}', b'{"a":Infinity}', b'{"a":[1e400]}', b'{"a":-1e400,"a":0}'),
)
async def test_request_preserves_json_decode_error_type(body):
    request = make_mocked_request("POST", "/", payload=body)
    with pytest.raises(json.JSONDecodeError):
        await request.json()


@pytest.mark.asyncio
@pytest.mark.parametrize("opening, closing, empty", [(b"[", b"]", b"[]"), (b'{"k":', b"}", b"{}")])
@pytest.mark.parametrize("leaf, accepted", [(b"0", True), (b"0", False), (None, True), (None, False)])
async def test_request_jiter_nesting_limit(opening, closing, empty, leaf, accepted):
    # The parser can read a terminal empty container without descending into another value.
    levels = 200 if accepted else 201
    body = opening * levels + (empty if leaf is None else leaf) + closing * levels
    request = make_mocked_request("POST", "/", payload=body)
    if accepted:
        assert await request.json() == json.loads(body)
    else:
        with pytest.raises(json.JSONDecodeError, match="recursion limit exceeded"):
            await request.json()


@pytest.mark.asyncio
async def test_request_preserves_multiline_json_error_location():
    body = '{\n  "cafè": }\n'
    request = make_mocked_request("POST", "/", payload=body.encode())
    with pytest.raises(json.JSONDecodeError) as error:
        await request.json()
    assert error.value.doc == body
    assert error.value.pos == body.index("}")
    assert (error.value.lineno, error.value.colno) == (2, 11)


@pytest.mark.asyncio
async def test_content_creation_returns_existing_error_for_malformed_json(container_requester):
    async with container_requester as requester:
        response, status = await requester("POST", "/db/guillotina", data=b'{"@type":}')
        assert status == 412
        assert response["reason"] == "jsonDecodeError"
        assert response["type"] == "PreconditionFailed"


@pytest.mark.asyncio
@pytest.mark.parametrize("frame", ["text", "bytes"])
async def test_websocket_json_request_and_binary_response(container_requester, frame):
    payload = '{"op":"GET","value":"/@registry/guillotina.interfaces.registry.ILayers.active_layers"}'
    async with container_requester as requester:
        headers = {"AUTHORIZATION": "Basic %s" % ADMIN_TOKEN}
        async with requester.client.websocket_connect("db/guillotina/@ws", headers=headers) as ws:
            if frame == "text":
                await ws.send_str(payload)
            else:
                await ws.send_bytes(payload.encode())
            assert await ws.receive_bytes() == b'{"data":"{\\"value\\":[]}","id":"0"}'


@pytest.mark.parametrize(
    "frame", [{"text": '{"a":}'}, {"bytes": b'{"a":}'}, {"text": "1e400"}, {"bytes": b"-1e400"}]
)
def test_websocket_invalid_json_preserves_error_type(frame):
    with pytest.raises(WebSocketJsonDecodeError):
        WebSocketMsg(frame).json
