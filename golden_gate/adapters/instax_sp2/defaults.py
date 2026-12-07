"""Package defaults for the SP-2 adapter, read from defaults.toml.

The printer's factory PIN is a config default (AGENTS.md), so it lives in
defaults.toml, not as a literal in code. secrets.env (INSTAX_PIN) overrides it.
"""
from __future__ import annotations

import tomllib
from functools import cache
from importlib.resources import files


@cache
def load() -> dict:
    return tomllib.loads(files(__package__).joinpath("defaults.toml").read_text())


def factory_pin() -> int:
    return int(load()["pin"]["factory"])
