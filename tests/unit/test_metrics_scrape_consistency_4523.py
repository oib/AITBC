"""#4523: per-worker prometheus registries must not shard `/metrics` scrapes.

The #4510 topology fix is complete only while every repo-managed service unit
serves uvicorn from one process. These pins cover both halves of that proof:
no unit/drop-in may reintroduce a multi-worker uvicorn command, and a counter
incremented once is visible at the same value across repeated real network
scrapes.
"""

from __future__ import annotations

import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import psutil
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
RPC_RUNNER = REPO_ROOT / "apps/blockchain-node/scripts/run-rpc.sh"
PROBE_METRIC = "rpc_scrape_consistency_probe_total"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def _unit_like_files() -> list[Path]:
    paths: set[Path] = set()
    for base in ("apps", "scripts"):
        paths.update((REPO_ROOT / base).rglob("*.service"))
    paths.update((REPO_ROOT / "apps").rglob("overrides/**/*.conf"))
    return sorted(paths)


def _unquote(value: str) -> str:
    return value.strip("\"'")


def _exec_start_workers(line: str) -> str | None:
    if not line.startswith("ExecStart=") or ("uvicorn" not in line and "gunicorn" not in line):
        return None
    match = re.search(r"(?:^|\s)--workers(?:\s+|=)(\"[^\"]*\"|'[^']*'|[^\s]+)", line)
    return _unquote(match.group(1)) if match else None


def _environment_value(line: str, key: str) -> str | None:
    if not line.startswith("Environment="):
        return None
    match = re.search(rf"(?:^|[\s=\"']){re.escape(key)}\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s]+)", line)
    return _unquote(match.group(1)) if match else None


def test_repo_units_never_launch_multiple_uvicorn_workers() -> None:
    """Ratchet: no repo-managed unit or drop-in may shard metrics by worker."""
    offenders: list[str] = []
    for path in _unit_like_files():
        rel = path.relative_to(REPO_ROOT)
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            stripped = line.strip()
            workers = _exec_start_workers(stripped)
            if workers is not None and workers != "1":
                offenders.append(f"{rel}:{lineno}: --workers {workers}")
            rpc_workers = _environment_value(stripped, "RPC_WORKERS")
            if rpc_workers is not None and rpc_workers not in {"", "1"}:
                offenders.append(f"{rel}:{lineno}: RPC_WORKERS={rpc_workers}")
    assert offenders == []


def test_unit_option_parsers_cover_quoted_systemd_spellings() -> None:
    env_cases = {
        "Environment=RPC_WORKERS=2": "2",
        'Environment=RPC_WORKERS="2"': "2",
        'Environment="RPC_WORKERS=2"': "2",
        "Environment=FOO=1 RPC_WORKERS='2'": "2",
        "Environment=FOO_RPC_WORKERS=2": None,
    }
    for line, expected in env_cases.items():
        assert _environment_value(line, "RPC_WORKERS") == expected

    exec_cases = {
        "ExecStart=/opt/aitbc/venv/bin/python -m uvicorn app:app --workers 4": "4",
        'ExecStart=/opt/aitbc/venv/bin/python -m uvicorn app:app --workers="4"': "4",
        "ExecStart=/opt/aitbc/venv/bin/python -m gunicorn app:app -k uvicorn.workers.UvicornWorker --workers '4'": "4",
        "ExecStart=/opt/aitbc/venv/bin/python -m uvicorn app:app --workers 1": "1",
    }
    for line, expected in exec_cases.items():
        assert _exec_start_workers(line) == expected


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _write_probe_files(tmp_path: Path) -> Path:
    (tmp_path / "probe_app.py").write_text(
        "from fastapi import FastAPI\n"
        "from fastapi.responses import PlainTextResponse\n"
        "from prometheus_client import CONTENT_TYPE_LATEST, Counter, generate_latest\n"
        f"counter = Counter({PROBE_METRIC!r}, 'scrape consistency probe')\n"
        "app = FastAPI()\n"
        "@app.post('/increment')\n"
        "def increment():\n"
        "    counter.inc()\n"
        "    return {'ok': True}\n"
        "@app.get('/metrics')\n"
        "def metrics():\n"
        "    return PlainTextResponse(generate_latest(), media_type=CONTENT_TYPE_LATEST)\n",
        encoding="utf-8",
    )
    wrapper = tmp_path / "python-wrapper"
    wrapper.write_text(
        f"#!{sys.executable}\n"
        "import os\n"
        "import sys\n"
        "args = sys.argv[1:]\n"
        "try:\n"
        "    idx = args.index('aitbc_chain.app:app')\n"
        "except ValueError as exc:\n"
        "    raise SystemExit('run-rpc.sh no longer invokes aitbc_chain.app:app') from exc\n"
        "args[idx] = 'probe_app:app'\n"
        "os.execv(sys.executable, [sys.executable, *args])\n",
        encoding="utf-8",
    )
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
    return wrapper


