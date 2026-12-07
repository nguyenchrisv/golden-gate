"""SP-2 packet framing, command builders and response parsers.

Protocol layouts follow the MIT-licensed ``instax-api`` reference
implementation (Copyright (c) 2017 James Sutton,
https://github.com/jpwsutton/instax_api). Reimplemented with only the
standard library -- the library is a protocol reference, not a dependency.

Frame layout (offsets in bytes)::

    0        mode     36 = command, 42 = response
    1        type     one of the CMD_* constants
    2-3      length   total frame length, big-endian u16
    4-7      session  timestamp (u32, echoed by the printer)
    8-11     command: pin (u16) + 2 pad bytes
             response: return code (u8), unknown (u8), ejecting (u8, high 6
             bits), battery (high nibble) and prints left (low nibble)
    12..     payload  command payload / response payload
    L-4..L-3 checksum complement (u16, big-endian)
    L-2..L-1 frame end marker 0x0d 0x0a

The checksum covers bytes 0..L-5; the stored complement must complete the
sum to 0xffff. Field offsets are validated against a real SP-2 version
response recorded on 2026-11-22 (tests/fixtures/instax_sp2_version_response.hex).

Never log raw frames or error payloads: command frames carry the PIN at
offset 8. Callers log types and lengths only.
"""
from __future__ import annotations

# Frame modes
MODE_COMMAND = 36
MODE_RESPONSE = 42

# Command types
CMD_SPECIFICATIONS = 79
CMD_RESET = 80
CMD_PREP_IMAGE = 81
CMD_SEND_IMAGE = 82
CMD_TYPE83 = 83
CMD_SET_LOCK_STATE = 176
CMD_LOCK_DEVICE = 179
CMD_PRINTER_VERSION = 192
CMD_PRINT_COUNT = 193
CMD_MODEL_NAME = 194
CMD_TYPE195 = 195
CMD_PRE_PRINT = 196

# Pre-print command numbers 1..8 and the respNumber the printer answers
# with (reference mock server, spec-derived).
PRE_PRINT_COUNT = 8
_PRE_PRINT_RESP = {1: 2, 2: 2, 3: 2, 4: 1, 5: 1, 6: 0, 7: 0, 8: 0}

# Image payload: 600 x 800 RGB in the printer's column-planar layout.
IMAGE_WIDTH = 800
IMAGE_HEIGHT = 600
IMAGE_BYTES = IMAGE_WIDTH * IMAGE_HEIGHT * 3
IMAGE_TYPE_INSTAX_ORIGINAL = 16

FRAME_END = b"\x0d\x0a"
MIN_FRAME = 16
MAX_FRAME = 100_000  # response frames are tiny; send_image commands are <= 60016

# Return codes (names used in error messages only).
RTN_OK = 0
RTN_E_NOT_IMAGE_DATA = 161
RTN_E_PRINTING = 163
RTN_E_FILM_EMPTY = 244
RTN_E_UNMATCH_PASS = 247
RTN_E_RCV_FRAME = 255  # frame error / print complete (context-dependent)
RTN_E_GENERAL = 254

RETURN_CODE_NAMES = {
    RTN_OK: "ok",
    RTN_E_NOT_IMAGE_DATA: "not image data",
    RTN_E_PRINTING: "printing",
    RTN_E_FILM_EMPTY: "film empty",
    RTN_E_UNMATCH_PASS: "pin rejected",
    RTN_E_RCV_FRAME: "frame error",
    RTN_E_GENERAL: "general failure",
}


class ProtocolError(Exception):
    """Raised for malformed or unparseable frames."""


def _u16(data: bytes, offset: int) -> int:
    return (data[offset] << 8) | data[offset + 1]


def _u32(data: bytes, offset: int) -> int:
    return int.from_bytes(data[offset:offset + 4], "big")


def _pack_u16(value: int) -> bytes:
    return int(value).to_bytes(2, "big")


def _pack_u32(value: int) -> bytes:
    return int(value).to_bytes(4, "big")


def checksum_complement(data: bytes) -> int:
    """Complement of the byte sum over everything before the checksum."""
    return (~sum(data)) & 0xFFFF


