import io
import json

import pytest
from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from golden_gate.core.api import make_app
from golden_gate.core.jobs import JobManager
from golden_gate.core.registry import Registry
from golden_gate.core.uploads import UploadStore
from tests.fakes import KINDS, FakeLink, cfg


@pytest.fixture
async def ctx(tmp_path):
    reg = Registry([cfg("instax", ssid="INSTAX-1"), cfg("lamp", kind="fake_ble")], kinds=KINDS)
    jobs = JobManager(reg, links={"wifi_ap": FakeLink()}, backoff=0)
    uploads = UploadStore(tmp_path / "uploads", max_bytes=200_000)
    client = TestClient(TestServer(make_app(reg, jobs, uploads)))   # 127.0.0.1, random port
    await client.start_server()
    yield client, reg, jobs, uploads
    await client.close()


def png(w=60, h=80) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (200, 50, 50)).save(buf, "PNG")
    return buf.getvalue()


async def upload(client, data: bytes, filename="../../etc/passwd.png"):
    form = FormData()
    form.add_field("file", data, filename=filename, content_type="image/png")
    return await client.post("/api/uploads", data=form)


async def test_devices_list_and_detail_never_expose_secrets_or_settings(ctx):
    client, *_ = ctx
    r = await client.get("/api/devices")
    assert r.status == 200
    text = await r.text()
    assert "9999-fake" not in text and "INSTAX-1" not in text
    devices = json.loads(text)["devices"]
    assert [d["id"] for d in devices] == ["instax", "lamp"]
    p = devices[0]
    assert p["state"] == "offline" and p["link"] == "wifi_ap"
    assert p["actions"]["print"]["confirm"] is True
    assert [i["name"] for i in p["actions"]["print"]["inputs"]] == ["image", "copies", "brightness"]
    r = await client.get("/api/devices/instax")
    assert (await r.json())["status"] == {}
    assert (await client.get("/api/devices/nope")).status == 404


async def test_upload_accepts_images_with_generated_names(ctx, tmp_path):
    client, _, _, uploads = ctx
    r = await upload(client, png())
    assert r.status == 201
    up = await r.json()
    assert up["format"] == "png" and (up["width"], up["height"]) == (60, 80)
    stored = uploads.get(up["id"]).path
    assert stored.parent == tmp_path / "uploads" and stored.name == f"{up['id']}.png"
    assert "passwd" not in str(stored)
    assert [u["id"] for u in (await (await client.get("/api/uploads")).json())["uploads"]] == [up["id"]]


async def test_upload_rejects_non_images_oversize_and_missing_field(ctx):
    client, *_ = ctx
    assert (await upload(client, b"#!/bin/sh\nrm -rf /\n")).status == 400
    assert (await upload(client, png(2000, 2000) + b"\0" * 300_000)).status == 413
    form = FormData()
    form.add_field("other", b"x", filename="x.txt")
    assert (await client.post("/api/uploads", data=form)).status == 400
    assert (await client.post("/api/uploads", json={})).status == 400


async def test_print_needs_confirmation_then_runs_with_the_stored_file(ctx):
    client, reg, jobs, uploads = ctx
    up = await (await upload(client, png())).json()
    body = {"inputs": {"image": up["id"], "copies": 2}}
    r = await client.post("/api/devices/instax/actions/print", json=body)
    assert r.status == 409 and "confirm" in (await r.json())["error"]
    assert reg.get("instax").adapter.runs == [], "nothing printed without confirmation"
    r = await client.post("/api/devices/instax/actions/print", json={**body, "confirm": True})
    assert r.status == 202
    job_id = (await r.json())["job_id"]
    await jobs.wait_idle()
    job = await (await client.get(f"/api/jobs/{job_id}")).json()
    assert job["state"] == "done" and job["result"] == {"ok": True, "action": "print"}
    (action, inputs), = reg.get("instax").adapter.runs
    assert inputs == {"image": str(uploads.get(up["id"]).path), "copies": 2}
    assert [j["id"] for j in (await (await client.get("/api/jobs")).json())["jobs"]] == [job_id]
    detail = await (await client.get("/api/devices/instax")).json()
    assert detail["status"]["prints_remaining"] == 8


@pytest.mark.parametrize("inputs, message", [
    ({}, "image is required"),
    ({"image": "nope"}, "unknown upload id"),
    ({"image": "UP", "copies": 4}, "at most 3"),
    ({"image": "UP", "copies": 1.5}, "whole number"),
    ({"image": "UP", "copies": True}, "must be a number"),
    ({"image": "UP", "brightness": "high"}, "must be a number"),
    ({"image": "UP", "colour": "red"}, "unknown input"),
    ("not-an-object", "inputs must be an object"),
])
async def test_action_input_validation(ctx, inputs, message):
    client, reg, *_ = ctx
    up = await (await upload(client, png())).json()
    if isinstance(inputs, dict) and inputs.get("image") == "UP":
        inputs = {**inputs, "image": up["id"]}
    r = await client.post("/api/devices/instax/actions/print", json={"inputs": inputs, "confirm": True})
    assert r.status == 400
    assert message in (await r.json())["error"]
    assert reg.get("instax").adapter.runs == []


async def test_unknown_device_action_and_bad_body(ctx):
    client, *_ = ctx
    assert (await client.post("/api/devices/nope/actions/beep", json={})).status == 404
    assert (await client.post("/api/devices/instax/actions/explode", json={})).status == 404
    r = await client.post("/api/devices/instax/actions/beep", data="{nope", headers={"Content-Type": "application/json"})
    assert r.status == 400
    assert (await client.get("/api/jobs/nope")).status == 404


async def test_non_confirm_action_and_refresh(ctx):
    client, reg, jobs, _ = ctx
    r = await client.post("/api/devices/lamp/actions/beep", json={"inputs": {"text": "hi"}})
    assert r.status == 202
    r = await client.post("/api/devices/instax/refresh")
    assert r.status == 202
    await jobs.wait_idle()
    assert reg.get("lamp").adapter.runs == [("beep", {"text": "hi"})]
    assert (await (await client.get("/api/devices/instax")).json())["status"]["battery"] == 80
