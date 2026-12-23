from __future__ import annotations

import os
import uuid

from pydantic import BaseModel

# Re-exported from aitbc.constants rather than spelled out again. This module used to hold its
# own `Path("/var/lib/aitbc")`, which is the same value the shared constant already resolves
# to -- except that the shared one honours `AITBC_DATA_DIR` and this copy did not. That is how
# the test suite came to create `chain-a/` and `chain-sig/`, named after test-only chain IDs,
# inside the deployed data directory: nothing the tests could set moved this path (V23-73).
from aitbc.constants import DATA_DIR

KEYSTORE_DIR = DATA_DIR / "keystore"

# AITBC_CHAIN_ENV_FILE lets tests (and alternate deployments) override the env file
# the chain settings are loaded from. Set it to "" to load no env file.
_chain_env_raw = os.environ.get("AITBC_CHAIN_ENV_FILE")
if _chain_env_raw is None:
    _CHAIN_ENV_FILES: list[str] = ["/etc/aitbc/blockchain.env"]
elif _chain_env_raw:
    _CHAIN_ENV_FILES = [p for p in _chain_env_raw.split(",") if p]
else:
    _CHAIN_ENV_FILES = []


import logging
import re
from pathlib import Path

_logger = logging.getLogger(__name__)

# A rung-height pin: STATE_TRANSITION_V<n>_HEIGHT=<height>. Only exact,
# uncommented assignments count — anything else in the sibling files is
# legitimate service configuration.
_RUNG_KEY_RE = re.compile(r"^(STATE_TRANSITION_V\d+_HEIGHT)\s*=\s*(\d+)\s*$")


_CHAIN_ID_RE = re.compile(r"^CHAIN_ID\s*=\s*(\S+)")


def _rung_assignments(path: Path) -> dict[str, int]:
    """The uncommented rung-height assignments one env file carries."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    out: dict[str, int] = {}
    for line in text.splitlines():
        m = _RUNG_KEY_RE.match(line.strip())
        if m:
            out[m.group(1)] = int(m.group(2))
    return out


def _declared_chain_id(path: Path) -> str | None:
    """The CHAIN_ID a file declares, if any."""
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            m = _CHAIN_ID_RE.match(line.strip())
            if m:
                return m.group(1).strip("\"'")
    except OSError:
        pass
    return None


def warn_scattered_rung_heights(canonical_path: str) -> None:
    """Warn loudly when rung heights are pinned outside the canonical file (#5131).

    AUDIT-BN-V35-PIN-NODE-ONLY-1: v35 (and v32) sat only in
    ``aitbc-blockchain-node.env`` while the pydantic resolution path and most
    systemd units read only ``/etc/aitbc/blockchain.env`` — resync tools and
    the RPC resolved post-rung heights under pre-rung rules, and an import
    over a claim-carrying block writes divergent state. Rung heights have one
    home — the canonical blockchain env file — and this check makes the next
    wrong-file pin loud at every service start instead of invisible:

    - a key present in a sibling file but absent from the canonical file is
      the v35 failure mode — invisible to every process that does not load
      the sibling;
    - a key present in both with different heights is the split-brain shape.

    All three produce one warning each naming the key, the file holding it,
    and the remediation — a value-identical duplicate is not dangerous yet,
    but it is a wrong-file pin and one edit away from divergence, so the
    strict one-place reading warns on it too. Any unreadable or absent path
    is silent — dev machines and CI have no ``/etc/aitbc`` and startup must
    never crash on a consistency *warning*.
    """
    canonical = Path(canonical_path)
    canonical_rungs = _rung_assignments(canonical)
    canonical_chain = _declared_chain_id(canonical)
    try:
        siblings = sorted(canonical.parent.glob("*.env"))
    except OSError:
        return
    for sibling in siblings:
        if sibling == canonical:
            continue
        # Multi-chain hosts (e.g. bc-2 plus its island on one machine) keep a
        # canonical env file per chain side by side — rung sets legitimately
        # differ across chains, so a sibling declaring a different CHAIN_ID is
        # out of scope entirely. Files with no CHAIN_ID are service fragments
        # of the host's chain and stay in scope.
        sibling_chain = _declared_chain_id(sibling)
        if canonical_chain and sibling_chain and sibling_chain != canonical_chain:
            continue
        for key, height in sorted(_rung_assignments(sibling).items()):
            if key not in canonical_rungs:
                _logger.warning(
                    "RUNG-HEIGHT SCATTER (#5131): %s=%d is pinned in %s but missing from %s — "
                    "tools and services that read only the canonical file resolve this rung as inactive. "
                    "Rung heights belong in %s only; move the pin there.",
                    key,
                    height,
                    sibling,
                    canonical,
                    canonical,
                )
            elif canonical_rungs[key] != height:
                _logger.warning(
                    "RUNG-HEIGHT DIVERGENCE (#5131): %s is %d in %s but %d in %s — "
                    "processes resolve different rules at the same height. Unify the pin in %s.",
                    key,
                    height,
                    sibling,
                    canonical_rungs[key],
                    canonical,
                    canonical,
                )
            else:
                _logger.warning(
                    "RUNG-HEIGHT DUPLICATE (#5131): %s=%d is pinned in %s redundantly — the canonical "
                    "home %s already carries it. A duplicate is a divergence waiting to happen: "
                    "remove the pin from %s.",
                    key,
                    height,
                    sibling,
                    canonical,
                    sibling,
                )


class ProposerConfig(BaseModel):
    chain_id: str
    proposer_id: str
    interval_seconds: int
    max_block_size_bytes: int
    max_txs_per_block: int
    default_peer_rpc_url: str | None = None


# Default island ID for new installations
DEFAULT_ISLAND_ID = str(uuid.uuid4())

# Deliberately unreachable sentinel for the ``state_transition_v*_height``
# thresholds: the chain can never produce block 2**62, so a threshold set to
# it parks that version's rules as dead code (the STOP-rule "cancel the
# activation" path moves both v13 and v14 here).
V13_HEIGHT_NOT_ARMED = 2**62

# Shared ACT-1 activation height (H). From H: v13 binds GOVERNANCE_EXECUTE to
# the sealed GOVERNANCE_PROPOSE's stored execution_payload (V-2); v14 commits
# the 13-table side-table root into the block header as aux_state_root (V-3)
# and turns the bridge-lock missing-data guard from dry-run counting into a
# refusal (V-4). Operator decision 12 Oct: "tomorrow" — about 18:00 UTC on
# 13 Oct at ~68 s per block (head was 44,827 at 18:11 UTC). Environment
# overrides STATE_TRANSITION_V13_HEIGHT / STATE_TRANSITION_V14_HEIGHT keep the
# heights movable (the STOP-rule "move H" path sets BOTH on every host).
SHARED_ACTIVATION_HEIGHT = 46100


UC_TIMING_MARGIN_SECONDS = 5.0  # slack on top of evidence + collect for signing/propagation
