"""Output-pin TTL retention for ffmpeg IPFS delivery (Refs #3765).

Every delivered output is pinned on the island daemon (#1786) so GC cannot
drop it — but before this fix nothing ever unpinned, so each paid transcode
added up to 4 GiB of permanent pins. These tests pin the retention rule:
each delivered CID is recorded with an unpin deadline, the sweeper issues
``pin/rm`` once the deadline passes, failed unpins stay queued for retry,
and the state file (not memory) carries the deadlines across restarts.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
import requests

_spec = importlib.util.spec_from_file_location("aitbc_ffmpeg_main_3765", Path(__file__).resolve().parents[1] / "main.py")
ffmpeg_main = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(ffmpeg_main)


class _MockResp:
    def __init__(self, *, status: int = 200, json_data: dict | None = None):
        self.status_code = status
        self._json = json_data or {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(response=self)

    def json(self) -> dict:
        return self._json


@pytest.fixture
def pin_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Point the retention state file at tmp_path and shrink the TTL."""
    state_file = tmp_path / "pins.json"
    monkeypatch.setattr(ffmpeg_main, "_PIN_STATE_PATH", str(state_file))
    monkeypatch.setattr(ffmpeg_main, "_OUTPUT_PIN_TTL_S", 3600.0)
    return state_file


def _state(path: Path) -> dict:
    return json.loads(path.read_text())["cids"]


def test_record_output_pin_persists_deadline(pin_state: Path):
    asyncio.run(ffmpeg_main._record_output_pin("bafyCID1"))
    cids = _state(pin_state)
    assert list(cids) == ["bafyCID1"]
    deadline = cids["bafyCID1"]
    assert deadline == pytest.approx(time.time() + 3600.0, abs=60)


def test_sweeper_unpins_only_expired(pin_state: Path, monkeypatch: pytest.MonkeyPatch):
    removed: list[str] = []

    def fake_unpin(cid: str) -> None:
        removed.append(cid)

    monkeypatch.setattr(ffmpeg_main, "_ipfs_unpin_cid", fake_unpin)
    asyncio.run(ffmpeg_main._record_output_pin("bafyEXPIRED"))
    asyncio.run(ffmpeg_main._record_output_pin("bafyFRESH"))
    # Age one entry past its deadline directly in the state file.
    data = json.loads(pin_state.read_text())
    data["cids"]["bafyEXPIRED"] = time.time() - 1
    pin_state.write_text(json.dumps(data))

    asyncio.run(ffmpeg_main._unpin_due_outputs())

    assert removed == ["bafyEXPIRED"]
    remaining = _state(pin_state)
    assert "bafyEXPIRED" not in remaining
    assert "bafyFRESH" in remaining


def test_sweeper_keeps_failed_unpin_queued(pin_state: Path, monkeypatch: pytest.MonkeyPatch):
    def failing_unpin(cid: str) -> None:
        raise RuntimeError("daemon down")

    monkeypatch.setattr(ffmpeg_main, "_ipfs_unpin_cid", failing_unpin)
    asyncio.run(ffmpeg_main._record_output_pin("bafySTUCK"))
    data = json.loads(pin_state.read_text())
    data["cids"]["bafySTUCK"] = time.time() - 1
    pin_state.write_text(json.dumps(data))

    asyncio.run(ffmpeg_main._unpin_due_outputs())

    assert "bafySTUCK" in _state(pin_state)


def test_ipfs_unpin_cid_calls_pin_rm(monkeypatch: pytest.MonkeyPatch):
    calls: list[tuple[str, dict]] = []

    def fake_post(url: str, **kwargs):
        calls.append((url, kwargs))
        return _MockResp()

    monkeypatch.setattr(requests, "post", fake_post)
    ffmpeg_main._ipfs_unpin_cid("bafyDOOMED")

    assert calls == [
        (
            f"{ffmpeg_main._ISLAND_IPFS_API.rstrip('/')}/api/v0/pin/rm",
            {"params": {"arg": "bafyDOOMED"}, "timeout": 120},
        )
    ]


