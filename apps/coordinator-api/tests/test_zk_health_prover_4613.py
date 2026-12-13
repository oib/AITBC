"""Pins for the /v1/zk/health prover probe (#4613).

Circuits loading is not proof the prover can run: every generate/verify call
is a ``node`` subprocess resolving snarkjs through SNARKJS_NODE_PATH. The
sandbox rebuild shipped artifacts without the runtime and /zk/health kept
reporting healthy while ZK-gated jobs failed on a missing ``node``.
"""

from __future__ import annotations

import subprocess
from unittest.mock import MagicMock, patch

from coordinator_api.contexts.zk_applications.routers import zk_proofs as zk_router
from coordinator_api.contexts.zk_applications.services import zk_proofs as zk_svc


def _service() -> zk_svc.ZKProofService:
    # prover_status touches no instance state — a bare instance is enough and
    # avoids loading real circuit artifacts in a unit test.
    return zk_svc.ZKProofService.__new__(zk_svc.ZKProofService)


def _proc(version: str = "v24.24.0") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=["node", "--version"], returncode=0, stdout=version + "\n", stderr="")


class TestProverStatus:
    def test_all_legs_present_is_ready(self):
        with (
            patch.object(zk_svc.shutil, "which", return_value="/usr/local/bin/node"),
            patch.object(zk_svc.subprocess, "run", return_value=_proc()),
            patch.object(zk_svc, "snarkjs_available", return_value=True),
            patch.object(zk_svc, "poseidon_lite_available", return_value=True),
        ):
            status = _service().prover_status()
        assert status["ready"] is True
        assert status["node"] is True
        assert status["node_version"] == "v24.24.0"
        assert status["snarkjs"] is True
        assert status["poseidon_lite"] is True

    def test_missing_node_binary_is_not_ready(self):
        with (
            patch.object(zk_svc.shutil, "which", return_value=None),
            patch.object(zk_svc.subprocess, "run") as run,
            patch.object(zk_svc, "snarkjs_available", return_value=True),
            patch.object(zk_svc, "poseidon_lite_available", return_value=True),
        ):
            status = _service().prover_status()
        run.assert_not_called()
        assert status["ready"] is False
        assert status["node"] is False
        assert status["node_path"] is None

    def test_node_without_snarkjs_is_not_ready(self):
        with (
            patch.object(zk_svc.shutil, "which", return_value="/usr/bin/node"),
            patch.object(zk_svc.subprocess, "run", return_value=_proc()),
            patch.object(zk_svc, "snarkjs_available", return_value=False),
            patch.object(zk_svc, "poseidon_lite_available", return_value=True),
        ):
            status = _service().prover_status()
        assert status["ready"] is False
        assert status["node"] is True
        assert status["snarkjs"] is False

    def test_node_version_failure_counts_as_missing(self):
        boom = subprocess.CompletedProcess(args=["node"], returncode=1, stdout="", stderr="boom")
        with (
            patch.object(zk_svc.shutil, "which", return_value="/usr/bin/node"),
            patch.object(zk_svc.subprocess, "run", return_value=boom),
            patch.object(zk_svc, "snarkjs_available", return_value=True),
            patch.object(zk_svc, "poseidon_lite_available", return_value=True),
        ):
            status = _service().prover_status()
        assert status["ready"] is False
        assert status["node"] is False
        assert status["node_version"] is None

    def test_node_spawn_error_counts_as_missing(self):
        with (
            patch.object(zk_svc.shutil, "which", return_value="/usr/bin/node"),
            patch.object(zk_svc.subprocess, "run", side_effect=OSError("exec failed")),
            patch.object(zk_svc, "snarkjs_available", return_value=True),
            patch.object(zk_svc, "poseidon_lite_available", return_value=True),
        ):
            status = _service().prover_status()
        assert status["ready"] is False
        assert status["node"] is False


class TestHealthEndpoint:
    def _service_mock(self, *, enabled: bool, ready: bool) -> MagicMock:
        svc = MagicMock()
        svc.is_enabled.return_value = enabled
        svc.available_circuits = {"receipt_public": {}} if enabled else {}
        svc.prover_status.return_value = {
            "node": ready,
            "node_path": "/usr/local/bin/node" if ready else None,
            "node_version": "v24.24.0" if ready else None,
            "snarkjs": ready,
            "poseidon_lite": ready,
            "ready": ready,
        }
        return svc

    def test_enabled_and_prover_ready_is_healthy(self):
        with patch.object(zk_router, "zk_proof_service", self._service_mock(enabled=True, ready=True)):
            result = zk_router.health_check(request=None)
        assert result["status"] == "healthy"
        assert result["prover"]["ready"] is True
        assert result["available_circuits"] == ["receipt_public"]

    def test_enabled_without_prover_is_degraded(self):
        # The #4613 shape: circuits loaded, node runtime absent.
        with patch.object(zk_router, "zk_proof_service", self._service_mock(enabled=True, ready=False)):
            result = zk_router.health_check(request=None)
        assert result["status"] == "degraded"
        assert result["prover"]["ready"] is False
        assert result["prover"]["node"] is False

    def test_disabled_stays_disabled(self):
        with patch.object(zk_router, "zk_proof_service", self._service_mock(enabled=False, ready=False)):
            result = zk_router.health_check(request=None)
        assert result["status"] == "disabled"
