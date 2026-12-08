"""Root-side Wi-Fi helper: the only code that runs nmcli.

The service runs as the unprivileged ``golden-gate`` user and has no
NetworkManager rights of its own: NetworkManager's polkit actions cannot be
scoped to one interface or profile, so granting them would also let the
service change eth0. Instead systemd starts this module as root, once per
request, on ``golden-gate-wifi.socket`` (group ``golden-gate`` only).

A request is one JSON line, the reply is one JSON line::

    {"op": "up", "device": "instax", "ssid": "INSTAX-1234", "password": null, "timeout": 45}
    {"op": "down", "device": "instax"}
    -> {"code": 0, "out": "last line of nmcli output"}

The helper builds every nmcli argv itself, so a request can only ever touch
the profile ``golden-gate-<device>`` on wlan0, created with
``ipv4.never-default yes``, IPv6 disabled, DNS ignored and autoconnect off.
A Wi-Fi password goes to nmcli through a root-only temporary file.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from typing import Callable, Sequence

SOCKET_PATH = "/run/golden-gate-wifi/wifi.sock"
INTERFACE = "wlan0"
PROFILE_PREFIX = "golden-gate-"
MAX_REQUEST = 4096
COMMAND_TIMEOUT = 15
MIN_TIMEOUT, MAX_TIMEOUT = 5, 120

_DEVICE_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
_WPA_HEX = re.compile(r"[0-9a-fA-F]{64}")


class RequestError(ValueError):
    """The request is malformed or asks for something the helper never does."""


@dataclass(frozen=True)
class Step:
    argv: tuple[str, ...]
    timeout: float
    check: bool = True          # False: result ignored (deleting a stale profile)
    password: str | None = None  # passed to nmcli via a private passwd-file


def profile_name(device_id: str) -> str:
    return PROFILE_PREFIX + device_id


def _utf8(text: str) -> bytes:
    """JSON can carry lone surrogates (\\ud800) that no argv can: reject them here."""
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError:
        raise RequestError("text must be valid UTF-8") from None


def validate(req: object) -> dict:
    """Return a normalized request or raise RequestError."""
    if not isinstance(req, dict):
        raise RequestError("request must be a JSON object")
    op = req.get("op")
    if op not in ("up", "down"):
        raise RequestError("op must be 'up' or 'down'")
    device = req.get("device")
    if not isinstance(device, str) or not _DEVICE_ID.fullmatch(device):
        raise RequestError("device must be a short lowercase id")
    out = {"op": op, "device": device}
    if op == "down":
        return out
    ssid = req.get("ssid")
    if not isinstance(ssid, str) or not 1 <= len(_utf8(ssid)) <= 32 \
            or any(ord(c) < 32 or ord(c) == 127 for c in ssid):
        raise RequestError("ssid must be 1-32 bytes of UTF-8 without control characters")
    password = req.get("password")
    if password is not None:
        ok_passphrase = isinstance(password, str) and 8 <= len(password) <= 63 \
            and all(32 <= ord(c) < 127 for c in password)
        if not (ok_passphrase or (isinstance(password, str) and _WPA_HEX.fullmatch(password))):
            raise RequestError("password must be a WPA passphrase (8-63 printable ASCII) or 64 hex digits")
    timeout = req.get("timeout", 45)
    if not isinstance(timeout, int) or isinstance(timeout, bool) \
            or not MIN_TIMEOUT <= timeout <= MAX_TIMEOUT:
        raise RequestError(f"timeout must be an integer {MIN_TIMEOUT}-{MAX_TIMEOUT}")
    out.update(ssid=ssid, password=password, timeout=timeout)
    return out


def plan(req: dict) -> list[Step]:
    """The nmcli steps for a validated request. Pure: no side effects."""
    if req.get("op") not in ("up", "down") or not _DEVICE_ID.fullmatch(str(req.get("device", ""))):
        raise RequestError("plan() needs a request that passed validate()")
    name = profile_name(req["device"])
    if req["op"] == "down":
        return [Step(("nmcli", "connection", "down", "id", name), COMMAND_TIMEOUT)]
    add = ["nmcli", "connection", "add", "type", "wifi", "con-name", name,
           "ifname", INTERFACE, "ssid", req["ssid"], "connection.autoconnect", "no",
           "ipv4.method", "auto", "ipv4.never-default", "yes", "ipv4.ignore-auto-dns", "yes",
           "ipv6.method", "disabled"]
    if req["password"]:
        add += ["wifi-sec.key-mgmt", "wpa-psk"]
    timeout = req["timeout"]
    return [
        Step(("nmcli", "connection", "delete", "id", name), COMMAND_TIMEOUT, check=False),
        Step(tuple(add), COMMAND_TIMEOUT),
        Step(("nmcli", "--wait", str(timeout), "connection", "up", "id", name), timeout + 10,
             password=req["password"]),
    ]


Runner = Callable[[Sequence[str], float], tuple[int, str]]


def run_nmcli(argv: Sequence[str], timeout: float) -> tuple[int, str]:
    try:
        done = subprocess.run(list(argv), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              stdin=subprocess.DEVNULL, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return 124, f"nmcli {' '.join(argv[1:3])} timed out after {timeout:g} s"
    return done.returncode, done.stdout.decode(errors="replace")


def execute(steps: list[Step], runner: Runner = run_nmcli) -> tuple[int, str]:
    code, out = 0, ""
    for step in steps:
        if step.password is None:
            code, out = runner(step.argv, step.timeout)
        else:
            with tempfile.TemporaryDirectory(prefix="gg-wifi-") as tmp:   # 0700, root
                path = os.path.join(tmp, "passwd")
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w") as f:
                    f.write(f"802-11-wireless-security.psk:{step.password}\n")
                code, out = runner((*step.argv, "passwd-file", path), step.timeout)
        if step.check and code != 0:
            return code, out
    return code, out


def tail(out: str) -> str:
    lines = [line for line in out.strip().splitlines() if line.strip()]
    return lines[-1][:200] if lines else ""


def handle(raw: bytes, runner: Runner = run_nmcli) -> dict:
    """One request line in, one reply object out. Never raises."""
    if len(raw) > MAX_REQUEST:
        return {"code": 2, "out": "request too large"}
    try:
        req = validate(json.loads(raw.decode()))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {"code": 2, "out": "request is not JSON"}
    except RequestError as exc:
        return {"code": 2, "out": str(exc)}
    try:
        code, out = execute(plan(req), runner)
    except Exception as exc:   # never die without a reply (Dinesh, #16)
        return {"code": 1, "out": f"helper error: {type(exc).__name__}"}
    return {"code": code, "out": tail(out)}


def main() -> None:
    # systemd (Accept=yes, StandardInput=socket) hands us the connection as stdin/stdout
    raw = sys.stdin.buffer.readline(MAX_REQUEST + 1)
    reply = handle(raw)
    sys.stdout.write(json.dumps(reply) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