def test_state_survives_reload(pin_state: Path):
    """Deadlines live in the file, so a process restart does not leak pins."""
    asyncio.run(ffmpeg_main._record_output_pin("bafyPERSIST"))
    reloaded = ffmpeg_main._load_pin_state()
    assert "bafyPERSIST" in reloaded


def _imported_pin_state_path(env: dict[str, str]) -> str:
    script = """
import importlib.util
import sys

spec = importlib.util.spec_from_file_location("ff_pin_state_probe", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
print(module._PIN_STATE_PATH)
"""
    repo_root = Path(__file__).resolve().parents[3]
    child_env = env.copy()
    pythonpath = [str(repo_root)]
    if child_env.get("PYTHONPATH"):
        pythonpath.append(child_env["PYTHONPATH"])
    child_env["PYTHONPATH"] = os.pathsep.join(pythonpath)
    proc = subprocess.run(
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[1] / "main.py")],
        env=child_env,
        cwd="/",
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return proc.stdout.strip().splitlines()[-1]


def test_pin_state_default_follows_data_dir_env(tmp_path: Path):
    env = os.environ.copy()
    env.pop("FFMPEG_PIN_STATE_FILE", None)
    env["AITBC_DATA_DIR"] = str(tmp_path)

    imported = _imported_pin_state_path(env)

    assert imported == str(tmp_path / "ffmpeg-output-pins.json")
    assert not os.path.realpath(imported).startswith("/var/lib/aitbc/")


def test_explicit_pin_state_file_still_wins(tmp_path: Path):
    override = tmp_path / "explicit-pins.json"
    env = os.environ.copy()
    env["AITBC_DATA_DIR"] = str(tmp_path / "data")
    env["FFMPEG_PIN_STATE_FILE"] = str(override)

    assert _imported_pin_state_path(env) == str(override)


def test_this_suite_imported_pin_state_is_not_the_live_default():
    assert os.path.realpath(ffmpeg_main._PIN_STATE_PATH) != "/var/lib/aitbc/ffmpeg-output-pins.json"


def _seed_expired(pin_state: Path, cid: str) -> None:
    """Record a pin and age it past its deadline directly in the state file."""
    asyncio.run(ffmpeg_main._record_output_pin(cid))
    data = json.loads(pin_state.read_text())
    data["cids"][cid] = time.time() - 1
    pin_state.write_text(json.dumps(data))


def test_sweeper_drops_cid_after_bounded_answered_refusals(pin_state: Path, monkeypatch: pytest.MonkeyPatch):
    """#4558: a daemon-answered refusal (HTTP error — not pinned / invalid
    cid) is deterministic; past the refusal bound the entry drops instead of
    retrying forever."""
    monkeypatch.setattr(ffmpeg_main, "_OUTPUT_PIN_MAX_REFUSALS", 3)
    ffmpeg_main._pin_refusal_counts.clear()

    def refusing_unpin(cid: str) -> None:
        raise requests.HTTPError(response=_MockResp(status=500))

    monkeypatch.setattr(ffmpeg_main, "_ipfs_unpin_cid", refusing_unpin)
    # #4558 respin: the refusal alone proves nothing — the count only moves
    # because the pin-state probe positively reports absence.
    monkeypatch.setattr(ffmpeg_main, "_ipfs_pin_absent_proven", lambda cid: True)
    _seed_expired(pin_state, "bafyFAKE")

    for _ in range(2):
        asyncio.run(ffmpeg_main._unpin_due_outputs())
        assert "bafyFAKE" in _state(pin_state)
    asyncio.run(ffmpeg_main._unpin_due_outputs())
    assert "bafyFAKE" not in _state(pin_state)
    assert ffmpeg_main._pin_refusal_counts.get("bafyFAKE") is None


