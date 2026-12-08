"""Join and leave a device's Wi-Fi AP on wlan0.

Safety (docs/ARCHITECTURE.md): the device network must never become a route to
anywhere. The service has no NetworkManager rights itself. It asks the root
helper (golden_gate.links.nm_helper, on golden-gate-wifi.socket) to bring
the profile ``golden-gate-<device id>`` up or down; the helper builds the
nmcli commands itself, always on wlan0 with ``ipv4.never-default yes``,
IPv6 disabled, DNS ignored and autoconnect off. A Wi-Fi password travels
over that socket and reaches nmcli through a root-only file, never argv.

Settings (devices.toml ``[device.settings]``): ``ssid`` (required),
``interface`` (only ``wlan0`` is accepted). Secret: ``wifi_password``
(optional; the Instax SP-2 AP is open, its PIN is a protocol-level secret the
adapter uses).
"""
from __future__ import annotations

import asyncio
import json
from typing import Awaitable, Callable

from golden_gate.core.adapter import DeviceConfig
from golden_gate.links import nm_helper
from golden_gate.links.base import LinkError

# request(dict) -> reply dict {"code": int, "out": str}
Requester = Callable[[dict], Awaitable[dict]]


async def socket_request(req: dict, path: str = nm_helper.SOCKET_PATH) -> dict:
    """Send one request to the root helper and read its one-line reply."""
    try:
        reader, writer = await asyncio.open_unix_connection(path)
    except OSError as exc:
        return {"code": 3, "out": f"Wi-Fi helper unavailable ({exc.strerror or exc})"}
    try:
        writer.write(json.dumps(req).encode() + b"\n")
        await writer.drain()
        line = await reader.readline()
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass
    try:
        reply = json.loads(line)
        return {"code": int(reply["code"]), "out": str(reply.get("out", ""))}
    except (ValueError, KeyError, TypeError):
        return {"code": 3, "out": "Wi-Fi helper sent no valid reply"}


def profile_name(device: DeviceConfig) -> str:
    return nm_helper.profile_name(device.id)


class WifiApLink:
    """Every helper call has a wall-clock limit: a hung NetworkManager must not hold
    the wlan0 lock (and so every Wi-Fi device) forever (Monica, PR #9). The helper
    enforces the same limits on its nmcli calls."""

    def __init__(self, requester: Requester = socket_request, timeout: int = 45,
                 command_timeout: float = nm_helper.COMMAND_TIMEOUT, slack: float = 15):
        self.requester = requester
        self.timeout = timeout                  # activation (`nmcli --wait`), sent to the helper
        self.command_timeout = command_timeout  # each other nmcli call in the helper
        self.slack = slack                      # helper start-up and reply overhead

    async def request(self, req: dict, limit: float) -> dict:
        try:
            return await asyncio.wait_for(self.requester(req), limit)
        except TimeoutError:
            return {"code": 124, "out": f"Wi-Fi {req['op']} timed out after {limit:g} s"}

    async def up(self, device: DeviceConfig) -> None:
        ssid = device.settings.get("ssid")
        if not ssid:
            raise LinkError(f"{device.name}: no ssid configured")
        iface = str(device.settings.get("interface", nm_helper.INTERFACE))
        if iface != nm_helper.INTERFACE:
            raise LinkError(f"{device.name}: only {nm_helper.INTERFACE} is supported, not {iface}")
        req = {"op": "up", "device": device.id, "ssid": str(ssid),
               "password": device.secrets.get("wifi_password") or None, "timeout": self.timeout}
        # delete + add + activate inside the helper: bound by all three of its limits
        reply = await self.request(req, self.timeout + 2 * self.command_timeout + self.slack)
        if reply["code"] != 0:
            raise LinkError(f"{device.name}: could not join {ssid} ({reply['out'] or 'no output'})")

    async def down(self, device: DeviceConfig) -> None:
        await self.request({"op": "down", "device": device.id}, self.command_timeout + self.slack)
