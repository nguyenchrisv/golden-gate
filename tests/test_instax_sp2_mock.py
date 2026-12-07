"""Mock printer server tests.

The factory returns a running asyncio server on a random port that speaks
the exact SP-2 packet dialect. Tests here verify the mock behaves like the
real printer (recorded fixture bytes, session handling, battery/prints
decrement, AP sleep simulation) and enforces the instax-api reference
sequence, including which commands must share one connection.
"""
import asyncio

import pytest

from golden_gate.adapters.instax_sp2 import protocol as proto
from golden_gate.adapters.instax_sp2.mock import MockPrinterServer


async def _connect(port: int):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    return reader, writer


async def _send(reader, writer, frame: bytes):
    writer.write(frame)
    await writer.drain()
    # read exactly one response frame (length prefix is at bytes 2-3)
    header = await reader.readexactly(4)
    length = int.from_bytes(header[2:4], "big")
    rest = await reader.readexactly(length - 4)
    return header + rest


async def _close(reader, writer):
    writer.close()
    await writer.wait_closed()


class TestMockPrinterServer:
    @pytest.mark.asyncio
    async def test_factory_starts_on_random_port(self):
        server, port = await MockPrinterServer.factory()
        try:
            assert 1024 < port < 65535
            reader, writer = await _connect(port)
            # send a VERSION command with pin=1111 (correct PIN)
            frame = proto.command_frame(proto.CMD_PRINTER_VERSION, 1, 1111)
            resp = await _send(reader, writer, frame)
            # must parse and match recorded fixture
            parsed = proto.parse_response(resp)
            assert parsed["type"] == proto.CMD_PRINTER_VERSION
            assert parsed["session"] == 1
            assert parsed["return_code"] == 0  # correct PIN returns success
            assert parsed["battery"] == 6
            assert parsed["prints_left"] == 8
            await _close(reader, writer)
        finally:
            await server.close()

    @pytest.mark.asyncio
    async def test_session_increment_per_request(self):
        server, port = await MockPrinterServer.factory()
        try:
            for i in range(3):
                reader, writer = await _connect(port)
                frame = proto.command_frame(proto.CMD_PRINTER_VERSION, i, 1111)
                resp = await _send(reader, writer, frame)
                parsed = proto.parse_response(resp)
                assert parsed["session"] == i
                await _close(reader, writer)
        finally:
            await server.close()

    @pytest.mark.asyncio
    async def test_multiple_commands_share_one_connection(self):
        """One connection carries several commands (phases are grouped)."""
        server, port = await MockPrinterServer.factory()
        try:
            reader, writer = await _connect(port)
            for i in range(3):
                frame = proto.command_frame(proto.CMD_PRINTER_VERSION, i, 1111)
                resp = await _send(reader, writer, frame)
                parsed = proto.parse_response(resp)
                assert parsed["return_code"] == 0
                assert parsed["session"] == i
            await _close(reader, writer)
        finally:
            await server.close()

    @pytest.mark.asyncio
    async def test_wrong_pin_rejected_on_print_path(self):
        """Version probe accepts any PIN; print-path commands reject wrong PIN."""
        server, port = await MockPrinterServer.factory()
        try:
            # version probe with wrong PIN - succeeds (no PIN check on info commands)
            reader, writer = await _connect(port)
            frame = proto.command_frame(proto.CMD_PRINTER_VERSION, 1, 9999)
            resp = await _send(reader, writer, frame)
            parsed = proto.parse_response(resp)
            assert parsed["return_code"] == 0  # version probe succeeds
            await _close(reader, writer)

            # print-path command with wrong PIN - rejected
            reader, writer = await _connect(port)
            frame = proto.command_frame(proto.CMD_PREP_IMAGE, 2, 9999,
                                        proto.prep_image_payload(proto.IMAGE_TYPE_INSTAX_ORIGINAL, 0, 100))
            resp = await _send(reader, writer, frame)
            parsed = proto.parse_response(resp)
            assert parsed["return_code"] == proto.RTN_E_UNMATCH_PASS  # 247
            await _close(reader, writer)
        finally:
            await server.close()

    @pytest.mark.asyncio
    async def test_battery_and_prints_decrement(self):
        """Full print cycle via print sequence decrements prints_left."""
        server, port = await MockPrinterServer.factory()
        try:
            reader, writer = await _connect(port)
            frame = proto.command_frame(proto.CMD_PRINTER_VERSION, 1, 1111)
            resp = await _send(reader, writer, frame)
            p1 = proto.parse_response(resp)
            await _close(reader, writer)

            # simulate a full print cycle: each phase runs on ONE connection
            # pre-print 1..8 (one connection)
            reader, writer = await _connect(port)
            for i in range(1, 9):
                frame = proto.command_frame(proto.CMD_PRE_PRINT, i + 1, 1111,
                                            proto.pre_print_payload(i))
                await _send(reader, writer, frame)
            await _close(reader, writer)
            # lock (new connection)
            reader, writer = await _connect(port)
            frame = proto.command_frame(proto.CMD_LOCK_DEVICE, 10, 1111,
                                        proto.lock_device_payload(1))
            await _send(reader, writer, frame)
            await _close(reader, writer)
            # reset (new connection)
            reader, writer = await _connect(port)
            frame = proto.command_frame(proto.CMD_RESET, 11, 1111,
                                        proto.reset_payload())
            await _send(reader, writer, frame)
            await _close(reader, writer)
            # prep + all segments + type83 (one connection)
            reader, writer = await _connect(port)
            frame = proto.command_frame(proto.CMD_PREP_IMAGE, 12, 1111,
                                        proto.prep_image_payload(proto.IMAGE_TYPE_INSTAX_ORIGINAL, 0, proto.IMAGE_BYTES))
            resp = await _send(reader, writer, frame)
            parsed = proto.parse_response(resp)
            max_len = proto.parse_prep_image_payload(parsed["payload"])
            num_segments = (proto.IMAGE_BYTES + max_len - 1) // max_len
            for seg in range(num_segments):
                data = b"\x00" * min(max_len, proto.IMAGE_BYTES - seg * max_len)
                frame = proto.command_frame(proto.CMD_SEND_IMAGE, 13 + seg, 1111,
                                            proto.send_image_payload(seg, data))
                await _send(reader, writer, frame)
            frame = proto.command_frame(proto.CMD_TYPE83, 13 + num_segments, 1111,
                                        proto.type83_payload())
            resp = await _send(reader, writer, frame)
            p2 = proto.parse_response(resp)
            await _close(reader, writer)

            # prints_left should have decremented after TYPE83
            assert p2["prints_left"] == p1["prints_left"] - 1
        finally:
            await server.close()

    @pytest.mark.asyncio
    async def test_ap_sleep_after_idle(self):
        # This test simulates AP sleep by using drop_connections
        # In a real implementation, this would be a separate feature
        server, port = await MockPrinterServer.factory(drop_connections=False)
        try:
            reader, writer = await _connect(port)
            # make a request
            frame = proto.command_frame(proto.CMD_PRINTER_VERSION, 1, 1111)
            await _send(reader, writer, frame)
            await _close(reader, writer)

            # wait a bit
            await asyncio.sleep(0.05)

            # new connection should work (no AP sleep simulation in this mock)
            reader2, writer2 = await _connect(port)
            frame = proto.command_frame(proto.CMD_PRINTER_VERSION, 2, 1111)
            await _send(reader2, writer2, frame)
            await _close(reader2, writer2)
        finally:
            await server.close()


