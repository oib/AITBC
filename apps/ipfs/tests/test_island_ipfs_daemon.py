"""Tests for island_ipfs_daemon argument validation (#1451, #1454)."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import island_ipfs_daemon as daemon  # noqa: E402


def test_repo_path_rejects_traversal() -> None:
    for bad in ("../escape", "..", "a/b", "a\\b", ".", "", "a b", "..%2f..%2fetc"):
        with pytest.raises(ValueError):
            daemon._repo_path(bad)


def test_repo_path_accepts_normal_ids() -> None:
    path = daemon._repo_path("island-01")
    assert path.name == "island-01"
    assert path.parent.name == "ipfs-island"


def test_main_rejects_bad_island_id_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AITBC_DATA_DIR", "/tmp/aitbc-test-data")
    rc = daemon.main(["--island-id", "../../etc/evil"])
    assert rc == 2


def test_main_rejects_out_of_range_ports(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AITBC_DATA_DIR", "/tmp/aitbc-test-data")
    for flag in ("--api-port", "--gateway-port", "--swarm-port"):
        assert daemon.main(["--island-id", "ok-island", flag, "99999"]) == 2
        assert daemon.main(["--island-id", "ok-island", flag, "0"]) == 2
        assert daemon.main(["--island-id", "ok-island", flag, "-1"]) == 2


def test_resolve_repo_arg_rejects_foreign_path(tmp_path, monkeypatch):
    """#1670: --repo must name the island-derived repo, nothing else."""
    monkeypatch.setenv("AITBC_DATA_DIR", str(tmp_path))
    for bad in ("/etc/ipfs", str(tmp_path / "other"), "/tmp", "relative/dir"):
        with pytest.raises(ValueError, match="does not match the island repo path"):
            daemon._resolve_repo_arg(bad, "ok-island")


def test_resolve_repo_arg_accepts_canonical_path(tmp_path, monkeypatch):
    monkeypatch.setenv("AITBC_DATA_DIR", str(tmp_path))
    expected = tmp_path / "ipfs-island" / "ok-island"
    assert daemon._resolve_repo_arg(str(expected), "ok-island") == expected.resolve()


def test_main_rejects_repo_path_mismatch(monkeypatch, tmp_path):
    monkeypatch.setenv("AITBC_DATA_DIR", str(tmp_path))
    rc = daemon.main(["--island-id", "ok-island", "--repo", "/tmp/evil-repo"])
    assert rc == 2
    assert not Path("/tmp/evil-repo").exists()


def test_set_island_config_writes_atomically(tmp_path):
    """#1670: config rewrite is write-then-rename, no truncated config."""
    import json as _json

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "config").write_text(_json.dumps({"Existing": {"Key": 1}}))
    daemon._set_island_config(repo, 5002, 8081, 4002, ["/ip4/1.2.3.4/tcp/4002"])
    config = _json.loads((repo / "config").read_text())
    assert config["Existing"]["Key"] == 1
    assert config["Addresses"]["API"] == "/ip4/127.0.0.1/tcp/5002"
    assert config["AutoConf"] == {"Enabled": False}
    # #4057: the wrapper owns Bootstrap — 'auto' can never survive with
    # AutoConf off (Kubo exits "no usable bootstrap peers" on a fresh repo).
    assert config["Bootstrap"] == []
    # #1951: no 'auto' placeholders may survive — they ERROR under pnet.
    assert config["AutoTLS"] == {"Enabled": False}
    assert config["DNS"] == {"Resolvers": {}}
    assert config["Routing"]["Type"] == "dht"
    assert config["Routing"]["DelegatedRouters"] == []
    assert config["Ipns"]["DelegatedPublishers"] == []
    assert not (repo / "config.tmp").exists()


