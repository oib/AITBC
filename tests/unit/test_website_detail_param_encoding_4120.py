"""Pin URL-encoding of path params in ``website/tx.js`` and ``website/block.js``.

AUDIT-WS-TX-BLOCK-QUERY-PARAMS-UNENCODED-IN-API-PATH-1 (#4120): the
``hash``/``height`` query parameters were interpolated into API paths
raw, so ``tx.html?hash=../blocks/47092`` made the page request another
endpoint and render a block as a transaction. explorer.js and search.js
already encode the same values — these pages must too.
"""

import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def _src(name: str) -> str:
    return (REPO / "website" / name).read_text(encoding="utf-8")


class TestDetailParamEncoding(unittest.TestCase):
    def test_tx_hash_is_encoded_in_both_fetches(self) -> None:
        src = _src("tx.js")
        self.assertIn("/api/transactions/${encodeURIComponent(hash)}", src)
        self.assertIn("/api/blocks/by-hash/${encodeURIComponent(hash)}", src)

    def test_block_height_and_hash_are_encoded(self) -> None:
        src = _src("block.js")
        self.assertIn("/api/blocks/${encodeURIComponent(height)}", src)
        self.assertIn("/api/blocks/by-hash/${encodeURIComponent(hash)}", src)

    def test_no_raw_param_reaches_a_fetch_path(self) -> None:
        # Every ${...} inside a fetch(`...`) template in these two files
        # must be wrapped in encodeURIComponent — a raw interpolation is
        # the bug class this row pins.
        for name in ("tx.js", "block.js"):
            src = _src(name)
            for m in re.finditer(r"fetch\(`([^`]*)`\)", src):
                for interp in re.findall(r"\$\{([^}]*)\}", m.group(1)):
                    # ALL-CAPS identifiers are module constants (e.g.
                    # EXPLORER_API_URL), not user input.
                    if re.fullmatch(r"[A-Z_][A-Z0-9_]*", interp):
                        continue
                    self.assertIn(
                        "encodeURIComponent",
                        interp,
                        f"{name}: fetch path interpolates {interp!r} unencoded",
                    )
