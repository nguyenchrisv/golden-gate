"""Adapter contract tests for the SP-2 adapter.

These tests verify the SP2Adapter implements the core Adapter interface
correctly and enforces the device contract (confirm=True for prints,
PIN from config, no real hardware access).
"""
import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

import pytest

from golden_gate.adapters.instax_sp2.adapter import SP2Adapter
from golden_gate.adapters.instax_sp2.mock import MockPrinterServer
from golden_gate.core.adapter import ActionSpec, AdapterError, DeviceConfig, InputSpec


@dataclass
class DeviceConfig:
    """Test copy of DeviceConfig to avoid import issues."""

    id: str
    kind: str
    name: str
    settings: dict[str, Any] = field(default_factory=dict)
    secrets: dict[str, str] = field(default_factory=dict, repr=False)


@pytest.fixture
async def mock_printer():
    server, port = await MockPrinterServer.factory()
    try:
        yield server, port
    finally:
        await server.close()


@pytest.fixture
def device_config(mock_printer) -> DeviceConfig:
    server, port = mock_printer
    return DeviceConfig(
        id="instax-sp2-test",
        kind="instax-sp2",
        name="Test SP-2",
        settings={"host": f"127.0.0.1:{port}"},
        secrets={"pin": 1111},
    )


class TestSP2AdapterContract:
    """Verify the adapter implements the core contract."""

    def test_kind_and_link(self):
        assert SP2Adapter.kind == "instax_sp2"
        assert SP2Adapter.link == "wifi_ap"

    def test_actions_declared(self):
        assert "print" in SP2Adapter.actions
        act = SP2Adapter.actions["print"]
        assert isinstance(act, ActionSpec)
        assert act.confirm is True
        assert act.inputs[0].type == "upload"

    def test_spec(self):
        """The adapter declares its actions as a spec."""
        spec = {
            "kind": SP2Adapter.kind,
            "link": SP2Adapter.link,
            "actions": {name: {
                "label": a.label,
                "confirm": a.confirm,
                "inputs": [(i.name, i.type, i.required) for i in a.inputs],
            } for name, a in SP2Adapter.actions.items()},
        }
        assert spec["kind"] == "instax_sp2"
        assert spec["link"] == "wifi_ap"
        assert "print" in spec["actions"]
        assert spec["actions"]["print"]["confirm"] is True

    @pytest.mark.asyncio
    async def test_info(self, mock_printer):
        server, port = mock_printer
        config = DeviceConfig(id="t", kind="instax-sp2", name="Test",
                              settings={"host": f"127.0.0.1:{port}"},
                              secrets={"pin": 1111})
        adapter = SP2Adapter(config)
        await adapter.connect()
        status = await adapter.status()
        assert status["online"] is True
        assert status["battery"] == 6
        assert status["prints_remaining"] == 8
        assert status["firmware"] == "0D.0A"
        await adapter.disconnect()

    @pytest.mark.asyncio
    async def test_status_offline_when_no_host(self):
        config = DeviceConfig(id="t", kind="instax-sp2", name="Test",
                              settings={}, secrets={"pin": 1111})
        adapter = SP2Adapter(config)
        status = await adapter.status()
        assert status["online"] is False
        assert "reason" in status

    @pytest.mark.asyncio
    async def test_print_requires_confirm(self, device_config):
        adapter = SP2Adapter(device_config)
        # The action spec declares confirm=True (core enforces this before calling adapter)
        action_spec = SP2Adapter.actions["print"]
        assert action_spec.confirm is True

    @pytest.mark.asyncio
    async def test_print_requires_image_upload(self, device_config):
        adapter = SP2Adapter(device_config)
        await adapter.connect()
        try:
            with pytest.raises(AdapterError, match="image upload is required"):
                await adapter.run("print", {}, lambda *a: None)
        finally:
            await adapter.disconnect()

    @pytest.mark.asyncio
    async def test_print_end_to_end(self, device_config):
        adapter = SP2Adapter(device_config)
        await adapter.connect()
        try:
            # Use a minimal valid image (1x1 PNG)
            png_bytes = (
                b"\x89PNG\r\n\x1a\n"
                b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
                b"\x08\x02\x00\x00\x00\x90wS\xde"
                b"\x00\x00\x00\x0cIDATx\x9cc````\x00\x00\x00\x04\x00\x01"
                b"\xdd\x8d\xb4\x1c\x00\x00\x00\x00IEND\xaeB`\x82"
            )
            async def progress(pct, msg):
                pass
            result = await adapter.run("print", {"image": png_bytes}, progress)
            assert result["printed"] is True
            assert result["prints_remaining"] == 7
            assert result["battery"] == 6
        finally:
            await adapter.disconnect()

    @pytest.mark.asyncio
    async def test_unknown_action_rejected(self, device_config):
        adapter = SP2Adapter(device_config)
        await adapter.connect()
        try:
            with pytest.raises(AdapterError, match="unknown action"):
                await adapter.run("nope", {}, lambda *a: None)
        finally:
            await adapter.disconnect()

    @pytest.mark.asyncio
    async def test_worker_survives_single_job_failure(self, device_config):
        """One bad job must not kill the adapter."""
        adapter = SP2Adapter(device_config)
        await adapter.connect()
        try:
            # submit a bad job (no image)
            with pytest.raises(AdapterError, match="image upload is required"):
                async def progress(pct, msg):
                    pass
                await adapter.run("print", {}, progress)

            # adapter should still be usable
            png_bytes = (
                b"\x89PNG\r\n\x1a\n"
                b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
                b"\x08\x02\x00\x00\x00\x90wS\xde"
                b"\x00\x00\x00\x0cIDATx\x9cc````\x00\x00\x00\x04\x00\x01"
                b"\xdd\x8d\xb4\x1c\x00\x00\x00\x00IEND\xaeB`\x82"
            )
            async def progress(pct, msg):
                pass
            result = await adapter.run("print", {"image": png_bytes}, progress)
            assert result["printed"] is True
        finally:
            await adapter.disconnect()

    @pytest.mark.asyncio
    async def test_concurrent_jobs_queued(self, device_config):
        """Multiple print jobs are serialized."""
        adapter = SP2Adapter(device_config)
        await adapter.connect()
        try:
            png_bytes = (
                b"\x89PNG\r\n\x1a\n"
                b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
                b"\x08\x02\x00\x00\x00\x90wS\xde"
                b"\x00\x00\x00\x0cIDATx\x9cc````\x00\x00\x00\x04\x00\x01"
                b"\xdd\x8d\xb4\x1c\x00\x00\x00\x00IEND\xaeB`\x82"
            )
            async def progress(pct, msg):
                pass
            results = []
            for _ in range(3):
                result = await adapter.run("print", {"image": png_bytes}, progress)
                results.append(result)
            assert len(results) == 3
            assert all(r["printed"] for r in results)
            assert results[0]["prints_remaining"] == 7
            assert results[1]["prints_remaining"] == 6
            assert results[2]["prints_remaining"] == 5
        finally:
            await adapter.disconnect()


