"""Website wording must follow the #3704 reversal: operator diagnostics are
anonymous by operator policy.

AUDIT-WS-OPERATOR-ONLY-WORDING-STALE-AFTER-3704-REVERSAL-1 (#4124): the
nginx example and ``test_website_operator_alerts_3704.py`` pin the routes as
public, but alerts.html, network-status.js and llms.txt still told visitors
the alert details and journals were "operator-only". This pin keeps the
website text aligned with the routing policy so the next policy flip cannot
leave stale wording behind again.
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WEBSITE = ROOT / "website"

# Every file the auditor found carrying the stale claim.
STALE_CLAIM_FILES = [
    WEBSITE / "alerts.html",
    WEBSITE / "network-status.js",
    WEBSITE / "llms.txt",
]


def test_no_operator_only_wording_for_public_diagnostics():
    for path in STALE_CLAIM_FILES:
        text = path.read_text(encoding="utf-8")
        assert "operator-only" not in text, (
            f"{path.name} still calls public diagnostics 'operator-only' — "
            "/explorer-api/api/alerts, /journal and /operator-alerts.html are anonymous by policy"
        )


def test_wording_names_the_public_detail_page():
    for path in STALE_CLAIM_FILES:
        text = path.read_text(encoding="utf-8")
        assert "/operator-alerts.html" in text, f"{path.name} no longer points readers at the public detail page"


def test_llms_txt_marks_alerts_and_journal_anonymous():
    llms = (WEBSITE / "llms.txt").read_text(encoding="utf-8")
    assert "`alerts*`/`journal*` are operator-only" not in llms
    assert "anonymous" in llms