def validate_frame(frame: bytes) -> int:
    """Validate framing and checksum. Returns the total frame length."""
    if len(frame) < MIN_FRAME:
        raise ProtocolError(f"frame too short ({len(frame)} bytes)")
    if frame[-2:] != FRAME_END:
        raise ProtocolError("missing frame end marker")
    length = _u16(frame, 2)
    if length != len(frame):
        raise ProtocolError(f"length field {length} != frame size {len(frame)}")
    if length > MAX_FRAME:
        raise ProtocolError(f"frame too large ({length} bytes)")
    if frame[0] not in (MODE_COMMAND, MODE_RESPONSE):
        raise ProtocolError(f"unknown frame mode {frame[0]}")
    # Checksum: sum of bytes 0..length-5 plus stored complement = 0xFFFF
    data = frame[:length - 4]
    stored = _u16(frame, length - 4)
    if (sum(data) + stored) & 0xFFFF != 0xFFFF:
        raise ProtocolError("checksum mismatch")
    return length


def command_frame(cmd_type: int, session: int, pin: int, payload: bytes = b"") -> bytes:
    """Build a command frame. The PIN rides at offset 8 -- never log it."""
    if not 0 <= int(pin) <= 0xFFFF:
        raise ProtocolError("pin out of range")
    body = bytes([MODE_COMMAND, cmd_type]) + _pack_u16(MIN_FRAME + len(payload))
    body += _pack_u32(session) + _pack_u16(pin) + b"\x00\x00" + payload
    return body + checksum_complement(body).to_bytes(2, "big") + FRAME_END


def response_frame(cmd_type: int, session: int, payload: bytes = b"", *,
                   return_code: int = RTN_OK, ejecting: int = 0,
                   battery: int = 0, prints_left: int = 0, unknown1: int = 0) -> bytes:
    """Build a response frame (mock printer side)."""
    if not 0 <= int(battery) <= 0xF or not 0 <= int(prints_left) <= 0xF:
        raise ProtocolError("battery and prints_left must fit in a nibble")
    body = bytes([MODE_RESPONSE, cmd_type]) + _pack_u16(MIN_FRAME + len(payload))
    body += _pack_u32(session)
    body += bytes([return_code & 0xFF, unknown1 & 0xFF, (ejecting & 0x3F) << 2,
                   ((battery & 0xF) << 4) | (prints_left & 0xF)])
    body += payload
    return body + checksum_complement(body).to_bytes(2, "big") + FRAME_END


def parse_response(frame: bytes) -> dict:
    """Parse any response frame into its header fields and payload slice."""
    validate_frame(frame)
    length = _u16(frame, 2)
    return {
        "type": frame[1],
        "session": _u32(frame, 4),
        "return_code": frame[8],
        "unknown1": frame[9],
        "ejecting": frame[10] >> 2,
        "battery": frame[11] >> 4,
        "prints_left": frame[11] & 0xF,
        "payload": frame[12:length - 4],
    }


def parse_command(frame: bytes) -> dict:
    """Parse a command frame (mock printer side). Payload is at offset 12."""
    validate_frame(frame)
    length = _u16(frame, 2)
    return {
        "type": frame[1],
        "session": _u32(frame, 4),
        "pin": _u16(frame, 8),
        "payload": frame[12:length - 4],
    }


def return_code_name(code: int) -> str:
    return RETURN_CODE_NAMES.get(code, f"code {code}")


# --- response payload parsers (payload starts at offset 16) ---------------

def parse_version_payload(payload: bytes) -> dict:
    if len(payload) < 4:
        raise ProtocolError(f"version payload too short ({len(payload)} bytes)")
    return {"unknown1": _u16(payload, 0), "firmware": format_version_number(_u16(payload, 2))}


def parse_specifications_payload(payload: bytes) -> dict:
    if len(payload) < 14:
        raise ProtocolError(f"specifications payload too short ({len(payload)} bytes)")
    return {
        "max_height": _u16(payload, 0),
        "max_width": _u16(payload, 2),
        "max_colours": _u16(payload, 4),
        "unknown1": _u16(payload, 6),
        "max_message_size": _u16(payload, 8),
        "unknown2": _u16(payload, 10),
        "unknown3": _u16(payload, 12),
    }


def parse_print_count_payload(payload: bytes) -> int:
    if len(payload) < 4:
        raise ProtocolError(f"print count payload too short ({len(payload)} bytes)")
    return _u32(payload, 0)


def parse_model_name_payload(payload: bytes) -> str:
    """ASCII name. Parse defensively: the real printer can send non-ASCII."""
    return payload.decode("ascii", errors="replace").rstrip("\x00").strip()


