"""Image uploads used as job inputs.

Only images Pillow can open are accepted, capped at max_bytes, and stored under
upload_dir with a generated name: the client's filename never reaches a path.
"""
from __future__ import annotations

import asyncio
import io
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image, UnidentifiedImageError

FORMATS = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp", "GIF": "gif", "BMP": "bmp", "TIFF": "tif"}


class UploadError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


@dataclass
class Upload:
    id: str
    path: Path
    format: str
    width: int
    height: int
    size: int
    created_at: float

    def public(self) -> dict[str, Any]:
        return {"id": self.id, "format": self.format, "width": self.width, "height": self.height,
                "size": self.size, "created_at": self.created_at}


class UploadStore:
    def __init__(self, directory: Path, max_bytes: int = 10 * 1024 * 1024):
        self.dir = Path(directory)
        self.max_bytes = max_bytes
        self.uploads: dict[str, Upload] = {}

    async def save(self, data: bytes) -> Upload:
        if len(data) > self.max_bytes:
            raise UploadError(f"file is larger than {self.max_bytes // (1024 * 1024)} MB", 413)
        fmt, w, h = await asyncio.to_thread(_identify, data)
        upload_id = secrets.token_hex(8)
        path = self.dir / f"{upload_id}.{FORMATS[fmt]}"
        await asyncio.to_thread(self._write, path, data)
        up = Upload(id=upload_id, path=path, format=fmt.lower(), width=w, height=h,
                    size=len(data), created_at=time.time())
        self.uploads[upload_id] = up
        return up

    def get(self, upload_id: str) -> Upload | None:
        return self.uploads.get(upload_id)

    def list(self) -> list[Upload]:
        return sorted(self.uploads.values(), key=lambda u: u.created_at, reverse=True)

    def _write(self, path: Path, data: bytes) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def _identify(data: bytes) -> tuple[str, int, int]:
    try:
        with Image.open(io.BytesIO(data)) as im:
            im.verify()
        with Image.open(io.BytesIO(data)) as im:   # verify() leaves the image unusable
            fmt, (w, h) = im.format, im.size
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as e:
        raise UploadError("not an image") from e
    if fmt not in FORMATS:
        raise UploadError(f"unsupported image format: {fmt}")
    if w * h > 50_000_000:
        raise UploadError("image dimensions too large")
    return fmt, w, h
