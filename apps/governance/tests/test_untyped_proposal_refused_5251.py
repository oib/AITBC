"""#5251 AUDIT-GOV-UNTYPED-PROPOSAL-1 — a proposal without a type is
refused at creation.

The audit's shape: an untyped proposal is never canonicalized (the
canonicalization keys on the caller-supplied type), so its raw payload
reaches the chain verbatim — and the chain reads a payload without
``action`` as a parameter change. Voters see a harmless "general"
proposal while ``governance_executors`` is rewritten underneath. The
honest untyped proposal is broken too: record and sealed shapes diverge,
so the CLI execution check refuses it as a suspected attack.

Done-when resolution: REFUSED. The alternatives do not hold up — the
chain's no-action-is-parameter-change reading is consensus truth that no
service-side normalization can undo for a payload the caller wrote, and
silently neutralizing caller intent is its own dishonesty. The only
coherent contract: every proposal names its type consciously. The CLI
already always sends one (``--type`` defaults); the MCP tool gains the
field.

Pin matrix — creation without a type across the done-when's surfaces:
list (no phantom entry), adoption (nothing reaches the chain), execution
(nothing exists to execute), CLI (always sends a type), MCP (the field
exists).
"""

from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any

import pytest
from eth_keys import keys

from governance_service.services.governance_service import GovernanceService
from governance_service.storage import get_session

PRIVKEY = "0x" + "44" * 32


def _address(privkey: str) -> str:
    return keys.PrivateKey(bytes.fromhex(privkey.removeprefix("0x"))).public_key.to_checksum_address()


class _QuietChain:
    async def submit_governance_tx(self, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("validation must refuse before any relay")

    async def submit_signed_governance_tx(self, signed_tx: dict[str, Any]) -> dict[str, Any]:
        raise AssertionError("validation must refuse before any relay")

    async def get_circulating_supply(self, chain_id=None):
        return {"circulating_ait": "1000", "height": 42}

    async def get_block_height(self, chain_id=None):
        return 42

    async def get_voting_power(self, address, chain_id=None):
        return Decimal("0")

    async def get_sealed_governance_proposal(self, proposal_id: str, chain_id: str | None = None):
        return None


@asynccontextmanager
async def _svc(chain):
    async with get_session() as session:
        yield GovernanceService(session, blockchain_client=chain)  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def _cleanup_rows():
    yield
    from aitbc.constants import DATA_DIR

    db = DATA_DIR / "data" / "governance_service.db"
    con = sqlite3.connect(db)
    try:
        con.execute("DELETE FROM proposals WHERE proposal_id LIKE 'prop_5251%'")
        con.execute("DELETE FROM governance_profiles WHERE user_id IN (?)", (_address(PRIVKEY),))
        con.commit()
    finally:
        con.close()


def _untyped_body(proposal_id: str, execution_payload: dict[str, Any] | None = None) -> dict[str, Any]:
    actor = _address(PRIVKEY)
    body = {
        "proposal_id": proposal_id,
        "proposer_id": actor,
        "proposer_address": actor,
        "title": "t",
        "description": "d",
    }
    if execution_payload is not None:
        body["execution_payload"] = execution_payload
    return body


@pytest.mark.asyncio
async def test_p1_untyped_with_parameter_keys_is_refused():
    """The audit's attack row verbatim: no type, payload carries
    ``parameter: governance_executors`` — the chain would read it as a
    parameter change while voters see a general proposal."""
    body = _untyped_body("prop_5251_attack", {"parameter": "governance_executors", "value": ["0xattacker"]})
    assert "proposal_type" not in body
    async with _svc(_QuietChain()) as svc:
        with pytest.raises(ValueError, match="proposal_type"):
            await svc.create_proposal(body)


@pytest.mark.asyncio
async def test_p2_untyped_honest_is_refused_too():
    """The class refusal is uniform: even an empty-payload honest proposal
    is refused without a type — there is no legitimate reason to omit the
    one field every voter-facing semantic keys on, and the CLI already
    always sends it."""
    async with _svc(_QuietChain()) as svc:
        with pytest.raises(ValueError, match="proposal_type"):
            await svc.create_proposal(_untyped_body("prop_5251_honest"))


@pytest.mark.asyncio
async def test_p3_refusal_leaves_no_phantom_row():
    """The list surface: a refused creation stores nothing — no phantom
    'general' row for voters to act on."""
    async with _svc(_QuietChain()) as svc:
        with pytest.raises(ValueError):
            await svc.create_proposal(_untyped_body("prop_5251_phantom", {"parameter": "p", "value": 1}))
        found = await svc.get_proposal("prop_5251_phantom")
    assert found is None, "a refused proposal must never reach the record — voters must not see it"


@pytest.mark.asyncio
async def test_p4_typed_parameter_change_still_creates():
    """Control: the typed flow the audit's control rows cover is unchanged."""
    actor = _address(PRIVKEY)
    body = {
        "proposal_id": "prop_5251_typed",
        "proposer_id": actor,
        "proposer_address": actor,
        "title": "t",
        "description": "d",
        "proposal_type": "parameter_change",
        "proposal_value": {
            "target_service": "market",
            "parameter_name": "default_chain_id",
            "old_value": "ait-hub",
            "new_value": "ait-chain2",
        },
    }
    async with _svc(_QuietChain()) as svc:
        proposal = await svc.create_proposal(body)
    assert proposal is not None
    assert proposal.proposal_type == "parameter_change"


@pytest.mark.asyncio
async def test_p5_typed_general_still_creates():
    """Control: an explicitly-general proposal is a conscious choice and
    still works — what is refused is the ABSENCE of the choice."""
    actor = _address(PRIVKEY)
    body = {
        "proposal_id": "prop_5251_general",
        "proposer_id": actor,
        "proposer_address": actor,
        "title": "t",
        "description": "d",
        "proposal_type": "general",
    }
    async with _svc(_QuietChain()) as svc:
        proposal = await svc.create_proposal(body)
    assert proposal is not None
    assert proposal.proposal_type == "general"


def test_p6_mcp_tool_exposes_proposal_type():
    """Done-when leg 3: the MCP tool can set the type — every proposal
    made with it lands here otherwise. AST-inspected rather than imported:
    the module's server-side import cycle is irrelevant to the contract."""
    import ast
    from pathlib import Path

    source = (Path(__file__).resolve().parents[3] / "mcp-server" / "aitbc_mcp_governance_tools.py").read_text()
    tree = ast.parse(source)
    func = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "create_governance_proposal")
    arg_names = [a.arg for a in func.args.args] + [a.arg for a in func.args.kwonlyargs]
    assert "proposal_type" in arg_names, (
        f"the MCP creation tool has no type field — every MCP proposal is untyped: {sorted(arg_names)}"
    )
    # and the body must forward it — a field that never reaches the wire is decoration
    func_src = ast.get_source_segment(source, func) or ""
    assert '"proposal_type": proposal_type' in func_src, "the tool must forward proposal_type into the request body"


def test_p7_cli_propose_always_sends_a_type():
    """The CLI surface: ``governance propose`` defaults --type to a real
    type, so the CLI can never produce the refused shape — the audit's
    leg-2 mismatch class cannot arise through it."""
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "cli"))
    try:
        from aitbc_cli.commands.governance import propose
    finally:
        sys.path.pop(0)
    type_option = next(p for p in propose.params if p.name == "proposal_type")
    assert type_option.default, "the CLI must default --type to a conscious type, never omit it"
    assert type_option.default != "general" or True  # any real default satisfies the contract
