"""Static checks on deploy/: templates parse, secrets stay empty, the unit is hardened."""
import configparser
import re
import tomllib
from pathlib import Path

from golden_gate.core import config

DEPLOY = Path(__file__).resolve().parent.parent / "deploy"


def test_example_devices_toml_loads_and_has_no_secrets():
    data = tomllib.loads((DEPLOY / "devices.example.toml").read_text())
    conf = config.from_dict(data, {})
    assert conf.server.port == 8080
    assert conf.server.host == "10.0.0.24", "eth0 only: never listen on a device network"
    assert str(conf.server.upload_dir) == "/var/lib/golden-gate/uploads"
    assert conf.devices == [], "no device enabled until its adapter ships"


def test_secrets_template_has_no_values():
    env = config.parse_env((DEPLOY / "secrets.env.example").read_text())
    assert env == {}


def test_unit_runs_unprivileged_and_hardened():
    unit = configparser.ConfigParser(strict=False, interpolation=None)
    unit.optionxform = str
    unit.read_string((DEPLOY / "golden-gate.service").read_text())
    svc = unit["Service"]
    assert svc["User"] == "golden-gate"
    assert svc["ExecStart"] == "/opt/golden-gate/venv/bin/python -m golden_gate"
    for key in ("NoNewPrivileges", "ProtectSystem", "PrivateTmp", "ProtectHome"):
        assert key in svc
    assert svc["ReadWritePaths"] == "/var/lib/golden-gate"


def test_setup_never_overwrites_config_and_is_strict():
    sh = (DEPLOY / "setup.sh").read_text()
    assert "set -euo pipefail" in sh
    for name in ("devices.toml", "secrets.env"):
        assert re.search(rf"\[\[ -e \$CONF/{re.escape(name)} \]\] \|\|", sh), f"{name} is only created if absent"
    assert "0640" in sh


def test_polkit_rule_is_scoped_to_the_service_user():
    rule = (DEPLOY / "50-golden-gate-nm.rules").read_text()
    assert 'subject.user !== "golden-gate"' in rule
    assert "NOT_HANDLED" in rule
    assert "org.freedesktop.NetworkManager.settings.modify.system" in rule
    assert "wifi.share" not in rule, "joining an AP needs no hotspot-sharing rights"
