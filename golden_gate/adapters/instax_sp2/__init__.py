"""Instax SHARE SP-2 printer adapter (Wi-Fi AP link).

Exports ``ADAPTER`` for the golden-gate registry. Protocol work lives in
``protocol.py``/``client.py`` (clean-room reimplementation of the
MIT-licensed instax-api reference), image conversion in ``image.py``, and
the test-only mock printer in ``mock.py``.
"""
from golden_gate.adapters.instax_sp2.adapter import SP2Adapter

ADAPTER = SP2Adapter

__all__ = ["ADAPTER", "SP2Adapter"]
