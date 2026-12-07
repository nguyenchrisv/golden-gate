"""Replay real SP-2 response captures through our parser.

The frames below are copied from instax-api 0.8.0, tests/test_premade.py
(MIT, Copyright (c) 2017 James Sutton), where they decode as real printer
answers. They pin the 16-byte response header: return code at byte 12,
battery/prints at byte 15, payload from byte 16. No hardware involved.
"""
import pytest

from golden_gate.adapters.instax_sp2 import protocol as proto


def frame(hexstr: str) -> bytes:
    return bytes.fromhex(hexstr.replace(" ", ""))


VERSION = frame("2ac0 001c e759 eede 0000 0000 0000 0027 0101 0113 0000 0000 fbb0 0d0a")
SPECIFICATIONS = frame(
    "2a4f 0030 e759 eede 0000 0000 0000 0027 0258 0320 0100 000a 0000 0000 ea60 1000"
    " 0000 0000 0000 0000 0000 0000 fa41 0d0a")
PRINT_COUNT = frame(
    "2ac1 0024 e759 eede 0000 0000 0000 0027 0000 0003 00f3 c048 0000 1645 001e 0000 f946 0d0a")
SEND_IMAGE = frame("2a52 0018 75b8 bd8e 0000 0000 0000 003a 0000 0014 fca5 0d0a")
TYPE83 = frame("2a53 0014 75b8 bd8e 0000 0000 0000 003a fcbc 0d0a")
LOCK_STATE = frame("2ab0 0018 f130 d7cc 0000 0000 0000 0036 0000 0064 fbaf 0d0a")
T195_FIRST = frame("2ac3 0014 f130 d7cc 0000 0000 7f00 0436 fb81 0d0a")
T195_LAST = frame("2ac3 0014 f130 d7cc 0000 0000 0000 0035 fc05 0d0a")


def test_version_capture():
    resp = proto.parse_response(VERSION)
    assert resp["type"] == proto.CMD_PRINTER_VERSION
    assert resp["return_code"] == proto.RTN_OK
    assert (resp["battery"], resp["prints_left"]) == (2, 7)
    assert proto.parse_version_payload(resp["payload"]) == {"unknown1": 257, "firmware": "01.13"}


def test_specifications_capture():
    resp = proto.parse_response(SPECIFICATIONS)
    assert proto.parse_specifications_payload(resp["payload"]) == {
        "max_width": 600, "max_height": 800, "max_colours": 256, "unknown1": 10,
        "max_message_size": 60000, "unknown2": 16, "unknown3": 0,
    }


def test_specifications_builder_matches_capture_payload():
    assert proto.specifications_payload() == proto.parse_response(SPECIFICATIONS)["payload"]


def test_print_count_capture():
    resp = proto.parse_response(PRINT_COUNT)
    assert resp["return_code"] == proto.RTN_OK
    assert proto.parse_print_count_payload(resp["payload"]) == 3


@pytest.mark.parametrize("raw,cmd", [(SEND_IMAGE, proto.CMD_SEND_IMAGE),
                                     (TYPE83, proto.CMD_TYPE83),
                                     (LOCK_STATE, proto.CMD_SET_LOCK_STATE)])
def test_print_path_captures_are_ok(raw, cmd):
    resp = proto.parse_response(raw)
    assert resp["type"] == cmd
    assert resp["return_code"] == proto.RTN_OK
    assert (resp["battery"], resp["prints_left"]) in ((3, 10), (3, 6))


def test_send_image_capture_echoes_segment():
    assert proto.parse_send_image_payload(proto.parse_response(SEND_IMAGE)["payload"]) == 20


def test_type195_first_poll_is_in_progress():
    resp = proto.parse_response(T195_FIRST)
    assert resp["return_code"] == proto.RTN_ST_UPDATE == 127
    assert resp["return_code"] in proto.PRINT_IN_PROGRESS
    assert resp["ejecting"] == 1


def test_type195_last_poll_is_done():
    resp = proto.parse_response(T195_LAST)
    assert resp["return_code"] == proto.RTN_OK
    assert resp["ejecting"] == 0


def test_rebuilt_frames_match_captures_byte_for_byte():
    """Our mock-side builder emits the same bytes as the real printer."""
    rebuilt = proto.response_frame(proto.CMD_TYPE195, 0xF130D7CC, b"",
                                   return_code=127, ejecting=1, battery=3, prints_left=6)
    assert rebuilt == T195_FIRST
    rebuilt = proto.response_frame(proto.CMD_PRINTER_VERSION, 0xE759EEDE,
                                   bytes.fromhex("0101 0113 0000 0000".replace(" ", "")),
                                   battery=2, prints_left=7)
    assert rebuilt == VERSION
