"""#3693 pins: the dead multi-region load-balancer example stays deleted.

``apps/api-gateway/examples/main.py`` was an unrelated 584-line
"AITBC Multi-Region Load Balancer" (port 8019) with unauthenticated
rule/weight/health-registration POSTs and ``random.uniform``/``randint``
fabricated region health — nothing referenced it.
"""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
EXAMPLES = REPO_ROOT / "apps/api-gateway/examples"


def test_examples_dir_is_gone() -> None:
    assert not EXAMPLES.exists()


def test_no_repo_reference_to_the_example_app() -> None:
    """No source file may point at the deleted example (port 8019 app)."""
    src = REPO_ROOT / "apps/api-gateway/src"
    for path in src.rglob("*.py"):
        text = path.read_text()
        assert "8019" not in text, path
        assert "Multi-Region Load Balancer" not in text, path
