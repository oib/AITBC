"""#4123 pin: llms.txt / agent-card must match the real nginx access matrix.

The docs once claimed all of /v1/bridge/* was fleet-gated, listed a
nonexistent /v1/sla/metrics, put public /v1/market reads behind a key, and
presented /agent/openapi.json as a separate spec (it is the same bytes as
/openapi.json). These tests pin the corrected claims against the nginx
example so the docs cannot silently drift from the edge policy again.
"""

import json
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
WEBSITE = ROOT / "website"
LLMS = (WEBSITE / "llms.txt").read_text(encoding="utf-8")
NGINX = (ROOT / "examples/nginx/nginx-aitbc.conf.example").read_text(encoding="utf-8")


def _bullet_containing(text: str, marker: str) -> str:
    for line in text.splitlines():
        if marker in line:
            return line
    raise AssertionError(f"no llms.txt line contains {marker!r}")


def test_llms_txt_drops_paths_the_hub_does_not_serve():
    for gone in ("/v1/sla/metrics", "/v1/chains"):
        for line in LLMS.splitlines():
            if gone in line:
                assert "not served" in line or "404" in line, f"{gone} is advertised as live: {line}"


def test_bridge_bullet_matches_nginx_loopback_gates():
    # The nginx example loopback-gates exactly these bridge/wallet surfaces.
    for pattern in (
        r"location ~ \^/v1/bridge/\(deposits\|withdrawals\)/\?\$ \{",
        r"location ~ \^/v1/bridge/\(poll\|polling\)\(/\|\$\) \{",
        r"location /v1/wallets \{",
    ):
        match = re.search(pattern, NGINX)
        assert match, f"nginx gate missing: {pattern}"
        block = NGINX[match.start() :][:800]
        assert "deny all" in block, f"nginx gate lost deny all: {pattern}"

    bullet = _bullet_containing(LLMS, "Wallet/bridge")
    assert "loopback-only" in bullet
    for gated in ("/deposits", "/withdrawals", "/poll", "/v1/wallets"):
        assert gated in bullet, f"gated surface {gated} not named in {bullet}"
    # Public reads must be named too — the old text denied them all.
    for public_read in ("status", "price", "estimate", "history"):
        assert public_read in bullet
    assert "/deposit" in bullet  # POST /deposit is the public exchange flow


def test_market_reads_documented_public_mutations_keyed():
    surfaces = _bullet_containing(LLMS, "Marketplace `/v1/market/*`")
    assert "catalog reads" in surfaces and "public" in surfaces
    assert "x-api-key" in surfaces
    auth = _bullet_containing(LLMS, "Follower API key")
    assert "mutations" in auth
    public = _bullet_containing(LLMS, "Public/read-only")
    assert "/v1/market" in public and "/v1/bridge" in public


def test_agent_openapi_presented_as_alias_not_separate_spec():
    assert "/agent/openapi.json` is an alias" in LLMS
    assert "Agent API OpenAPI" not in LLMS
    card = json.loads((WEBSITE / ".well-known/agent-card.json").read_text(encoding="utf-8"))
    examples = [ex for skill in card["skills"] for ex in skill.get("examples", [])]
    assert "/agent/openapi.json" not in examples
    messaging = next(s for s in card["skills"] if s["id"] == "agent-messaging")
    assert any("/api/v1/agent/messages/" in ex for ex in messaging["examples"])


def test_structured_data_jsonld_removed_and_unreferenced():
    assert not (WEBSITE / "structured-data.jsonld").exists()
    for path in WEBSITE.iterdir():
        if not path.is_file():
            continue
        if path.suffix in {".html", ".js", ".txt", ".xml"} or path.name == "README.md":
            assert "structured-data.jsonld" not in path.read_text(encoding="utf-8", errors="replace"), path
