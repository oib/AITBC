"""Integration tests for ZK circuit cache system"""

import pytest
from compile_cached import compile_circuit_cached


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
