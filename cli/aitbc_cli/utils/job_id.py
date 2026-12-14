"""Job/task id classification for CLI output (#4696 JOBID-PREFIX-UX-1).

Job ids minted by different subsystems carry different prefixes, but the
prefixes were never surfaced — a ``sw_job_…`` escrow id and a coordinator
``job-…``/bare-hex id looked interchangeable in CLI output. ``job_kind``
classifies an id by its minting prefix so list/status renderers can show
which subsystem owns it.
"""

from __future__ import annotations

import re

_HEX_ID = re.compile(r"^[0-9a-fA-F]{8,64}$")


def job_kind(job_id: str | None) -> str:
    """Classify a job/task id by its minting prefix.

    Returns one of ``"market"`` (``sw_job_…`` — market-minted, escrow-backed),
    ``"agent-task"`` (``atask_…`` — agent-coordinator tasks), ``"coordinator"``
    (coordinator-minted: bare uuid hex, ``job-…``/``job_…``/``manual_…``), or
    ``"unknown"``.
    """
    if not job_id:
        return "unknown"
    if job_id.startswith("sw_job_"):
        return "market"
    if job_id.startswith("atask_"):
        return "agent-task"
    if job_id.startswith(("job-", "job_", "manual_")) or _HEX_ID.match(job_id):
        return "coordinator"
    return "unknown"
