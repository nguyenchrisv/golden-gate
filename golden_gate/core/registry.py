"""Device registry: one Device per enabled devices.toml entry, built from its adapter.

Adapters are found by kind: the package ``golden_gate.adapters.<kind>`` must
expose ``ADAPTER`` (the Adapter subclass). Tests pass their own kind map.
"""
from __future__ import annotations

import importlib
import time
from dataclasses import dataclass, field
from typing import Any

from golden_gate.core.adapter import Adapter, DeviceConfig, DeviceState


def load_adapter_class(kind: str) -> type[Adapter]:
    if not kind.replace("_", "").isalnum():
        raise LookupError(f"invalid adapter kind: {kind!r}")
    try:
        module = importlib.import_module(f"golden_gate.adapters.{kind}")
    except ModuleNotFoundError as e:
        raise LookupError(f"no adapter for kind {kind!r}") from e
    cls = getattr(module, "ADAPTER", None)
    if not (isinstance(cls, type) and issubclass(cls, Adapter)):
        raise LookupError(f"golden_gate.adapters.{kind} has no ADAPTER class")
    return cls


@dataclass
class Device:
    config: DeviceConfig
    adapter: Adapter
    state: DeviceState = DeviceState.OFFLINE
    connected: bool = False
    last_error: str | None = None
    status: dict[str, Any] = field(default_factory=dict)
    status_at: float | None = None

    @property
    def id(self) -> str:
        return self.config.id

    def set_status(self, status: dict[str, Any]) -> None:
        self.status = status
        self.status_at = time.time()

    def summary(self) -> dict[str, Any]:
        """Public view for the API. Never includes settings or secrets."""
        a = self.adapter
        return {
            "id": self.id,
            "name": self.config.name,
            "kind": self.config.kind,
            "link": a.link,
            "state": self.state.value,
            "last_error": self.last_error,
            "actions": {
                name: {
                    "label": spec.label,
                    "confirm": spec.confirm,
                    "help": spec.help,
                    "inputs": [
                        {"name": i.name, "type": i.type, "required": i.required, "default": i.default,
                         "min": i.min, "max": i.max, "help": i.help}
                        for i in spec.inputs
                    ],
                }
                for name, spec in a.actions.items()
            },
        }

    def detail(self) -> dict[str, Any]:
        return {**self.summary(), "status": self.status, "status_at": self.status_at}


class Registry:
    def __init__(self, devices: list[DeviceConfig], kinds: dict[str, type[Adapter]] | None = None):
        self.devices: dict[str, Device] = {}
        for cfg in devices:
            cls = kinds[cfg.kind] if kinds and cfg.kind in kinds else load_adapter_class(cfg.kind)
            self.devices[cfg.id] = Device(config=cfg, adapter=cls(cfg))

    def get(self, device_id: str) -> Device | None:
        return self.devices.get(device_id)

    def __iter__(self):
        return iter(self.devices.values())
