"""Pin the explorer live-feed cadence to once a minute (#4119).

``refreshData`` (30 s) used to call ``updateLiveFeed`` *and* a separate
60 s interval called it again — the feed was read ~3x a minute while the
comments, the "two missed 60 s polls" disconnect rule and the page's real
load all assumed once a minute. The feed now has exactly one cadence
owner: the 60 s interval (plus the guarded initial call), ``refreshData``
does not touch it, overlapping reads are dropped, and
``FEED_DISCONNECT_MS`` matches the real cadence.
"""

import re
import unittest
from pathlib import Path

SRC = (Path(__file__).resolve().parents[2] / "website" / "explorer.js").read_text(encoding="utf-8")


def _function_body(name: str) -> str:
    """Slice a top-level ``async function name(...) { ... }`` body."""
    m = re.search(rf"async function {name}\([^)]*\) \{{", SRC)
    assert m, f"{name} not found"
    start = m.end()
    depth = 1
    i = start
    while depth and i < len(SRC):
        if SRC[i] == "{":
            depth += 1
        elif SRC[i] == "}":
            depth -= 1
        i += 1
    return SRC[start : i - 1]


class TestLiveFeedCadence(unittest.TestCase):
    def test_refresh_data_does_not_read_the_feed(self) -> None:
        body = _function_body("refreshData")
        self.assertNotIn("updateLiveFeed", body)
        self.assertNotIn("fetchLiveFeed", body)

    def test_exactly_one_feed_interval(self) -> None:
        intervals = re.findall(r"setInterval\((\w+),\s*(\d+)\)", SRC)
        feed_ticks = [ms for fn, ms in intervals if fn == "updateLiveFeed"]
        self.assertEqual(["60000"], feed_ticks, f"feed intervals: {feed_ticks}")

    def test_overlap_guard_present(self) -> None:
        body = _function_body("updateLiveFeed")
        self.assertIn("feedReading", body)
        self.assertIn("fetchLiveFeed", body)

    def test_disconnect_threshold_matches_cadence(self) -> None:
        # Two missed 60 s polls — the comment and the constant must agree
        # with the single 60 s interval.
        self.assertIn("FEED_DISCONNECT_MS = 2 * 60 * 1000", SRC)
        self.assertIn("two missed 60 s polls", SRC)

    def test_initial_load_starts_the_feed(self) -> None:
        # Dropping the feed from refreshData must not leave the feed
        # empty until the first 60 s tick.
        tail = SRC[SRC.index("// Initial load") :]
        self.assertIn("updateLiveFeed()", tail)