def test_sweeper_transport_failures_never_count_towards_refusal_bound(pin_state: Path, monkeypatch: pytest.MonkeyPatch):
    """#4558: a daemon that never answers (connection error) leaves the pin
    state genuinely unknown — retries continue without counting, forever."""
    monkeypatch.setattr(ffmpeg_main, "_OUTPUT_PIN_MAX_REFUSALS", 3)
    ffmpeg_main._pin_refusal_counts.clear()

    def unreachable_unpin(cid: str) -> None:
        raise requests.ConnectionError("daemon down")

    monkeypatch.setattr(ffmpeg_main, "_ipfs_unpin_cid", unreachable_unpin)
    _seed_expired(pin_state, "bafyREAL")

    for _ in range(6):
        asyncio.run(ffmpeg_main._unpin_due_outputs())
        assert "bafyREAL" in _state(pin_state)
    assert ffmpeg_main._pin_refusal_counts.get("bafyREAL") is None


def test_sweeper_successful_unpin_clears_refusal_count(pin_state: Path, monkeypatch: pytest.MonkeyPatch):
    """#4558: refusal counts are per-cid consecutive — a success drops both
    the entry and any stale count."""
    monkeypatch.setattr(ffmpeg_main, "_OUTPUT_PIN_MAX_REFUSALS", 3)
    ffmpeg_main._pin_refusal_counts.clear()
    ffmpeg_main._pin_refusal_counts["bafyCID"] = 2

    monkeypatch.setattr(ffmpeg_main, "_ipfs_unpin_cid", lambda cid: None)
    _seed_expired(pin_state, "bafyCID")

    asyncio.run(ffmpeg_main._unpin_due_outputs())
    assert "bafyCID" not in _state(pin_state)
    assert ffmpeg_main._pin_refusal_counts.get("bafyCID") is None


def test_sweeper_answered_refusal_without_absence_proof_never_drops(pin_state: Path, monkeypatch: pytest.MonkeyPatch):
    """#4558 respin — the validator probe: HTTP 500 'internal daemon error'
    on the unpin with an inconclusive pin-state probe must NEVER count.
    The original diff treated any answered HTTP error as deterministic and
    dropped a real pin's record after 3 sweeps, stranding the pin forever."""
    monkeypatch.setattr(ffmpeg_main, "_OUTPUT_PIN_MAX_REFUSALS", 3)
    ffmpeg_main._pin_refusal_counts.clear()

    def refusing_unpin(cid: str) -> None:
        raise requests.HTTPError(
            response=_MockResp(status=500, json_data={"Message": "internal daemon error while reading pin state"})
        )

    monkeypatch.setattr(ffmpeg_main, "_ipfs_unpin_cid", refusing_unpin)
    monkeypatch.setattr(ffmpeg_main, "_ipfs_pin_absent_proven", lambda cid: False)
    _seed_expired(pin_state, "bafyREALPIN")

    for _ in range(8):
        asyncio.run(ffmpeg_main._unpin_due_outputs())
        assert "bafyREALPIN" in _state(pin_state)
    assert not ffmpeg_main._pin_refusal_counts