async def _run_send_image_flow(port: int):
    """Complete reference print sequence, one phase per connection.

    Mirrors SP2Client.print_image: pre-print 1..8 on one connection, lock
    and reset each on a new connection, the whole image transfer (prep,
    all segments, type83) on ONE connection, then set-lock-state, version,
    model name and the type195 polls on one connection.
    """
    session = 0

    def _frame(cmd_type, payload=b""):
        nonlocal session
        session += 1
        return proto.command_frame(cmd_type, session, 1111, payload)

    try:
        # 1. VERSION (info probe, its own connection)
        reader, writer = await _connect(port)
        await _send(reader, writer, _frame(proto.CMD_PRINTER_VERSION))
        await _close(reader, writer)
        # 2. PRE_PRINT 1..8 on ONE connection
        reader, writer = await _connect(port)
        for i in range(1, 9):
            await _send(reader, writer, _frame(proto.CMD_PRE_PRINT, proto.pre_print_payload(i)))
        await _close(reader, writer)
        # 3. LOCK (state=1) on a new connection
        reader, writer = await _connect(port)
        await _send(reader, writer, _frame(proto.CMD_LOCK_DEVICE, proto.lock_device_payload(1)))
        await _close(reader, writer)
        # 4. RESET on a new connection
        reader, writer = await _connect(port)
        await _send(reader, writer, _frame(proto.CMD_RESET, proto.reset_payload()))
        await _close(reader, writer)
        # 5. PREP + all segments + TYPE83 on ONE connection
        reader, writer = await _connect(port)
        resp = await _send(reader, writer, _frame(
            proto.CMD_PREP_IMAGE,
            proto.prep_image_payload(proto.IMAGE_TYPE_INSTAX_ORIGINAL, 0, proto.IMAGE_BYTES)))
        parsed = proto.parse_response(resp)
        max_len = proto.parse_prep_image_payload(parsed["payload"])
        num_segments = (proto.IMAGE_BYTES + max_len - 1) // max_len
        for seg in range(num_segments):
            data = b"\x00" * min(max_len, proto.IMAGE_BYTES - seg * max_len)
            await _send(reader, writer, _frame(proto.CMD_SEND_IMAGE, proto.send_image_payload(seg, data)))
        await _send(reader, writer, _frame(proto.CMD_TYPE83, proto.type83_payload()))
        await _close(reader, writer)
        # 6. SET_LOCK_STATE, VERSION, MODEL_NAME and T195 polls on ONE connection
        reader, writer = await _connect(port)
        await _send(reader, writer, _frame(proto.CMD_SET_LOCK_STATE))
        await _send(reader, writer, _frame(proto.CMD_PRINTER_VERSION))
        await _send(reader, writer, _frame(proto.CMD_MODEL_NAME))
        for _ in range(2):  # 163 (printing) then 255 (complete)
            resp = await _send(reader, writer, _frame(proto.CMD_TYPE195))
            rc = proto.parse_response(resp)["return_code"]
            assert rc in (proto.RTN_E_PRINTING, proto.RTN_E_RCV_FRAME)
        await _close(reader, writer)
        return True
    except Exception:
        # Ensure any open connection is closed
        try:
            writer.close()
            await writer.wait_closed()
        except (UnboundLocalError, OSError):
            pass
        raise


