"""HTTP API (docs/ARCHITECTURE.md), LAN only, JSON.

GET  /api/devices                        devices with state and declared actions
GET  /api/devices/{id}                   one device plus its last status
POST /api/devices/{id}/actions/{action}  queue a job -> 202 {"job_id": ...}
POST /api/devices/{id}/refresh           queue a status refresh -> 202 {"job_id": ...}
GET  /api/jobs                           recent jobs, newest first
GET  /api/jobs/{id}                      one job
GET  /api/uploads                        uploaded images
POST /api/uploads                        multipart field "file" -> 201 upload

Action body: {"inputs": {...}, "confirm": true}. Actions declared confirm=True
(film, device settings) are refused with 409 unless "confirm" is true, so a
stray request can't print. Upload inputs take an upload id and reach the
adapter as the stored file's path.
"""
from __future__ import annotations

import math
from typing import Any

from aiohttp import web

from golden_gate.core.adapter import ActionSpec, InputSpec
from golden_gate.core.jobs import STATUS_ACTION, JobManager
from golden_gate.core.registry import Registry
from golden_gate.core.uploads import UploadError, UploadStore

REGISTRY = web.AppKey("registry", Registry)
JOBS = web.AppKey("jobs", JobManager)
UPLOADS = web.AppKey("uploads", UploadStore)


def error(status: int, message: str) -> web.Response:
    return web.json_response({"error": message}, status=status)


def validate_inputs(spec: ActionSpec, raw: Any, uploads: UploadStore) -> dict[str, Any]:
    """Check inputs against the action's InputSpecs. Raises ValueError with a user-safe message."""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("inputs must be an object")
    known = {i.name for i in spec.inputs}
    unknown = sorted(set(raw) - known)
    if unknown:
        raise ValueError(f"unknown input(s): {', '.join(unknown)}")
    out: dict[str, Any] = {}
    for i in spec.inputs:
        if i.name not in raw or raw[i.name] is None:
            if i.required and i.default is None:
                raise ValueError(f"{i.name} is required")
            if i.default is not None:
                out[i.name] = i.default
            continue
        out[i.name] = _coerce(i, raw[i.name], uploads)
    return out


def _coerce(i: InputSpec, v: Any, uploads: UploadStore) -> Any:
    if i.type == "upload":
        up = uploads.get(v) if isinstance(v, str) else None
        if up is None:
            raise ValueError(f"{i.name}: unknown upload id")
        return str(up.path)
    if i.type == "bool":
        if not isinstance(v, bool):
            raise ValueError(f"{i.name} must be true or false")
        return v
    if i.type == "str":
        if not isinstance(v, str):
            raise ValueError(f"{i.name} must be a string")
        return v
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        raise ValueError(f"{i.name} must be a number")
    if i.type == "int":
        if float(v) != int(v):
            raise ValueError(f"{i.name} must be a whole number")
        v = int(v)
    else:
        v = float(v)
    if i.min is not None and v < i.min:
        raise ValueError(f"{i.name} must be at least {i.min:g}")
    if i.max is not None and v > i.max:
        raise ValueError(f"{i.name} must be at most {i.max:g}")
    return v


async def _json_body(request: web.Request) -> dict[str, Any]:
    if not request.can_read_body:
        return {}
    try:
        body = await request.json()
    except ValueError:
        raise web.HTTPBadRequest(text='{"error": "body must be JSON"}', content_type="application/json")
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text='{"error": "body must be a JSON object"}', content_type="application/json")
    return body


async def list_devices(request: web.Request) -> web.Response:
    return web.json_response({"devices": [d.summary() for d in request.app[REGISTRY]]})


async def get_device(request: web.Request) -> web.Response:
    d = request.app[REGISTRY].get(request.match_info["id"])
    return web.json_response(d.detail()) if d else error(404, "no such device")


async def run_action(request: web.Request) -> web.Response:
    d = request.app[REGISTRY].get(request.match_info["id"])
    if d is None:
        return error(404, "no such device")
    name = request.match_info["action"]
    spec = d.adapter.actions.get(name)
    if spec is None:
        return error(404, "no such action")
    body = await _json_body(request)
    try:
        inputs = validate_inputs(spec, body.get("inputs"), request.app[UPLOADS])
    except ValueError as e:
        return error(400, str(e))
    if spec.confirm and body.get("confirm") is not True:
        return error(409, f"{spec.label} needs confirmation: resend with \"confirm\": true")
    job = request.app[JOBS].submit(d.id, name, inputs)
    return web.json_response({"job_id": job.id, "job": job.public()}, status=202)


async def refresh(request: web.Request) -> web.Response:
    d = request.app[REGISTRY].get(request.match_info["id"])
    if d is None:
        return error(404, "no such device")
    job = request.app[JOBS].submit(d.id, STATUS_ACTION, {})
    return web.json_response({"job_id": job.id, "job": job.public()}, status=202)


async def list_jobs(request: web.Request) -> web.Response:
    return web.json_response({"jobs": [j.public() for j in request.app[JOBS].list()]})


async def get_job(request: web.Request) -> web.Response:
    j = request.app[JOBS].jobs.get(request.match_info["id"])
    return web.json_response(j.public()) if j else error(404, "no such job")


async def list_uploads(request: web.Request) -> web.Response:
    return web.json_response({"uploads": [u.public() for u in request.app[UPLOADS].list()]})


async def create_upload(request: web.Request) -> web.Response:
    store = request.app[UPLOADS]
    if not request.content_type.startswith("multipart/"):
        return error(400, "send multipart/form-data with a \"file\" field")
    reader = await request.multipart()
    async for part in reader:
        if getattr(part, "name", None) != "file":
            continue
        data = bytearray()
        while chunk := await part.read_chunk(64 * 1024):
            data += chunk
            if len(data) > store.max_bytes:
                return error(413, f"file is larger than {store.max_bytes // (1024 * 1024)} MB")
        try:
            up = await store.save(bytes(data))
        except UploadError as e:
            return error(e.status, str(e))
        return web.json_response(up.public(), status=201)
    return error(400, "no \"file\" field")


def make_app(registry: Registry, jobs: JobManager, uploads: UploadStore) -> web.Application:
    # client_max_size bounds the whole request; the per-file cap is enforced above.
    app = web.Application(client_max_size=uploads.max_bytes + 1024 * 1024)
    app[REGISTRY], app[JOBS], app[UPLOADS] = registry, jobs, uploads
    app.router.add_get("/api/devices", list_devices)
    app.router.add_get("/api/devices/{id}", get_device)
    app.router.add_post("/api/devices/{id}/actions/{action}", run_action)
    app.router.add_post("/api/devices/{id}/refresh", refresh)
    app.router.add_get("/api/jobs", list_jobs)
    app.router.add_get("/api/jobs/{id}", get_job)
    app.router.add_get("/api/uploads", list_uploads)
    app.router.add_post("/api/uploads", create_upload)

    async def shutdown(app: web.Application) -> None:
        await jobs.close()

    app.on_cleanup.append(shutdown)
    return app
