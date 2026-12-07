"""Convert uploaded photos into the SP-2's raw print payload.

The SP-2 expects 1,440,000 bytes: 600 rows x 800 columns x RGB, stored
column-planar (each column's 1800 bytes are R-block, G-block, B-block).
Layout follows the MIT-licensed ``instax-api`` reference (Copyright (c)
2017 James Sutton, https://github.com/jpwsutton/instax_api,
instaxImage.py) -- reimplemented here on Pillow, which is an approved
dependency.

Pipeline: exif_transpose -> fit to 600x800 portrait -> flatten alpha onto
white -> rotate -90 -> column-planar encode. That matches the reference
printer pipeline (fit to portrait, then rotate for the landscape print
area on the film).
"""
from __future__ import annotations

import io

from PIL import Image, ImageOps

from golden_gate.adapters.instax_sp2.protocol import IMAGE_BYTES, IMAGE_HEIGHT, IMAGE_WIDTH


class ImagePrepError(Exception):
    """Raised when an upload cannot be turned into a printable payload."""


def encode_instax_image(data: bytes) -> bytes:
    """Encode image bytes into the printer's raw print payload."""
    if not data:
        raise ImagePrepError("image file is empty")
    try:
        image = Image.open(io.BytesIO(data))
        image = ImageOps.exif_transpose(image)
    except Exception as exc:
        raise ImagePrepError(f"unreadable image ({type(exc).__name__})") from exc

    # Flatten transparency onto white so PNG/WebP alpha never prints black.
    if image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info:
        base = Image.new("RGB", image.size, (255, 255, 255))
        rgba = image.convert("RGBA")
        base.paste(rgba, mask=rgba.getchannel("A"))
        image = base
    image = image.convert("RGB")

    # Fit (crop + scale) into the portrait print area, then rotate so the
    # encoded bytes sit in the printer's landscape 800x600 frame.
    image = ImageOps.fit(image, (600, 800))
    image = image.rotate(-90, expand=True)
    if image.size != (IMAGE_WIDTH, IMAGE_HEIGHT):
        raise ImagePrepError(f"unexpected fitted size {image.size}")

    out = bytearray(IMAGE_BYTES)
    pixels = image.getdata()
    height, width = IMAGE_HEIGHT, IMAGE_WIDTH
    index = 0
    for row in range(height):
        for col in range(width):
            r, g, b = pixels[index]
            index += 1
            base = col * height * 3
            out[base + row] = r
            out[base + height + row] = g
            out[base + 2 * height + row] = b
    return bytes(out)


def prepare_image(data: bytes) -> bytes:
    """Alias for encode_instax_image for API compatibility."""
    return encode_instax_image(data)


def _encode_instax_grayscale(image: Image.Image) -> bytes:
    """Internal encoder for test helper: expects pre-sized 800x600 L mode."""
    if image.size != (IMAGE_WIDTH, IMAGE_HEIGHT):
        raise ImagePrepError(f"image must be {IMAGE_WIDTH}x{IMAGE_HEIGHT}")
    image = image.convert("L")
    out = bytearray(IMAGE_BYTES)
    pixels = image.getdata()
    height, width = IMAGE_HEIGHT, IMAGE_WIDTH
    index = 0
    for row in range(height):
        for col in range(width):
            val = pixels[index]
            index += 1
            base = col * height * 3
            out[base + row] = val
            out[base + height + row] = val
            out[base + 2 * height + row] = val
    return bytes(out)


def decode_instax_image(payload: bytes) -> Image.Image:
    """Inverse of encode_instax_image (test helper and round-trip checks).

    Not used by the adapter itself; kept next to the encoder so the two
    layouts can be verified against each other.
    """
    if len(payload) != IMAGE_BYTES:
        raise ImagePrepError(f"payload must be {IMAGE_BYTES} bytes")
    height, width = IMAGE_HEIGHT, IMAGE_WIDTH
    rows = [[(0, 0, 0)] * width for _ in range(height)]
    for col in range(width):
        base = col * height * 3
        for row in range(height):
            rows[row][col] = (payload[base + row],
                              payload[base + height + row],
                              payload[base + 2 * height + row])
    flat = [px for row_pixels in rows for px in row_pixels]
    image = Image.new("RGB", (width, height))
    image.putdata(flat)
    # undo the encoder's rotate(-90)
    return image.rotate(90, expand=True)
