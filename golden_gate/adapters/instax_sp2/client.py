"""SP-2 TCP client: one short-lived connection per command phase.

The printer answers on the same connection it was contacted on. A print job
opens a fresh connection for each phase (version, info, handshake, prep,
transfer, type83, poll type195). That mirrors the observed protocol flow
and survives the AP sleeping between phases.

Protocol credit: the command/response layout follows the MIT-licensed
``instax-api`` reference (Copyright (c) 2017 James Sutton). This is a
clean-room reimplementation on the standard library; the library is a
reference, not a dependency.

Never log the PIN. Error messages use return_code_name() only.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Awaitable, Callable

from golden_gate.adapters.instax_sp2 import protocol as proto
from golden_gate.core.adapter import AdapterError

log = logging.getLogger(__name__)

Progress = Callable[[float, str], Awaitable[None]]

# Read-only info commands tolerate a non-zero return code.
# The version response of real hardware with the correct PIN returns 0.
# A return code of 247 (RTN_E_UNMATCH_PASS) means PIN rejected.
# CMD_TYPE195 is included so the poll loop can handle RTN_E_PRINTING/RTN_E_RCV_FRAME.
_INFO_COMMANDS = frozenset({
    proto.CMD_MODEL_NAME,
    proto.CMD_PRINT_COUNT,
    proto.CMD_SPECIFICATIONS,
    proto.CMD_SET_LOCK_STATE,
    proto.CMD_TYPE195,
})


class SP2Client:
    """Short-lived TCP client for one SP-2 printer.

    Use get_version() / get_info() for status probes (RC=0 required).
    Use print_image(payload) for the full print flow (RC=0 required).
    """

    def __init__(self, host: str, port: int, pin: int, *,
                 connect_timeout: float = 5.0, io_timeout: float = 5.0,
                 phase_delay: float = 1.0, poll_interval: float = 1.0,
                 print_timeout: float = 90.0):
        self.host = host
        self.port = port
        self.pin = pin
        self.connect_timeout = connect_timeout
        self.io_timeout = io_timeout
        self.phase_delay = phase_delay
        self.poll_interval = poll_interval
        self.print_timeout = print_timeout
        self.session = int(time.time() * 1000) & 0xFFFFFFFF

    def _next_session(self) -> int:
        self.session = (self.session + 1) & 0xFFFFFFFF
        return self.session

    async def connect(self) -> None:
        """Test connectivity with a version probe. Fails if PIN is rejected."""
        resp = await self._transact(proto.CMD_PRINTER_VERSION)
        if resp["return_code"] == proto.RTN_E_UNMATCH_PASS:
            raise AdapterError("printer rejected the PIN (code 247)")
        if resp["return_code"] != proto.RTN_OK:
            raise AdapterError(
                f"printer version probe failed: {proto.return_code_name(resp['return_code'])}")

    async def _connect(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        return await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port),
            timeout=self.connect_timeout)

    async def _transact(self, cmd_type: int, payload: bytes = b"") -> dict:
        """Send one command and parse the response frame."""
        frame = proto.command_frame(cmd_type, self._next_session(), self.pin, payload)
        try:
            reader, writer = await self._connect()
        except (asyncio.TimeoutError, OSError) as exc:
            raise AdapterError(f"printer unreachable: {exc}") from exc
        try:
            writer.write(frame)
            await asyncio.wait_for(writer.drain(), self.io_timeout)
            head = await asyncio.wait_for(reader.readexactly(4), self.io_timeout)
            length = int.from_bytes(head[2:4], "big")
            if not proto.MIN_FRAME <= length <= proto.MAX_FRAME:
                raise AdapterError(f"printer sent invalid length {length}")
            rest = await asyncio.wait_for(reader.readexactly(length - 4), self.io_timeout)
        except asyncio.TimeoutError as exc:
            raise AdapterError("printer timed out") from exc
        except (asyncio.IncompleteReadError, OSError) as exc:
            raise AdapterError(f"connection lost: {exc}") from exc
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (OSError, asyncio.TimeoutError):
                pass
        resp = proto.parse_response(head + rest)
        if resp["type"] != cmd_type:
            raise AdapterError(f"printer answered type {resp['type']} to command {cmd_type:#04x}")
        if resp["return_code"] != proto.RTN_OK and cmd_type not in _INFO_COMMANDS:
            raise AdapterError(
                f"printer rejected {cmd_type:#04x}: "
                f"{proto.return_code_name(resp['return_code'])}")
        return resp

    # -- info probes (require RC=0, except TYPE195 poll) --------------------

    async def get_version(self) -> dict:
        """Version probe. Fails if PIN is rejected (RC=247)."""
        resp = await self._transact(proto.CMD_PRINTER_VERSION)
        fields = proto.parse_version_payload(resp["payload"])
        fields["return_code"] = resp["return_code"]
        fields["battery"] = resp["battery"]
        fields["prints_left"] = resp["prints_left"]
        return fields

    async def get_info(self) -> dict:
        """Model name, specifications and print count."""
        version = await self.get_version()
        model = (await self._transact(proto.CMD_MODEL_NAME))["payload"]
        specs = (await self._transact(proto.CMD_SPECIFICATIONS))["payload"]
        count = (await self._transact(proto.CMD_PRINT_COUNT))["payload"]
        return {
            "model": proto.parse_model_name_payload(model),
            "specifications": proto.parse_specifications_payload(specs),
            "print_count": proto.parse_print_count_payload(count),
            **version,
        }

    # -- full print flow ----------------------------------------------------

    async def print_image(self, image_payload: bytes, progress=None) -> dict:
        """Full print job following instax-api reference sequence.

        Phase 1 (pre-print): eight PRE_PRINT commands (1..8) on separate connections.
        Phase 2 (handshake): LOCK_DEVICE(state=1), RESET on separate connections.
        Phase 3 (image prep): PREP_IMAGE, 24 SEND_IMAGE segments, TYPE83 on ONE connection.
        Phase 4 (poll): LOCK_DEVICE(state=0), VERSION, MODEL_NAME, then TYPE195 poll on new connection.

        Raises AdapterError on any failure. Returns final status.
        """
        if progress is None:
            async def progress(_p: float, _s: str) -> None:
                pass
        elif not callable(progress):
            raise TypeError("progress must be callable")
        if len(image_payload) != proto.IMAGE_BYTES:
            raise AdapterError(f"image payload must be {proto.IMAGE_BYTES} bytes")

        # --- Phase 1: Pre-print 1..8 (separate connections) ---
        await progress(0.01, "pre-print")
        for n in range(1, proto.PRE_PRINT_COUNT + 1):
            await self._transact(proto.CMD_PRE_PRINT, proto.pre_print_payload(n))
            if self.phase_delay > 0:
                await asyncio.sleep(self.phase_delay)

        # --- Phase 2: Lock device (state=1), then RESET (separate connections) ---
        await progress(0.10, "handshake")
        await self._transact(proto.CMD_LOCK_DEVICE, proto.lock_device_payload(1))
        if self.phase_delay > 0:
            await asyncio.sleep(self.phase_delay)
        await self._transact(proto.CMD_RESET, proto.reset_payload())
        if self.phase_delay > 0:
            await asyncio.sleep(self.phase_delay)

        # --- Phase 3: Prep, send image segments, TYPE83 (single connection) ---
        await progress(0.15, "preparing")
        prep = proto.prep_image_payload(proto.IMAGE_TYPE_INSTAX_ORIGINAL, 0, proto.IMAGE_BYTES)
        prep_resp = await self._transact(proto.CMD_PREP_IMAGE, prep)
        max_len = proto.parse_prep_image_payload(prep_resp["payload"])
        if max_len <= 0:
            raise AdapterError("printer reported zero max segment size")
        if self.phase_delay > 0:
            await asyncio.sleep(self.phase_delay)

        await progress(0.20, "transferring")
        segment_bytes = 60000
        segments = (proto.IMAGE_BYTES + segment_bytes - 1) // segment_bytes
        for segment in range(segments):
            start = segment * segment_bytes
            end = start + segment_bytes
            await self._transact(proto.CMD_SEND_IMAGE,
                                 proto.send_image_payload(segment, image_payload[start:end]))
            await progress(0.20 + 0.65 * (segment + 1) / segments, "transferring")
        if self.phase_delay > 0:
            await asyncio.sleep(self.phase_delay)

        await progress(0.90, "printing")
        await self._transact(proto.CMD_TYPE83, proto.type83_payload())
        if self.phase_delay > 0:
            await asyncio.sleep(self.phase_delay)

        # --- Phase 4: Poll completion (new connection sequence) ---
        await progress(0.92, "post-print handshake")
        await self._transact(proto.CMD_LOCK_DEVICE, proto.lock_device_payload(0))
        await self._transact(proto.CMD_PRINTER_VERSION)
        await self._transact(proto.CMD_MODEL_NAME)
        if self.phase_delay > 0:
            await asyncio.sleep(self.phase_delay)

        deadline = time.monotonic() + self.print_timeout
        while True:
            resp = await self._transact(proto.CMD_TYPE195)
            rc = resp["return_code"]
            if rc == proto.RTN_OK:
                break
            if rc == proto.RTN_E_RCV_FRAME:  # 255 = print complete
                break
            if rc != proto.RTN_E_PRINTING:
                raise AdapterError(
                    f"printer reported {proto.return_code_name(rc)}")
            if time.monotonic() > deadline:
                raise AdapterError("printer did not finish in time")
            await asyncio.sleep(self.poll_interval)

        await progress(1.0, "printed")
        return {"battery": resp["battery"], "prints_left": resp["prints_left"]}

    # -- granular print steps (for testing/advanced use) --------------------

    async def close(self) -> None:
        """No-op: connections are per-transaction."""
        pass

    async def get_model_name(self) -> str:
        """Return the printer model name."""
        resp = await self._transact(proto.CMD_MODEL_NAME)
        return proto.parse_model_name_payload(resp["payload"])

    async def get_specifications(self) -> dict:
        resp = await self._transact(proto.CMD_SPECIFICATIONS)
        return proto.parse_specifications_payload(resp["payload"])

    async def get_print_count(self) -> int:
        resp = await self._transact(proto.CMD_PRINT_COUNT)
        return proto.parse_print_count_payload(resp["payload"])

    async def pre_print(self, number: int) -> dict:
        resp = await self._transact(proto.CMD_PRE_PRINT, proto.pre_print_payload(number))
        return {"battery": resp["battery"], "prints_left": resp["prints_left"]}

    async def prep_image(self, image_type: int, options: int, image_length: int) -> dict:
        payload = proto.prep_image_payload(image_type, options, image_length)
        resp = await self._transact(proto.CMD_PREP_IMAGE, payload)
        max_len = proto.parse_prep_image_payload(resp["payload"])
        return {"max_len": max_len, "battery": resp["battery"], "prints_left": resp["prints_left"]}

    async def send_image(self, segment: int, data: bytes) -> dict:
        resp = await self._transact(proto.CMD_SEND_IMAGE,
                                    proto.send_image_payload(segment, data))
        return {"battery": resp["battery"], "prints_left": resp["prints_left"]}

    async def type83(self) -> dict:
        resp = await self._transact(proto.CMD_TYPE83, proto.type83_payload())
        return {"battery": resp["battery"], "prints_left": resp["prints_left"]}

    async def type195(self) -> dict:
        resp = await self._transact(proto.CMD_TYPE195)
        return {"return_code": resp["return_code"], "battery": resp["battery"],
                "prints_left": resp["prints_left"]}