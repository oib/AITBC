"""#3700 wallet-side pin — ``_canonical_address`` must reject 0x-prefixed
non-hex text, in step with the bridge-monitor parser fix. The lenient
``canonical_address`` returns non-EVM input unchanged, so "0x" + 40
non-hex chars used to pass the shape check and only fail at signing time.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from wallet_app.bridge.bridge_monitor import _canonical_address, _parse_recipient_from_input  # noqa: E402


def _tx_input_for(text: str) -> str:
    return "0x" + text.encode().hex()


def test_canonical_address_rejects_nonhex_42char():
    assert _canonical_address("0x" + "z" * 40) is None


def test_canonical_address_accepts_valid_hex():
    addr = "0x" + "ab" * 20
    out = _canonical_address(addr)
    assert out is not None and out.lower() == addr


def test_parse_recipient_from_input_rejects_nonhex():
    assert _parse_recipient_from_input(_tx_input_for("0x" + "z" * 40)) is None
    assert _parse_recipient_from_input(_tx_input_for("0x" + "ab" * 20)) is not None


def test_parse_recipient_raw_20byte_fallback():
    # 20 raw bytes that are not valid UTF-8 → raw-address fallback.
    tx_input = "0x" + bytes([0xFF] * 20).hex()
    out = _parse_recipient_from_input(tx_input)
    assert out == "0x" + "ff" * 20
