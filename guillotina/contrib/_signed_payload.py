import hmac

from guillotina import app_settings


_FORMAT = b"guillotina-broker-v1"
_TAG_SIZE = 32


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

    def _tag(self, name: str, payload: bytes) -> bytes:
        target = name.encode("utf-8")
        mac = hmac.new(self._key, _FORMAT + b"\x00" + self._purpose + b"\x00", "sha256")
        mac.update(len(target).to_bytes(4, "big"))
        mac.update(target)
        mac.update(payload)
        return mac.digest()

    def sign(self, name: str, payload: bytes) -> bytes:
        return _FORMAT + self._tag(name, payload) + payload

    def verify(self, name: str, value: bytes) -> bytes:
        tag_start = len(_FORMAT)
        payload_start = tag_start + _TAG_SIZE
        if not isinstance(value, bytes) or len(value) < payload_start or not value.startswith(_FORMAT):
            raise InvalidBrokerPayload()
        payload = value[payload_start:]
        if not hmac.compare_digest(value[tag_start:payload_start], self._tag(name, payload)):
            raise InvalidBrokerPayload()
        return payload
