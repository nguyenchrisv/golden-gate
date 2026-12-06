"""Run the golden-gate service: python -m golden_gate

Config paths default to /etc/golden-gate/{devices.toml,secrets.env}; override
with GOLDEN_GATE_DEVICES / GOLDEN_GATE_SECRETS.
"""
from __future__ import annotations

import logging

from aiohttp import web

from golden_gate.core import config as cfg
from golden_gate.core.api import make_app
from golden_gate.core.jobs import JobManager
from golden_gate.core.registry import Registry
from golden_gate.core.uploads import UploadStore
from golden_gate.links.wifi_ap import WifiApLink


def build_app(conf: cfg.Config) -> web.Application:
    registry = Registry(conf.devices)
    jobs = JobManager(registry, links={"wifi_ap": WifiApLink()})
    uploads = UploadStore(conf.server.upload_dir, conf.server.max_upload_bytes)
    return make_app(registry, jobs, uploads)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    conf = cfg.load()
    web.run_app(build_app(conf), host=conf.server.host, port=conf.server.port)


if __name__ == "__main__":
    main()