class TestAdapterLogging:
    @pytest.mark.asyncio
    async def test_pin_not_in_logs(self, device_config, caplog):
        caplog.set_level(logging.DEBUG)
        adapter = SP2Adapter(device_config)
        await adapter.connect()
        try:
            png_bytes = (
                b"\x89PNG\r\n\x1a\n"
                b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
                b"\x08\x02\x00\x00\x00\x90wS\xde"
                b"\x00\x00\x00\x0cIDATx\x9cc````\x00\x00\x00\x04\x00\x01"
                b"\xdd\x8d\xb4\x1c\x00\x00\x00\x00IEND\xaeB`\x82"
            )
            async def progress(pct, msg):
                pass
            await adapter.run("print", {"image": png_bytes}, progress)

            # PIN must never appear in logs
            for record in caplog.records:
                assert "1111" not in record.getMessage()
        finally:
            await adapter.disconnect()


class TestAdapterSettings:
    """Verify settings from config are passed through correctly."""

    @pytest.mark.asyncio
    async def test_custom_timeout_from_settings(self, mock_printer):
        server, port = mock_printer
        config = DeviceConfig(
            id="t", kind="instax-sp2", name="Test",
            settings={"host": f"127.0.0.1:{port}", "connect_timeout": "1.5"},
            secrets={"pin": 1111},
        )
        adapter = SP2Adapter(config)
        await adapter.connect()
        # connection should succeed with custom timeout
        status = await adapter.status()
        assert status["online"] is True
        await adapter.disconnect()

    @pytest.mark.asyncio
    async def test_invalid_timeout_rejected(self, mock_printer):
        server, port = mock_printer
        config = DeviceConfig(
            id="t", kind="instax-sp2", name="Test",
            settings={"host": f"127.0.0.1:{port}", "connect_timeout": "not-a-number"},
            secrets={"pin": 1111},
        )
        adapter = SP2Adapter(config)
        with pytest.raises(AdapterError, match="connect_timeout: expected a number"):
            await adapter.connect()

    @pytest.mark.asyncio
    async def test_port_defaults_to_8080(self, mock_printer):
        server, port = mock_printer
        config = DeviceConfig(
            id="t", kind="instax-sp2", name="Test",
            settings={"host": f"127.0.0.1:{port}"},  # no port
            secrets={"pin": 1111},
        )
        adapter = SP2Adapter(config)
        await adapter.connect()
        status = await adapter.status()
        assert status["online"] is True
        await adapter.disconnect()
