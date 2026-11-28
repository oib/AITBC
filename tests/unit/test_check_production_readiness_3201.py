"""#3201: check-production-readiness placeholder check must catch variants
and fail on unreadable env files.

The old check compared each value against a four-entry exact-match set, so
``change-me-in-production``, ``your_secret_here`` and
``your_api_key_here`` passed; and ``except (OSError, ValueError):
continue`` skipped files it could not read while the summary stayed
clean. Now a case-insensitive substring pattern and unreadable-is-failure.
"""

import importlib.util
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check-production-readiness.py"
spec = importlib.util.spec_from_file_location("check_production_readiness", SCRIPT)
cpr = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = cpr
spec.loader.exec_module(cpr)


def _env_dir(tmp_path: Path, files: dict[str, str]) -> Path:
    d = tmp_path / "etc-aitbc"
    d.mkdir()
    for name, body in files.items():
        (d / name).write_text(body)
    return d


def test_placeholder_variants_fail(tmp_path, monkeypatch, capsys):
    d = _env_dir(
        tmp_path,
        {
            "a.env": "SECRET=change-me-in-production\n",
            "b.env": "SECRET=your_secret_here\n",
            "c.env": "SECRET=your_api_key_here\n",
            "d.env": "SECRET=placeholder\n",
        },
    )
    monkeypatch.setenv("AITBC_ENV_DIR", str(d))
    assert cpr.check_secrets() is False
    out = capsys.readouterr().out
    assert out.count("Placeholder secret") == 4


def test_real_values_pass(tmp_path, monkeypatch, capsys):
    d = _env_dir(
        tmp_path,
        {
            "a.env": 'SECRET="9f8e7d6c5b4a3210fedcba9876543210"\nOTHER_KEY=abc123-real-looking-value\n',
            "b.env": "# SECRET=change-me  (commented out)\nEMPTY=\nNOEQUALS\n",
        },
    )
    monkeypatch.setenv("AITBC_ENV_DIR", str(d))
    assert cpr.check_secrets() is True
    assert "No placeholder secrets" in capsys.readouterr().out


def test_unreadable_file_fails(tmp_path, monkeypatch, capsys):
    d = _env_dir(tmp_path, {"a.env": "SECRET=realvalue\n"})
    # A directory named *.env matches the glob but read_text() raises
    # IsADirectoryError — deterministic unreadable input on any euid.
    (d / "broken.env").mkdir()
    monkeypatch.setenv("AITBC_ENV_DIR", str(d))
    assert cpr.check_secrets() is False
    out = capsys.readouterr().out
    assert "Cannot read" in out
