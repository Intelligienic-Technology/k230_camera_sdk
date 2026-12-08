"""Version 1 K230 camera control mailbox client."""
import json
import secrets
import struct
import time

HEADER = struct.Struct("<BBBBIHH")
PAGE = 48
SIZE = HEADER.size + PAGE
CAPABILITIES, CATALOG, ACTIVE, STAGE, APPLY, SAVE, STATUS = range(1, 8)
OK, ERROR, BUSY = range(3)
CONFIG_SCHEMA_VERSION = 1


class ControlError(RuntimeError):
    pass


def editable_settings(document):
    if not isinstance(document, dict):
        raise ControlError("Invalid camera settings reply")
    return {key: value for key, value in document.items() if key != "schema_version"}


def settings_for_apply(settings, capabilities):
    document = editable_settings(settings)
    if "config_schema_version" in capabilities:
        schema = capabilities["config_schema_version"]
        if type(schema) is not int or schema != CONFIG_SCHEMA_VERSION:
            raise ControlError("Camera configuration schema is unsupported")
        document["schema_version"] = CONFIG_SCHEMA_VERSION
    return document


class CameraControl:
    def __init__(self, transport):
        self.transport = transport

    @staticmethod
    def transaction():
        return secrets.randbelow(0xffffffff) + 1

    def exchange(self, op, tx, offset=0, total=0, data=b""):
        request = HEADER.pack(1, op, 0, len(data), tx, offset, total) + data.ljust(PAGE, b"\0")
        response = self.transport.exchange(request)
        if len(response) != SIZE:
            raise ControlError("Incomplete camera control reply")
        version, opcode, status, size, ident, start, length = HEADER.unpack_from(response)
        if (version, opcode, ident) != (1, op, tx) or size > PAGE:
            raise ControlError("Camera control reply does not match the request")
        payload = response[HEADER.size:HEADER.size + size]
        if status == ERROR:
            raise ControlError(payload.decode("utf-8", errors="replace") or "Camera rejected the operation")
        if status not in (OK, BUSY):
            raise ControlError("Unknown camera operation status")
        return status, start, length, payload

    def read(self, op):
        tx = self.transaction()
        document = bytearray()
        total = None
        while True:
            status, start, length, page = self.exchange(op, tx, len(document))
            if (status != OK or start != len(document) or not page or
                    total not in (None, length) or len(document) + len(page) > length):
                raise ControlError("Invalid paged camera response")
            document.extend(page)
            total = length
            if len(document) == total:
                return json.loads(document.decode("utf-8"))

    def complete(self, op, tx):
        status = self.exchange(op, tx)[0]
        deadline = time.monotonic() + 90
        while status == BUSY:
            if time.monotonic() >= deadline:
                raise ControlError("Camera operation is still pending. Reconnect to read active settings.")
            time.sleep(0.15)
            status = self.exchange(STATUS, tx)[0]

    def apply(self, settings):
        document = json.dumps(settings, ensure_ascii=False, allow_nan=False,
                              separators=(",", ":")).encode("utf-8")
        if len(document) > 16384:
            raise ControlError("Settings exceed the camera’s 16384-byte limit")
        tx = self.transaction()
        for offset in range(0, len(document), PAGE):
            status = self.exchange(STAGE, tx, offset, len(document), document[offset:offset + PAGE])[0]
            if status != OK:
                raise ControlError("Camera is busy")
        self.complete(APPLY, tx)

    def save(self):
        self.complete(SAVE, self.transaction())

