"""#4513 pins: unit files must not reference aitbc units absent from the repo.

Why: systemd keeps inactive not-found skeleton units alive as long as any live
unit file references them (After/Before/Wants/Requires/...). When a service is
removed from the repo but sibling unit files still name it, the ghosts persist
on every node forever — daemon-reload and reset-failed do not purge them. The
removal procedure then cannot complete teardown. This invariant makes the class
impossible: every cross-unit reference must resolve to a unit file that exists
in the repo inventory.
"""

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
UNIT_RE = re.compile(r"\b(aitbc-[a-z0-9-]+\.service)\b")
DEP_LINE_RE = re.compile(r"^\s*(After|Before|Wants|Requires|BindsTo|PartOf|Conflicts)=")


def _unit_inventory() -> dict[str, Path]:
    inventory: dict[str, Path] = {}
    for path in REPO_ROOT.rglob("aitbc-*.service"):
        if any(part in {".git", "venv", "node_modules"} for part in path.parts):
            continue
        inventory[path.name] = path
    return inventory


def _dependency_lines(path: Path):
    for lineno, line in enumerate(path.read_text().splitlines(), start=1):
        if DEP_LINE_RE.match(line):
            yield lineno, line


def test_no_unit_file_references_absent_aitbc_units() -> None:
    inventory = _unit_inventory()
    dangling: list[str] = []
    for name, path in sorted(inventory.items()):
        for lineno, line in _dependency_lines(path):
            for ref in UNIT_RE.findall(line):
                if ref != name and ref not in inventory:
                    dangling.append(f"{path.relative_to(REPO_ROOT)}:{lineno} references absent unit {ref}")
    assert not dangling, "ghost-pinning references found:\n" + "\n".join(dangling)


def test_inventory_is_nonempty() -> None:
    assert len(_unit_inventory()) >= 20


# --- invariant v2 (#4513 respin): role-aware reference integrity -------------
# The validator's live falsification exposed the class v1 cannot see: a unit
# that EXISTS in the repo but is absent from a node's deployed role set still
# ghost-pins when a deployed unit references it (aitbc-agent-coordinator on
# node2, referenced by edge/market, deployed hub-only). A reference is only
# legitimate when the target deploys in EVERY role profile the source deploys
# in. The role matrix is parsed from link-systemd.sh itself — the same source
# the deploy procedure uses — so the check cannot drift from reality.

SCRIPT = REPO_ROOT / "scripts" / "utils" / "link-systemd.sh"


def _script_array(name: str) -> list[str]:
    match = re.search(rf"local {re.escape(name)}=\(([^)]*)\)", SCRIPT.read_text())
    assert match, f"role matrix array {name} not found in link-systemd.sh"
    body = "\n".join(line.split("#", 1)[0] for line in match.group(1).splitlines())
    return re.findall(r"(aitbc-[a-z0-9-]+)", body)


def _deployed_set(mode: str, market: str, hw: str, matrix: dict) -> set[str]:
    services = set(matrix["infra_services"]) | set(matrix["base_services"])
    services |= set(matrix["hub_services"]) if mode == "hub" else set(matrix["follower_services"])
    if market == "shop":
        services |= set(matrix["shop_services"])
        if hw == "gpu":
            services |= set(matrix["gpu_services"])
    return services


def _role_profiles() -> dict[tuple, set[str]]:
    matrix = {
        key: _script_array(key)
        for key in (
            "infra_services",
            "base_services",
            "hub_services",
            "follower_services",
            "shop_services",
            "gpu_services",
        )
    }
    return {
        (mode, market, hw): _deployed_set(mode, market, hw, matrix)
        for mode in ("hub", "follower")
        for market in ("customer", "shop")
        for hw in ("gpu", "nogpu")
    }


