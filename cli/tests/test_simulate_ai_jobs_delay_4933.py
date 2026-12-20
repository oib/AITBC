"""PLAYER-G3-SIM-AI-JOBS-DELAY0-1 (#4933):
``aitbc simulate ai-jobs --delay 0`` reported every job as failed.

``_process_simulated_jobs`` advanced the simulated clock by ``delay`` —
zero means the clock never moved, so no job ever left ``queued`` and the
still-processing leftovers were printed under "Failed Jobs". The delay
paces real-time sleeps; the simulated clock now advances by its own step
when delay is non-positive (and the iteration budget scales with the
actual step, which also un-breaks sub-0.1 delays that used to hit the
cap mid-run).
"""

from __future__ import annotations

from click.testing import CliRunner

from aitbc_cli.commands.simulate import _process_simulated_jobs, simulate
from aitbc_cli.utils.simulation import SimulatedRNG


def _jobs(n: int, duration: int, base: float = 1000.0) -> list[dict]:
    return [
        {
            "job_id": f"job_{i + 1:03d}",
            "model": "llama3",
            "status": "queued",
            "submit_time": base,
            "duration": duration,
            "wallet": "wallet_001",
        }
        for i in range(n)
    ]


def test_delay_zero_completes_every_job():
    """Unit pin: delay=0 must still move the simulated clock."""
    jobs = _jobs(3, duration=30)
    completed, processing = _process_simulated_jobs(jobs, 3, 30, 0, False, SimulatedRNG(42), 1000.0)

    assert processing == []
    assert len(completed) == 3
    assert all(j["status"] == "completed" for j in completed)


def test_delay_zero_command_reports_completions(capsys):
    """done_when: the player's exact repro — --delay 0 --seed 42."""
    runner = CliRunner()
    result = runner.invoke(
        simulate,
        [
            "ai-jobs",
            "--jobs",
            "10",
            "--models",
            "llama3,whisper",
            "--duration-range",
            "5-60",
            "--delay",
            "0",
            "--seed",
            "42",
        ],
    )

    out = result.output
    assert result.exit_code == 0, out
    assert "Completed Jobs: 10" in out
    assert "Failed Jobs: 0" in out
    assert "Average Duration:" in out


def test_positive_delay_still_completes(capsys):
    """Regression: the default pacing path is unchanged — seeded runs skip
    real sleeps, so --delay 2 still finishes deterministically."""
    jobs = _jobs(2, duration=10)
    completed, processing = _process_simulated_jobs(jobs, 2, 10, 2.0, False, SimulatedRNG(7), 500.0)

    assert processing == []
    assert len(completed) == 2
