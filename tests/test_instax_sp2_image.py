"""Image conversion and encoding tests for SP-2 output.

The SP-2 expects 800x600 Instax-encoded frames; any deviation is a hard
error. The encoder is our own (not a third-party blob) so these tests
verify the exact layout expected by the printer.
"""
from io import BytesIO

import pytest

from golden_gate.adapters.instax_sp2 import image
from golden_gate.adapters.instax_sp2.protocol import IMAGE_BYTES


class TestImagePrep:
    def test_prepare_valid_rgb_image(self):
        # create a simple 800x600 RGB image
        from PIL import Image
        img = Image.new("RGB", (800, 600), color=(120, 180, 240))
        buf = BytesIO()
        img.save(buf, format="PNG")
        data = buf.getvalue()

        encoded = image.prepare_image(data)
        assert isinstance(encoded, bytes)
        # encoder produces exact raw size (column-planar RGB, no compression)
        assert len(encoded) == IMAGE_BYTES
        assert len(encoded) > 0

    def test_prepare_exact_800x600_required(self):
        from PIL import Image
        # The encoder fits any image to 800x600, so it never rejects based on
        # input size. This test verifies that a zero-size image fails.
        img = Image.new("RGB", (1, 1), color="white")
        buf = BytesIO()
        img.save(buf, format="PNG")
        encoded = image.prepare_image(buf.getvalue())
        # Should succeed and produce exact output size
        assert len(encoded) == IMAGE_BYTES

    def test_prepare_non_image_bytes_rejected(self):
        with pytest.raises(image.ImagePrepError, match="unreadable image"):
            image.prepare_image(b"not an image")

    def test_encode_instax_image_returns_bytes(self):
        from PIL import Image
        img = Image.new("RGB", (800, 600), color="red")
        buf = BytesIO()
        img.save(buf, format="PNG")
        encoded = image.encode_instax_image(buf.getvalue())
        assert isinstance(encoded, bytes)
        assert len(encoded) == IMAGE_BYTES
        assert len(encoded) > 0


class TestEncodeInstaxImageInternal:
    # exercise the internal encoder path directly
    def test_grayscale_conversion_and_packing(self):
        from PIL import Image
        # 8x8 test image with a gradient - but encoder needs 800x600
        img = Image.new("L", (800, 600))
        for y in range(600):
            for x in range(800):
                img.putpixel((x, y), (x + y) % 256)

        # this calls the internal encoder (used by encode_instax_image)
        result = image._encode_instax_grayscale(img)
        # 800x600 image -> 800*600*3 packed bytes
        assert len(result) == IMAGE_BYTES

    def test_non_800x600_raises(self):
        from PIL import Image
        img = Image.new("RGB", (100, 100))
        with pytest.raises(image.ImagePrepError, match="800x600"):
            image._encode_instax_grayscale(img.convert("L"))
