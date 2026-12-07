"""Mock SP-2 printer: an asyncio TCP server speaking the same packets.

Test double only -- it binds 127.0.0.1 on a random port and never touches
hardware. Behaviour is modelled on the reference mock server from the
MIT-licensed ``instax-api`` (Copyright (c) 2017 James Sutton), with the
one observed hardware quirk pinned by the recorded fixture: the real
SP-2 answers the version command with return code 247 while the factory
PIN is accepted, so info commands must not treat non-zero codes as fatal.

Simulated hardware rules (spec-derived where marked):
- lock / prep / send / type83 check the PIN and answer 247 on mismatch
- prep refuses with 244 (film empty) when no prints are left
- type83 with missing or wrong-sized segments answers 161 (not image data)
- after type83 the printer is busy; type195 reports 163 while printing and
  0 once the (simulated) print completes after ``print_delay`` seconds
"""
from __future__ import annotations

import asyncio
import logging
import time
import tomllib
from pathlib import Path

from golden_gate.adapters.instax_sp2 import protocol as proto

log = logging.getLogger(__name__)

_DEFAULTS_PATH = Path(__file__).with_name("defaults.toml")


def factory_pin() -> str:
    """The printer's factory PIN, read from this package's defaults.toml.

    The value deliberately lives in that config file, not in source code.
    """
    data = tomllib.loads(_DEFAULTS_PATH.read_text())
    return str(data["pin"]["factory"])


