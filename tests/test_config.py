import pytest

from golden_gate.core import config


def test_parse_env_handles_comments_quotes_and_export():
    env = config.parse_env("""
# comment
INSTAX_PIN=1234
export OTHER="quoted value"
SINGLE='x=y'
bad line
1BAD=no
""")
    assert env == {"INSTAX_PIN": "1234", "OTHER": "quoted value", "SINGLE": "x=y"}


def test_devices_and_secret_mapping():
    conf = config.from_dict({
        "server": {"port": 9000, "upload_dir": "/tmp/u"},
        "device": [
            {"id": "instax", "kind": "instax_sp2", "name": "Instax", "settings": {"ssid": "INSTAX-1"},
             "secrets": {"pin": "INSTAX_PIN", "wifi_password": "MISSING_VAR"}},
            {"id": "off", "kind": "instax_sp2", "enabled": False},
        ],
    }, {"INSTAX_PIN": "1234"})
    assert conf.server.port == 9000
    assert [d.id for d in conf.devices] == ["instax"]
    d = conf.devices[0]
    assert d.settings == {"ssid": "INSTAX-1"}
    assert d.secrets == {"pin": "1234"}, "missing vars are left out so adapter defaults apply"
    assert "1234" not in repr(d)


@pytest.mark.parametrize("devices, message", [
    ([{"id": "Bad Id", "kind": "k"}], "id must match"),
    ([{"id": "a"}], "kind is required"),
    ([{"id": "a", "kind": "k"}, {"id": "a", "kind": "k"}], "duplicate"),
])
def test_invalid_devices(devices, message):
    with pytest.raises(config.ConfigError, match=message):
        config.from_dict({"device": devices}, {})


def test_load_from_files_and_errors_never_show_secrets(tmp_path):
    devices = tmp_path / "devices.toml"
    secrets = tmp_path / "secrets.env"
    devices.write_text('[[device]]\nid = "p"\nkind = "fake"\n[device.secrets]\npin = "PIN"\n')
    secrets.write_text("PIN=s3cret\n")
    conf = config.load(devices, secrets)
    assert conf.devices[0].secrets == {"pin": "s3cret"}
    devices.write_text("not = [toml")
    with pytest.raises(config.ConfigError) as e:
        config.load(devices, secrets)
    assert "s3cret" not in str(e.value)
    with pytest.raises(config.ConfigError, match="not found"):
        config.load(tmp_path / "nope.toml", secrets)


def test_missing_secrets_file_is_fine(tmp_path):
    devices = tmp_path / "devices.toml"
    devices.write_text('[[device]]\nid = "p"\nkind = "fake"\n')
    assert config.load(devices, tmp_path / "absent.env").devices[0].secrets == {}
