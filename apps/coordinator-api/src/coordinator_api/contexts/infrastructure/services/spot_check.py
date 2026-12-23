from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlmodel import Session, select

from aitbc.aitbc_logging import get_logger
from aitbc.constants import LOG_DIR

from ....config import settings
from ..domain import Job
from .jobs import JobService

logger = get_logger(__name__)

# Expected failure surface for the spot-check log writer: filesystem and
# JSON serialization errors. BaseExceptions still propagate.
_OPS_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
)


def _spot_check_log_path() -> Path:
    """Return the log path for spot-check comparisons."""
    # Use the audit log directory if configured, otherwise LOG_DIR.
    base = Path(getattr(settings, "audit_log_dir", None) or LOG_DIR)
    return base / "spot_checks.jsonl"


def _output_text(result: dict[str, Any] | str | None) -> str:
    """Extract the canonical output string from a job result payload.

    Stored shapes differ by writer: ``submit_result`` keeps the flat result
    payload (``{"status": ..., "output": ...}``), ``JobService.execute_job``
    stores the miner's output payload itself, and the nested
    ``{"result": {"output": ...}}`` form is the legacy/test shape (#2690).
    """
    if not result:
        return ""
    if isinstance(result, str):
        return result.strip()
    flat = result.get("output")
    if flat is not None:
        return str(flat).strip()
    inner = result.get("result")
    if isinstance(inner, dict):
        nested = inner.get("output")
        if nested is not None:
            return str(nested).strip()
    return ""


def _hash_output(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _shadow_excluded_wallets(session: Session, job: Job) -> list[str]:
    """Payout addresses a spot-check shadow must never pay into (#4409).

    The original provider's payee (``job.provider_address``) and every
    wallet the buying client controls. A miner paid into either has a
    conflict of interest; binding by wallet (not miner id) also catches
    the same party operating under a second miner account. A party using
    an undeclared wallet is not identifiable and stays claimable — the
    account-id list covers the buyer's own miner login.
    """
    wallets: list[str] = []
    if job.provider_address:
        wallets.append(job.provider_address)
    try:
        from ..domain.user import Wallet

        for row in session.exec(select(Wallet).where(Wallet.user_id == job.client_id)).all():
            wallets.append(row.address)
    except _OPS_ERRORS as e:
        # Degrade to provider_address + the account-id exclusion rather than
        # break the settlement path that schedules the shadow; the gap is
        # logged for the operator.
        logger.warning("Spot-check exclusion: client wallet lookup failed for %s: %s", job.client_id, e)
    return wallets


def _write_log(record: dict[str, Any]) -> None:
    """Append a structured JSON line to the spot-check log."""
    path = _spot_check_log_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, sort_keys=True, default=str) + "\n")
    except _OPS_ERRORS as e:
        logger.warning("Failed to write spot-check log to %s: %s", path, e)