def test_pin_absent_proven_only_on_deterministic_daemon_message(monkeypatch: pytest.MonkeyPatch):
    """#4558 r3: the probe itself, against the REAL transport shape — Kubo's
    API is POST-only, so the test patches ``requests.post`` and hard-fails
    on any GET. 200 means pinned, a daemon not-pinned/invalid-cid answer or
    the malformed-CID invalid-path shape proves absence, and transport
    failure, internal errors, 405, or malformed answers are all unknown
    (never absence)."""
    import requests as real_requests

    monkeypatch.setattr(ffmpeg_main, "_ISLAND_IPFS_API", "http://ipfs.test")

    def exploding_get(*args, **kwargs):
        raise AssertionError("pin/ls over GET is answered 405 by Kubo — the probe must POST (#4558 r3)")

    def fake_post(url, params=None, timeout=None, **kwargs):
        assert url.endswith("/api/v0/pin/ls"), f"unexpected probe url {url}"
        answer = fake_post.answer
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(real_requests, "get", exploding_get)
    monkeypatch.setattr(real_requests, "post", fake_post)

    fake_post.answer = _MockResp(status=200, json_data={"Keys": {"bafyX": {}}})
    assert ffmpeg_main._ipfs_pin_absent_proven("bafyX") is False

    fake_post.answer = _MockResp(status=500, json_data={"Message": "path 'bafyX' is not pinned"})
    assert ffmpeg_main._ipfs_pin_absent_proven("bafyX") is True

    fake_post.answer = _MockResp(status=500, json_data={"Message": "pin rm: not pinned or pinned indirectly"})
    assert ffmpeg_main._ipfs_pin_absent_proven("bafyX") is True

    fake_post.answer = _MockResp(status=500, json_data={"Message": "invalid cid 'xyz'"})
    assert ffmpeg_main._ipfs_pin_absent_proven("bafyX") is True

    fake_post.answer = _MockResp(status=500, json_data={"Message": "internal daemon error while reading pin state"})
    assert ffmpeg_main._ipfs_pin_absent_proven("bafyX") is False

    fake_post.answer = _MockResp(status=503, json_data={"Message": "upstream timeout"})
    assert ffmpeg_main._ipfs_pin_absent_proven("bafyX") is False

    fake_post.answer = requests.ConnectionError("daemon down")
    assert ffmpeg_main._ipfs_pin_absent_proven("bafyX") is False


def test_pin_absent_proven_method_not_allowed_is_never_absence(monkeypatch: pytest.MonkeyPatch):
    """#4558 r3 validator reproduction 1: production Kubo answers GET
    pin/ls with 405 'Method Not Allowed'. Whatever method a future refactor
    uses, a 405 says nothing about pin state — it must never classify as
    absence, or a regression to the wrong verb would silently terminalize
    real pins."""
    import requests as real_requests

    monkeypatch.setattr(ffmpeg_main, "_ISLAND_IPFS_API", "http://ipfs.test")

    def fake_post(url, params=None, timeout=None, **kwargs):
        return _MockResp(status=405, json_data={"Message": "405 - Method Not Allowed"})

    monkeypatch.setattr(real_requests, "post", fake_post)
    assert ffmpeg_main._ipfs_pin_absent_proven("bafyX") is False


def test_pin_absent_proven_classifies_live_malformed_cid_shapes(monkeypatch: pytest.MonkeyPatch):
    """#4558 r3 validator reproduction 2: the exact live residue shapes from
    the cleaned backup — bafyTESTCID, bafycid, bafy, bafytestcid — answered
    by node2's real daemon with the deterministic malformed-CID body
    'invalid path "<cid>": path does not have enough components'. These are
    the records the row exists to terminalize; unclassified, they retry
    forever and the trap stays closed."""
    import requests as real_requests

    monkeypatch.setattr(ffmpeg_main, "_ISLAND_IPFS_API", "http://ipfs.test")

    def daemon_shaped_post(url, params=None, timeout=None, **kwargs):
        cid = (params or {}).get("arg", "")
        if cid in {"bafyTESTCID", "bafycid", "bafy", "bafytestcid"}:
            return _MockResp(
                status=500,
                json_data={
                    "Message": f'invalid path "{cid}": path does not have enough components',
                    "Code": 0,
                    "Type": "error",
                },
            )
        # a well-formed but genuinely unpinned cid answers differently
        return _MockResp(status=500, json_data={"Message": f"path '{cid}' is not pinned", "Code": 0, "Type": "error"})

    monkeypatch.setattr(real_requests, "post", daemon_shaped_post)
    for fake_cid in ("bafyTESTCID", "bafycid", "bafy", "bafytestcid"):
        assert ffmpeg_main._ipfs_pin_absent_proven(fake_cid) is True, fake_cid
    wellformed = "bafybeihdwdcefgh4dqkjv67uzcmw7ojee6xedzdetojuzjevtenxquvyku"
    assert ffmpeg_main._ipfs_pin_absent_proven(wellformed) is True  # not pinned is absence too
