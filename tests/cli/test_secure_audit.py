"""
Secure Audit Tests
Tests for tamper-evident audit logger
"""

import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from aitbc_cli.utils.secure_audit import SecureAuditLogger


class TestSecureAuditLogger:
    """Test SecureAuditLogger class"""

    def test_init(self):
        """Test SecureAuditLogger initialization"""
        with tempfile.TemporaryDirectory() as tmpdir:
            logger = SecureAuditLogger(log_dir=Path(tmpdir))

            assert logger.log_dir == Path(tmpdir)
            assert logger.log_file == Path(tmpdir) / "audit_secure.jsonl"
            assert logger.integrity_file == Path(tmpdir) / "integrity.json"
            assert logger.integrity_file.exists()

    def test_init_integrity(self):
        """Test integrity file initialization"""
        with tempfile.TemporaryDirectory() as tmpdir:
            logger = SecureAuditLogger(log_dir=Path(tmpdir))

            integrity_data = logger._get_integrity_data()

            assert integrity_data["genesis_hash"] is None
            assert integrity_data["last_hash"] is None
            assert integrity_data["entry_count"] == 0
            assert "created_at" in integrity_data
            assert integrity_data["version"] == "1.0"

    def test_log(self):
        """Test logging an audit event"""
        with tempfile.TemporaryDirectory() as tmpdir:
            logger = SecureAuditLogger(log_dir=Path(tmpdir))

            logger.log("test_action", {"key": "value"}, "test_user")

            # Check log file was created
            assert logger.log_file.exists()

            # Check integrity was updated
            integrity_data = logger._get_integrity_data()
            assert integrity_data["entry_count"] == 1
            assert integrity_data["genesis_hash"] is not None
            assert integrity_data["last_hash"] is not None

    def test_verify_integrity_no_log(self):
        """Test integrity verification with no log file"""
        with tempfile.TemporaryDirectory() as tmpdir:
            logger = SecureAuditLogger(log_dir=Path(tmpdir))

            is_valid, issues = logger.verify_integrity()

            assert is_valid is True
            assert "No audit log exists" in issues

    def test_get_logs_empty(self):
        """Test getting logs when empty"""
        with tempfile.TemporaryDirectory() as tmpdir:
            logger = SecureAuditLogger(log_dir=Path(tmpdir))

            logs = logger.get_logs(verify=False)

            assert logs == []

    def test_get_logs_with_entries(self):
        """Test getting logs with entries"""
        with tempfile.TemporaryDirectory() as tmpdir:
            logger = SecureAuditLogger(log_dir=Path(tmpdir))

            logger.log("action1", {"key": "value1"}, "user1")
            logger.log("action2", {"key": "value2"}, "user2")

            logs = logger.get_logs(limit=10, verify=False)

            assert len(logs) == 2
            assert logs[0]["action"] == "action1"
            assert logs[1]["action"] == "action2"

    def test_get_logs_with_filter(self):
        """Test getting logs with action filter"""
        with tempfile.TemporaryDirectory() as tmpdir:
            logger = SecureAuditLogger(log_dir=Path(tmpdir))

            logger.log("action1", {"key": "value1"}, "user1")
            logger.log("action2", {"key": "value2"}, "user2")
            logger.log("action1", {"key": "value3"}, "user3")

            logs = logger.get_logs(limit=10, action_filter="action1", verify=False)

            assert len(logs) == 2
            assert all(log["action"] == "action1" for log in logs)

    def test_search_logs(self):
        """Test searching logs"""
        with tempfile.TemporaryDirectory() as tmpdir:
            logger = SecureAuditLogger(log_dir=Path(tmpdir))

            logger.log("create_wallet", {"address": "0x123"}, "user1")
            logger.log("delete_wallet", {"address": "0x456"}, "user2")
            logger.log("create_wallet", {"address": "0x789"}, "user3")

            results = logger.search_logs("create_wallet", limit=10)

            assert len(results) == 2
            assert all("create_wallet" in str(r) for r in results)

    def test_get_chain_info(self):
        """Test getting chain information"""
        with tempfile.TemporaryDirectory() as tmpdir:
            logger = SecureAuditLogger(log_dir=Path(tmpdir))

            logger.log("test_action", {}, "test_user")

            chain_info = logger.get_chain_info()

            assert "genesis_hash" in chain_info
            assert "last_hash" in chain_info
            assert "entry_count" in chain_info
            assert chain_info["entry_count"] == 1
            assert "created_at" in chain_info
            assert "version" in chain_info

    def test_export_audit_report(self):
        """Test exporting audit report"""
        with tempfile.TemporaryDirectory() as tmpdir:
            logger = SecureAuditLogger(log_dir=Path(tmpdir))

            logger.log("action1", {"key": "value1"}, "user1")
            logger.log("action2", {"key": "value2"}, "user2")

            report = logger.export_audit_report()

            assert "audit_report" in report
            assert "integrity" in report["audit_report"]
            assert "statistics" in report["audit_report"]
            assert report["audit_report"]["statistics"]["total_entries"] == 2