class SpotCheckService:
    """G3 shadow-mode spot-check re-runs for deterministic-decoding jobs.

    A deterministic job can be re-executed by another (or the same) miner with
    identical decoding parameters. The coordinator compares the two outputs and
    logs whether they match exactly. This is intentionally log-only; no automatic
    slashing happens at this stage.
    """

    def __init__(self, session: Session) -> None:
        self.session = session
        self.job_service = JobService(session)

    def schedule_if_eligible(self, job: Job) -> Job | None:
        """Create a shadow re-run of a completed deterministic-decoding job."""
        constraints = job.constraints or {}
        if not constraints.get("deterministic_decoding"):
            return None
        if constraints.get("spot_check_for") or constraints.get("shadow_mode"):
            return None

        now = datetime.now(UTC)
        shadow_constraints = dict(constraints)
        shadow_constraints["deterministic_decoding"] = True
        shadow_constraints["shadow_mode"] = True
        shadow_constraints["spot_check_for"] = job.id
        # #4409: the parties with a conflict of interest must not be able to
        # claim the shadow — the original provider could force a 'match'
        # that hides a bad result, and the buyer could force a 'mismatch'
        # that becomes dispute evidence for refund + FRAUD slash. The claim
        # gate enforces both lists (JobService._spot_check_exclusion_reason).
        shadow_constraints["spot_check_exclude_miner_ids"] = sorted({m for m in (job.assigned_miner_id, job.client_id) if m})
        shadow_constraints["spot_check_exclude_wallets"] = _shadow_excluded_wallets(self.session, job)
        # Ensure the same decode seed is reused.
        if "decode_seed" not in shadow_constraints:
            shadow_constraints["decode_seed"] = 0

        shadow = Job(
            client_id=job.client_id,
            client_ref=job.client_ref,
            state="QUEUED",
            payload=job.payload,
            constraints=shadow_constraints,
            ttl_seconds=job.ttl_seconds,
            requested_at=now,
            expires_at=now + timedelta(seconds=job.ttl_seconds),
        )
        self.session.add(shadow)
        self.session.commit()
        self.session.refresh(shadow)

        _write_log(
            {
                "event": "scheduled",
                "timestamp": now.isoformat(),
                "original_job_id": job.id,
                "spot_check_job_id": shadow.id,
            }
        )
        logger.info("Scheduled shadow spot-check job %s for deterministic job %s", shadow.id, job.id)
        return shadow

    def complete_spot_check(self, job: Job) -> dict[str, Any]:
        """Compare a completed spot-check re-run to the original job and log it."""
        constraints = job.constraints or {}
        original_id = constraints.get("spot_check_for")
        if not original_id:
            return {}

        original = self.session.execute(select(Job).where(Job.id == original_id)).scalars().first()
        if not original:
            logger.warning("Spot-check job %s references missing original %s", job.id, original_id)
            return {}

        spot_output = _output_text(job.result)
        original_output = _output_text(original.result)
        # #5178: three verdicts, not two. #2690's fail-closed made an empty
        # extraction never a MATCH — correct — but the boolean then counted
        # "could not compare" as "compared and different", and the batch
        # refunds + slashes on it: an empty re-run, a status-only re-run,
        # two empty outputs, or byte-identical text under a key the
        # extractor does not read all became proof against the provider.
        # Only a non-empty comparison that DIFFERS is evidence; everything
        # the extractor cannot read is for the operator. Extraction is
        # deliberately not widened: a shape we cannot read IS not
        # comparable — guessing at keys would compare the wrong thing
        # silently.
        if not spot_output or not original_output:
            verdict = "not_comparable"
            match: bool | None = None
        elif spot_output == original_output:
            verdict = "match"
            match = True
        else:
            verdict = "different"
            match = False

        spot_hash = _hash_output(spot_output)
        original_hash = _hash_output(original_output)

        record = {
            "event": "completed",
            "timestamp": datetime.now(UTC).isoformat(),
            "original_job_id": original_id,
            "spot_check_job_id": job.id,
            "assigned_miner_id": job.assigned_miner_id,
            "match": match,
            "verdict": verdict,
            "original_output_hash": original_hash,
            "spot_output_hash": spot_hash,
            "original_output_length": len(original_output),
            "spot_output_length": len(spot_output),
        }
        _write_log(record)

        # S-3: the authoritative spot-check record is on the shadow job itself,
        # which is a server-created Job row. This separates client-writable
        # constraints on the original job from the coordinator-owned verification
        # record. get_dispute_evidence() now reads from the shadow job.
        shadow_constraints = dict(constraints)
        shadow_constraints["spot_check_result"] = record
        job.constraints = shadow_constraints
        self.session.add(job)
        self.session.commit()

        if verdict == "match":
            logger.info("Spot-check match for job %s (shadow %s)", original_id, job.id)
        elif verdict == "not_comparable":
            logger.warning(
                "Spot-check NOT COMPARABLE for job %s (shadow %s): original_len=%s spot_len=%s — manual ruling needed",
                original_id,
                job.id,
                len(original_output),
                len(spot_output),
            )
        else:
            logger.warning(
                "Spot-check MISMATCH for job %s (shadow %s): original_hash=%s spot_hash=%s",
                original_id,
                job.id,
                original_hash,
                spot_hash,
            )
        return record
