"""#3323 pins — wallet deposit watcher rejects non-hex 0x recipients at parse time.

``canonical_address`` lenient + a 0x/42-length test accepted ``0x`` + 40
non-hex chars; the junk recipient was recorded 'pending' and only failed
at mint time. ``_canonical_address`` now uses ``strict=True``.
"""

from __future__ import annotations


def _bm():
    from wallet_app.bridge import bridge_monitor as bm

    return bm


def test_canonical_address_rejects_non_hex():
    bm = _bm()
    assert bm._canonical_address("0x" + "z" * 40) is None
    assert bm._canonical_address("0x" + "g" * 40) is None
    assert bm._canonical_address("0x" + "Z" * 40) is None


def test_canonical_address_accepts_valid_evm():
    bm = _bm()
    out = bm._canonical_address("0x" + "d" * 40)
    assert out is not None and out.startswith("0x") and len(out) == 42
    # mixed case still canonicalizes
    assert bm._canonical_address("0x" + "D" * 40) == out


def test_canonical_address_rejects_legacy_and_empty():
    bm = _bm()
    assert bm._canonical_address("ait1qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqq") is None
    assert bm._canonical_address("") is None


def test_parse_recipient_utf8_junk_rejected():
    bm = _bm()
    junk = "0x" + "z" * 40
    tx_input = "0x" + junk.encode().hex()
    assert bm._parse_recipient_from_input(tx_input) is None


def test_parse_recipient_utf8_valid_accepted():
    bm = _bm()
    addr = "0x" + "ab" * 20
    tx_input = "0x" + addr.encode().hex()
    out = bm._parse_recipient_from_input(tx_input)
    assert out is not None and out.lower() == addr


def test_parse_recipient_raw_20_bytes_still_works():
    bm = _bm()
    raw = bytes.fromhex("11" * 20)
    tx_input = "0x" + raw.hex()
    assert bm._parse_recipient_from_input(tx_input) == "0x" + "11" * 20


def test_resolve_recipient_junk_input_no_default():
    bm = _bm()
    junk = "0x" + "z" * 40
    tx_input = "0x" + junk.encode().hex()
    assert bm._resolve_deposit_recipient(tx_input, "0xeth") is None


def test_resolve_recipient_junk_input_no_fallback():
    # #3312 removed the DEFAULT_RECIPIENT/operator-wallet fallback: a junk or
    # missing recipient must fail closed, never substitute any default address.
    bm = _bm()
    junk = "0x" + "z" * 40
    tx_input = "0x" + junk.encode().hex()
    assert bm._resolve_deposit_recipient(tx_input, "0xeth") is None
    assert not hasattr(bm, "DEFAULT_RECIPIENT")


def test_resolve_recipient_empty_input_rejected():
    bm = _bm()
    assert bm._resolve_deposit_recipient("0x", "0xeth") is None
