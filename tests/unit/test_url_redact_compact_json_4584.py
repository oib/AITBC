r"""Regression tests for aitbc.url_redact compact-JSON swallowing (#4584).

``redact_text`` matched URLs with ``https?://\S+`` — in compact JSON log
lines the URL is followed immediately by ``","next_key":...`` with no
whitespace, so the match swallowed every following key up to the next
whitespace and the redacted output corrupted the journal line (surfaced in
hub explorer CSP lines losing ``effective_directive``/``sample``).

The match now terminates at ``"`` only. RFC 3986 excludes the double quote
from every URL component (it would have to be percent-encoded), while the
single quote is a legal sub-delim in userinfo, path and query — excluding
``'`` would leak the tail of any credential containing an apostrophe
(caught in validation of the first respin).
"""

from __future__ import annotations

import pytest

from aitbc.url_redact import redact_text


@pytest.mark.unit
def test_compact_json_keys_after_url_survive():
    text = '{"url":"http://192.0.2.10:8545/keyedpath","effective_directive":"script-src","sample":"x"}'
    out = redact_text(text)
    assert "http://192.0.2.10:8545" in out
    assert "keyedpath" not in out  # keyed path still redacted
    assert '"effective_directive":"script-src"' in out
    assert '"sample":"x"' in out
    assert out.endswith("}")


@pytest.mark.unit
def test_keyed_gateway_url_still_redacted_in_json():
    text = '{"rpc":"https://gw.example.com/v2/SECRETKEYAABBCC","chain":1}'
    out = redact_text(text)
    assert "SECRETKEYAABBCC" not in out
    assert "https://gw.example.com" in out
    assert '"chain":1' in out


@pytest.mark.unit
def test_single_quoted_dict_repr_keys_survive():
    text = "cfg={'url': 'http://h:1/secret', 'x': 2}"
    out = redact_text(text)
    assert "secret" not in out
    assert "'x': 2}" in out


@pytest.mark.unit
def test_explorer_csp_shape_effective_directive_not_swallowed():
    text = (
        'CSP violation {"csp-report":{"blocked_uri":"http://192.0.2.99:8500/inline",'
        '"effective_directive":"script-src-elem","sample":"alert(1)"}} tail'
    )
    out = redact_text(text)
    assert "inline" not in out
    assert '"effective_directive":"script-src-elem"' in out
    assert '"sample":"alert(1)"' in out
    assert "tail" in out


@pytest.mark.unit
def test_apostrophe_in_userinfo_password_tail_not_leaked():
    # ' is a legal RFC 3986 sub-delim in userinfo — the URL match must
    # include it so redact_url drops the whole userinfo. Terminating at '
    # would leave the password tail and host in the clear.
    out = redact_text("dial https://svc:pa'ss99@db.internal:5432/app failed")
    assert out == "dial https://db.internal:5432 failed"
    assert "ss99" not in out
    assert "svc" not in out
    assert "/app" not in out


@pytest.mark.unit
def test_apostrophe_in_query_token_tail_not_leaked():
    out = redact_text("GET https://api.example.org/v1/x?token=ab'cd123&u=1 -> 401")
    assert out == "GET https://api.example.org -> 401"
    assert "cd123" not in out
    assert "token" not in out
