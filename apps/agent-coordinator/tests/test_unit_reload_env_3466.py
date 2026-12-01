import shlex
from pathlib import Path

unit = Path(__file__).resolve().parents[1] / "aitbc-agent-coordinator.service"


def test_sighup_reload_reads_the_same_env_file_as_systemd_startup():
    lines = [line.strip() for line in unit.read_text().splitlines()]
    env_files = [line.removeprefix("EnvironmentFile=").lstrip("-") for line in lines if line.startswith("EnvironmentFile=")]
    reload_files = [
        assignment.partition("=")[2].split(":")
        for line in lines
        if line.startswith("Environment=")
        for assignment in shlex.split(line.removeprefix("Environment="))
        if assignment.startswith("AITBC_AUTH_ENV_FILES=")
    ]

    assert env_files == ["/etc/aitbc/aitbc-agent-coordinator.env"]
    assert reload_files == [env_files]
    assert "ExecReload=/bin/kill -HUP $MAINPID" in lines
