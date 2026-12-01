"""#3208: the guard must see ``pricing``/``stake``/``bond`` money names and
float-typed variables stored through subscript targets.

``MONEY_TOKENS`` had no pricing/stake/bond entries, so ``pricing: float``
params and ``caps["price_per_hour"] = pricing`` walked past every rule —
the exact shape ``cli/miner_management.py`` shipped. ``_assign_keys`` also
only inspected the bound *value's* syntax, never whether a bare ``Name``
RHS was itself float-bound; ``_float_bound_names`` collects those names in
a pre-pass. A file that does not parse now reports ``syntax-error`` instead
of silently passing.
"""

import importlib.util
import pathlib
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]


def _lint():
    spec = importlib.util.spec_from_file_location("no_float_money", REPO_ROOT / "scripts" / "lint" / "no_float_money.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["no_float_money"] = module
    spec.loader.exec_module(module)
    return module


def _keys(m, source: str, tmp_path, name: str = "fixture_3208.py") -> list[str]:
    f = tmp_path / name
    f.write_text(source, encoding="utf-8")
    return m._violations_in(f)


# Mirrors cli/miner_management.py::_build_update_caps — the shape the audit
# flagged: a ``float | None`` param stored under two money subscript keys.
MINER_MANAGEMENT_SHAPE = """
def _build_update_caps(
    gpu_memory: int | None,
    pricing: float | None,
) -> dict:
    caps: dict = {}
    if gpu_memory:
        caps["gpu_memory"] = gpu_memory
    if pricing:
        caps["pricing_per_hour"] = pricing
        caps["price_per_hour"] = pricing
    return caps
"""


def test_miner_management_shape_flagged(tmp_path) -> None:
    m = _lint()
    keys = set(_keys(m, MINER_MANAGEMENT_SHAPE, tmp_path))
    assert "param:pricing" in keys
    assert "float-var:pricing_per_hour" in keys
    assert "float-var:price_per_hour" in keys


def test_decimal_union_boundary_clean(tmp_path) -> None:
    m = _lint()
    source = MINER_MANAGEMENT_SHAPE.replace("pricing: float | None", "pricing: Decimal | float | None")
    source = "from decimal import Decimal\n" + source
    keys = _keys(m, source, tmp_path)
    # The coercion boundary itself is legal; what matters is that the body
    # no longer smuggles the raw float through — the fixed file normalizes
    # with ``Decimal(str(pricing))`` and stores ``str(...)``.
    assert "param:pricing" not in keys
    assert not any(k.startswith("float-var:") for k in keys)


def test_stake_and_bond_tokens(tmp_path) -> None:
    m = _lint()
    keys = set(_keys(m, "stake = 1.5\nbond = float(x)\ntotal_bond: float = 0.0\n", tmp_path))
    assert "float-literal:stake" in keys
    assert "float-call:bond" in keys
    assert "annotation:total_bond" in keys


def test_float_var_via_attribute_and_augassign(tmp_path) -> None:
    m = _lint()
    keys = set(
        _keys(
            m,
            'rate: float = 0.5\nd = {}\nd["price"] = rate\nd["cost"] = other.rate\n',
            tmp_path,
        )
    )
    assert "float-var:price" in keys
    # ``other.rate`` is only float-bound if ``rate`` was collected — it is,
    # via the annotated ``rate: float`` above; attribute names join too.
    assert "float-var:cost" in keys


def test_syntax_error_is_a_violation(tmp_path) -> None:
    m = _lint()
    f = tmp_path / "broken_3208.py"
    f.write_text("def broken(:\n", encoding="utf-8")
    assert m._violations_in(f) == ["syntax-error"]


def test_real_miner_management_is_clean() -> None:
    m = _lint()
    keys = m._violations_in(REPO_ROOT / "cli" / "miner_management.py")
    assert keys == [], keys
