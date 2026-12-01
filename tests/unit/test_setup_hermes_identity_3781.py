"""Stock setup provisions the identity and private home required by Hermes."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_setup_provisions_hermes_unit_identity_and_home() -> None:
    unit = (ROOT / "apps/hermes_agent/aitbc-hermes-agent.service").read_text()
    setup = (ROOT / "scripts/deployment/setup.sh").read_text()
    users = setup.split("\nsetup_service_users() {\n", 1)[1].split("\n}\n", 1)[0]
    assert "User=aitbc-hermes" in unit.splitlines()
    assert "Group=aitbc-hermes" in unit.splitlines()
    group = "groupadd --system aitbc-hermes"
    user = 'useradd --system --shell /bin/false --gid aitbc-hermes --home-dir "${AITBC_DATA_DIR}/hermes" aitbc-hermes'
    home = 'install -d -o aitbc-hermes -g aitbc-hermes -m 0700 "${AITBC_DATA_DIR}/hermes"'
    assert group in users and user in users and home in users
    assert users.index(group) < users.index(user) < users.index(home)
    assert "chown -R aitbc:aitbc ${AITBC_DATA_DIR}/hermes" not in users
    assert "chmod 750 ${AITBC_DATA_DIR}/hermes" not in users
