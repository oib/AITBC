"""Pin: every npm ecosystem entry in dependabot.yml must point at a directory
that actually contains a package.json.

#4280: the previous npm entry pointed at "/" where no package.json exists, so
dependabot could never do anything with it — while the six real package.json
dirs (contracts, apps/zk-circuits, packages ×3, website) went uncovered. The
entry was dropped entirely: dependabot only runs on the public GitHub export,
which ships neither .github/ nor any package.json, so no npm entry can ever
execute. If npm entries are re-added, each directory must contain a
package.json or the entry is dead config again.
"""

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
DEPENDABOT = REPO_ROOT / ".github" / "dependabot.yml"


def _updates():
    return yaml.safe_load(DEPENDABOT.read_text())["updates"]


def test_dependabot_config_parses():
    assert _updates(), "dependabot.yml must define at least one update entry"


def test_npm_entries_point_at_package_json_dirs():
    for entry in _updates():
        if entry.get("package-ecosystem") != "npm":
            continue
        directory = entry["directory"].lstrip("/")
        assert (REPO_ROOT / directory / "package.json").is_file(), (
            f"npm dependabot entry for '{entry['directory']}' has no package.json — dead config"
        )
