"""AUDIT-SCR-HEALTH-CHECK-SH-CURL-WITHOUT-TIMEOUT-HANGS-UPDATE-AND-SYNC-CHECK-ACCEPTS-ANY-HEIGHT-1 (#3198).

Two defects pinned here:

1. ``check_endpoint_health`` and ``check_blockchain_sync`` called ``curl``
   without ``--max-time`` — a service that accepts TCP but stalls the
   response hung ``update.sh``/``setup.sh`` mid-deploy. Every ``curl`` in
   the script must carry ``--max-time``.
2. The "sync" check passed for *any* non-zero height, so a stalled or
   forked follower reported healthy. It must compare the local head with
   the hub/peer head (``AITBC_HEALTH_HUB_URL`` or
   ``DEFAULT_PEER_RPC_URL``) within a gap threshold, mirroring
   ``aitbc sync status --gap-threshold``.
"""

import os
import re
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "monitoring" / "health_check.sh"
UPDATE_SH = Path(__file__).resolve().parents[2] / "scripts" / "deployment" / "update.sh"
SETUP_SH = Path(__file__).resolve().parents[2] / "scripts" / "deployment" / "setup.sh"

LOCAL_HEAD = '{"height":100,"hash":"0xaaa","timestamp":"2026-11-28T00:00:00"}'
HUB_HEAD = '{"height":%s,"hash":"%s","timestamp":"2026-11-28T00:00:00"}'


def _stub_curl(tmp_path, local=LOCAL_HEAD, hub=HUB_HEAD % (100, "0xaaa"), record=None):
    """curl stub: last arg is the URL; /rpc/head answers per host."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    rec = f'echo "$@" >> "{record}"' if record else ":"
    (bindir / "curl").write_text(
        "#!/bin/bash\n"
        f"{rec}\n"
        'url="${!#}"\n'
        'case "$url" in\n'
        "  *8202*|*localhost*) printf '%s' \"$LOCAL_JSON\" ;;\n"
        "  *) printf '%s' \"$HUB_JSON\" ;;\n"
        "esac\n"
    )
    (bindir / "curl").chmod(0o755)
    return bindir


def _run_blockchain_check(tmp_path, local=LOCAL_HEAD, hub=HUB_HEAD % (100, "0xaaa"), extra_env=None):
    bindir = _stub_curl(tmp_path, local=local, hub=hub)
    env = {
        **os.environ,
        "PATH": f"{bindir}:/usr/bin:/bin",
        "LOG_DIR": str(tmp_path / "log"),
        "BLOCKCHAIN_MODE": "follower",
        "AITBC_HEALTH_HUB_URL": "http://peer.invalid",
        "AITBC_HEALTH_ENV_DIR": str(tmp_path / "noetc"),
        "LOCAL_JSON": local,
        "HUB_JSON": hub,
    }
    env.update(extra_env or {})
    return subprocess.run(
        ["bash", str(SCRIPT), "blockchain"],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )


class TestCurlTimeouts:
    def test_every_curl_call_has_max_time(self):
        # Strip comments so prose mentioning curl does not count.
        for lineno, line in enumerate(SCRIPT.read_text().splitlines(), 1):
            code = line.split("#", 1)[0]
            # An invocation is `curl` followed by a flag, quote or URL —
            # prose like "curl not available" does not match.
            for call in re.findall(r'(?<![\w-])curl\s+(?=-|"|\$|http)[^|;&]*', code):
                assert "--max-time" in call, f"{SCRIPT.name}:{lineno}: {call.strip()}"

    def test_endpoint_probe_passes_max_time_to_curl(self, tmp_path):
        record = tmp_path / "curl_args.log"
        bindir = _stub_curl(tmp_path, record=record)
        (tmp_path / "bin" / "systemctl").write_text(
            '#!/bin/bash\ncase "$*" in *is-enabled*) echo enabled;; *) echo "";; esac\n'
        )
        (tmp_path / "bin" / "systemctl").chmod(0o755)
        env = {
            **os.environ,
            "PATH": f"{bindir}:/usr/bin:/bin",
            "LOG_DIR": str(tmp_path / "log"),
            "BLOCKCHAIN_MODE": "customer",  # minimal role, no systemd noise
            "REPO_ROOT": str(tmp_path),
        }
        # customer role still probes base services; stub systemctl makes them skip.
        r = subprocess.run(
            ["bash", str(SCRIPT), "endpoints"],
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )
        assert record.exists(), r.stdout + r.stderr
        for line in record.read_text().splitlines():
            assert "--max-time" in line, line

    def test_update_and_setup_wrap_health_check_in_timeout(self):
        for path in (UPDATE_SH, SETUP_SH):
            text = path.read_text()
            assert re.search(r"timeout\s+\d+\s+\"\$HEALTH_CHECK_SCRIPT\"", text), path


class TestSyncVsHub:
    def test_behind_hub_reports_divergence(self, tmp_path):
        r = _run_blockchain_check(tmp_path, hub=HUB_HEAD % (500, "0xbbb"))
        assert "behind hub by 400 blocks" in r.stdout
        assert "Blockchain current height: 100" in r.stdout

    def test_synced_with_hub_passes(self, tmp_path):
        r = _run_blockchain_check(tmp_path, hub=HUB_HEAD % (100, "0xaaa"))
        assert "synced with hub" in r.stdout
        assert "behind hub" not in r.stdout

    def test_within_gap_threshold_is_synced(self, tmp_path):
        r = _run_blockchain_check(tmp_path, hub=HUB_HEAD % (103, "0xbbb"))
        assert "synced with hub" in r.stdout

    def test_equal_height_hash_mismatch_warns_fork(self, tmp_path):
        r = _run_blockchain_check(tmp_path, hub=HUB_HEAD % (100, "0xbbb"))
        assert "head hash differs" in r.stdout

    def test_hub_unreachable_degrades_to_warning_not_failure(self, tmp_path):
        # Local head answers; only the hub fetch fails.
        bindir = tmp_path / "bin"
        bindir.mkdir(exist_ok=True)
        (bindir / "curl").write_text(
            "#!/bin/bash\n"
            'url="${!#}"\n'
            'case "$url" in\n'
            "  *8202*|*localhost*) printf '%s' \"$LOCAL_JSON\" ;;\n"
            "  *) exit 7 ;;\n"
            "esac\n"
        )
        (bindir / "curl").chmod(0o755)
        env = {
            **os.environ,
            "PATH": f"{bindir}:/usr/bin:/bin",
            "LOG_DIR": str(tmp_path / "log"),
            "BLOCKCHAIN_MODE": "follower",
            "AITBC_HEALTH_HUB_URL": "http://peer.invalid",
            "AITBC_HEALTH_ENV_DIR": str(tmp_path / "noetc"),
            "LOCAL_JSON": LOCAL_HEAD,
        }
        r = subprocess.run(
            ["bash", str(SCRIPT), "blockchain"],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )
        assert "Blockchain current height: 100" in r.stdout
        assert "Hub head unreachable" in r.stdout
        assert "sync vs hub unverified" in r.stdout
        assert r.returncode == 0

    def test_no_hub_url_skips_comparison(self, tmp_path):
        r = _run_blockchain_check(
            tmp_path,
            hub=HUB_HEAD % (99999, "0xzzz"),
            extra_env={"AITBC_HEALTH_HUB_URL": "", "AITBC_HEALTH_ENV_DIR": str(tmp_path / "noetc")},
        )
        # No DEFAULT_PEER_RPC_URL in test env files -> comparison skipped.
        assert "sync comparison skipped" in r.stdout
        assert "Blockchain current height: 100" in r.stdout
