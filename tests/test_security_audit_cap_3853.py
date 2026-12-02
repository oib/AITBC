"""#3853 (MEM-AUDITLOGS-CAP-1): SecurityAuditor.audit_logs must stay bounded.

``SecurityAuditor.audit_logs`` was an unbounded ``list`` appended on every
``log_event()``. Only ``clear_old_logs(days=30)`` pruned it and nothing ever
called it on a schedule — and the module-level ``security_auditor`` singleton
in ``apps/blockchain-node/src/aitbc_chain/rpc/market.py`` logs every market
create/delete plus bad-signature warnings on all fleet nodes, so the list
grew for the life of the process. The durable record is the file sink
(``log_file``) and the application logger; the in-memory list only backs the
query helpers (``get_recent_logs`` / ``get_logs_by_user`` /
``get_logs_by_action`` / ``get_logs_by_severity`` / ``get_statistics``).

These tests pin that the in-memory list is capped, the oldest entries are
evicted first, and every query helper still works on the retained window.
"""

from __future__ import annotations

from aitbc.security.audit import _MAX_AUDIT_LOGS, SecurityAuditor


def test_audit_logs_bounded_after_many_events() -> None:
    auditor = SecurityAuditor()
    for i in range(_MAX_AUDIT_LOGS + 500):
        auditor.log_event(action=f"action_{i}", user=f"user_{i % 7}")

    assert len(auditor.audit_logs) == _MAX_AUDIT_LOGS
    # Oldest events were evicted: the first retained entry is not action_0.
    assert auditor.audit_logs[0].action != "action_0"
    # Newest event is retained.
    assert auditor.audit_logs[-1].action == f"action_{_MAX_AUDIT_LOGS + 499}"


def test_audit_log_helpers_still_work_on_retained_window() -> None:
    auditor = SecurityAuditor()
    # Overflow the cap, then confirm the query helpers operate on what
    # remains (the most recent _MAX_AUDIT_LOGS events).
    for i in range(_MAX_AUDIT_LOGS + 10):
        auditor.log_event(
            action="bulk_action" if i % 2 == 0 else "other_action",
            user="alice" if i % 3 == 0 else "bob",
            severity="WARNING" if i % 5 == 0 else "INFO",
        )

    recent = auditor.get_recent_logs(hours=24)
    assert len(recent) == _MAX_AUDIT_LOGS

    by_user = auditor.get_logs_by_user("alice")
    assert by_user and all(log.user == "alice" for log in by_user)

    by_action = auditor.get_logs_by_action("other_action")
    assert by_action and all(log.action == "other_action" for log in by_action)

    by_severity = auditor.get_logs_by_severity("WARNING")
    assert by_severity and all(log.severity == "WARNING" for log in by_severity)

    stats = auditor.get_statistics()
    assert stats["total_logs"] == _MAX_AUDIT_LOGS
    assert stats["unique_users"] == 2
    assert stats["unique_actions"] == 2


def test_clear_old_logs_still_works() -> None:
    auditor = SecurityAuditor()
    auditor.log_event(action="recent")
    assert auditor.clear_old_logs(days=30) == 0
    assert len(auditor.audit_logs) == 1


def test_audit_logs_type_still_supports_list_semantics() -> None:
    """Existing callers/tests treat audit_logs as a plain list."""
    auditor = SecurityAuditor()
    assert auditor.audit_logs == []
    auditor.log_event(action="x")
    assert auditor.audit_logs[0].action == "x"
    # Keep a small bounded-sample sanity check without looping the full cap.
    assert isinstance(auditor.audit_logs, list)
