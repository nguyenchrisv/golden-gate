import asyncio
import json
import os
import tempfile

import pytest

from golden_gate.core.adapter import DeviceConfig
from golden_gate.links import nm_helper
from golden_gate.links.base import LinkError
from golden_gate.links.wifi_ap import WifiApLink, socket_request


class FakeHelper:
    """Stands in for the root helper: records requests, answers like it would."""

    def __init__(self, code: int = 0, out: str = ""):
        self.requests: list[dict] = []
        self.code, self.out = code, out

    async def __call__(self, req):
        self.requests.append(req)
        return {"code": self.code, "out": self.out}


def dev(**secrets):
    return DeviceConfig(id="instax", kind="instax_sp2", name="Instax",
                        settings={"ssid": "INSTAX-12345678"}, secrets=secrets)


async def test_up_sends_only_device_ssid_password_and_timeout():
    helper = FakeHelper()
    await WifiApLink(helper).up(dev(wifi_password="hunter22"))
    assert helper.requests == [{"op": "up", "device": "instax", "ssid": "INSTAX-12345678",
                                "password": "hunter22", "timeout": 45}]
    # what the service sends is exactly what the helper accepts
    assert nm_helper.validate(helper.requests[0])["op"] == "up"


async def test_open_network_sends_no_password():
    helper = FakeHelper()
    await WifiApLink(helper).up(dev())
    assert helper.requests[0]["password"] is None


async def test_only_wlan0_is_accepted():
    helper = FakeHelper()
    d = DeviceConfig(id="instax", kind="k", name="Instax",
                     settings={"ssid": "X", "interface": "eth0"})
    with pytest.raises(LinkError, match="only wlan0"):
        await WifiApLink(helper).up(d)
    assert helper.requests == [], "never asks the helper about another interface"


async def test_failures_raise_link_error_without_secrets():
    helper = FakeHelper(code=4, out="Error: Connection activation failed: No network with SSID found.")
    with pytest.raises(LinkError) as e:
        await WifiApLink(helper).up(dev(wifi_password="hunter22"))
    assert "No network with SSID found" in str(e.value)
    assert "hunter22" not in str(e.value)


async def test_missing_ssid_and_down():
    helper = FakeHelper()
    with pytest.raises(LinkError, match="no ssid"):
        await WifiApLink(helper).up(DeviceConfig(id="x", kind="k", name="X"))
    await WifiApLink(helper).down(dev())
    assert helper.requests == [{"op": "down", "device": "instax"}]


async def test_hung_helper_times_out_instead_of_holding_the_radio():
    async def hang(req):
        await asyncio.sleep(3600)

    link = WifiApLink(hang, timeout=0.05, command_timeout=0.05, slack=0)
    with pytest.raises(LinkError, match="timed out"):
        await asyncio.wait_for(link.up(dev()), 2)
    await asyncio.wait_for(link.down(dev()), 2)   # best effort, returns instead of hanging


async def test_socket_request_round_trip_over_a_unix_socket():
    """The real client against a stand-in server speaking the helper's protocol."""
    seen = []

    async def serve(reader, writer):
        line = await reader.readline()
        seen.append(json.loads(line))
        writer.write(json.dumps({"code": 0, "out": "ok"}).encode() + b"\n")
        await writer.drain()
        writer.close()

    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "wifi.sock")
        server = await asyncio.start_unix_server(serve, path)
        async with server:
            reply = await socket_request({"op": "down", "device": "instax"}, path)
    assert reply == {"code": 0, "out": "ok"}
    assert seen == [{"op": "down", "device": "instax"}]


async def test_missing_helper_socket_is_a_clean_error():
    reply = await socket_request({"op": "down", "device": "instax"}, "/nonexistent/wifi.sock")
    assert reply["code"] == 3
    assert "helper unavailable" in reply["out"]