class TestAuditLogDirOverride:
    """#4378: AITBC_AUDIT_LOG_DIR redirects the trail so tests/dry-runs never
    append to the real ~/.aitbc/audit hash chain; the default is unchanged."""

    def test_env_override_selects_log_dir(self, tmp_path, monkeypatch):
        target = tmp_path / "env-audit"
        monkeypatch.setenv("AITBC_AUDIT_LOG_DIR", str(target))
        logger = SecureAuditLogger()
        assert logger.log_dir == target
        assert logger.log_file == target / "audit_secure.jsonl"
        logger.log("env_action", {}, "u")
        assert logger.log_file.exists()

    def test_explicit_log_dir_beats_env(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AITBC_AUDIT_LOG_DIR", str(tmp_path / "env-audit"))
        logger = SecureAuditLogger(log_dir=tmp_path / "explicit")
        assert logger.log_dir == tmp_path / "explicit"

    def test_default_is_home_aitbc_audit(self, tmp_path, monkeypatch):
        monkeypatch.delenv("AITBC_AUDIT_LOG_DIR", raising=False)
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        logger = SecureAuditLogger()
        assert logger.log_dir == home / ".aitbc" / "audit"
        assert logger.log_dir.exists()

    def test_empty_env_falls_back_to_default(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AITBC_AUDIT_LOG_DIR", "")
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        logger = SecureAuditLogger()
        assert logger.log_dir == home / ".aitbc" / "audit"


class TestConvenienceFunctions:
    """Test convenience functions"""

    def test_log_action(self):
        """Test log_action convenience function"""
        with tempfile.TemporaryDirectory() as tmpdir:
            # Patch the global logger's log_dir
            new_logger = SecureAuditLogger(log_dir=Path(tmpdir))

            # Temporarily replace global logger
            with patch("aitbc_cli.utils.secure_audit.secure_audit_logger", new_logger):
                from aitbc_cli.utils.secure_audit import log_action

                log_action("test_action", {"key": "value"}, "test_user")

                integrity_data = new_logger._get_integrity_data()
                assert integrity_data["entry_count"] == 1

    def test_verify_audit_integrity(self):
        """Test verify_audit_integrity convenience function"""
        with tempfile.TemporaryDirectory() as tmpdir:
            new_logger = SecureAuditLogger(log_dir=Path(tmpdir))

            with patch("aitbc_cli.utils.secure_audit.secure_audit_logger", new_logger):
                from aitbc_cli.utils.secure_audit import verify_audit_integrity

                is_valid, issues = verify_audit_integrity()

                assert is_valid is True
                assert "No audit log exists" in issues

    def test_get_audit_logs(self):
        """Test get_audit_logs convenience function"""
        with tempfile.TemporaryDirectory() as tmpdir:
            new_logger = SecureAuditLogger(log_dir=Path(tmpdir))

            with patch("aitbc_cli.utils.secure_audit.secure_audit_logger", new_logger):
                from aitbc_cli.utils.secure_audit import get_audit_logs

                logs = get_audit_logs()

                assert logs == []


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
