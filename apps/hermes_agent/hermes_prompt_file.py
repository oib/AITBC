"""Prompt-file launcher for the AITBC hermes-agent /run service (#3779).

``hermes -z/--oneshot`` accepts the prompt only as an argv element, so
passing it on the service's command line exposed every buyer's prompt to
any local user via ``/proc/<pid>/cmdline`` for the whole run. The service
now writes the prompt to a 0600 file inside the run's private tmpdir and
spawns this launcher with the hermes venv interpreter instead:

    <hermes-venv-python> hermes_prompt_file.py <prompt-file> <hermes args...>

The launcher reads the prompt file and rebuilds ``sys.argv`` as
``hermes -z <prompt> <args>`` *inside* the process before delegating to
``hermes_cli.main.main`` — identical CLI semantics, but the OS-visible
command line carries only paths, never prompt content.
"""

from __future__ import annotations

import sys
from pathlib import Path


def _read_prompt(path: str) -> str:
    return Path(path).read_text(encoding="utf-8")


def main() -> int:
    """Rebuild the hermes argv with the file-borne prompt and run hermes_cli."""
    if len(sys.argv) < 2:
        sys.stderr.write("usage: hermes_prompt_file.py <prompt-file> [hermes args...]\n")
        return 2
    prompt_path, hermes_args = sys.argv[1], sys.argv[2:]
    sys.argv = ["hermes", "-z", _read_prompt(prompt_path), *hermes_args]
    from hermes_cli.main import main as hermes_main

    return hermes_main()


if __name__ == "__main__":
    sys.exit(main())
