"""The root Wi-Fi helper: what it accepts, and the nmcli it would run."""
import json
import os

import pytest

from golden_gate.links import nm_helper as h

UP = {"op": "up", "device": "instax", "ssid": "INSTAX-12345678", "password": None, "timeout": 45}


class Recorder:
    """Stands in for nmcli: records argv, checks the passwd-file while it exists."""

    def __init__(self, fail_on: str | None = None):
        self.calls: list[list[str]] = []
        self.passwd = None
        self.fail_on = fail_on

    def __call__(self, argv, timeout):
        argv = list(argv)
        self.calls.append(argv)
        if "passwd-file" in argv:
            path = argv[argv.index("passwd-file") + 1]
            assert os.stat(path).st_mode & 0o077 == 0, "password file must be private"
            self.passwd = (path, open(path).read())
        if self.fail_on and self.fail_on in argv:
            return 4, "Error: Connection activation failed: No network with SSID found."
        return 0, ""


def test_up_profile_is_wlan0_and_never_a_route():
    steps = h.plan(h.validate(UP))
    add = next(s.argv for s in steps if s.argv[:3] == ("nmcli", "connection", "add"))
    pairs = dict(zip(add[3::2], add[4::2]))
    assert pairs["con-name"] == "golden-gate-instax"
    assert pairs["ifname"] == "wlan0"
    assert pairs["ipv4.never-default"] == "yes"
    assert pairs["ipv6.method"] == "disabled"
    assert pairs["ipv4.ignore-auto-dns"] == "yes"
    assert pairs["connection.autoconnect"] == "no"
    assert pairs["ssid"] == "INSTAX-12345678"


def test_every_step_targets_only_our_profile():
    for req in (UP, {"op": "down", "device": "instax"}):
        for step in h.plan(h.validate(req)):
            assert "golden-gate-instax" in step.argv
            assert not {"modify", "eth0", "netplan-eth0"} & set(step.argv)


@pytest.mark.parametrize("bad", [
    {"op": "modify", "device": "instax"},
    {"op": "delete", "device": "instax", "ssid": "x"},             # valid but for the op
    {"op": "UP", "device": "instax", "ssid": "x"},
    {"op": "down", "device": "netplan.eth0"},
    {"op": "down", "device": "x" * 41},
    {"op": "up", "device": "../eth0", "ssid": "x"},
    {"op": "down", "device": "Instax"},
    {"op": "down", "device": "netplan-eth0 ; true"},
    {"op": "down", "device": ""},
    {"op": "up", "device": "instax"},                                # no ssid
    {"op": "up", "device": "instax", "ssid": "a" * 33},
    {"op": "up", "device": "instax", "ssid": "bad\nssid"},
    {"op": "up", "device": "instax", "ssid": "x", "password": "short"},
    {"op": "up", "device": "instax", "ssid": "x", "password": "naïve-password"},
    {"op": "up", "device": "instax", "ssid": "x", "timeout": 3600},
    {"op": "up", "device": "instax", "ssid": "x", "timeout": True},
    ["op", "up"],
])
def test_rejects_anything_outside_the_two_operations(bad):
    with pytest.raises(h.RequestError):
        h.validate(bad)


def test_extra_fields_are_dropped_not_obeyed():
    req = h.validate(dict(UP, ifname="eth0", argv=["nmcli", "con", "delete", "netplan-eth0"]))
    assert set(req) == {"op", "device", "ssid", "password", "timeout"}


def test_password_goes_through_a_private_file_not_argv():
    nmcli = Recorder()
    code, _ = h.execute(h.plan(h.validate(dict(UP, password="hunter22"))), nmcli)
    assert code == 0
    assert not any("hunter22" in " ".join(c) for c in nmcli.calls)
    path, content = nmcli.passwd
    assert content == "802-11-wireless-security.psk:hunter22\n"
    assert not os.path.exists(path), "temp file removed after use"
    add = next(c for c in nmcli.calls if c[:3] == ["nmcli", "connection", "add"])
    assert add[-2:] == ["wifi-sec.key-mgmt", "wpa-psk"]


def test_stale_profile_delete_failure_is_ignored_but_add_failure_stops():
    calls = []

    def nmcli(argv, timeout):
        calls.append(list(argv))
        return (10, "not found") if "delete" in argv else (4, "add failed") if "add" in argv else (0, "")

    code, out = h.execute(h.plan(h.validate(UP)), nmcli)
    assert (code, out) == (4, "add failed")
    assert not any("up" in c for c in calls), "never activates a profile it failed to create"


def test_handle_replies_one_line_and_never_raises():
    nmcli = Recorder(fail_on="up")
    reply = h.handle(json.dumps(dict(UP, password="hunter22")).encode(), nmcli)
    assert reply["code"] == 4 and "No network with SSID found" in reply["out"]
    assert "hunter22" not in json.dumps(reply)
    assert h.handle(b"not json", nmcli) == {"code": 2, "out": "request is not JSON"}
    assert h.handle(b"x" * (h.MAX_REQUEST + 1), nmcli)["code"] == 2
    assert h.handle(json.dumps({"op": "modify", "device": "x"}).encode(), nmcli)["code"] == 2


def test_timeouts_are_bounded():
    steps = h.plan(h.validate(dict(UP, timeout=120)))
    assert max(s.timeout for s in steps) == 130
    assert all(s.timeout == h.COMMAND_TIMEOUT for s in h.plan(h.validate({"op": "down", "device": "x"})))


@pytest.mark.parametrize("req", [{"op": "delete", "device": "instax"},
                                 {"op": "down", "device": "../eth0"}])
def test_plan_refuses_unvalidated_requests(req):
    with pytest.raises(h.RequestError):
        h.plan(req)


def test_lone_surrogate_gets_a_reply_not_a_crash():
    """Dinesh's #16 probe: "\\ud800" is valid JSON but not encodable UTF-8."""
    raw = b'{"op": "up", "device": "instax", "ssid": "x\\ud800", "timeout": 45}'
    assert h.handle(raw, Recorder()) == {"code": 2, "out": "text must be valid UTF-8"}


def test_unexpected_runner_failure_still_replies():
    def boom(argv, timeout):
        raise OSError("nmcli missing")

    reply = h.handle(json.dumps(UP).encode(), boom)
    assert reply == {"code": 1, "out": "helper error: OSError"}
