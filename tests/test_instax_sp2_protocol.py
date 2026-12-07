"""Protocol framing tests, anchored on the recorded real SP-2 version response.

The fixture is the 20-byte answer of the printer at 192.168.0.251:8080
during issue #1 bring-up (factory PIN accepted, info-only probing). The
mock's response builder must reproduce it byte-for-byte.
"""
from pathlib import Path

import pytest

from golden_gate.adapters.instax_sp2 import protocol as proto

FIXTURE = Path(__file__).parent / "fixtures" / "instax_sp2_version_response.hex"


def load_fixture() -> bytes:
    text = "\n".join(line for line in FIXTURE.read_text().splitlines()
                     if not line.startswith("#"))
    return bytes.fromhex(text.replace(" ", "").replace("\n", ""))


def test_recorded_fixture_parses():
    frame = load_fixture()
    assert len(frame) == 20
    resp = proto.parse_response(frame)
    assert resp["type"] == proto.CMD_PRINTER_VERSION
    assert resp["session"] == 0x0516BAB3
    # the real printer answers 247 with the factory PIN accepted:
    # info commands must not treat a non-zero return code as fatal
    assert resp["return_code"] == 247
    assert resp["battery"] == 6
    assert resp["prints_left"] == 8
    fields = proto.parse_version_payload(resp["payload"])
    assert fields["firmware"] == "0D.0A"
    assert fields["unknown1"] == 64538


def test_response_builder_reproduces_recorded_bytes():
    frame = proto.response_frame(
        proto.CMD_PRINTER_VERSION, 0x0516BAB3,
        proto._pack_u16(64538) + proto._pack_u16(0x0D0A),
        return_code=247, battery=6, prints_left=8)
    assert frame == load_fixture()


def test_command_frame_roundtrip_through_parse():
    frame = proto.command_frame(proto.CMD_PRINTER_VERSION, 1234, 1111)
    cmd = proto.parse_command(frame)
    assert cmd["type"] == proto.CMD_PRINTER_VERSION
    assert cmd["session"] == 1234
    assert cmd["pin"] == 1111
    assert cmd["payload"] == b""
    assert frame[:1] == bytes([proto.MODE_COMMAND])
    assert frame[-2:] == proto.FRAME_END


def test_checksum_validated():
    frame = bytearray(proto.command_frame(proto.CMD_PRINTER_VERSION, 1, 1111))
    frame[-3] ^= 0xFF  # flip a checksum byte
    with pytest.raises(proto.ProtocolError, match="checksum"):
        proto.validate_frame(bytes(frame))


def test_truncated_frame_rejected():
    frame = proto.command_frame(proto.CMD_PRINTER_VERSION, 1, 1111)
    with pytest.raises(proto.ProtocolError, match="too short"):
        proto.validate_frame(frame[:10])


def test_length_field_mismatch_rejected():
    frame = bytearray(proto.command_frame(proto.CMD_PRINTER_VERSION, 1, 1111))
    frame[2:4] = (9999).to_bytes(2, "big")
    with pytest.raises(proto.ProtocolError, match="length field"):
        proto.validate_frame(bytes(frame))


def test_end_marker_missing_rejected():
    frame = bytearray(proto.command_frame(proto.CMD_PRINTER_VERSION, 1, 1111))
    frame[-1] = 0x0B
    with pytest.raises(proto.ProtocolError, match="end marker"):
        proto.validate_frame(bytes(frame))


def test_prep_image_payload_layout():
    payload = proto.prep_image_payload(proto.IMAGE_TYPE_INSTAX_ORIGINAL, 0, 1_440_000)
    assert payload == (proto.IMAGE_TYPE_INSTAX_ORIGINAL.to_bytes(2, "big")
                       + (0).to_bytes(2, "big")
                       + (1_440_000).to_bytes(4, "big"))
    assert proto.parse_prep_image_command(payload) == (16, 0, 1_440_000)


def test_send_image_payload_layout():
    payload = proto.send_image_payload(3, b"\x01\x02")
    assert payload == b"\x00\x03\x00\x00\x01\x02"
    assert proto.parse_send_image_command(payload) == (3, b"\x01\x02")


def test_pre_print_payload_validated():
    # pre_print payload is number (u16) + expected response number (u16) = 4 bytes
    assert proto.pre_print_payload(8) == (8).to_bytes(2, "big") + (0).to_bytes(2, "big")
    with pytest.raises(proto.ProtocolError, match="1..8"):
        proto.pre_print_payload(9)
    assert proto.expected_pre_print_resp(4) == 1
    assert proto.expected_pre_print_resp(8) == 0


def test_lock_device_payload_layout():
    # Reference PrinterLockCommand.encodeComPayload: state byte, zero byte,
    # two-byte zero. State 1 locks (phase 2), state 0 unlocks.
    assert proto.lock_device_payload(1) == b"\x01\x00\x00\x00"
    assert proto.lock_device_payload(0) == b"\x00\x00\x00\x00"


def test_model_name_parsed_defensively():
    assert proto.parse_model_name_payload(b"SP-2") == "SP-2"
    # non-ASCII garbage from the printer must not crash the client
    assert "\ufffd" in proto.parse_model_name_payload(b"\xfc\xfc")


def test_format_version_number():
    assert proto.format_version_number(0x0D0A) == "0D.0A"
    assert proto.format_version_number(0x0100) == "01.00"


def test_pin_out_of_range_rejected():
    with pytest.raises(proto.ProtocolError, match="pin"):
        proto.command_frame(proto.CMD_LOCK_DEVICE, 1, 70_000)


def test_response_frame_nibbles():
    frame = proto.response_frame(proto.CMD_TYPE83, 5, b"", battery=6, prints_left=8)
    resp = proto.parse_response(frame)
    assert resp["battery"] == 6
    assert resp["prints_left"] == 8
    assert resp["return_code"] == 0
    with pytest.raises(proto.ProtocolError, match="nibble"):
        proto.response_frame(proto.CMD_TYPE83, 5, b"", battery=17)
