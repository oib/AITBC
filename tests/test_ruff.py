"""
Ruff Linter Tests
Tests for ruff linter configuration and code quality validation
"""

import shutil
import subprocess
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
THIS_FILE = Path(__file__).resolve()


def get_ruff_command():
    """Get the ruff command, trying venv first then system"""
    # Try venv ruff
    venv_ruff = REPO_ROOT / "venv" / "bin" / "ruff"
    if venv_ruff.exists():
        return [str(venv_ruff)]

    # Try system ruff
    if shutil.which("ruff"):
        return ["ruff"]

    return None


def _ruff() -> list[str]:
    """ruff argv, or a skip — the old ``if ruff_cmd is None: pass`` stubs
    let every check die on ``None + [...]`` or pass vacuously (#4135)."""
    cmd = get_ruff_command()
    if cmd is None:
        pytest.skip("ruff not installed")
    return cmd


def _run_ruff(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(_ruff() + list(args), capture_output=True, text=True, cwd=REPO_ROOT, timeout=120)


class TestRuffConfiguration:
    """Test ruff linter configuration"""

    def test_ruff_is_installed(self):
        """Test that ruff is installed and available"""
        result = _run_ruff("--version")
        assert result.returncode == 0
        assert "ruff" in result.stdout.lower()

    def test_ruff_config_exists(self):
        """Test that ruff configuration exists in pyproject.toml"""
        pyproject_path = REPO_ROOT / "pyproject.toml"
        assert pyproject_path.exists()

        content = pyproject_path.read_text()
        assert "[tool.ruff]" in content

    def test_ruff_line_length_config(self):
        """Test that ruff line length is configured"""
        content = (REPO_ROOT / "pyproject.toml").read_text()
        assert "line-length = 127" in content

    def test_ruff_target_version(self):
        """Test that ruff target version is set to py313"""
        content = (REPO_ROOT / "pyproject.toml").read_text()
        assert 'target-version = "py313"' in content

    def test_ruff_lint_rules_configured(self):
        """Test that ruff lint rules are configured"""
        content = (REPO_ROOT / "pyproject.toml").read_text()
        assert "[tool.ruff.lint]" in content
        assert "select = [" in content
        assert '"E"' in content  # pycodestyle errors
        assert '"F"' in content  # pyflakes
        assert '"I"' in content  # isort
        assert '"B"' in content  # flake8-bugbear


class TestRuffLinting:
    """Test ruff linting on core modules"""

    def test_ruff_check_aitbc_module(self):
        """Repo-wide ruff check on aitbc/ must be clean — pre-commit only
        sees touched files, this is the whole-tree pin (#4135)."""
        result = _run_ruff("check", "aitbc/")
        assert result.returncode == 0, result.stdout + result.stderr

    def test_ruff_check_tests_module(self):
        """Repo-wide ruff check on tests/ must be clean."""
        result = _run_ruff("check", "tests/")
        assert result.returncode == 0, result.stdout + result.stderr

    def test_ruff_check_specific_file(self):
        """This file must itself be ruff-clean."""
        result = _run_ruff("check", str(THIS_FILE))
        assert result.returncode == 0, result.stdout + result.stderr

    def test_ruff_format_check(self):
        """This file must be ruff-format clean."""
        result = _run_ruff("format", "--check", str(THIS_FILE))
        assert result.returncode == 0, result.stdout + result.stderr


class TestRuffRules:
    """Test specific ruff rules are enforced — planted violations in
    tmp_path with an explicit --select so the check cannot pass vacuously
    (#4135)."""

    def _planted(self, tmp_path: Path, name: str, content: str, *codes: str) -> subprocess.CompletedProcess:
        planted = tmp_path / name
        planted.write_text(content)
        return _run_ruff("check", "--isolated", "--select", ",".join(codes), str(planted))

    def test_no_bare_except(self, tmp_path):
        """Bare except is caught (E722)."""
        result = self._planted(
            tmp_path,
            "planted_bare_except.py",
            "try:\n    x = 1 / 0\nexcept:\n    pass\n",
            "E722",
        )
        assert result.returncode != 0
        assert "E722" in result.stdout

    def test_unused_imports_caught(self, tmp_path):
        """Unused imports are caught (F401)."""
        result = self._planted(
            tmp_path,
            "planted_unused_import.py",
            "import os\nimport sys\n\nx = 1\n",
            "F401",
        )
        assert result.returncode != 0
        assert "F401" in result.stdout

    def test_isort_imports_caught(self, tmp_path):
        """Import order is checked (I001)."""
        result = self._planted(
            tmp_path,
            "planted_import_order.py",
            "import sys\nimport os\n",
            "I",
        )
        assert result.returncode != 0
        assert "I001" in result.stdout


class TestRuffPerformance:
    """Test ruff performance on codebase"""

    def test_ruff_check_speed(self):
        """Test that ruff check completes in reasonable time"""
        start = time.time()
        _run_ruff("check", "aitbc/testing.py")
        assert time.time() - start < 5.0

    def test_ruff_format_speed(self):
        """Test that ruff format completes in reasonable time"""
        start = time.time()
        _run_ruff("format", "--check", "aitbc/testing.py")
        assert time.time() - start < 5.0


class TestRuffIntegration:
    """Test ruff integration with other tools"""

    def test_ruff_and_black_compatibility(self):
        """ruff format --check must agree with black --check."""
        result = _run_ruff("format", "--check", str(THIS_FILE))
        assert result.returncode == 0, result.stdout + result.stderr

        black_cmd = shutil.which("black")
        if black_cmd is None:
            pytest.skip("black not installed")
        result = subprocess.run(
            [black_cmd, "--check", str(THIS_FILE)], capture_output=True, text=True, cwd=REPO_ROOT, timeout=60
        )
        assert result.returncode == 0, result.stdout + result.stderr

    def test_ruff_and_isort_compatibility(self):
        """ruff's own check must be clean; isort --check-only must agree."""
        result = _run_ruff("check", str(THIS_FILE))
        assert result.returncode == 0, result.stdout + result.stderr

        isort_cmd = shutil.which("isort")
        if isort_cmd is None:
            pytest.skip("isort not installed")
        result = subprocess.run(
            [isort_cmd, "--check-only", str(THIS_FILE)], capture_output=True, text=True, cwd=REPO_ROOT, timeout=60
        )
        assert result.returncode == 0, result.stdout + result.stderr


if __name__ == "__main__":
    import pytest

    pytest.main([__file__, "-v"])