class MockPrinterServer:
    """In-process fake printer. Use ``await MockPrinterServer.factory()``."""

    def __init__(self, *, pin: str | None = None, battery: int = 6,
                 prints_left: int = 8, print_count: int = 20,
                 max_len: int = 60000, firmware: int = 0x0D0A,
                 model: str = "SP-2", version_return_code: int = proto.RTN_E_UNMATCH_PASS,
                 version_unknown1: int = 64538, print_delay: float = 0.0,
                 accept_delay: float = 0.0, drop_connections: bool = False):
        self.pin = factory_pin() if pin is None else str(pin)
        self.battery = battery
        self.prints_left = prints_left
        self.print_count = print_count
        self.max_len = max_len
        self.firmware = firmware
        self.model = model
        self.version_return_code = version_return_code
        self.version_unknown1 = version_unknown1
        self.print_delay = print_delay
        self.accept_delay = accept_delay
        self.drop_connections = drop_connections
        self._server: asyncio.AbstractServer | None = None
        self._image: bytearray | None = None
        self._image_length = 0
        self._segments: dict[int, bytes] = {}
        self._print_done_at: float | None = None
        # inspection for tests (never contains the pin)
        self.commands: list[int] = []
        self.connections = 0
        self.last_pin = None

    @classmethod
    async def factory(cls, **kwargs) -> tuple["MockPrinterServer", int]:
        """Create and start a mock printer on a random port.

        Returns (server_instance, port).
        """
        instance = cls(**kwargs)
        await instance.start()
        return instance, instance.port

    # -- lifecycle ----------------------------------------------------------

    async def start(self) -> "MockPrinterServer":
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        return self

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    @property
    def host(self) -> str:
        return "127.0.0.1"

    @property
    def port(self) -> int:
        if self._server is None:
            raise RuntimeError("mock printer is not running")
        return self._server.sockets[0].getsockname()[1]

    async def __aenter__(self) -> "MockPrinterServer":
        return await self.start()

    async def __aexit__(self, *exc) -> None:
        await self.stop()

    # Alias for tests
    close = stop

    # -- per-connection loop --------------------------------------------------

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        try:
            if self.drop_connections:
                return
            if self.accept_delay > 0:
                await asyncio.sleep(self.accept_delay)
            while True:
                head = await reader.readexactly(4)
                length = int.from_bytes(head[2:4], "big")
                if not proto.MIN_FRAME <= length <= proto.MAX_FRAME:
                    return
                frame = head + await reader.readexactly(length - 4)
                try:
                    resp = self._dispatch(proto.parse_command(frame))
                except (proto.ProtocolError, ValueError):
                    log.debug("mock printer dropped a malformed frame")
                    return
                writer.write(resp)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            return
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (OSError, asyncio.TimeoutError):
                pass

    # -- protocol state machine -------------------------------------------------

    def _dispatch(self, cmd: dict) -> bytes:
        self.commands.append(cmd["type"])
        self.last_pin = cmd["pin"]
        session = cmd["session"]
        cmd_type = cmd["type"]
        payload = cmd["payload"]

        if cmd_type == proto.CMD_PRINTER_VERSION:
            return self._response(cmd_type, session,
                                  proto._pack_u16(self.version_unknown1)
                                  + proto._pack_u16(self.firmware),
                                  return_code=self.version_return_code,
                                  battery=self.battery, prints_left=self.prints_left)
        if cmd_type == proto.CMD_MODEL_NAME:
            return self._response(cmd_type, session, self.model.encode("ascii"),
                                  battery=self.battery, prints_left=self.prints_left)
        if cmd_type == proto.CMD_SPECIFICATIONS:
            body = (proto._pack_u16(800) + proto._pack_u16(600) + proto._pack_u16(256)
                    + proto._pack_u16(10) + proto._pack_u16(self.max_len)
                    + proto._pack_u16(16) + proto._pack_u16(0))
            return self._response(cmd_type, session, body,
                                  battery=self.battery, prints_left=self.prints_left)
        if cmd_type == proto.CMD_PRINT_COUNT:
            return self._response(cmd_type, session, proto._pack_u32(self.print_count)
                                  + b"\x00" * 12,
                                  battery=self.battery, prints_left=self.prints_left)
        if cmd_type == proto.CMD_SET_LOCK_STATE:
            return self._response(cmd_type, session, proto._pack_u32(0),
                                  battery=self.battery, prints_left=self.prints_left)
        if cmd_type == proto.CMD_PRE_PRINT:
            number, _ = proto.parse_pre_print_payload(payload)
            resp_number = proto.expected_pre_print_resp(number)
            body = proto.pre_print_payload(number) + proto._pack_u16(resp_number)
            return self._response(cmd_type, session, body,
                                  battery=self.battery, prints_left=self.prints_left)

        # print-path commands: PIN is checked here
        if cmd["pin"] != int(self.pin):
            return self._response(cmd_type, session, b"",
                                  return_code=proto.RTN_E_UNMATCH_PASS,
                                  battery=self.battery, prints_left=self.prints_left)

        if cmd_type == proto.CMD_LOCK_DEVICE:
            return self._response(cmd_type, session, b"",
                                  battery=self.battery, prints_left=self.prints_left)
        if cmd_type == proto.CMD_RESET:
            return self._response(cmd_type, session, b"",
                                  battery=self.battery, prints_left=self.prints_left)
        if cmd_type == proto.CMD_PREP_IMAGE:
            if self.prints_left <= 0:
                return self._response(cmd_type, session, b"\x00\x00\x00\x00",
                                      return_code=proto.RTN_E_FILM_EMPTY,
                                      battery=self.battery, prints_left=self.prints_left)
            image_type, _, self._image_length = proto.parse_prep_image_command(payload)
            if image_type != proto.IMAGE_TYPE_INSTAX_ORIGINAL:
                return self._response(cmd_type, session, b"\x00\x00\x00\x00",
                                      return_code=proto.RTN_E_NOT_IMAGE_DATA,
                                      battery=self.battery, prints_left=self.prints_left)
            self._image = bytearray(self._image_length)
            self._segments = {}
            return self._response(cmd_type, session,
                                  b"\x00\x00" + proto._pack_u16(self.max_len),
                                  battery=self.battery, prints_left=self.prints_left)
        if cmd_type == proto.CMD_SEND_IMAGE:
            segment, data = proto.parse_send_image_command(payload)
            self._segments[segment] = data
            return self._response(cmd_type, session,
                                  b"\x00\x00\x00" + bytes([segment & 0xFF]),
                                  battery=self.battery, prints_left=self.prints_left)
        if cmd_type == proto.CMD_TYPE83:
            complete = (self._image is not None and self._image_length > 0
                        and sum(len(v) for v in self._segments.values()) == self._image_length)
            if not complete:
                return self._response(cmd_type, session, b"",
                                      return_code=proto.RTN_E_NOT_IMAGE_DATA,
                                      battery=self.battery, prints_left=self.prints_left)
            offset = 0
            for segment in sorted(self._segments):
                self._image[offset:offset + len(self._segments[segment])] = self._segments[segment]
                offset += len(self._segments[segment])
            self.prints_left -= 1
            self.print_count += 1
            self._print_done_at = time.monotonic() + self.print_delay
            return self._response(cmd_type, session, b"",
                                  battery=self.battery, prints_left=self.prints_left)
        if cmd_type == proto.CMD_TYPE195:
            printing = self._print_done_at is not None and time.monotonic() < self._print_done_at
            code = proto.RTN_E_PRINTING if printing else proto.RTN_OK
            return self._response(cmd_type, session, b"", return_code=code,
                                  battery=self.battery, prints_left=self.prints_left)
        # unknown command: frame error
        return self._response(cmd_type, session, b"",
                              return_code=proto.RTN_E_RCV_FRAME,
                              battery=self.battery, prints_left=self.prints_left)

    def _response(self, cmd_type: int, session: int, payload: bytes, **kw) -> bytes:
        return proto.response_frame(cmd_type, session, payload, **kw)


# Backwards-compat alias
MockSP2Printer = MockPrinterServer
