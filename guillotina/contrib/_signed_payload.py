import hmac
import logging
import time
from typing import Optional

from guillotina import app_settings


logger = logging.getLogger("guillotina")

_FORMAT = b"guillotina-broker-v1"
_TAG_SIZE = 32
_WARNING_INTERVAL = 60


class InvalidBrokerPayload(ValueError):
    """A missing or invalid authentication tag on a broker payload."""


class SignedPayload:
    def __init__(self, purpose: bytes):
        configured_key = app_settings.get("broker_signing_key")
        try:
            key = bytes.fromhex(configured_key) if isinstance(configured_key, str) else b""
        except ValueError:
            key = b""
        if len(key) != 32:
            raise ValueError("Configure broker_signing_key with 32 random bytes encoded as hex")
        self._key = key
        self._purpose = purpose
        self._last_warning: Optional[float] = None
        self._unreported = 0

    def _tag(self, name: str, payload: bytes) -> bytes:
        target = name.encode("utf-8")
        mac = hmac.new(self._key, _FORMAT + b"\x00" + self._purpose + b"\x00", "sha256")
        mac.update(len(target).to_bytes(4, "big"))
        mac.update(target)
        mac.update(payload)
        return mac.digest()

    def sign(self, name: str, payload: bytes) -> bytes:
        return _FORMAT + self._tag(name, payload) + payload

    def _reject(self, name: str) -> InvalidBrokerPayload:
        # Anyone who can write to the broker can cause this, so limit how often it is logged
        now = time.monotonic()
        if self._last_warning is not None and now - self._last_warning < _WARNING_INTERVAL:
            self._unreported += 1
        else:
            logger.warning(
                "Ignored a %s payload with an invalid signature for %r (%d more since the last warning). "
                "Check that all workers use the same broker_signing_key and who can write to the broker.",
                self._purpose.decode(),
                name,
                self._unreported,
            )
            self._last_warning = now
            self._unreported = 0
        return InvalidBrokerPayload()

    def verify(self, name: str, value: bytes) -> bytes:
        tag_start = len(_FORMAT)
        payload_start = tag_start + _TAG_SIZE
        if not isinstance(value, bytes) or len(value) < payload_start or not value.startswith(_FORMAT):
            raise self._reject(name)
        payload = value[payload_start:]
        if not hmac.compare_digest(value[tag_start:payload_start], self._tag(name, payload)):
            raise self._reject(name)
        return payload
