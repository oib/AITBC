"""Integration tests for ZK circuit cache system"""

import subprocess

import compile_cached
import pytest
from compile_cached import compile_circuit_cached
from zk_cache import ZKCircuitCache


@pytest.fixture
def compile_input(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    circuit = tmp_path / "fixture.circom"
    circuit.write_text("pragma circom 2.0.0;")
    return circuit


@pytest.mark.integration
def test_full_cache_workflow(zk_cache, tmp_path):
    """Test complete cache workflow: cache, validate, retrieve"""
    cache = zk_cache

    test_file = tmp_path / "test_workflow.circom"
    test_file.write_text("pragma circom 2.0.0;")

    output_dir = tmp_path / "build/test_workflow"
    output_dir.mkdir(parents=True, exist_ok=True)

    output_file = output_dir / "test_workflow.r1cs"
    output_file.write_text("dummy r1cs content")

    cache.cache_artifacts(test_file, output_dir, 2.5)

    is_valid = cache.is_cache_valid(test_file, output_dir)
    assert is_valid is True

    cached = cache.get_cached_artifacts(test_file, output_dir)
    assert cached is not None
    assert cached["compilation_time"] == 2.5
    assert len(cached["output_files"]) > 0


@pytest.mark.integration
def test_cache_invalidation(zk_cache, tmp_path):
    """Test cache invalidation when source changes"""
    cache = zk_cache

    test_file = tmp_path / "test_invalidation.circom"
    test_file.write_text("pragma circom 2.0.0;")

    output_dir = tmp_path / "build/test_invalidation"
    output_dir.mkdir(parents=True, exist_ok=True)

    output_file = output_dir / "test_invalidation.r1cs"
    output_file.write_text("dummy content")

    cache.cache_artifacts(test_file, output_dir, 1.0)
    is_valid = cache.is_cache_valid(test_file, output_dir)
    assert is_valid is True

    test_file.write_text('pragma circom 2.0.0;\ninclude "new.circom"')

    is_valid = cache.is_cache_valid(test_file, output_dir)
    assert is_valid is False


@pytest.mark.integration
def test_cache_stats_with_entries(zk_cache, tmp_path):
    """Test cache statistics with multiple entries"""
    cache = zk_cache

    for i in range(3):
        test_file = tmp_path / f"test_stats_{i}.circom"
        test_file.write_text(f"pragma circom 2.0.0; /* test {i} */")

        output_dir = tmp_path / f"build/test_stats_{i}"
        output_dir.mkdir(parents=True, exist_ok=True)

        output_file = output_dir / f"test_stats_{i}.r1cs"
        output_file.write_text(f"dummy content {i}")

        cache.cache_artifacts(test_file, output_dir, 1.0 + i)

    stats = cache.get_cache_stats()
    assert stats["entries"] == 3
    assert stats["total_size_mb"] > 0


@pytest.mark.integration
def test_compile_circuit_cached_file_not_found(tmp_path):
    """Test compile_circuit_cached with nonexistent file"""
    with pytest.raises(FileNotFoundError):
        compile_circuit_cached(str(tmp_path / "missing.circom"), use_cache=False)


@pytest.mark.integration
def test_reverted_source_cannot_reuse_overwritten_artifacts(zk_cache, tmp_path):
    source = tmp_path / "fixture.circom"
    output_dir = tmp_path / "build"
    output_dir.mkdir()
    artifact = output_dir / "fixture.r1cs"

    source.write_text("version 1")
    artifact.write_text("compiled 1")
    zk_cache.cache_artifacts(source, output_dir, 1.0)
    assert zk_cache.is_cache_valid(source, output_dir)

    source.write_text("version 2")
    artifact.write_text("compiled 2")
    zk_cache.cache_artifacts(source, output_dir, 1.0)
    assert zk_cache.is_cache_valid(source, output_dir)

    source.write_text("version 1")
    assert zk_cache.get_cached_artifacts(source, output_dir) is None


@pytest.mark.integration
def test_legacy_cache_entry_without_artifact_hashes_is_a_miss(zk_cache, tmp_path):
    source = tmp_path / "fixture.circom"
    source.write_text("fixture")
    artifact = tmp_path / "fixture.r1cs"
    artifact.write_text("compiled")
    key = zk_cache._get_cache_key(source, tmp_path)
    zk_cache._save_cache_entry(
        key,
        {
            "circuit_hash": zk_cache._calculate_file_hash(source),
            "dependencies": {},
            "output_files": [str(artifact)],
        },
    )
    assert zk_cache.get_cached_artifacts(source, tmp_path) is None


@pytest.mark.parametrize("stderr", ["line 7: expected semicolon", "x" * 5000, ""])
def test_compile_failure_reports_bounded_stderr(compile_input, monkeypatch, stderr):
    error = subprocess.CalledProcessError(1, ["circom"], stderr=stderr)

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(compile_cached.subprocess, "run", fail)
    result = compile_circuit_cached(str(compile_input))
    assert result["succeeded"] is False
    if not stderr:
        assert result["error"] == str(error)
    elif len(stderr) > 4096:
        assert result["error"] == stderr[:4096] + " [truncated]"
    else:
        assert result["error"] == stderr


def test_compile_missing_binary_has_actionable_error(compile_input, monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError("circom")

    monkeypatch.setattr(compile_cached.subprocess, "run", missing)
    result = compile_circuit_cached(str(compile_input))
    assert result["succeeded"] is False
    assert "circom 2.x not found on PATH" in result["error"]


def test_fresh_compile_and_cache_hit_are_distinct(compile_input, monkeypatch, tmp_path):
    calls = []
    output_dir = tmp_path / "compiled"

    def compile_stub(*args, **kwargs):
        calls.append(args)
        (output_dir / "fixture.r1cs").write_text("mock artifact")

    monkeypatch.setattr(compile_cached.subprocess, "run", compile_stub)
    first = compile_circuit_cached(str(compile_input), str(output_dir))
    second = compile_circuit_cached(str(compile_input), str(output_dir))
    assert first["succeeded"] is second["succeeded"] is True
    assert first["cache_hit"] is False
    assert second["cache_hit"] is True
    assert "cached" not in first and "cached" not in second
    assert len(calls) == 1


@pytest.mark.integration
def test_library_includes_are_cycle_safe_cache_inputs(tmp_path):
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    main = source_dir / "main.circom"
    main.write_text(
        'include /* library dependency */ "circomlib/bitify.circom";\n'
        '// include "missing-line.circom";\n'
        '/* include "missing-block.circom"; */\n'
    )
    library = tmp_path / "node_modules" / "circomlib"
    library.mkdir(parents=True)
    bitify = library / "bitify.circom"
    comparators = library / "comparators.circom"
    bitify.write_text('include "comparators.circom";\n')
    comparators.write_text('include "bitify.circom";\n')

    cache = ZKCircuitCache(tmp_path / "cache", library_paths=(tmp_path / "node_modules",))
    assert cache._find_dependencies(main) == sorted([bitify, comparators])

    output_dir = tmp_path / "build"
    output_dir.mkdir()
    (output_dir / "main.r1cs").write_text("compiled")
    cache.cache_artifacts(main, output_dir, 1.0)
    assert cache.get_cached_artifacts(main, output_dir) is not None

    comparators.write_text('include "bitify.circom";\n// extra constraint input\n')
    assert cache.get_cached_artifacts(main, output_dir) is None

    bitify.unlink()
    assert cache.get_cached_artifacts(main, output_dir) is None
    cache.cache_artifacts(main, output_dir, 1.0)
    assert cache.get_cache_stats()["entries"] == 1


@pytest.mark.integration
def test_compiler_uses_workspace_library_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(compile_cached, "CIRCOM_LIBRARY_PATHS", (tmp_path / "library", tmp_path / "workspace"))
    commands = []

    def run_stub(cmd, *args, **kwargs):
        commands.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(compile_cached.subprocess, "run", run_stub)
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "fixture.circom"
    source.write_text("pragma circom 2.0.0;")
    compile_circuit_cached(str(source), use_cache=False)
    assert len(commands) == 1
    assert commands[0][-4:] == ["-l", str(tmp_path / "library"), "-l", str(tmp_path / "workspace")]
