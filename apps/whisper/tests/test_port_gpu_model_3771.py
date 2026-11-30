"""Pins for AUDIT-WH-PORT-GPU-MODEL-STATEMENTS-DISAGREE-1 (#3771).

The service's port, GPU requirement and model list were stated
inconsistently: the module docstring said port 8210 (the pool hub's), the
example nginx routed /whisper/ to :8080, the README called the GPU
optional while the unit ships WHISPER_DEVICE=cuda, and /models advertised
a five-model catalog the single-model instance cannot serve.
"""

import ast
import asyncio
import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location("aitbc_whisper_main_3771", Path(__file__).resolve().parents[1] / "main.py")
whisper = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(whisper)

_ROOT = Path(__file__).resolve().parents[3]
_MAIN = Path(whisper.__file__)


def test_module_docstring_is_first_and_names_real_port():
    tree = ast.parse(_MAIN.read_text())
    assert isinstance(tree.body[0], ast.Expr) and isinstance(tree.body[0].value, ast.Constant)
    doc = tree.body[0].value.value
    assert "8110" in doc
    assert "8210" not in doc


def test_nginx_whisper_route_targets_8110():
    conf = (_ROOT / "examples/nginx/nginx-aitbc.conf.example").read_text()
    start = conf.index("location /whisper/")
    block = conf[start : conf.index("\n    }", start)]
    assert "proxy_pass http://127.0.0.1:8110/" in block
    assert "8080" not in block


def test_readme_gpu_requirement_matches_unit():
    readme = (_ROOT / "apps/whisper/README.md").read_text()
    unit = (_ROOT / "apps/whisper/aitbc-whisper.service").read_text()
    assert "WHISPER_DEVICE=cuda" in unit
    gpu_section = readme[readme.index("## GPU Required") :]
    assert "**Required**" in gpu_section.split("\n")[2]


def test_models_reports_only_the_loaded_model():
    body = asyncio.run(whisper.list_models())
    assert body["loaded"] == whisper._model_name  # noqa: SLF001
    assert len(body["models"]) == 1
    entry = body["models"][0]
    assert entry["name"] == whisper._model_name  # noqa: SLF001
    assert entry["ready"] is False  # no model loaded under tests
    assert "tiny" not in str(body) and "large" not in str(body)
