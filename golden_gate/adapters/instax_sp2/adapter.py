"""Instax SHARE SP-2 printer adapter.

Implements the golden-gate device contract for the SP-2 over its Wi-Fi
AP (link "wifi_ap"; the core brings wlan0 up and retries connect with
backoff, which also covers the AP sleeping when the printer is idle).

Contract notes:
- ``print`` is the only action and is confirm=True: every print uses one
  sheet of film, so the UI must ask before running it.
- The device PIN comes from ``config.secrets["pin"]`` (INSTAX_PIN in
  secrets.env), falling back to the printer's factory default held in
  this package's defaults.toml -- never a literal in code.
- ``status()`` is read-only info probing, never raises when the printer
  is unreachable, and never consumes film.
- The PIN is never logged and never appears in error messages.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from golden_gate.adapters.instax_sp2.client import SP2Client
from golden_gate.adapters.instax_sp2.image import ImagePrepError, encode_instax_image
from golden_gate.adapters.instax_sp2.defaults import factory_pin
from golden_gate.core.adapter import ActionSpec, Adapter, AdapterError, InputSpec, Progress

log = logging.getLogger(__name__)


class SP2Adapter(Adapter):
    kind = "instax_sp2"
    link = "wifi_ap"
    actions = {
        "print": ActionSpec(
            label="Print",
            inputs=(InputSpec("image", "upload",
                              help="Photo to print on instax film"),),
            confirm=True,  # uses one sheet of film per run -- always ask first
            help="Print one photo. Uses one sheet of instax film.",
        ),
    }

    def __init__(self, config):
        super().__init__(config)
        self._client: SP2Client | None = None

    # -- settings -----------------------------------------------------------

    def _setting(self, name: str, default: float, *, minimum: float) -> float:
        raw = self.config.settings.get(name, default)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            raise AdapterError(f"setting {name}: expected a number, got {raw!r}") from None
        if value < minimum:
            raise AdapterError(f"setting {name}: must be >= {minimum}")
        return value

    def _host_port(self) -> tuple[str, int]:
        host = str(self.config.settings.get("host", "")).strip()
        if not host:
            raise AdapterError(
                f"device {self.config.id}: no host configured (set host in devices.toml)")
        # Allow host:port in the host setting, otherwise use port setting
        if ":" in host:
            host_part, port_part = host.rsplit(":", 1)
            try:
                port = int(port_part)
            except ValueError:
                raise AdapterError(f"invalid port in host: {host!r}")
            return host_part, port
        port = int(self._setting("port", 8080, minimum=1))
        return host, port

    def _pin(self) -> int:
        raw = str(self.config.secrets.get("pin") or factory_pin()).strip()
        if not raw.isdigit() or not 0 <= int(raw) <= 0xFFFF:
            raise AdapterError("pin: set INSTAX_PIN in secrets.env (digits, 0-65535)")
        return int(raw)

    def _make_client(self, *, short_lived: bool = False) -> SP2Client:
        if short_lived or self._client is None:
            return SP2Client(
                *self._host_port(), self._pin(),
                connect_timeout=self._setting("connect_timeout", 2.0 if short_lived else 5.0,
                                              minimum=0.1),
                io_timeout=self._setting("io_timeout", 2.0 if short_lived else 5.0, minimum=0.1),
                phase_delay=self._setting("phase_delay", 1.0, minimum=0.0),
                poll_interval=self._setting("poll_interval", 1.0, minimum=0.01),
                print_timeout=self._setting("print_timeout", 90.0, minimum=1.0),
            )
        return self._client

    # -- contract -----------------------------------------------------------

    async def connect(self) -> None:
        """Verify the printer answers (info probe). The core retries with backoff.

        Fails with AdapterError if the PIN is rejected (RC=247).
        """
        await self.disconnect()
        client = self._make_client()
        await client.connect()  # Fails on PIN mismatch (RTN_E_UNMATCH_PASS)
        self._client = client

    async def disconnect(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            await client.close()

    async def status(self) -> dict[str, Any]:
        """Read-only probe. Offline is reported, never raised.

        Uses one short-lived connection so a sleeping AP is a fast, clean
        offline answer instead of an error on the status job.
        """
        try:
            version = await self._make_client(short_lived=True).get_version()
        except AdapterError as exc:
            return {"online": False, "reason": str(exc)}
        rc = version["return_code"]
        pin_ok = rc == 0
        pin_reason = "pin rejected" if rc == 247 else None
        return {
            "online": True,
            "battery": version["battery"],
            "prints_remaining": version["prints_left"],
            "firmware": version["firmware"],
            "return_code": version["return_code"],
            "pin_ok": pin_ok,
            "pin_reason": pin_reason,
        }

    async def run(self, action: str, inputs: dict[str, Any], progress: Progress) -> dict[str, Any]:
        if action != "print":
            raise AdapterError(f"unknown action {action!r}")
        image = inputs.get("image")
        if image is None:
            raise AdapterError("print: an image upload is required")
        try:
            if isinstance(image, (bytes, bytearray)):
                data = bytes(image)
            else:
                path = str(image)
                if not path:
                    raise AdapterError("print: an image upload is required")
                data = await asyncio.to_thread(_read_file, path)
        except OSError as exc:
            raise AdapterError(f"print: cannot read image ({exc.strerror or exc})") from exc
        await progress(0.02, "preparing image")
        try:
            payload = await asyncio.to_thread(encode_instax_image, data)
        except ImagePrepError as exc:
            raise AdapterError(f"print: {exc}") from exc
        await progress(0.05, "image ready")
        client = self._make_client()
        result = await client.print_image(payload, progress)
        log.info("device %s printed one photo (%s sheets left)",
                 self.config.id, result["prints_left"])
        return {"printed": True,
                "prints_remaining": result["prints_left"],
                "battery": result["battery"]}


def _read_file(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()
