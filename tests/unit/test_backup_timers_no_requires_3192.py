"""#3192: backup timers must not carry Requires=/Wants= on their service.

A dependency directive on a .timer queues a start job for the bound
service whenever the timer unit itself starts — at boot through
timers.target and on install through ``systemctl start``. Every reboot
(and every install) ran a full backup, and the verify timer ran a
restore-verify next to it, in the boot storm (#2950 race class). The
timer's implicit ``Unit=<name>.service`` binding is sufficient; ordering
against other units belongs on the .service, not the timer.
"""

import re
from pathlib import Path

MAINT = Path(__file__).resolve().parents[2] / "scripts" / "maintenance"
TIMERS = ["aitbc-backup.timer", "aitbc-backup-verify.timer"]


def _unit_section(path: Path) -> str:
    text = path.read_text()
    m = re.search(r"\[Unit\](.*?)(?=\n\[)", text, re.S)
    assert m, f"{path.name}: no [Unit] section"
    return m.group(1)


def test_timers_have_no_service_pull_in():
    for name in TIMERS:
        section = _unit_section(MAINT / name)
        for directive in ("Requires=", "Wants=", "BindsTo=", "PartOf="):
            for line in section.splitlines():
                code = line.split("#", 1)[0].strip()
                assert not code.startswith(directive), f"{name}: {line.strip()}"


def test_timers_keep_schedule_and_implicit_unit_binding():
    for name in TIMERS:
        text = (MAINT / name).read_text()
        assert "OnCalendar=" in text, name
        assert "Persistent=true" in text, name
        # No explicit Unit= needed: <name>.timer binds <name>.service.
        service = name.removesuffix(".timer") + ".service"
        assert (MAINT / service).exists(), f"{name}: implicit unit {service} missing"