def parse_prep_image_payload(payload: bytes) -> int:
    if len(payload) < 4:
        raise ProtocolError(f"prep image payload too short ({len(payload)} bytes)")
    return _u16(payload, 2)


def parse_send_image_payload(payload: bytes) -> int:
    if len(payload) < 4:
        raise ProtocolError(f"send image payload too short ({len(payload)} bytes)")
    return payload[3]


def parse_pre_print_payload(payload: bytes) -> tuple[int, int]:
    if len(payload) < 4:
        raise ProtocolError(f"pre print payload too short ({len(payload)} bytes)")
    return _u16(payload, 0), _u16(payload, 2)


def parse_lock_state_payload(payload: bytes) -> int:
    if len(payload) < 4:
        raise ProtocolError(f"lock state payload too short ({len(payload)} bytes)")
    return _u32(payload, 0)


def format_version_number(value: int) -> str:
    """Two-byte firmware version, e.g. 0x0d0a -> "0D.0A"."""
    return f"{(value >> 8) & 0xFF:02X}.{value & 0xFF:02X}"


# --- command payload builders (payload starts at offset 12) ---------------

def pre_print_payload(number: int) -> bytes:
    if number not in _PRE_PRINT_RESP:
        raise ProtocolError(f"pre print number must be 1..{PRE_PRINT_COUNT}")
    return _pack_u16(number) + _pack_u16(_PRE_PRINT_RESP[number])


def expected_pre_print_resp(number: int) -> int:
    return _PRE_PRINT_RESP[number]


def prep_image_payload(image_type: int, options: int, image_length: int) -> bytes:
    return _pack_u16(image_type) + _pack_u16(options) + _pack_u32(image_length)


def send_image_payload(segment: int, data: bytes) -> bytes:
    return _pack_u16(segment) + b"\x00\x00" + data


def type83_payload() -> bytes:
    return b"\x00\x00\x00\x00"


def lock_device_payload(state: int) -> bytes:
    """Lock device state: 1 = lock, 0 = unlock.

    Wire format follows the reference PrinterLockCommand.encodeComPayload:
    one state byte, one zero byte, then a two-byte zero (4 bytes total).
    """
    return bytes([state & 0xFF]) + b"\x00\x00\x00"


def reset_payload() -> bytes:
    """Reset command payload (empty)."""
    return b""


# --- command payload parsers (mock printer side, payload starts at 12) ----

def parse_prep_image_command(payload: bytes) -> tuple[int, int, int]:
    """Returns (image_type, options, image_length)."""
    if len(payload) < 8:
        raise ProtocolError(f"prep image command too short ({len(payload)} bytes)")
    return _u16(payload, 0), _u16(payload, 2), _u32(payload, 4)


def parse_send_image_command(payload: bytes) -> tuple[int, bytes]:
    """Returns (segment_number, image_data)."""
    if len(payload) < 4:
        raise ProtocolError(f"send image command too short ({len(payload)} bytes)")
    return _u16(payload, 0), payload[4:]


def build_response(cmd_type: int, session: int, return_code: int,
                   battery: int, prints_left: int, payload: bytes) -> bytes:
    """Build a complete SP-2 response frame."""
    # Response frame structure (from fixture analysis):
    # 0: mode, 1: type, 2-3: length (includes frame_end), 4-7: session
    # 8: return_code (1 byte), 9: unknown1 (1 byte)
    # 10: ejecting+battery_high, 11: battery_low+prints
    # 12..: payload
    # -4: checksum_complement(2), -2: 0x0d 0x0a (frame_end)
    # Length = 16 + len(payload) (header 12 + payload + checksum 2 + frame_end 2)

    length = 16 + len(payload)

    frame = bytearray()
    frame.append(MODE_RESPONSE)
    frame.append(cmd_type)
    frame.extend(length.to_bytes(2, "big"))
    frame.extend(session.to_bytes(4, "big"))
    frame.append(return_code & 0xFF)  # return_code (1 byte)
    frame.append(0x00)  # unknown1
    frame.append(0x00)  # ejecting = 0
    frame.append((battery << 4) | (prints_left & 0xF))
    frame.extend(payload)

    # Compute checksum: sum of all bytes from offset 0 to end of payload
    checksum = sum(frame) & 0xFFFF
    frame.extend((0xFFFF - checksum).to_bytes(2, "big"))  # complement
    frame.extend(FRAME_END)  # frame end

    return bytes(frame)
