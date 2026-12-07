"""
Tamper-Evident Audit Logger
Provides cryptographic integrity for audit logs
"""

import json
import logging
import os
import secrets
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


class SecureAuditLogger:
    """
    Tamper-evident audit logger with cryptographic integrity
    Each entry includes hash of previous entry for chain integrity
    """

    def __init__(self, log_dir: Path | None = None):
        # #4378: resolution order is explicit arg > AITBC_AUDIT_LOG_DIR >
        # ~/.aitbc/audit. The env override lets tests, pins and dry-runs
        # redirect the trail so simulated events never append to the real
        # hash-chained log on the host.
        if log_dir is None:
            env_dir = os.environ.get("AITBC_AUDIT_LOG_DIR")
            log_dir = Path(env_dir).expanduser() if env_dir else Path.home() / ".aitbc" / "audit"
        self.log_dir = log_dir
        self.log_dir.mkdir(parents=True, exist_ok=True)
        # The audit trail records who did what with wallets and keys, and the integrity
        # file is what makes it tamper-evident. mkdir and open() both apply the process
        # umask (commonly 0755/0644), so without this both were world-readable: any local
        # user could read the trail, and the hash chain offers no protection against
        # someone who can also rewrite it.
        self._restrict(self.log_dir, 0o700)
        self.log_file = self.log_dir / "audit_secure.jsonl"
        self.integrity_file = self.log_dir / "integrity.json"

        # Initialize integrity tracking
        self._init_integrity()
        self._restrict(self.log_file, 0o600)
        self._restrict(self.integrity_file, 0o600)

    @staticmethod
    def _restrict(path: Path, mode: int) -> None:
        """Best-effort permission tightening; never block auditing on a chmod failure."""
        try:
            if path.exists():
                path.chmod(mode)
        except OSError:  # pragma: no cover - platform/filesystem dependent
            pass

    def _init_integrity(self):
        """Initialize integrity tracking"""
        if not self.integrity_file.exists():
            integrity_data = {
                "genesis_hash": None,
                "last_hash": None,
                "entry_count": 0,
                "created_at": datetime.now(UTC).isoformat(),
                "version": "1.0",
            }
            # Created 0600 directly; a later chmod would leave a readable window.
            fd = os.open(self.integrity_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(integrity_data, f, indent=2)

    def _get_integrity_data(self) -> dict[str, Any]:
        """Get current integrity data"""
        with open(self.integrity_file) as f:
            return json.load(f)  # type: ignore[no-any-return]

    def _update_integrity(self, entry_hash: str):
        """Update integrity tracking"""
        integrity_data = self._get_integrity_data()

        if integrity_data["genesis_hash"] is None:
            integrity_data["genesis_hash"] = entry_hash

        integrity_data["last_hash"] = entry_hash
        integrity_data["entry_count"] += 1
        integrity_data["last_updated"] = datetime.now(UTC).isoformat()

        with open(self.integrity_file, "w") as f:
            json.dump(integrity_data, f, indent=2)

    def _create_entry_hash(self, entry: dict, previous_hash: str | None = None) -> str:
        """
        Create cryptographic hash for audit entry

        Args:
            entry: Audit entry data
            previous_hash: Hash of previous entry for chain integrity

        Returns:
            Entry hash
        """
        # Create canonical representation
        entry_data = {
            "timestamp": entry["timestamp"],
            "action": entry["action"],
            "user": entry["user"],
            "details": entry["details"],
            "previous_hash": previous_hash,
            "nonce": entry.get("nonce", ""),
        }

        from eth_utils import keccak

        # Sort keys for deterministic ordering
        entry_str = json.dumps(entry_data, sort_keys=True, separators=(",", ":"))
        return keccak(entry_str.encode()).hex()

    def log(self, action: str, details: dict[str, Any] | None = None, user: str | None = None):
        """
        Log an audit event with cryptographic integrity

        Args:
            action: Action being logged
            details: Additional details
            user: User performing action
        """
        # Get previous hash for chain integrity
        integrity_data = self._get_integrity_data()
        previous_hash = integrity_data["last_hash"]

        # Create audit entry
        entry = {
            "timestamp": datetime.now(UTC).isoformat(),
            "action": action,
            "user": user or _current_user(),
            "details": details or {},
            "nonce": secrets.token_hex(16),
        }

        # Create entry hash
        entry_hash = self._create_entry_hash(entry, previous_hash)
        entry["entry_hash"] = entry_hash
        entry["previous_hash"] = previous_hash

        # Write to log file. os.open carries the mode so a first-write creation is 0600
        # rather than umask-default; an existing file keeps its own permissions, which
        # __init__ has already tightened.
        fd = os.open(self.log_file, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as f:
            f.write(json.dumps(entry) + "\n")

        # Update integrity tracking
        self._update_integrity(entry_hash)

    def verify_integrity(self) -> tuple[bool, list[str]]:
        """
        Verify the integrity of the entire audit log

        Returns:
            Tuple of (is_valid, issues)
        """
        if not self.log_file.exists():
            return True, ["No audit log exists"]

        issues = []
        previous_hash = None
        entry_count = 0

        try:
            with open(self.log_file) as f:
                for line_num, line in enumerate(f, 1):
                    if not line.strip():
                        continue

                    entry = json.loads(line)
                    entry_count += 1

                    # Verify entry hash
                    expected_hash = self._create_entry_hash(entry, previous_hash)
                    actual_hash = entry.get("entry_hash")

                    if actual_hash != expected_hash:
                        issues.append(f"Line {line_num}: Hash mismatch - entry may be tampered")

                    # Verify chain integrity
                    if previous_hash and entry.get("previous_hash") != previous_hash:
                        issues.append(f"Line {line_num}: Chain integrity broken")

                    previous_hash = actual_hash

            # Verify against integrity file
            integrity_data = self._get_integrity_data()

            if integrity_data["entry_count"] != entry_count:
                issues.append(f"Entry count mismatch: log has {entry_count}, integrity says {integrity_data['entry_count']}")

            if integrity_data["last_hash"] != previous_hash:
                issues.append("Final hash mismatch with integrity file")

            return len(issues) == 0, issues

        except (OSError, RecursionError, ValueError, TypeError, KeyError, AttributeError) as e:
            return False, [f"Verification failed: {str(e)}"]

    def get_logs(self, limit: int = 50, action_filter: str | None = None, verify: bool = True) -> list[dict[str, Any]]:
        """
        Read audit log entries with optional integrity verification

        Args:
            limit: Maximum number of entries
            action_filter: Filter by action type
            verify: Whether to verify integrity

        Returns:
            List of audit entries
        """
        if verify:
            is_valid, issues = self.verify_integrity()
            if not is_valid:
                raise ValueError(f"Audit log integrity compromised: {issues}")

        if not self.log_file.exists():
            return []

        entries = []
        with open(self.log_file) as f:
            for line in f:
                line = line.strip()
                if line:
                    entry = json.loads(line)
                    if action_filter and entry.get("action") != action_filter:
                        continue
                    entries.append(entry)

        return entries[-limit:]

    def export_audit_report(self, output_file: Path | None = None) -> dict:
        """
        Export comprehensive audit report with integrity verification

        Args:
            output_file: Optional file to write report

        Returns:
            Audit report data
        """
        # Verify integrity
        is_valid, issues = self.verify_integrity()

        # Get statistics
        all_entries = self.get_logs(limit=10000, verify=True)  # Always verify integrity

        # Action statistics
        action_counts: dict[str, int] = {}
        user_counts: dict[str, int] = {}
        hourly_counts: dict[str, int] = {}

        for entry in all_entries:
            # Action counts
            action = entry.get("action", "unknown")
            action_counts[action] = action_counts.get(action, 0) + 1

            # User counts
            user = entry.get("user", "unknown")
            user_counts[user] = user_counts.get(user, 0) + 1

            # Hourly counts
            try:
                hour = entry["timestamp"][:13]  # YYYY-MM-DDTHH
                hourly_counts[hour] = hourly_counts.get(hour, 0) + 1
            except (KeyError, TypeError):
                pass

        # Create report
        report = {
            "audit_report": {
                "generated_at": datetime.now(UTC).isoformat(),
                "integrity": {"is_valid": is_valid, "issues": issues},
                "statistics": {
                    "total_entries": len(all_entries),
                    "unique_actions": len(action_counts),
                    "unique_users": len(user_counts),
                    "date_range": {
                        "first_entry": all_entries[0]["timestamp"] if all_entries else None,
                        "last_entry": all_entries[-1]["timestamp"] if all_entries else None,
                    },
                },
                "action_breakdown": action_counts,
                "user_breakdown": user_counts,
                "recent_activity": hourly_counts,
            },
            "sample_entries": all_entries[-10:],  # Last 10 entries
        }

        # Write to file if specified
        if output_file:
            with open(output_file, "w") as f:
                json.dump(report, f, indent=2)

        return report

    def search_logs(self, query: str, limit: int = 50) -> list[dict]:
        """
        Search audit logs for specific content

        Args:
            query: Search query
            limit: Maximum results

        Returns:
            Matching entries
        """
        entries = self.get_logs(limit=1000, verify=True)  # Always verify integrity

        matches = []
        query_lower = query.lower()

        for entry in entries:
            # Search in action, user, and details
            searchable_text = f"{entry.get('action', '')} {entry.get('user', '')} {json.dumps(entry.get('details', {}))}"

            if query_lower in searchable_text.lower():
                matches.append(entry)
                if len(matches) >= limit:
                    break

        return matches

    def get_chain_info(self) -> dict:
        """
        Get information about the audit chain

        Returns:
            Chain information
        """
        integrity_data = self._get_integrity_data()

        return {
            "genesis_hash": integrity_data["genesis_hash"],
            "last_hash": integrity_data["last_hash"],
            "entry_count": integrity_data["entry_count"],
            "created_at": integrity_data["created_at"],
            "last_updated": integrity_data.get("last_updated"),
            "version": integrity_data["version"],
            "log_file": str(self.log_file),
            "integrity_file": str(self.integrity_file),
        }


def _current_user() -> str:
    """Best-effort username recorded on audit entries.

    Prefers the real uid's passwd entry (``pwd.getpwuid``) over env-var
    names so ``LOGNAME``/``USER`` spoofing cannot rewrite the trail;
    falls back to ``getpass.getuser()`` and finally ``"unknown"``.
    """
    try:
        import pwd

        return pwd.getpwuid(os.getuid()).pw_name
    except (ImportError, KeyError, OSError, AttributeError):
        pass
    try:
        import getpass

        return getpass.getuser()
    # getuser raises when no env identity exists
    except Exception:  # noqa: BLE001
        return "unknown"


# Global secure audit logger instance
secure_audit_logger = SecureAuditLogger()


# Convenience functions for backward compatibility
def log_action(action: str, details: dict[str, Any] | None = None, user: str | None = None):
    """Log an action with secure audit logger"""
    secure_audit_logger.log(action, details, user)


def try_log_action(action: str, details: dict[str, Any] | None = None, user: str | None = None) -> None:
    """Best-effort :func:`log_action` — never raises.

    Commands call this *after* their sensitive work has already succeeded.
    An unwritable ``~/.aitbc/audit`` must not fail the operation itself;
    ``aitbc security audit`` surfaces a missing or broken trail separately.
    """
    try:
        log_action(action, details, user)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, ImportError) as e:
        logger.debug("audit log write failed for %r (ignored): %s", action, e)


def verify_audit_integrity() -> tuple[bool, list[str]]:
    """Verify audit log integrity"""
    return secure_audit_logger.verify_integrity()


def get_audit_logs(limit: int = 50, action_filter: str | None = None) -> list[dict[str, Any]]:
    """Get audit logs with integrity verification"""
    return secure_audit_logger.get_logs(limit, action_filter)