def _request(url: str, *, method: str = "GET") -> tuple[int, str]:
    data = b"" if method == "POST" else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Connection": "close"})
    with urllib.request.urlopen(req, timeout=1.5) as resp:
        return resp.status, resp.read().decode("utf-8")


def _sample(body: str, name: str = PROBE_METRIC) -> float | None:
    match = re.search(rf"^{re.escape(name)}\s+([0-9.]+)$", body, re.MULTILINE)
    return float(match.group(1)) if match else None


def test_repeated_network_scrapes_see_one_increment_consistently(tmp_path: Path) -> None:
    """Run the production rpc runner against a prometheus probe app.

    The wrapper preserves run-rpc.sh's exact uvicorn argv and swaps only the
    ASGI import target. One POST lands on whichever worker the kernel picks;
    with the fixed single-process topology every later scrape must report 1.
    If a multi-worker topology returns, scrapes that land on sibling workers
    report 0/absent instead — the defect observed on hub.
    """
    wrapper = _write_probe_files(tmp_path)
    port = _free_port()
    env = os.environ.copy()
    env.update(
        {
            "AITBC_RPC_PYTHON": str(wrapper),
            "RPC_BIND_HOST": "127.0.0.1",
            "RPC_BIND_PORT": str(port),
            "PYTHONPATH": str(tmp_path) + os.pathsep + env.get("PYTHONPATH", ""),
        }
    )
    env.pop("RPC_WORKERS", None)
    env.pop("PROMETHEUS_MULTIPROC_DIR", None)
    proc = subprocess.Popen(
        ["bash", str(RPC_RUNNER)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 10
        while True:
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=1)
                raise AssertionError(f"probe server exited rc={proc.returncode}\nstdout={out}\nstderr={err}")
            try:
                status, _ = _request(base + "/metrics")
                if status == 200:
                    break
            except (OSError, urllib.error.URLError):
                if time.monotonic() >= deadline:
                    raise AssertionError("probe server did not become ready") from None
                time.sleep(0.1)

        status, _ = _request(base + "/increment", method="POST")
        assert status == 200
        scrapes = 24
        samples = [_sample(_request(base + "/metrics")[1]) for _ in range(scrapes)]
        worker_children = psutil.Process(proc.pid).children(recursive=False)
        assert samples == [1.0] * scrapes
        assert worker_children == []
    finally:
        proc.terminate()
        try:
            proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate(timeout=2)


def test_production_metrics_route_repeats_incremented_prometheus_counter(monkeypatch: pytest.MonkeyPatch) -> None:
    """The production `/metrics` route preserves one incremented counter sample."""
    from fastapi.testclient import TestClient

    from aitbc_chain.app import create_app
    from aitbc_chain.config import settings
    from aitbc_chain.metrics import escrow_change_pass_total

    monkeypatch.setattr(settings, "chain_id", "bc-2.test")
    monkeypatch.setattr(settings, "supported_chains", "bc-2.test")
    monkeypatch.setenv("AITBC_ENABLE_RATE_LIMITING", "false")

    result = "scrape_consistency_probe"
    probe = escrow_change_pass_total.labels(result=result)

    def value(body: str) -> float:
        match = re.search(
            rf"^blockchain_escrow_change_pass_total\{{[^}}]*result=\"{result}\"[^}}]*\}}\s+([0-9.]+)$",
            body,
            re.MULTILINE,
        )
        return float(match.group(1)) if match else 0.0

    with TestClient(create_app()) as client:
        before = value(client.get("/metrics").text)
        probe.inc()
        samples = [value(client.get("/metrics").text) for _ in range(6)]
    assert samples == [before + 1.0] * 6