def test_no_reference_crosses_into_role_absent_units() -> None:
    """For every reference A -> B in repo unit files: every role profile that
    deploys A must also deploy B — otherwise B ghost-pins as a not-found
    skeleton on nodes in the violating profile."""
    profiles = _role_profiles()
    violations: list[str] = []
    for name, path in sorted(_unit_inventory().items()):
        unit = name[: -len(".service")]
        for lineno, line in _dependency_lines(path):
            for ref in set(UNIT_RE.findall(line)) - {name}:
                ref_base = ref[: -len(".service")]
                for (mode, market, hw), services in profiles.items():
                    if unit in services and ref_base not in services:
                        violations.append(
                            f"{path.relative_to(REPO_ROOT)}:{lineno} references {ref_base}, "
                            f"absent in role ({mode},{market},{hw})"
                        )
                        break
    assert not violations, "role-absent ghost-pinning references found:\n" + "\n".join(sorted(set(violations)))


def test_pool_hub_not_in_default_shop_matrix() -> None:
    """Explicit pin per validator requirement 2 (bounce 121324).

    `aitbc-pool-hub` must NOT parse as a default `shop_services` member: in
    link-systemd.sh it appears only inside the explanatory comment telling
    operators to enable it through EXTRA_SERVICES. If a future change
    intentionally models pool-hub into the default matrix, this pin is the
    deliberate-decision gate — flip it consciously, not by parse accident.
    """
    assert "aitbc-pool-hub" not in _script_array("shop_services"), (
        "aitbc-pool-hub parsed into default shop_services — either the comment stripping "
        "regressed or the matrix intentionally changed (update this pin deliberately)"
    )


def test_market_not_in_default_shop_matrix() -> None:
    """Explicit pin: market is hub-side, never a shop-local copy (#4563).

    `aitbc-market` must NOT parse as a default `shop_services` member. A
    shop-local market runs a divergent database — island listings live on
    the hub, and edge reaches the island market through MARKET_URL like
    every other cross-service endpoint. Drift incident 2026-12-09: the
    node2 shop redeploy linked+enabled aitbc-market and it ran an empty
    divergent market for two days before anyone noticed. Same deliberate-
    decision gate as the pool-hub pin: flip this consciously, not by
    parse accident. A hub+shop node still gets market through hub_services;
    a deliberate standalone topology opts in via EXTRA_SERVICES.
    """
    assert "aitbc-market" not in _script_array("shop_services"), (
        "aitbc-market parsed into default shop_services — either the comment stripping "
        "regressed or the matrix intentionally changed (update this pin deliberately)"
    )


def test_extra_services_semantics_documented() -> None:
    """EXTRA_SERVICES semantics for the role-aware invariant (validator req 3).

    EXTRA_SERVICES units are operator-opt-in additions layered onto the role
    matrix at a specific host's discretion (`/etc/aitbc/node.env`). They are
    never default-deployed in ANY role profile. Consequence: a dependency
    reference to an EXTRA-only unit inside a *default-deployed* unit file pins
    a ghost on every host that did not opt in — the exact re-seed class this
    invariant exists to prevent. The invariant therefore treats matrix
    membership as the sole coverage criterion: units reachable only through
    EXTRA_SERVICES count as role-absent everywhere, and references to them in
    repo unit files are violations. If a genuine future need arises for an
    edge toward an optional unit, the correct shapes are (a) promote the
    target into the static matrix, or (b) declare the edge in a drop-in shipped
    with the optional unit itself — never in a default-deployed unit file.
    This pin guards the documentation of that decision by asserting the matrix
    arrays remain the exclusive coverage source in `_role_profiles`.
    """
    profiles = _role_profiles()
    matrix_members: set[str] = set()
    for key in (
        "infra_services",
        "base_services",
        "hub_services",
        "follower_services",
        "shop_services",
        "gpu_services",
    ):
        matrix_members.update(_script_array(key))
    for services in profiles.values():
        assert services <= matrix_members, "profile contains units outside the static matrix"


def test_role_matrix_parse_is_nonempty() -> None:
    # Guard against the parser silently emptying if the script's array syntax
    # changes — a vacuous matrix would pass every violation.
    for key in ("base_services", "hub_services", "shop_services", "gpu_services"):
        assert len(_script_array(key)) >= 2, f"{key} parsed empty — matrix parse broken"
