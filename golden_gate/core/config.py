"""Configuration: devices.toml plus secrets.env.

devices.toml (default /etc/golden-gate/devices.toml)::

    [server]
    host = "0.0.0.0"
    port = 8080
    upload_dir = "/var/lib/golden-gate/uploads"

    [[device]]
    id = "instax"
    kind = "instax_sp2"
    name = "Instax SP-2"
    enabled = true
    [device.settings]
    ssid = "INSTAX-12345678"
    [device.secrets]          # secret name -> variable in secrets.env
    pin = "INSTAX_PIN"

secrets.env (default /etc/golden-gate/secrets.env, root:chris 0640) holds
``KEY=value`` lines. Secret values are attached to DeviceConfig.secrets and are
never logged or returned by the API. A missing secret falls back to the
adapter's own default (for example the Instax default PIN), so it is left out.
"""
from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from golden_gate.core.adapter import DeviceConfig

DEFAULT_DEVICES = Path("/etc/golden-gate/devices.toml")
DEFAULT_SECRETS = Path("/etc/golden-gate/secrets.env")
_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


class ConfigError(Exception):
    """Invalid configuration. Messages never include secret values."""


@dataclass
class ServerConfig:
    host: str = "0.0.0.0"
    port: int = 8080
    upload_dir: Path = Path("/var/lib/golden-gate/uploads")
    max_upload_bytes: int = 10 * 1024 * 1024


@dataclass
class Config:
    server: ServerConfig = field(default_factory=ServerConfig)
    devices: list[DeviceConfig] = field(default_factory=list)


def parse_env(text: str) -> dict[str, str]:
    """Parse KEY=value lines (comments, blank lines, optional quotes, `export `)."""
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        out[key] = value
    return out


def load(devices_path: Path | None = None, secrets_path: Path | None = None) -> Config:
    devices_path = Path(devices_path or os.environ.get("GOLDEN_GATE_DEVICES", DEFAULT_DEVICES))
    secrets_path = Path(secrets_path or os.environ.get("GOLDEN_GATE_SECRETS", DEFAULT_SECRETS))
    try:
        data = tomllib.loads(devices_path.read_text())
    except FileNotFoundError as e:
        raise ConfigError(f"devices file not found: {devices_path}") from e
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"devices file is not valid TOML: {e}") from e
    env = parse_env(secrets_path.read_text()) if secrets_path.exists() else {}
    return from_dict(data, env)


def from_dict(data: dict, env: dict[str, str]) -> Config:
    srv = data.get("server", {})
    server = ServerConfig(
        host=str(srv.get("host", ServerConfig.host)),
        port=int(srv.get("port", ServerConfig.port)),
        upload_dir=Path(srv.get("upload_dir", ServerConfig.upload_dir)),
        max_upload_bytes=int(srv.get("max_upload_bytes", ServerConfig.max_upload_bytes)),
    )
    devices: list[DeviceConfig] = []
    seen: set[str] = set()
    for i, d in enumerate(data.get("device", [])):
        if not d.get("enabled", True):
            continue
        dev_id, kind = d.get("id"), d.get("kind")
        if not isinstance(dev_id, str) or not _ID.match(dev_id):
            raise ConfigError(f"device #{i + 1}: id must match {_ID.pattern}")
        if not isinstance(kind, str) or not kind:
            raise ConfigError(f"device {dev_id}: kind is required")
        if dev_id in seen:
            raise ConfigError(f"device {dev_id}: duplicate id")
        seen.add(dev_id)
        secrets = {}
        for name, var in (d.get("secrets") or {}).items():
            if var in env:
                secrets[name] = env[var]
        devices.append(DeviceConfig(id=dev_id, kind=kind, name=str(d.get("name", dev_id)),
                                    settings=dict(d.get("settings") or {}), secrets=secrets))
    return Config(server=server, devices=devices)
