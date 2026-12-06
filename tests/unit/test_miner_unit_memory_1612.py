"""Pin: aitbc-miner.service carries a measured memory cgroup cap (#1612).

MEDIA-MEMORY-DEPTH2-1's executor-memory item: agent_task_executor buffers
up to AGENT_TASK_MAX_PAYLOAD_BYTES (512 MiB) plus a response and an ffmpeg
output bounded by MINER_FFMPEG_MAX_OUTPUT_MB (4 GiB default), and the unit
ran with MemoryMax=infinity — one oversized task could grow the miner
until the node-wide OOM killer picked a victim. whisper and ffmpeg already
carry measured caps (3G/2G); the miner's worst case (~5 GiB) plus headroom
fits under 6G on node2's 24 GiB host.

This is a source scan like tests/test_service_file_memory_knobs.py —
the knob lives in the unit file, not in code.
"""

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
UNIT = REPO / "apps" / "miner" / "aitbc-miner.service"

_SUFFIX = {"K": 1 << 10, "M": 1 << 20, "G": 1 << 30, "T": 1 << 40}


def _service_directives(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    in_service = False
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            in_service = line == "[Service]"
            continue
        if in_service and "=" in line and not line.startswith("#"):
            key, _, val = line.partition("=")
            values[key.strip()] = val.strip()
    return values


def _bytes(val: str) -> int:
    import re

    m = re.fullmatch(r"(\d+(?:\.\d+)?)([KMGT]?)", val)
    assert m, f"unparseable systemd size: {val!r}"
    return int(float(m.group(1)) * _SUFFIX.get(m.group(2), 1))


def test_miner_unit_has_memory_high_and_max() -> None:
    svc = _service_directives(UNIT)
    assert "MemoryMax" in svc, "aitbc-miner.service lost its MemoryMax cap (#1612)"
    assert "MemoryHigh" in svc, "aitbc-miner.service: MemoryMax without MemoryHigh"
    hi, mx = _bytes(svc["MemoryHigh"]), _bytes(svc["MemoryMax"])
    assert hi < mx, f"MemoryHigh={svc['MemoryHigh']} not below MemoryMax={svc['MemoryMax']}"
    # The cap must stay under the ffmpeg output default it has to hold:
    # MINER_FFMPEG_MAX_OUTPUT_MB=4096 MiB plus the 512 MiB payload bound.
    assert mx >= (4096 + 512) * (1 << 20), f"MemoryMax={svc['MemoryMax']} cannot hold the 4.5 GiB executor worst case"
    # ...but remain a real ceiling, not a decorative one, on a 24 GiB node
    # shared with whisper (3G) and ffmpeg (2G).
    assert mx <= 8 * (1 << 30), f"MemoryMax={svc['MemoryMax']} too large to protect the node"
