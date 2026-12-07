"""SP-2 packet framing, command builders and response parsers.

Protocol layouts follow the MIT-licensed ``instax-api`` reference
implementation (Copyright (c) 2017 James Sutton,
https://github.com/jpwsutton/instax_api). Reimplemented with only the
standard library -- the library is a protocol reference, not a dependency.

Frame layout (offsets in bytes). Commands have a 12-byte header, responses
a 16-byte one::

    0        mode     36 = command, 42 = response
    1        type     one of the CMD_* constants
    2-3      length   total frame length, big-endian u16
    4-7      session  timestamp (u32, echoed by the printer)
    command:
    8-9      pin (u16), 10-11 zero
    12..     payload
    response:
    8-11     zero (see "short error header" below)
    12       return code (u8)
    13       unknown (u8)
    14       ejecting (u8, value >> 2)
    15       battery (bits 4-6) and prints left (low nibble)
    16..     payload
    L-4..L-3 checksum complement (u16, big-endian)
    L-2..L-1 frame end marker 0x0d 0x0a

The checksum covers bytes 0..L-5; the stored complement must complete the
sum to 0xffff.

Evidence for the response layout: the real SP-2 response captures in
instax-api's ``tests/test_premade.py`` (version, specifications, print
count, send, type 83, lock state and both type 195 polls). They are
replayed in tests/test_instax_sp2_captures.py.

Short error header: the one frame recorded from our own printer
(2026-11-22, tests/fixtures/instax_sp2_version_response.hex) carries a
non-zero code at byte 8 (247, PIN rejected) with battery/prints at byte 11
and no payload. parse_response() reads that shape whenever byte 8 is non-zero;
in every captured success frame bytes 8-11 are zero.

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
COMMAND_HEADER = 12
RESPONSE_HEADER = 16
MIN_FRAME = COMMAND_HEADER + 4    # smallest valid frame (command, no payload)
MIN_RESPONSE = RESPONSE_HEADER + 4
MAX_FRAME = 100_000  # response frames are tiny; send_image commands are <= 60016

# Return codes, as numbered by instax-api's Packet.RTN_* (names are used in
# error messages only). instax-api calls 0 both RTN_E_RCV_FRAME and "ok".
RTN_OK = 0
RTN_ST_UPDATE = 127          # "RET_HOLD": type 195 answer while the print runs
RTN_E_OTHER_USED = 160
RTN_E_NOT_IMAGE_DATA = 161
RTN_E_BATTERY_EMPTY = 162
RTN_E_PRINTING = 163
RTN_E_EJECTING = 164
RTN_E_TESTING = 165
RTN_E_CHARGE = 180
RTN_E_CONNECT = 224
RTN_E_FILM_EMPTY = 244
RTN_E_CAM_POINT = 245
RTN_E_MOTOR = 246
RTN_E_UNMATCH_PASS = 247
RTN_E_PI_SENSOR = 248

# Type 195 answers that mean "still printing, poll again". 127 is what the
# real printer sent on the first poll (instax-api capture); 163/164 are the
# documented printing/ejecting states.
PRINT_IN_PROGRESS = frozenset({RTN_ST_UPDATE, RTN_E_PRINTING, RTN_E_EJECTING})

RETURN_CODE_NAMES = {
    RTN_OK: "ok",
    RTN_ST_UPDATE: "busy",
    RTN_E_OTHER_USED: "in use by another device",
    RTN_E_NOT_IMAGE_DATA: "not image data",
    RTN_E_BATTERY_EMPTY: "battery empty",
    RTN_E_PRINTING: "printing",
    RTN_E_EJECTING: "ejecting",
    RTN_E_TESTING: "testing",
    RTN_E_CHARGE: "charging",
    RTN_E_CONNECT: "connection error",
    RTN_E_FILM_EMPTY: "film empty",
    RTN_E_CAM_POINT: "cam point error",
    RTN_E_MOTOR: "motor error",
    RTN_E_UNMATCH_PASS: "pin rejected",
    RTN_E_PI_SENSOR: "film cover open",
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
    if not 0 <= int(battery) <= 0x7 or not 0 <= int(prints_left) <= 0xF:
        raise ProtocolError("battery must fit in 3 bits and prints_left in a nibble")
    body = bytes([MODE_RESPONSE, cmd_type]) + _pack_u16(MIN_RESPONSE + len(payload))
    body += _pack_u32(session) + b"\x00\x00\x00\x00"
    body += bytes([return_code & 0xFF, unknown1 & 0xFF, (ejecting & 0x3F) << 2,
                   ((battery & 0x7) << 4) | (prints_left & 0xF)])
    body += payload
    return body + checksum_complement(body).to_bytes(2, "big") + FRAME_END


def parse_response(frame: bytes) -> dict:
    """Parse any response frame into its header fields and payload slice.

    Success frames use the 16-byte response header (return code at 12).
    A non-zero byte 8 marks the short error header seen on our printer
    (code at 8, battery/prints at 11, no payload); see the module docstring.
    """
    length = validate_frame(frame)
    if frame[0] != MODE_RESPONSE:
        raise ProtocolError(f"expected a response frame, got mode {frame[0]}")
    if frame[8] != 0:
        status, payload = frame[8:12], b""
    else:
        if length < MIN_RESPONSE:
            raise ProtocolError(f"response frame too short ({length} bytes)")
        status, payload = frame[12:16], frame[RESPONSE_HEADER:length - 4]
    return {
        "type": frame[1],
        "session": _u32(frame, 4),
        "return_code": status[0],
        "unknown1": status[1],
        "ejecting": status[2] >> 2,
        "battery": (status[3] >> 4) & 0x7,
        "prints_left": status[3] & 0xF,
        "payload": payload,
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
    """Layout of instax-api SpecificationsCommand (frame offsets 16..35)."""
    if len(payload) < 20:
        raise ProtocolError(f"specifications payload too short ({len(payload)} bytes)")
    return {
        "max_width": _u16(payload, 0),
        "max_height": _u16(payload, 2),
        "max_colours": _u16(payload, 4),
        "unknown1": _u16(payload, 6),
        "max_message_size": _u16(payload, 12),
        "unknown2": payload[14],
        "unknown3": _u32(payload, 16),
    }


def specifications_payload(*, max_width: int = 600, max_height: int = 800,
                           max_colours: int = 256, unknown1: int = 10,
                           max_message_size: int = 60000, unknown2: int = 16,
                           unknown3: int = 0) -> bytes:
    """Specifications response payload (mock printer side), 28 bytes."""
    return (_pack_u16(max_width) + _pack_u16(max_height) + _pack_u16(max_colours)
            + _pack_u16(unknown1) + bytes(4) + _pack_u16(max_message_size)
            + bytes([unknown2 & 0xFF, 0]) + _pack_u32(unknown3) + bytes(8))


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
    """Build a complete SP-2 response frame (16-byte header; mock side)."""
    return response_frame(cmd_type, session, payload, return_code=return_code,
                          battery=battery, prints_left=prints_left)
