"""Mock SP-2 printer server for zero-hardware tests.

The factory returns a running asyncio server on a random port that speaks
the exact SP-2 packet dialect. The mock enforces the instax-api reference
command sequence -- including which commands must share a connection --
and records command history (type, session, connection id, time) for test
assertions.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

from golden_gate.adapters.instax_sp2 import defaults
from golden_gate.adapters.instax_sp2 import protocol as proto
from golden_gate.core.adapter import AdapterError

log = logging.getLogger(__name__)

# Mock-only answer for a command sent out of sequence or on the wrong
# connection. Not a real printer code (instax-api documents none for this).
MOCK_E_SEQUENCE = 254


@dataclass
class MockState:
    """Internal state of the mock printer."""
    session: int = 0
    battery: int = 6
    prints_left: int = 8
    firmware: int = 0x0D0A
    model_name: str = "SP-2"
    max_height: int = 800
    max_width: int = 600
    max_colours: int = 256
    max_message_size: int = 60000
    version_return_code: int = proto.RTN_OK
    # Return code for SET_LOCK_STATE / VERSION / MODEL_NAME during phase 4
    # (0 = RTN_OK). Non-zero values let tests exercise the lenient phase-4
    # probes: only the final TYPE195 result decides job success.
    phase4_probe_return_code: int = proto.RTN_OK
    # Real-hardware behaviour: after TYPE83 the printer stays busy for
    # print_delay seconds -- TYPE195 polls answer RTN_ST_UPDATE (127) until
    # then, then RTN_OK (0). 0.0 keeps the count-based model
    # (first poll 127, second poll 0).
    print_delay: float = 0.0
    drop_connections: bool = False

    # Sequence enforcement
    phase: str = "idle"  # idle, pre_print, lock_reset, image, post_print, polling
    pre_print_count: int = 0
    lock_state: int = 0
    image_received: bool = False
    segments_received: list[int] = field(default_factory=list)
    type83_received: bool = False
    type83_time: float | None = None
    poll_count: int = 0
    # Number of TYPE195 polls that answered RTN_ST_UPDATE (127) — the
    # "printer busy" polls Winston's C1 acceptance test asserts on.
    printing_polls: int = 0

    # Connections accepted so far; each gets an id in acceptance order.
    connection_count: int = 0
    # Which connection each print phase ran on (None = not started yet).
    pre_print_conn: int | None = None
    lock_conn: int | None = None
    reset_conn: int | None = None
    image_conn: int | None = None

    # (cmd_type, session, connection id, time)
    command_log: list[tuple[int, int, int, float]] = field(default_factory=list)

    def reset(self):
        self.phase = "idle"
        self.pre_print_count = 0
        self.lock_state = 0
        self.image_received = False
        self.segments_received.clear()
        self.type83_received = False
        self.type83_time = None
        self.poll_count = 0
        self.printing_polls = 0
        self.pre_print_conn = None
        self.lock_conn = None
        self.reset_conn = None
        self.image_conn = None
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
                      phase4_probe_return_code: int = proto.RTN_OK,
                      print_delay: float = 0.0,
                      drop_connections: bool = False) -> tuple["MockPrinterServer", int]:
        state = MockState(
            battery=battery,
            prints_left=prints_left,
            firmware=firmware,
            version_return_code=version_return_code,
            phase4_probe_return_code=phase4_probe_return_code,
            print_delay=print_delay,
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
        # One connection may carry many commands (the reference groups a
        # phase's commands on one connection), so read frames until EOF.
        conn_id = self.state.connection_count
        self.state.connection_count += 1
        try:
            while True:
                try:
                    header = await reader.readexactly(4)
                except asyncio.IncompleteReadError:
                    break
                length = int.from_bytes(header[2:4], "big")
                if not proto.MIN_FRAME <= length <= proto.MAX_FRAME:
                    log.warning("Invalid frame length %d from client", length)
                    break
                rest = await reader.readexactly(length - 4)
                frame = header + rest

                try:
                    resp = self._process_frame(frame, conn_id)
                except AdapterError as exc:
                    # Send error response for the command
                    cmd_type = frame[1]
                    session = int.from_bytes(frame[4:8], "big")
                    log.debug("Mock SP-2 rejected frame: %s", exc)
                    resp = self._make_response(cmd_type, session, MOCK_E_SEQUENCE, b"")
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

    def _process_frame(self, frame: bytes, conn_id: int) -> bytes:
        """Process a command frame and return the response frame."""
        cmd_type = frame[1]
        session = int.from_bytes(frame[4:8], "big")
        pin = int.from_bytes(frame[8:10], "big")
        payload = frame[12:-4]

        # Record command: (cmd, session, connection id, time)
        self.state.command_log.append((cmd_type, session, conn_id, time.time()))

        # Check PIN for print-path commands (before sequence validation)
        if cmd_type in (proto.CMD_PREP_IMAGE, proto.CMD_SEND_IMAGE, proto.CMD_TYPE83,
                        proto.CMD_PRE_PRINT, proto.CMD_LOCK_DEVICE, proto.CMD_RESET):
            if pin != defaults.factory_pin():
                return self._make_response(cmd_type, session, proto.RTN_E_UNMATCH_PASS, b"")

        # Validate sequence
        self._validate_sequence(cmd_type, conn_id)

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
            return self._make_response(cmd_type, session, MOCK_E_SEQUENCE, b"")

    def _validate_sequence(self, cmd_type: int, conn_id: int):
        """Enforce the instax-api reference command sequence.

        The reference keeps each phase's commands on one connection and
        reopens between phases, so the mock tracks which connection each
        phase ran on and rejects cross-connection mixes.
        """
        if cmd_type == proto.CMD_PRE_PRINT:
            if self.state.phase not in ("idle", "pre_print"):
                # Allow new print job to start after previous completed
                if self.state.phase == "polling":
                    self.state.reset()
                else:
                    raise AdapterError(f"PRE_PRINT not allowed in phase {self.state.phase}")
            if self.state.phase == "pre_print":
                if conn_id != self.state.pre_print_conn:
                    raise AdapterError("PRE_PRINT commands must share one connection")
            else:
                self.state.pre_print_conn = conn_id
            self.state.phase = "pre_print"
            # Numbers 1..8 in order are validated in _handle_pre_print

        elif cmd_type == proto.CMD_LOCK_DEVICE:
            if self.state.phase != "pre_print":
                raise AdapterError(f"LOCK_DEVICE not allowed in phase {self.state.phase}")
            if self.state.pre_print_count != proto.PRE_PRINT_COUNT:
                raise AdapterError(
                    f"LOCK_DEVICE requires {proto.PRE_PRINT_COUNT} PRE_PRINT commands first")
            if conn_id == self.state.pre_print_conn:
                raise AdapterError("LOCK_DEVICE must run on a new connection after pre-print")
            self.state.lock_conn = conn_id
            self.state.phase = "lock_reset"

        elif cmd_type == proto.CMD_RESET:
            if self.state.phase != "lock_reset":
                raise AdapterError(f"RESET not allowed in phase {self.state.phase}")
            if conn_id == self.state.lock_conn:
                raise AdapterError("RESET must run on a new connection after lock")
            self.state.reset_conn = conn_id
            self.state.phase = "image"

        elif cmd_type == proto.CMD_PREP_IMAGE:
            if self.state.phase != "image":
                raise AdapterError(f"PREP_IMAGE not allowed in phase {self.state.phase}")
            if self.state.image_received:
                raise AdapterError("PREP_IMAGE already received")
            if conn_id == self.state.reset_conn:
                raise AdapterError("PREP_IMAGE must run on a new connection after reset")
            self.state.image_conn = conn_id
            self.state.image_received = True

        elif cmd_type == proto.CMD_SEND_IMAGE:
            if self.state.phase != "image" or not self.state.image_received:
                raise AdapterError("SEND_IMAGE not allowed in current phase")
            if conn_id != self.state.image_conn:
                raise AdapterError("image transfer commands must share one connection")
            # Segment number validation in handler

        elif cmd_type == proto.CMD_TYPE83:
            if self.state.phase != "image":
                raise AdapterError(f"TYPE83 not allowed in phase {self.state.phase}")
            if not self.state.image_received or conn_id != self.state.image_conn:
                raise AdapterError("TYPE83 must share the image transfer connection")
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
        if self.state.phase in ("post_print", "polling"):
            rc = self.state.phase4_probe_return_code
        else:
            rc = self.state.version_return_code
        return self._make_response(proto.CMD_PRINTER_VERSION, session, rc, payload)

    def _handle_model_name(self, session: int) -> bytes:
        # Model name is null-terminated ASCII
        payload = self.state.model_name.encode("ascii") + b"\x00"
        rc = self.state.phase4_probe_return_code if self.state.phase in ("post_print", "polling") else proto.RTN_OK
        return self._make_response(proto.CMD_MODEL_NAME, session, rc, payload)

    def _handle_specifications(self, session: int) -> bytes:
        payload = proto.specifications_payload(
            max_width=self.state.max_width, max_height=self.state.max_height,
            max_colours=self.state.max_colours,
            max_message_size=self.state.max_message_size)
        return self._make_response(proto.CMD_SPECIFICATIONS, session, proto.RTN_OK, payload)

    def _handle_print_count(self, session: int) -> bytes:
        payload = proto._pack_u32(self.state.prints_left)
        return self._make_response(proto.CMD_PRINT_COUNT, session, proto.RTN_OK, payload)

    def _handle_set_lock_state(self, session: int) -> bytes:
        # No state change in mock, just acknowledge.
        # In phase 4 the probe RC honours phase4_probe_return_code.
        rc = self.state.phase4_probe_return_code if self.state.phase in ("post_print", "polling") else proto.RTN_OK
        return self._make_response(proto.CMD_SET_LOCK_STATE, session, rc, b"")

    def _handle_pre_print(self, session: int, payload: bytes) -> bytes:
        if len(payload) < 4:
            raise AdapterError("PRE_PRINT payload too short")
        number = int.from_bytes(payload[0:2], "big")
        expected_resp = proto.expected_pre_print_resp(number)
        resp_payload = proto._pack_u16(number) + proto._pack_u16(expected_resp)

        # Validate sequence
        if number != self.state.pre_print_count + 1:
            raise AdapterError(
                f"PRE_PRINT out of order: expected {self.state.pre_print_count + 1}, got {number}")
        self.state.pre_print_count = number

        return self._make_response(proto.CMD_PRE_PRINT, session, proto.RTN_OK, resp_payload)

    def _handle_lock_device(self, session: int, payload: bytes) -> bytes:
        if not payload:
            raise AdapterError("LOCK_DEVICE payload too short")
        # Reference PrinterLockCommand: one state byte + three zero bytes
        state = payload[0]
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
        # TYPE83 is the "start printing" moment; with print_delay > 0 the
        # printer stays busy that many seconds afterwards. The sequence
        # validator allows one TYPE83 per job, so recording unconditionally
        # is safe.
        self.state.type83_time = time.monotonic()
        return self._make_response(proto.CMD_TYPE83, session, proto.RTN_OK, b"")

    def _handle_type195(self, session: int) -> bytes:
        # Answer RTN_ST_UPDATE (127) while printing, then RTN_OK (0) when done,
        # as in instax-api's real type 195 captures. The count restarts with each print job (reset()).
        if self.state.type83_received:
            self.state.poll_count += 1
            if self.state.print_delay > 0.0 and self.state.type83_time is not None:
                # Time-based model, like real hardware: 127 (RTN_ST_UPDATE)
                # until the sheet is done, 0 (RTN_OK) afterwards.
                elapsed = time.monotonic() - self.state.type83_time
                if elapsed < self.state.print_delay:
                    rc = proto.RTN_ST_UPDATE
                else:
                    rc = proto.RTN_OK
            elif self.state.poll_count == 1:
                rc = proto.RTN_ST_UPDATE
            else:
                rc = proto.RTN_OK
            if rc == proto.RTN_ST_UPDATE:
                self.state.printing_polls += 1
        else:
            rc = proto.RTN_E_CONNECT  # polled before a print was started
        return self._make_response(proto.CMD_TYPE195, session, rc, b"")

    def _make_response(self, cmd_type: int, session: int, return_code: int, payload: bytes) -> bytes:
        """Build a response frame."""
        return proto.build_response(cmd_type, session, return_code, self.state.battery,
                                    self.state.prints_left, payload)


def factory_pin() -> int:
    """The printer's factory PIN, from the package defaults.toml."""
    return defaults.factory_pin()