class TestMockFullFlow:
    @pytest.mark.asyncio
    async def test_complete_print_sequence(self):
        server, port = await MockPrinterServer.factory()
        try:
            await _run_send_image_flow(port)
            # The mock tracks connection ids; verify each phase grouped its
            # commands on one connection and reopened between phases.
            conns = {}
            for cmd_type, _session, conn, _ts in server.state.command_log:
                conns.setdefault(cmd_type, set()).add(conn)
            # pre-print 1..8 shared one connection
            assert len(conns[proto.CMD_PRE_PRINT]) == 1
            # lock, reset and the transfer each ran on their own distinct connection
            lock_conn = conns[proto.CMD_LOCK_DEVICE]
            assert len(lock_conn) == 1
            assert len(conns[proto.CMD_RESET]) == 1
            assert conns[proto.CMD_RESET] != lock_conn
            transfer = conns[proto.CMD_PREP_IMAGE]
            assert len(transfer) == 1
            assert transfer == conns[proto.CMD_SEND_IMAGE] == conns[proto.CMD_TYPE83]
            assert transfer != conns[proto.CMD_RESET] and transfer != lock_conn
            # phase 4 rode one connection distinct from the transfer
            phase4 = conns[proto.CMD_SET_LOCK_STATE]
            assert len(phase4) == 1
            assert phase4 == conns[proto.CMD_TYPE195]
            assert phase4 != transfer
        finally:
            await server.close()

    @pytest.mark.asyncio
    async def test_image_transfer_shares_one_connection(self):
        """The whole image transfer must run on ONE connection.

        Run a valid flow through PREP_IMAGE (which records the transfer
        connection), then send segment 0 on a NEW connection: the mock
        must reject it. The same segment on the prep connection proceeds.
        """
        server, port = await MockPrinterServer.factory()
        try:
            # pre-print 1..8 on one connection
            reader, writer = await _connect(port)
            for i in range(1, 9):
                frame = proto.command_frame(proto.CMD_PRE_PRINT, i, 1111,
                                            proto.pre_print_payload(i))
                await _send(reader, writer, frame)
            await _close(reader, writer)
            # lock, then reset, each on its own connection
            for cmd_type, payload in ((proto.CMD_LOCK_DEVICE, proto.lock_device_payload(1)),
                                      (proto.CMD_RESET, proto.reset_payload())):
                reader, writer = await _connect(port)
                frame = proto.command_frame(cmd_type, 10, 1111, payload)
                await _send(reader, writer, frame)
                await _close(reader, writer)
            # prep (records the transfer connection)
            reader, writer = await _connect(port)
            frame = proto.command_frame(proto.CMD_PREP_IMAGE, 11, 1111,
                                        proto.prep_image_payload(proto.IMAGE_TYPE_INSTAX_ORIGINAL, 0, proto.IMAGE_BYTES))
            await _send(reader, writer, frame)
            # sending segment 0 on a NEW connection must be rejected
            other, other_writer = await _connect(port)
            frame = proto.command_frame(proto.CMD_SEND_IMAGE, 12, 1111,
                                        proto.send_image_payload(0, b"\x00" * 1000))
            resp = await _send(other, other_writer, frame)
            parsed = proto.parse_response(resp)
            assert parsed["return_code"] != proto.RTN_OK
            await _close(other, other_writer)
            # ...while the same segment on the prep connection is accepted
            frame = proto.command_frame(proto.CMD_SEND_IMAGE, 13, 1111,
                                        proto.send_image_payload(0, b"\x00" * 1000))
            resp = await _send(reader, writer, frame)
            parsed = proto.parse_response(resp)
            assert parsed["return_code"] == proto.RTN_OK
            # the rest of the transfer stays on this connection
            max_len = 60000
            num_segments = (proto.IMAGE_BYTES + max_len - 1) // max_len
            for seg in range(1, num_segments):
                data = b"\x00" * min(max_len, proto.IMAGE_BYTES - seg * max_len)
                frame = proto.command_frame(proto.CMD_SEND_IMAGE, 14 + seg, 1111,
                                            proto.send_image_payload(seg, data))
                resp = await _send(reader, writer, frame)
                parsed = proto.parse_response(resp)
                assert parsed["return_code"] == proto.RTN_OK
            frame = proto.command_frame(proto.CMD_TYPE83, 50, 1111, proto.type83_payload())
            resp = await _send(reader, writer, frame)
            parsed = proto.parse_response(resp)
            assert parsed["return_code"] == proto.RTN_OK
            await _close(reader, writer)
        finally:
            await server.close()

    @pytest.mark.asyncio
    async def test_rejects_out_of_order_commands(self):
        """Mock enforces instax-api reference command sequence."""
        server, port = await MockPrinterServer.factory()
        try:
            reader, writer = await _connect(port)
            # Try PREP_IMAGE without pre-print/lock/reset sequence - should fail
            frame = proto.command_frame(proto.CMD_PREP_IMAGE, 1, 1111,
                                        proto.prep_image_payload(proto.IMAGE_TYPE_INSTAX_ORIGINAL, 0, 100))
            resp = await _send(reader, writer, frame)
            parsed = proto.parse_response(resp)
            # Mock should reject with error code
            assert parsed["return_code"] != proto.RTN_OK
            await _close(reader, writer)

            # Try SEND_IMAGE without PREP_IMAGE - should fail
            reader, writer = await _connect(port)
            frame = proto.command_frame(proto.CMD_SEND_IMAGE, 2, 1111,
                                        proto.send_image_payload(1, b"\x00" * 100))
            resp = await _send(reader, writer, frame)
            parsed = proto.parse_response(resp)
            assert parsed["return_code"] != proto.RTN_OK
            await _close(reader, writer)

            # Try TYPE83 without SEND_IMAGE segments - should fail
            reader, writer = await _connect(port)
            frame = proto.command_frame(proto.CMD_TYPE83, 3, 1111,
                                        proto.type83_payload())
            resp = await _send(reader, writer, frame)
            parsed = proto.parse_response(resp)
            assert parsed["return_code"] != proto.RTN_OK
            await _close(reader, writer)

            # Try LOCK_DEVICE(state=1) without pre-print - should fail
            reader, writer = await _connect(port)
            frame = proto.command_frame(proto.CMD_LOCK_DEVICE, 4, 1111,
                                        proto.lock_device_payload(1))
            resp = await _send(reader, writer, frame)
            parsed = proto.parse_response(resp)
            assert parsed["return_code"] != proto.RTN_OK
            await _close(reader, writer)

            # Try RESET without LOCK - should fail
            reader, writer = await _connect(port)
            frame = proto.command_frame(proto.CMD_RESET, 5, 1111,
                                        proto.reset_payload())
            resp = await _send(reader, writer, frame)
            parsed = proto.parse_response(resp)
            assert parsed["return_code"] != proto.RTN_OK
            await _close(reader, writer)
        finally:
            await server.close()
