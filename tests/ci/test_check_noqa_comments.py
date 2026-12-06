"""Tests for scripts/ci/check-noqa-comments.py (NOQA-COMMENT-STD-1, #4054).

The gate enforces the post-sweep convention: a noqa directive is
``# noqa: <codes>`` and nothing else — rationale lives on a preceding
comment line. It must accept ruff-shaped codes only, validate directives
embedded in longer comments, and reject bare noqas, empty code lists,
unknown codes, custom ratchet codes (``# noqa: unawaited-async`` —
they moved to ``# ratchet:`` markers in #4270 because ruff warns on
codes it does not know), and any trailing text.
"""

import importlib.util
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "ci" / "check-noqa-comments.py"


@pytest.fixture(scope="module")
def gate():
    spec = importlib.util.spec_from_file_location("check_noqa_comments", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _check(gate, tmp_path: Path, source: str) -> list[str]:
    target = tmp_path / "mod.py"
    target.write_text(source)
    return gate.check_file(target)


class TestCompliantForms:
    def test_codes_only_passes(self, gate, tmp_path):
        assert _check(gate, tmp_path, "x = f()  # noqa: BLE001\n") == []

    def test_multi_code_list_passes(self, gate, tmp_path):
        assert _check(gate, tmp_path, "x = f()  # noqa: F401, E402\n") == []

    def test_ratchet_markers_are_plain_comments(self, gate, tmp_path):
        # #4270: the custom markers must NOT live in the noqa namespace —
        # ruff warns "Invalid noqa directive" on codes it does not know.
        src = "async def f():\n    s.commit()  # ratchet: unawaited-async\n"
        assert _check(gate, tmp_path, src) == []
        src = "async def f():  # ratchet: fake-async\n    pass\n"
        assert _check(gate, tmp_path, src) == []

    def test_embedded_directive_codes_only_passes(self, gate, tmp_path):
        src = "x = f()  # type: ignore[assignment]  # noqa: E712\n"
        assert _check(gate, tmp_path, src) == []

    def test_noqa_mentioned_in_string_is_ignored(self, gate, tmp_path):
        src = 's = "use # noqa: F401 - reason here"\n'
        assert _check(gate, tmp_path, src) == []


class TestViolations:
    def test_trailing_dash_reason_fails(self, gate, tmp_path):
        findings = _check(gate, tmp_path, "x = f()  # noqa: BLE001 - non-fatal probe\n")
        assert len(findings) == 1 and "BLE001" in findings[0]

    def test_trailing_paren_reason_fails(self, gate, tmp_path):
        findings = _check(gate, tmp_path, "x = f()  # noqa: F401  (helpers/fixtures reused)\n")
        assert len(findings) == 1

    def test_bare_noqa_fails(self, gate, tmp_path):
        findings = _check(gate, tmp_path, "x = f()  # noqa\n")
        assert len(findings) == 1

    def test_noqa_colon_without_codes_fails(self, gate, tmp_path):
        findings = _check(gate, tmp_path, "x = f()  # noqa:\n")
        assert len(findings) == 1

    def test_lowercase_code_fails(self, gate, tmp_path):
        findings = _check(gate, tmp_path, "x = f()  # noqa: ble001\n")
        assert len(findings) == 1

    def test_custom_ratchet_code_in_noqa_fails(self, gate, tmp_path):
        # #4270: the pre-migration form must stay rejected — ruff warns on
        # it as an invalid directive, so it cannot come back.
        findings = _check(gate, tmp_path, "x = f()  # noqa: unawaited-async\n")
        assert len(findings) == 1
        findings = _check(gate, tmp_path, "x = f()  # noqa: fake-async\n")
        assert len(findings) == 1

    def test_embedded_directive_with_reason_fails(self, gate, tmp_path):
        src = "try:\n    pass\nexcept Exception:  # pragma: no cover  # noqa: BLE001,S110 - optional backend\n    pass\n"
        findings = _check(gate, tmp_path, src)
        assert len(findings) == 1 and "optional backend" in findings[0]


class TestStandaloneTypeIgnore:
    """#4239: a `# type: ignore` on a comment-only line suppresses
    nothing — it applies to the line it ends, which is itself a
    comment. NOQA-COMMENT-STD-1 stranded one in tests/cli/conftest.py
    and nothing policed the pattern."""

    def test_standalone_type_ignore_fails(self, gate, tmp_path):
        findings = _check(gate, tmp_path, "# type: ignore[import-not-found]\nfrom m import x  # noqa: E402\n")
        assert len(findings) == 1 and "stand-alone type-ignore" in findings[0]

    def test_standalone_bare_type_ignore_fails(self, gate, tmp_path):
        findings = _check(gate, tmp_path, "x = 1\n# type: ignore\n")
        assert len(findings) == 1

    def test_indented_standalone_type_ignore_fails(self, gate, tmp_path):
        findings = _check(gate, tmp_path, "def f():\n    # type: ignore[attr-defined]\n    pass\n")
        assert len(findings) == 1

    def test_inline_type_ignore_passes(self, gate, tmp_path):
        src = "from m import x  # type: ignore[import-not-found]  # noqa: E402\n"
        assert _check(gate, tmp_path, src) == []

    def test_type_ignore_inside_string_is_ignored(self, gate, tmp_path):
        src = 's = """\n# type: ignore[import-not-found]\n"""\n'
        assert _check(gate, tmp_path, src) == []
