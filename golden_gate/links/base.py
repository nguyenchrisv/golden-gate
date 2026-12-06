"""Links bring up the radio path to a device before its adapter connects.

A ``wifi_ap`` link joins the device's access point on wlan0; a ``ble`` link has
nothing to bring up (the adapter talks to BlueZ itself). Core arbitrates: wlan0
can join one AP at a time, so Wi-Fi-AP devices take turns on it.
"""
from __future__ import annotations

from typing import Protocol

from golden_gate.core.adapter import DeviceConfig


class LinkError(Exception):
    """The link could not be brought up. Safe to show in the UI (no secrets)."""


class Link(Protocol):
    async def up(self, device: DeviceConfig) -> None: ...
    async def down(self, device: DeviceConfig) -> None: ...


class NullLink:
    """For links with nothing to bring up (BLE: the adapter owns the connection)."""

    async def up(self, device: DeviceConfig) -> None:
        return None

    async def down(self, device: DeviceConfig) -> None:
        return None
