"""Mock SP-2 printer server for zero-hardware tests.

The factory returns a running asyncio server on a random port that speaks
the exact SP-2 packet dialect. The mock enforces the instax-api reference
command sequence and records command history for test assertions.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from golden_gate.adapters.instax_sp2 import protocol as proto
from golden_gate.core.adapter import AdapterError

log = logging.getLogger(__name__)


@dataclass
class MockState:
    """Internal state of the mock printer."""
    session: int = 0
    battery: int = 6
    prints_left: int = 8
    firmware: int = 0x0D0A
    model_name: str = "SP-2"
    max_height: int = 600
    max_width: int = 800
    max_colours: int = 3
    max_message_size: int = 1_440_000
    version_return_code: int = proto.RTN_OK
    drop_connections: bool = False

    # Sequence enforcement
    phase: str = "idle"  # idle, pre_print, lock_reset, image, post_print, polling
    pre_print_count: int = 0
    lock_state: int = 0
    image_received: bool = False
    segments_received: list[int] = field(default_factory=list)
    type83_received: bool = False
    command_log: list[tuple[int, int, float]] = field(default_factory=list)  # (cmd, session, time)

    def reset(self):
        self.phase = "idle"
        self.pre_print_count = 0
        self.lock_state = 0
        self.image_received = False
        self.segments_received.clear()
        self.type83_received = False
        self.command_log.clear()


class MockPrinterServer:
    """Asyncio TCP server that mimics the SP-2 printer protocol."""

    def __init__(self, state: MockState):
        self.state = state
        self.server: asyncio.Server | None = None
        self.port: int | None = None
        self._drop_connections = state.drop_connections

    @classmethod
    async def factory(cls, *, battery: int = 6, prints_left: int = 8,
                      firmware: int = 0x0D0A, version_return_code: int = proto.RTN_OK,
                      drop_connections: bool = False) -> tuple["MockPrinterServer", int]:
        state = MockState(
            battery=battery,
            prints_left=prints_left,
            firmware=firmware,
            version_return_code=version_return_code,
            drop_connections=drop_connections,
        )
        server = cls(state)
        await server.start()
        return server, server.port

    async def start(self):
        self.server = await asyncio.start_server(
            self._handle_client, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        log.debug("Mock SP-2 server started on port %d", self.port)

    async def close(self):
        if self.server:
            self.server.close()
            await self.server.wait_closed()
            self.server = None
            log.debug("Mock SP-2 server closed")

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            # Read one complete frame
            header = await reader.readexactly(4)
            length = int.from_bytes(header[2:4], "big")
            if not proto.MIN_FRAME <= length <= proto.MAX_FRAME:
                log.warning("Invalid frame length %d from client", length)
                writer.close()
                await writer.wait_closed()
                return
            rest = await reader.readexactly(length - 4)
            frame = header + rest

            try:
                resp = self._process_frame(frame)
            except AdapterError as exc:
                # Send error response for the command
                cmd_type = frame[1]
                session = int.from_bytes(frame[4:8], "big")
                resp = self._make_response(cmd_type, session, proto.RTN_E_GENERAL, b"")
            writer.write(resp)
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionResetError, OSError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (OSError, asyncio.TimeoutError):
                pass

    def _process_frame(self, frame: bytes) -> bytes:
        """Process a command frame and return the response frame."""
        cmd_type = frame[1]
        session = int.from_bytes(frame[4:8], "big")
        pin = int.from_bytes(frame[8:10], "big")
        payload = frame[12:-4]

        # Record command
        self.state.command_log.append((cmd_type, session, time.time()))

        # Check PIN for print-path commands (before sequence validation)
        if cmd_type in (proto.CMD_PREP_IMAGE, proto.CMD_SEND_IMAGE, proto.CMD_TYPE83,
                        proto.CMD_PRE_PRINT, proto.CMD_LOCK_DEVICE, proto.CMD_RESET):
            if pin != 1111:
                return self._make_response(cmd_type, session, proto.RTN_E_UNMATCH_PASS, b"")

        # Validate sequence
        self._validate_sequence(cmd_type)

        # Handle command
        if cmd_type == proto.CMD_PRINTER_VERSION:
            return self._handle_version(session)
        elif cmd_type == proto.CMD_MODEL_NAME:
            return self._handle_model_name(session)
        elif cmd_type == proto.CMD_SPECIFICATIONS:
            return self._handle_specifications(session)
        elif cmd_type == proto.CMD_PRINT_COUNT:
            return self._handle_print_count(session)
        elif cmd_type == proto.CMD_SET_LOCK_STATE:
            return self._handle_set_lock_state(session)
        elif cmd_type == proto.CMD_PRE_PRINT:
            return self._handle_pre_print(session, payload)
        elif cmd_type == proto.CMD_LOCK_DEVICE:
            return self._handle_lock_device(session, payload)
        elif cmd_type == proto.CMD_RESET:
            return self._handle_reset(session)
        elif cmd_type == proto.CMD_PREP_IMAGE:
            return self._handle_prep_image(session, payload)
        elif cmd_type == proto.CMD_SEND_IMAGE:
            return self._handle_send_image(session, payload)
        elif cmd_type == proto.CMD_TYPE83:
            return self._handle_type83(session)
        elif cmd_type == proto.CMD_TYPE195:
            return self._handle_type195(session)
        else:
            log.warning("Unknown command type %d", cmd_type)
            return self._make_response(cmd_type, session, proto.RTN_E_GENERAL, b"")

    def _validate_sequence(self, cmd_type: int):
        """Enforce the instax-api reference command sequence."""
        if cmd_type == proto.CMD_PRE_PRINT:
            if self.state.phase not in ("idle", "pre_print"):
                # Allow new print job to start after previous completed
                if self.state.phase == "polling":
                    self.state.reset()
                else:
                    raise AdapterError(f"PRE_PRINT not allowed in phase {self.state.phase}")
            self.state.phase = "pre_print"
            # Expect numbers 1..8 in order
            # The command payload has the pre-print number at offset 0-1
            # We'll validate the count in _handle_pre_print

        elif cmd_type == proto.CMD_LOCK_DEVICE:
            if self.state.phase == "pre_print":
                # Allow lock after pre-print (state=1)
                # But reject if we're not at the right pre-print count
                if self.state.pre_print_count != proto.PRE_PRINT_COUNT:
                    raise AdapterError(f"LOCK_DEVICE requires {proto.PRE_PRINT_COUNT} PRE_PRINT commands first")
                self.state.phase = "lock_reset"
            elif self.state.phase in ("image", "post_print"):
                # Allow unlock after TYPE83 (state=0)
                pass
            else:
                raise AdapterError(f"LOCK_DEVICE not allowed in phase {self.state.phase}")

        elif cmd_type == proto.CMD_RESET:
            if self.state.phase != "lock_reset":
                raise AdapterError(f"RESET not allowed in phase {self.state.phase}")
            # Reset transitions to image phase
            self.state.phase = "image"

        elif cmd_type == proto.CMD_PREP_IMAGE:
            if self.state.phase != "image":
                raise AdapterError(f"PREP_IMAGE not allowed in phase {self.state.phase}")
            if self.state.image_received:
                raise AdapterError("PREP_IMAGE already received")
            self.state.image_received = True

        elif cmd_type == proto.CMD_SEND_IMAGE:
            if self.state.phase != "image" or not self.state.image_received:
                raise AdapterError("SEND_IMAGE not allowed in current phase")
            # Segment number validation in handler

        elif cmd_type == proto.CMD_TYPE83:
            if self.state.phase != "image":
                raise AdapterError(f"TYPE83 not allowed in phase {self.state.phase}")
            expected_segments = (proto.IMAGE_BYTES + 60000 - 1) // 60000
            if len(self.state.segments_received) != expected_segments:
                raise AdapterError(f"TYPE83 requires {expected_segments} segments first")
            self.state.type83_received = True
            self.state.phase = "post_print"

        elif cmd_type == proto.CMD_TYPE195:
            if self.state.phase not in ("post_print", "polling"):
                raise AdapterError(f"TYPE195 not allowed in phase {self.state.phase}")
            self.state.phase = "polling"

        # Info commands are allowed in any phase
        elif cmd_type in (proto.CMD_PRINTER_VERSION, proto.CMD_MODEL_NAME,
                          proto.CMD_SPECIFICATIONS, proto.CMD_PRINT_COUNT,
                          proto.CMD_SET_LOCK_STATE):
            pass
        else:
            raise AdapterError(f"Unknown command type {cmd_type:#04x}")

    def _handle_version(self, session: int) -> bytes:
        # Version payload: unknown1 (2 bytes) + firmware (2 bytes)
        payload = b"\x00\x00" + proto._pack_u16(self.state.firmware)
        rc = self.state.version_return_code
        return self._make_response(proto.CMD_PRINTER_VERSION, session, rc, payload)

    def _handle_model_name(self, session: int) -> bytes:
        # Model name is null-terminated ASCII
        payload = self.state.model_name.encode("ascii") + b"\x00"
        return self._make_response(proto.CMD_MODEL_NAME, session, proto.RTN_OK, payload)

    def _handle_specifications(self, session: int) -> bytes:
        payload = (
            proto._pack_u16(self.state.max_height) +
            proto._pack_u16(self.state.max_width) +
            proto._pack_u16(self.state.max_colours) +
            proto._pack_u16(0) +  # unknown1
            proto._pack_u16(self.state.max_message_size)
        )
        return self._make_response(proto.CMD_SPECIFICATIONS, session, proto.RTN_OK, payload)

    def _handle_print_count(self, session: int) -> bytes:
        payload = proto._pack_u32(self.state.prints_left)
        return self._make_response(proto.CMD_PRINT_COUNT, session, proto.RTN_OK, payload)

    def _handle_set_lock_state(self, session: int) -> bytes:
        # No state change in mock, just acknowledge
        return self._make_response(proto.CMD_SET_LOCK_STATE, session, proto.RTN_OK, b"")

    def _handle_pre_print(self, session: int, payload: bytes) -> bytes:
        if len(payload) < 4:
            raise AdapterError("PRE_PRINT payload too short")
        number = int.from_bytes(payload[0:2], "big")
        expected_resp = proto.expected_pre_print_resp(number)
        resp_payload = proto._pack_u16(number) + proto._pack_u16(expected_resp)

        # Validate sequence
        if number != self.state.pre_print_count + 1:
            raise AdapterError(f"PRE_PRINT out of order: expected {self.state.pre_print_count + 1}, got {number}")
        self.state.pre_print_count = number
        if number == proto.PRE_PRINT_COUNT:
            # Stay in pre_print phase; LOCK_DEVICE will transition
            pass

        return self._make_response(proto.CMD_PRE_PRINT, session, proto.RTN_OK, resp_payload)

    def _handle_lock_device(self, session: int, payload: bytes) -> bytes:
        if len(payload) < 2:
            raise AdapterError("LOCK_DEVICE payload too short")
        state = int.from_bytes(payload[0:2], "big")
        self.state.lock_state = state
        return self._make_response(proto.CMD_LOCK_DEVICE, session, proto.RTN_OK, b"")

    def _handle_reset(self, session: int) -> bytes:
        self.state.lock_state = 0
        return self._make_response(proto.CMD_RESET, session, proto.RTN_OK, b"")

    def _handle_prep_image(self, session: int, payload: bytes) -> bytes:
        image_type, options, image_length = proto.parse_prep_image_command(payload)
        # Response: max segment size (u32)
        resp_payload = proto._pack_u32(60000)
        return self._make_response(proto.CMD_PREP_IMAGE, session, proto.RTN_OK, resp_payload)

    def _handle_send_image(self, session: int, payload: bytes) -> bytes:
        segment, data = proto.parse_send_image_command(payload)
        expected_segments = (proto.IMAGE_BYTES + 60000 - 1) // 60000
        if segment >= expected_segments:
            raise AdapterError(f"SEND_IMAGE segment {segment} out of range (0..{expected_segments - 1})")
        if segment in self.state.segments_received:
            raise AdapterError(f"SEND_IMAGE segment {segment} already received")
        if segment != len(self.state.segments_received):
            raise AdapterError(f"SEND_IMAGE out of order: expected {len(self.state.segments_received)}, got {segment}")
        if len(data) > 60000:
            raise AdapterError(f"SEND_IMAGE segment too large: {len(data)} > 60000")
        self.state.segments_received.append(segment)
        return self._make_response(proto.CMD_SEND_IMAGE, session, proto.RTN_OK, b"")

    def _handle_type83(self, session: int) -> bytes:
        # Decrement prints_left
        if self.state.prints_left > 0:
            self.state.prints_left -= 1
        return self._make_response(proto.CMD_TYPE83, session, proto.RTN_OK, b"")

    def _handle_type195(self, session: int) -> bytes:
        # Return RTN_E_PRINTING (163) while printing, then RTN_E_RCV_FRAME (255) when done
        # For the mock, we return 255 immediately after TYPE83 to signal completion
        if self.state.type83_received:
            # First poll after TYPE83 returns RTN_E_PRINTING, subsequent polls return RTN_E_RCV_FRAME
            # Track polls in a simple way
            if not hasattr(self.state, "_poll_count"):
                self.state._poll_count = 0
            self.state._poll_count += 1
            if self.state._poll_count == 1:
                rc = proto.RTN_E_PRINTING
            else:
                rc = proto.RTN_E_RCV_FRAME
        else:
            rc = proto.RTN_E_GENERAL
        return self._make_response(proto.CMD_TYPE195, session, rc, b"")

    def _make_response(self, cmd_type: int, session: int, return_code: int, payload: bytes) -> bytes:
        """Build a response frame."""
        return proto.build_response(cmd_type, session, return_code, self.state.battery,
                                    self.state.prints_left, payload)


def factory_pin() -> int:
    """Return the default PIN for the SP-2 (factory default is 1111)."""
    return 1111