"""Join and leave a device's Wi-Fi AP on wlan0 with NetworkManager (nmcli).

Safety (docs/ARCHITECTURE.md): the device network must never become a route to
anywhere. Every profile is created with ``ipv4.never-default yes``, IPv6
disabled, DNS ignored and autoconnect off, and is bound to wlan0. A Wi-Fi
password, if the device has one, is passed to nmcli through a private temporary
file, never on the command line (argv is visible to every user via ps).

Settings (devices.toml ``[device.settings]``): ``ssid`` (required),
``interface`` (default wlan0). Secret: ``wifi_password`` (optional; the Instax
SP-2 AP is open, its PIN is a protocol-level secret the adapter uses).
"""
from __future__ import annotations

import asyncio
import os
import tempfile
from typing import Awaitable, Callable, Sequence

from golden_gate.core.adapter import DeviceConfig
from golden_gate.links.base import LinkError

# run(argv) -> (returncode, combined output)
Runner = Callable[[Sequence[str]], Awaitable[tuple[int, str]]]


async def run_command(argv: Sequence[str]) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await proc.communicate()
    except asyncio.CancelledError:   # timed out or shutting down: don't leave nmcli behind
        proc.kill()
        await proc.wait()
        raise
    return proc.returncode or 0, out.decode(errors="replace")


def profile_name(device: DeviceConfig) -> str:
    return f"golden-gate-{device.id}"


class WifiApLink:
    """Every nmcli call has a wall-clock limit: a hung NetworkManager must not hold
    the wlan0 lock (and so every Wi-Fi device) forever (Monica, PR #9)."""

    def __init__(self, runner: Runner = run_command, timeout: float = 45, command_timeout: float = 15):
        self.runner = runner
        self.timeout = timeout                  # activation (`nmcli --wait`)
        self.command_timeout = command_timeout  # every other nmcli call

    async def run(self, argv: Sequence[str], limit: float | None = None) -> tuple[int, str]:
        limit = self.command_timeout if limit is None else limit
        try:
            return await asyncio.wait_for(self.runner(argv), limit)
        except TimeoutError:
            return 124, f"nmcli {' '.join(argv[1:3])} timed out after {limit:g} s"

    async def up(self, device: DeviceConfig) -> None:
        ssid = device.settings.get("ssid")
        if not ssid:
            raise LinkError(f"{device.name}: no ssid configured")
        iface = str(device.settings.get("interface", "wlan0"))
        name = profile_name(device)
        await self.run(["nmcli", "connection", "delete", "id", name])   # stale profile, ignore result
        add = ["nmcli", "connection", "add", "type", "wifi", "con-name", name, "ifname", iface,
               "ssid", str(ssid), "connection.autoconnect", "no",
               "ipv4.method", "auto", "ipv4.never-default", "yes", "ipv4.ignore-auto-dns", "yes",
               "ipv6.method", "disabled"]
        password = device.secrets.get("wifi_password")
        if password:
            add += ["wifi-sec.key-mgmt", "wpa-psk"]
        code, out = await self.run(add)
        if code != 0:
            raise LinkError(f"{device.name}: could not create the Wi-Fi profile ({_tail(out)})")
        await self._activate(device, name, password)

    async def _activate(self, device: DeviceConfig, name: str, password: str | None) -> None:
        argv = ["nmcli", "--wait", str(int(self.timeout)), "connection", "up", "id", name]
        if not password:
            code, out = await self.run(argv, self.timeout + 10)
        else:
            with tempfile.TemporaryDirectory(prefix="gg-") as tmp:
                path = os.path.join(tmp, "passwd")
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w") as f:
                    f.write(f"802-11-wireless-security.psk:{password}\n")
                code, out = await self.run(argv + ["passwd-file", path], self.timeout + 10)
        if code != 0:
            raise LinkError(f"{device.name}: could not join {device.settings.get('ssid')} ({_tail(out)})")

    async def down(self, device: DeviceConfig) -> None:
        await self.run(["nmcli", "connection", "down", "id", profile_name(device)])


def _tail(out: str) -> str:
    lines = [l for l in out.strip().splitlines() if l.strip()]
    return lines[-1][:200] if lines else "no output"
