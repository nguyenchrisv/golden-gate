import asyncio
import os

import pytest

from golden_gate.core.adapter import DeviceConfig
from golden_gate.links.base import LinkError
from golden_gate.links.wifi_ap import WifiApLink


class FakeRunner:
    """Stands in for nmcli: records argv, captures passwd-file contents while they exist."""

    def __init__(self, fail_on: str | None = None):
        self.calls: list[list[str]] = []
        self.passwd_files: dict[str, str] = {}
        self.fail_on = fail_on

    async def __call__(self, argv):
        argv = list(argv)
        self.calls.append(argv)
        if "passwd-file" in argv:
            path = argv[argv.index("passwd-file") + 1]
            st = os.stat(path)
            assert st.st_mode & 0o077 == 0, "password file must be private"
            self.passwd_files[path] = open(path).read()
        if self.fail_on and self.fail_on in argv:
            return 4, "Error: Connection activation failed: No network with SSID found."
        return 0, ""


def dev(**secrets):
    return DeviceConfig(id="instax", kind="instax_sp2", name="Instax",
                        settings={"ssid": "INSTAX-12345678"}, secrets=secrets)


async def test_profile_never_gets_a_default_route():
    run = FakeRunner()
    await WifiApLink(run).up(dev())
    add = next(c for c in run.calls if c[:3] == ["nmcli", "connection", "add"])
    pairs = dict(zip(add[3::2], add[4::2]))
    assert pairs["ipv4.never-default"] == "yes"
    assert pairs["ipv6.method"] == "disabled"
    assert pairs["ipv4.ignore-auto-dns"] == "yes"
    assert pairs["connection.autoconnect"] == "no"
    assert pairs["ifname"] == "wlan0"
    assert pairs["ssid"] == "INSTAX-12345678"
    assert any(c[:2] == ["nmcli", "--wait"] and "up" in c for c in run.calls)


async def test_password_goes_through_a_private_file_not_argv():
    run = FakeRunner()
    await WifiApLink(run).up(dev(wifi_password="hunter22"))
    assert not any("hunter22" in " ".join(c) for c in run.calls)
    (path, content), = run.passwd_files.items()
    assert content == "802-11-wireless-security.psk:hunter22\n"
    assert not os.path.exists(path), "temp file removed after use"


async def test_failures_raise_link_error_without_secrets():
    run = FakeRunner(fail_on="up")
    with pytest.raises(LinkError) as e:
        await WifiApLink(run).up(dev(wifi_password="hunter22"))
    assert "No network with SSID found" in str(e.value)
    assert "hunter22" not in str(e.value)


async def test_missing_ssid_and_down():
    run = FakeRunner()
    with pytest.raises(LinkError, match="no ssid"):
        await WifiApLink(run).up(DeviceConfig(id="x", kind="k", name="X"))
    await WifiApLink(run).down(dev())
    assert run.calls[-1] == ["nmcli", "connection", "down", "id", "golden-gate-instax"]


async def test_hung_nmcli_times_out_instead_of_holding_the_radio():
    async def hang(argv):
        await asyncio.sleep(3600)

    link = WifiApLink(hang, timeout=0.05, command_timeout=0.05)
    with pytest.raises(LinkError, match="timed out"):
        await asyncio.wait_for(link.up(dev()), 2)
    await asyncio.wait_for(link.down(dev()), 2)   # best effort, returns instead of hanging
