"""Edge case and error handling tests for ZK circuit cache system"""

from unittest.mock import patch

import pytest


@pytest.mark.unit
def test_is_cache_valid_no_cache_entry(zk_cache, tmp_path):
    """Test cache validation with no cache entry"""
    cache = zk_cache

    test_file = tmp_path / "test_circuit.circom"
    test_file.write_text("pragma circom 2.0.0;")

    output_dir = tmp_path / "build/test"

    is_valid = cache.is_cache_valid(test_file, output_dir)
    assert is_valid is False


@pytest.mark.unit
def test_is_cache_valid_missing_output_files(zk_cache, tmp_path):
    """Test cache validation when output files are missing"""
    cache = zk_cache

    test_file = tmp_path / "test_circuit.circom"
    test_file.write_text("pragma circom 2.0.0;")

    output_dir = tmp_path / "build/test_missing"

    # Create a cache entry with non-existent output files
    cache_key = cache._get_cache_key(test_file, output_dir)
    test_entry = {
        "circuit_file": str(test_file),
        "circuit_hash": cache._calculate_file_hash(test_file),
        "dependencies": {},
        "output_files": [str(tmp_path / "missing.r1cs")],
    }
    cache._save_cache_entry(cache_key, test_entry)

    is_valid = cache.is_cache_valid(test_file, output_dir)
    assert is_valid is False


@pytest.mark.unit
def test_is_cache_valid_changed_source(zk_cache, tmp_path):
    """Test cache validation when source file has changed"""
    cache = zk_cache

    test_file = tmp_path / "test_circuit_change.circom"
    test_file.write_text("pragma circom 2.0.0;")

    output_dir = tmp_path / "build/test_change"

    # Create a cache entry
    cache_key = cache._get_cache_key(test_file, output_dir)
    original_hash = cache._calculate_file_hash(test_file)
    test_entry = {"circuit_file": str(test_file), "circuit_hash": original_hash, "dependencies": {}, "output_files": []}
    cache._save_cache_entry(cache_key, test_entry)

    # Modify the source file
    test_file.write_text('pragma circom 2.0.0;\ninclude "new_dep.circom"')

    is_valid = cache.is_cache_valid(test_file, output_dir)
    assert is_valid is False


@pytest.mark.unit
def test_cache_artifacts_with_missing_files(zk_cache, tmp_path):
    """Test caching artifacts when output directory is empty"""
    cache = zk_cache

    test_file = tmp_path / "test_cache_empty.circom"
    test_file.write_text("pragma circom 2.0.0;")

    output_dir = tmp_path / "build/test_empty"
    output_dir.mkdir(parents=True, exist_ok=True)

    cache.cache_artifacts(test_file, output_dir, 1.5)

    cache_key = cache._get_cache_key(test_file, output_dir)
    entry = cache._load_cache_entry(cache_key)
    assert entry is not None
    assert entry["output_files"] == []


@pytest.mark.unit
def test_get_cached_artifacts_invalid(zk_cache, tmp_path):
    """Test getting cached artifacts when cache is invalid"""
    cache = zk_cache

    test_file = tmp_path / "test_cache_invalid.circom"
    test_file.write_text("pragma circom 2.0.0;")

    output_dir = tmp_path / "build/test_invalid"

    result = cache.get_cached_artifacts(test_file, output_dir)
    assert result is None


@pytest.mark.unit
def test_save_cache_entry_json_error(zk_cache, tmp_path):
    """Test saving cache entry with JSON error"""
    cache = zk_cache

    # Mock json.dump to raise an exception
    with patch("json.dump", side_effect=TypeError("JSON error")):
        test_entry = {"circuit_file": "/test.circom"}
        cache._save_cache_entry("test_key", test_entry)
        # Should not raise exception, just print warning


@pytest.mark.unit
def test_load_cache_entry_json_error(zk_cache, tmp_path):
    """Test loading cache entry with JSON error"""
    cache = zk_cache

    # Create a malformed manifest
    cache.cache_manifest.write_text("invalid json")

    entry = cache._load_cache_entry("test_key")
    assert entry is None


@pytest.mark.unit
def test_find_dependencies_file_read_error(zk_cache, tmp_path):
    """Test dependency finding with file read error"""
    cache = zk_cache

    test_file = tmp_path / "test_deps_error.circom"
    test_file.write_text('include "dep.circom"')

    with patch("pathlib.Path.open", side_effect=PermissionError("fixture denied")), pytest.raises(PermissionError):
        cache._find_dependencies(test_file)


@pytest.mark.unit
def test_get_cache_stats_file_stat_error(zk_cache, tmp_path):
    """Test cache stats with file stat errors"""
    cache = zk_cache

    # Add a cache entry with non-existent files
    test_entry = {"output_files": [str(tmp_path / "missing.r1cs")]}
    cache._save_cache_entry("test_key", test_entry)

    stats = cache.get_cache_stats()
    # Should handle missing files gracefully
    assert stats["entries"] == 1
    assert stats["total_size_mb"] >= 0


@pytest.mark.unit
def test_clear_cache_nonexistent_dir(zk_cache, tmp_path):
    """Test clearing cache when directory doesn't exist"""
    cache = zk_cache

    cache.cache_dir.rmdir()

    # Clear should recreate directory
    cache.clear_cache()
    assert cache.cache_dir.exists()
