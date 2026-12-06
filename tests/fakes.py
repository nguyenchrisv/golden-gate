"""Fakes for core tests: an adapter and a link. No network, radios or hardware."""
from __future__ import annotations

import asyncio

from golden_gate.core.adapter import ActionSpec, Adapter, AdapterError, DeviceConfig, InputSpec


class FakePrinter(Adapter):
    """Behaves like a film printer. Knobs: connect_failures, fail_run, slow."""

    kind = "fake_printer"
    link = "wifi_ap"
    actions = {
        "print": ActionSpec(label="Print", confirm=True, inputs=(
            InputSpec("image", "upload"),
            InputSpec("copies", "int", required=False, default=1, min=1, max=3),
            InputSpec("brightness", "float", required=False, min=-1, max=1),
        )),
        "beep": ActionSpec(label="Beep", inputs=(InputSpec("text", "str", required=False),)),
    }

    def __init__(self, config: DeviceConfig):
        super().__init__(config)
        self.connected = False
        self.connects = 0
        self.connect_failures = 0
        self.fail_run: Exception | None = None
        self.slow = 0.0
        self.runs: list[tuple[str, dict]] = []
        self.prints_left = 10

    async def connect(self):
        self.connects += 1
        if self.connect_failures > 0:
            self.connect_failures -= 1
            raise AdapterError("printer did not answer")
        self.connected = True

    async def disconnect(self):
        self.connected = False

    async def status(self):
        return {"prints_remaining": self.prints_left, "battery": 80}

    async def run(self, action, inputs, progress):
        assert self.connected, "run called while not connected"
        self.runs.append((action, dict(inputs)))
        await progress(0.5, "sending")
        if self.slow:
            await asyncio.sleep(self.slow)
        if self.fail_run:
            err, self.fail_run = self.fail_run, None
            self.connected = False
            raise err
        if action == "print":
            self.prints_left -= inputs.get("copies", 1)
        await progress(1.0, "done")
        return {"ok": True, "action": action}


class FakeBle(FakePrinter):
    kind = "fake_ble"
    link = "ble"


class FakeLink:
    """Records link calls and how many devices hold the radio at once."""

    def __init__(self, fail_up: int = 0):
        self.calls: list[tuple[str, str]] = []
        self.joined: set[str] = set()
        self.max_joined = 0
        self.fail_up = fail_up

    async def up(self, device):
        self.calls.append(("up", device.id))
        if self.fail_up > 0:
            self.fail_up -= 1
            from golden_gate.links.base import LinkError
            raise LinkError(f"{device.name}: AP not found")
        self.joined.add(device.id)
        self.max_joined = max(self.max_joined, len(self.joined))
        await asyncio.sleep(0)

    async def down(self, device):
        self.calls.append(("down", device.id))
        self.joined.discard(device.id)


KINDS = {"fake_printer": FakePrinter, "fake_ble": FakeBle}


def cfg(dev_id: str, kind: str = "fake_printer", **settings) -> DeviceConfig:
    return DeviceConfig(id=dev_id, kind=kind, name=dev_id.title(), settings=settings,
                        secrets={"pin": "9999-fake"})