def test_set_island_config_replaces_auto_and_writes_bootstrap(tmp_path):
    """#4057: a fresh `ipfs init` repo carries Bootstrap: ["auto"]; the
    wrapper must replace it with the configured peers — or [] — never
    leave the AutoConf-only placeholder behind."""
    import json as _json

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "config").write_text(_json.dumps({"Bootstrap": ["auto"], "Addresses": {}}))
    peers = ["/ip4/10.0.0.1/tcp/4002/p2p/12D3KooW"]
    daemon._set_island_config(repo, 5002, 8081, 4002, bootstrap=peers)
    config = _json.loads((repo / "config").read_text())
    assert config["Bootstrap"] == peers
    assert "auto" not in config["Bootstrap"]


def test_valid_bootstrap_addrs_drops_malformed():
    good = "/ip4/10.0.0.1/tcp/4002/p2p/12D3KooW"
    assert daemon._valid_bootstrap_addrs([good, "not-a-multiaddr", "/ip4/bad"]) == [good, "/ip4/bad"]


def test_run_scrubs_service_env(monkeypatch):
    """#1774: ipfs CLI children get the allowlisted env, not os.environ."""
    monkeypatch.setenv("AITBC_TEST_SECRET", "hunter2")
    monkeypatch.setenv("IPFS_CUSTOM", "kept")
    captured = {}

    class _Proc:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, env=None, check=True, capture_output=True, text=True):
        captured["env"] = env
        return _Proc()

    monkeypatch.setattr(daemon.subprocess, "run", fake_run)
    daemon._run(["ipfs", "version"])
    env = captured["env"]
    assert "AITBC_TEST_SECRET" not in env
    assert env.get("IPFS_CUSTOM") == "kept"
    assert "PATH" in env


def test_ipfs_cli_uses_configured_daemon_api(tmp_path, monkeypatch):
    """#4479: probe CLI calls must not open repo.lock while the daemon starts."""
    import json as _json

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "config").write_text(_json.dumps({"Addresses": {"API": "/ip4/127.0.0.1/tcp/5002"}}))
    captured = {}

    class _Proc:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return _Proc()

    monkeypatch.setattr(daemon.subprocess, "run", fake_run)
    assert daemon._ipfs_cli(repo, ["id", "-f", "<id>"], 5) is not None
    assert captured["cmd"][1] == "--api=/ip4/127.0.0.1/tcp/5002"
    assert captured["cmd"][-3:] == ["id", "-f", "<id>"]
    assert captured["kwargs"]["env"]["IPFS_PATH"] == str(repo)


# ── #4059: ISLAND_SWARM_KEY must never silently destroy a valid key ────────


def _key(hex_digit: str = "a") -> str:
    return f"/key/swarm/psk/1.0.0/\n/base16/\n{hex_digit * 64}\n"


def test_swarm_key_valid_format_accepted(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    daemon._write_swarm_key(repo, _key(), allow_generate=False)
    assert (repo / "swarm.key").read_text() == _key()
    assert (repo / "swarm.key").stat().st_mode & 0o777 == 0o600
    assert not (repo / "swarm.key.tmp").exists()


def test_swarm_key_malformed_refused_before_write(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    valid = _key("b")
    (repo / "swarm.key").write_text(valid)
    for bad in ("a" * 64, "/key/swarm/psk/1.0.0/\n/base16/\nnot-hex", "single line paste"):
        with pytest.raises(RuntimeError, match="not a valid swarm key"):
            daemon._write_swarm_key(repo, bad)
        assert (repo / "swarm.key").read_text() == valid, bad


def test_swarm_key_different_key_refused_without_rotate(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "swarm.key").write_text(_key("c"))
    with pytest.raises(RuntimeError, match="Refusing to replace"):
        daemon._write_swarm_key(repo, _key("d"))
    assert (repo / "swarm.key").read_text() == _key("c")


def test_swarm_key_rotate_flag_replaces(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "swarm.key").write_text(_key("c"))
    daemon._write_swarm_key(repo, _key("d"), allow_rotate=True)
    assert (repo / "swarm.key").read_text() == _key("d")


def test_swarm_key_same_key_is_idempotent(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    daemon._write_swarm_key(repo, _key("e"))
    daemon._write_swarm_key(repo, _key("e"))  # no rotate flag needed
    assert (repo / "swarm.key").read_text() == _key("e")


def test_swarm_key_trailing_whitespace_normalized(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    daemon._write_swarm_key(repo, _key("f") + "\n\n  ")
    assert (repo / "swarm.key").read_text() == _key("f")


# ── #4058: hub default must not mint silently; missing key fails loudly ────


def test_swarm_key_generate_logs_fingerprint(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    with patch.object(daemon.logger, "warning") as warn:
        daemon._write_swarm_key(repo, None, allow_generate=True)
    assert (repo / "swarm.key").exists()
    assert warn.call_count == 1
    msg = warn.call_args.args[0] % warn.call_args.args[1:]
    assert "fingerprint" in msg
    # fingerprint is a sha256 prefix of the minted key — not the key itself
    assert daemon._swarm_key_fingerprint((repo / "swarm.key").read_text()) in msg
    assert (repo / "swarm.key").read_text() not in msg


def test_main_missing_key_non_hub_fails_before_init(tmp_path, monkeypatch):
    monkeypatch.setenv("AITBC_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("ISLAND_SWARM_KEY", raising=False)
    monkeypatch.delenv("ISLAND_IPFS_HUB", raising=False)
    repo = tmp_path / "ipfs-island" / "ok-island"
    assert daemon.main(["--island-id", "ok-island"]) == 1
    assert not repo.exists(), "ipfs init must not run without a swarm key"


def test_main_malformed_env_key_fails_before_init(tmp_path, monkeypatch):
    monkeypatch.setenv("AITBC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ISLAND_SWARM_KEY", "one-line-paste")
    repo = tmp_path / "ipfs-island" / "ok-island"
    assert daemon.main(["--island-id", "ok-island"]) == 2
    assert not repo.exists()


def test_main_hub_still_generates(tmp_path, monkeypatch):
    """Hub opt-in keeps working: ISLAND_IPFS_HUB=true mints + logs."""
    monkeypatch.setenv("AITBC_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("ISLAND_SWARM_KEY", raising=False)
    monkeypatch.setenv("ISLAND_IPFS_HUB", "true")
    monkeypatch.setenv("ISLAND_IPFS_SWARM_PROBE", "0")  # no watchdog thread under test
    repo = tmp_path / "ipfs-island" / "ok-island"
    # _init_repo would call the real ipfs binary — stub it; the daemon
    # launch gets a fake proc so main() returns cleanly.
    monkeypatch.setattr(daemon, "_init_repo", lambda r: r.mkdir(parents=True, exist_ok=True))
    monkeypatch.setattr(daemon, "_set_island_config", lambda *a, **k: None)

    class _Proc:
        returncode = 0
        stdout = []

        def wait(self):
            return 0

    monkeypatch.setattr(daemon.subprocess, "Popen", lambda *a, **k: _Proc())
    assert daemon.main(["--island-id", "ok-island"]) == 0
    assert (repo / "swarm.key").exists()


def test_run_logs_kubo_stderr_on_failure(monkeypatch, caplog):
    """#4064: a failed check=True run surfaces Kubo's stderr through the
    logger instead of letting capture_output swallow it."""
    import logging

    def _fail(cmd, env=None, check=True, capture_output=True, text=True):
        raise daemon.subprocess.CalledProcessError(3, cmd, stderr="ipfs init: no space left on device")

    monkeypatch.setattr(daemon.subprocess, "run", _fail)
    with caplog.at_level(logging.ERROR):
        with pytest.raises(daemon.subprocess.CalledProcessError):
            daemon._run(["ipfs", "init"])
    assert "no space left on device" in caplog.text


def test_init_repo_failure_returns_nonzero(tmp_path, monkeypatch):
    """#4064: `ipfs init` failure is a provisioning error — non-zero exit,
    not a bare CalledProcessError traceback out of main()."""

    def _fail(cmd, env=None, check=True, capture_output=True, text=True):
        raise daemon.subprocess.CalledProcessError(1, cmd, stderr="permission denied")

    monkeypatch.setattr(daemon.subprocess, "run", _fail)
    assert daemon._init_repo(tmp_path / "repo") == 1


def test_main_init_failure_exits_nonzero(tmp_path, monkeypatch):
    """End-to-end: hub-mode island whose `ipfs init` fails exits 1."""
    monkeypatch.setenv("AITBC_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("ISLAND_SWARM_KEY", raising=False)
    monkeypatch.setenv("ISLAND_IPFS_HUB", "true")

    def _fail(cmd, env=None, check=True, capture_output=True, text=True):
        raise daemon.subprocess.CalledProcessError(1, cmd, stderr="disk full")

    monkeypatch.setattr(daemon.subprocess, "run", _fail)
    assert daemon.main(["--island-id", "ok-island"]) == 1


def test_run_passes_golog_env(monkeypatch):
    """#4066: GOLOG_* reaches ipfs CLI children; unrelated vars stay scrubbed."""
    monkeypatch.setenv("GOLOG_LOG_LEVEL", "debug")
    monkeypatch.setenv("AITBC_TEST_SECRET", "hunter2")
    captured = {}

    class _Proc:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, env=None, check=True, capture_output=True, text=True):
        captured["env"] = env
        return _Proc()

    monkeypatch.setattr(daemon.subprocess, "run", fake_run)
    daemon._run(["ipfs", "version"])
    env = captured["env"]
    assert env.get("GOLOG_LOG_LEVEL") == "debug"
    assert "AITBC_TEST_SECRET" not in env


def test_daemon_env_passes_golog(tmp_path, monkeypatch):
    """#4066: the `ipfs daemon` child gets GOLOG_* from the unit env file —
    the island daemon's log level is operator-tunable after all."""
    monkeypatch.setenv("AITBC_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("ISLAND_SWARM_KEY", raising=False)
    monkeypatch.setenv("ISLAND_IPFS_HUB", "true")
    monkeypatch.setenv("ISLAND_IPFS_SWARM_PROBE", "0")  # no watchdog thread under test
    monkeypatch.setenv("GOLOG_LOG_LEVEL", "info")
    monkeypatch.setattr(daemon, "_init_repo", lambda r: r.mkdir(parents=True, exist_ok=True))
    monkeypatch.setattr(daemon, "_set_island_config", lambda *a, **k: None)
    captured = {}

    class _Proc:
        returncode = 0
        stdout = []

        def wait(self):
            return 0

    def fake_popen(cmd, **kwargs):
        captured["env"] = kwargs.get("env", {})
        return _Proc()

    monkeypatch.setattr(daemon.subprocess, "Popen", fake_popen)
    assert daemon.main(["--island-id", "ok-island"]) == 0
    env = captured["env"]
    assert env.get("GOLOG_LOG_LEVEL") == "info"
    assert env.get("IPFS_FORCE_PNET") == "1"
    assert "AITBC_TEST_SECRET" not in env


# ── #4473: directional bitswap wedge watchdog ──────────────────────────────


def _proc(rc=0, out=""):
    class _P:
        returncode = rc
        stdout = out
        stderr = ""

    return _P()


def test_health_content_names_peer():
    assert daemon._health_content("12D3KooWABC") == "aitbc-ipfs-health:12D3KooWABC"


def test_health_cid_uses_only_hash_and_parses(tmp_path, monkeypatch):
    calls = []

    def fake_cli(repo, args, timeout, stdin_text=None):
        calls.append((args, stdin_text))
        return _proc(0, "QmHealthCid\n")

    monkeypatch.setattr(daemon, "_ipfs_cli", fake_cli)
    assert daemon._health_cid(tmp_path, "peer1") == "QmHealthCid"
    args, stdin_text = calls[0]
    assert "--only-hash" in args and "-Q" in args
    assert stdin_text == "aitbc-ipfs-health:peer1"


def test_health_cid_none_on_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "_ipfs_cli", lambda *a, **k: _proc(1))
    assert daemon._health_cid(tmp_path, "peer1") is None
    monkeypatch.setattr(daemon, "_ipfs_cli", lambda *a, **k: None)
    assert daemon._health_cid(tmp_path, "peer1") is None


def test_swarm_peers_parses_multiaddrs(tmp_path, monkeypatch):
    out = "/ip4/10.0.0.1/tcp/4002/p2p/12D3PeerA\n/ip4/10.0.0.2/tcp/4002/p2p/12D3PeerB\nnot-a-multiaddr-line\n"
    monkeypatch.setattr(daemon, "_ipfs_cli", lambda *a, **k: _proc(0, out))
    assert daemon._swarm_peers(tmp_path) == [
        ("12D3PeerA", "/ip4/10.0.0.1/tcp/4002/p2p/12D3PeerA"),
        ("12D3PeerB", "/ip4/10.0.0.2/tcp/4002/p2p/12D3PeerB"),
    ]


def test_peer_provides_matches_peer_id(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "_ipfs_cli", lambda *a, **k: _proc(0, "QmX <---> 12D3PeerA\n"))
    assert daemon._peer_provides(tmp_path, "QmX", "12D3PeerA", 5) is True
    assert daemon._peer_provides(tmp_path, "QmX", "12D3PeerB", 5) is False
    monkeypatch.setattr(daemon, "_ipfs_cli", lambda *a, **k: None)
    assert daemon._peer_provides(tmp_path, "QmX", "12D3PeerA", 5) is None


def test_fetch_health_evicts_then_cats(tmp_path, monkeypatch):
    calls = []

    def fake_cli(repo, args, timeout, stdin_text=None):
        calls.append(args)
        if args[0] == "cat":
            return _proc(0, "aitbc-ipfs-health:x")
        return _proc(0)

    monkeypatch.setattr(daemon, "_ipfs_cli", fake_cli)
    assert daemon._fetch_health(tmp_path, "QmX", 5) is True
    assert calls[0][:2] == ["block", "rm"] and calls[1][0] == "cat"


def test_probe_peer_ok_skips_heal(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "_health_cid", lambda *a, **k: "QmX")
    monkeypatch.setattr(daemon, "_fetch_health", lambda *a, **k: True)
    monkeypatch.setattr(daemon, "_heal_conn", lambda *a, **k: pytest.fail("must not heal"))
    assert daemon._probe_peer(tmp_path, "p1", "/ip4/1.1.1.1/tcp/1/p2p/p1", 5) == "ok"


def test_probe_peer_unserved_does_not_bounce(tmp_path, monkeypatch):
    """A peer that never pinned its health object (pre-#4473 build) must
    not get its healthy conn bounced every interval."""
    monkeypatch.setattr(daemon, "_health_cid", lambda *a, **k: "QmX")
    monkeypatch.setattr(daemon, "_fetch_health", lambda *a, **k: False)
    monkeypatch.setattr(daemon, "_peer_provides", lambda *a, **k: False)
    monkeypatch.setattr(daemon, "_heal_conn", lambda *a, **k: pytest.fail("must not heal"))
    assert daemon._probe_peer(tmp_path, "p1", "/ip4/1.1.1.1/tcp/1/p2p/p1", 5) == "unserved"


def test_probe_peer_heals_and_recovers(tmp_path, monkeypatch):
    heals = []
    monkeypatch.setattr(daemon, "_health_cid", lambda *a, **k: "QmX")
    monkeypatch.setattr(daemon, "_peer_provides", lambda *a, **k: True)
    monkeypatch.setattr(daemon.time, "sleep", lambda s: None)
    monkeypatch.setattr(daemon, "_heal_conn", lambda repo, addr: heals.append(addr))
    monkeypatch.setattr(daemon, "_fetch_health", lambda *a, **k: len(heals) > 0)
    assert daemon._probe_peer(tmp_path, "p1", "/ip4/1.1.1.1/tcp/1/p2p/p1", 5) == "healed"
    assert heals == ["/ip4/1.1.1.1/tcp/1/p2p/p1"]


def test_probe_peer_wedge_when_heal_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "_health_cid", lambda *a, **k: "QmX")
    monkeypatch.setattr(daemon, "_peer_provides", lambda *a, **k: True)
    monkeypatch.setattr(daemon.time, "sleep", lambda s: None)
    monkeypatch.setattr(daemon, "_heal_conn", lambda *a, **k: None)
    monkeypatch.setattr(daemon, "_fetch_health", lambda *a, **k: False)
    assert daemon._probe_peer(tmp_path, "p1", "/ip4/1.1.1.1/tcp/1/p2p/p1", 5) == "wedge"


def test_probe_peer_unknown_providers_still_heals(tmp_path, monkeypatch):
    """findprovs itself failing (None) must not be read as 'does not
    provide' — a real wedge would be skipped forever."""
    monkeypatch.setattr(daemon, "_health_cid", lambda *a, **k: "QmX")
    monkeypatch.setattr(daemon, "_peer_provides", lambda *a, **k: None)
    monkeypatch.setattr(daemon.time, "sleep", lambda s: None)
    monkeypatch.setattr(daemon, "_fetch_health", lambda *a, **k: False)
    monkeypatch.setattr(daemon, "_heal_conn", lambda *a, **k: None)
    assert daemon._probe_peer(tmp_path, "p1", "/ip4/1.1.1.1/tcp/1/p2p/p1", 5) == "wedge"


def test_probe_cycle_skips_self_and_counts_wedges(tmp_path, monkeypatch):
    streak = {}
    monkeypatch.setattr(
        daemon,
        "_swarm_peers",
        lambda *a, **k: [
            ("self", "/ip4/0.0.0.0/tcp/1/p2p/self"),
            ("p1", "/ip4/1.1.1.1/tcp/1/p2p/p1"),
        ],
    )
    seen = []
    monkeypatch.setattr(daemon, "_probe_peer", lambda repo, pid, addr, t: seen.append(pid) or "wedge")
    daemon._probe_cycle(tmp_path, "self", 5, streak)
    assert seen == ["p1"]
    assert streak == {"p1": 1}
    daemon._probe_cycle(tmp_path, "self", 5, streak)
    assert streak == {"p1": 2}


def test_probe_cycle_clears_streak_on_recovery(tmp_path, monkeypatch):
    streak = {"p1": 3}
    monkeypatch.setattr(daemon, "_swarm_peers", lambda *a, **k: [("p1", "/ip4/1.1.1.1/tcp/1/p2p/p1")])
    monkeypatch.setattr(daemon, "_probe_peer", lambda *a, **k: "ok")
    daemon._probe_cycle(tmp_path, "self", 5, streak)
    assert streak == {}


def test_ensure_own_health_pin_adds_and_pins(tmp_path, monkeypatch):
    calls = []

    def fake_cli(repo, args, timeout, stdin_text=None):
        calls.append(args)
        if args[0] == "add":
            return _proc(0, "QmOwn\n")
        return _proc(0)

    monkeypatch.setattr(daemon, "_ipfs_cli", fake_cli)
    assert daemon._ensure_own_health_pin(tmp_path, "ownpeer") is True
    assert calls[0][0] == "add" and calls[1] == ["pin", "add", "QmOwn"]


def test_start_swarm_probe_disabled_by_env(monkeypatch):
    monkeypatch.setenv("ISLAND_IPFS_SWARM_PROBE", "0")
    started = []
    monkeypatch.setattr(daemon.threading, "Thread", lambda **k: started.append(k))
    daemon._start_swarm_probe(Path("/tmp/x"))
    assert started == []


def test_start_swarm_probe_spawns_daemon_thread(monkeypatch):
    monkeypatch.delenv("ISLAND_IPFS_SWARM_PROBE", raising=False)
    started = []

    class _T:
        def __init__(self, **kwargs):
            started.append(kwargs)

        def start(self):
            pass

    monkeypatch.setattr(daemon.threading, "Thread", _T)
    daemon._start_swarm_probe(Path("/tmp/x"))
    assert len(started) == 1 and started[0]["daemon"] is True


def test_swarm_probe_loop_gives_up_without_api(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "_own_peer_id", lambda *a, **k: None)
    monkeypatch.setattr(daemon.time, "sleep", lambda s: None)
    # api_wait=0 -> deadline already passed -> immediate return
    assert daemon._swarm_probe_loop(tmp_path, 1, 1, api_wait=0) is None
