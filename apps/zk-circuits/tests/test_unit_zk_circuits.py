"""Unit tests for ZK circuit cache system"""

import pytest
from zk_cache import ZKCircuitCache


@pytest.mark.unit
def test_cache_initialization(tmp_path, monkeypatch):
    """Test that ZKCircuitCache initializes correctly"""
    monkeypatch.chdir(tmp_path)
    cache = ZKCircuitCache()
    assert cache.cache_dir.resolve() == tmp_path / ".zk_cache"
    assert cache.cache_dir.exists()
    assert cache.cache_manifest.name == "manifest.json"


@pytest.mark.unit
def test_cache_initialization_custom_dir(tmp_path):
    """Test ZKCircuitCache with custom cache directory"""
    custom_dir = tmp_path / "custom-cache"
    cache = ZKCircuitCache(cache_dir=custom_dir)
    assert cache.cache_dir == custom_dir


@pytest.mark.unit
def test_calculate_file_hash(zk_cache, tmp_path):
    """Test file hash calculation"""
    cache = zk_cache

    # Create a temporary file
    test_file = tmp_path / "test_hash.txt"
    test_file.write_text("test content")

    hash1 = cache._calculate_file_hash(test_file)
    hash2 = cache._calculate_file_hash(test_file)
    assert hash1 == hash2
    assert len(hash1) == 64  # SHA256 produces 64 hex chars


@pytest.mark.unit
def test_calculate_file_hash_nonexistent(zk_cache, tmp_path):
    """Test file hash calculation for nonexistent file"""
    cache = zk_cache
    hash_value = cache._calculate_file_hash(tmp_path / "missing.txt")
    assert hash_value == ""


@pytest.mark.unit
def test_find_dependencies(zk_cache, tmp_path):
    """Test dependency finding"""
    cache = zk_cache

    # Create a test circuit file with includes
    test_file = tmp_path / "test_circuit.circom"
    test_file.write_text('include "dependency.circom";')

    dep_file = tmp_path / "dependency.circom"
    dep_file.write_text("pragma circom 2.0.0;")

    deps = cache._find_dependencies(test_file)
    assert len(deps) == 1
    assert dep_file in deps


@pytest.mark.unit
def test_find_dependencies_none(zk_cache, tmp_path):
    """Test dependency finding with no includes"""
    cache = zk_cache

    test_file = tmp_path / "test_circuit_no_deps.circom"
    test_file.write_text("pragma circom 2.0.0;")

    deps = cache._find_dependencies(test_file)
    assert len(deps) == 0


@pytest.mark.unit
def test_find_dependencies_recursive(zk_cache, tmp_path):
    """Test recursive dependency finding"""
    cache = zk_cache

    # Create a chain of dependencies
    test_file = tmp_path / "test_main.circom"
    test_file.write_text('include "dep1.circom";')

    dep1 = tmp_path / "dep1.circom"
    dep1.write_text('include "dep2.circom";')

    dep2 = tmp_path / "dep2.circom"
    dep2.write_text("pragma circom 2.0.0;")

    deps = cache._find_dependencies(test_file)
    assert len(deps) == 2
    assert dep1 in deps
    assert dep2 in deps


@pytest.mark.unit
def test_get_cache_key(zk_cache, tmp_path):
    """Test cache key generation"""
    cache = zk_cache

    test_file = tmp_path / "test_circuit.circom"
    test_file.write_text("pragma circom 2.0.0;")

    output_dir = tmp_path / "build/test"

    key1 = cache._get_cache_key(test_file, output_dir)
    key2 = cache._get_cache_key(test_file, output_dir)
    assert key1 == key2
    assert len(key1) == 16  # Truncated to 16 chars


@pytest.mark.unit
def test_load_cache_entry_nonexistent(zk_cache, tmp_path):
    """Test loading cache entry when manifest doesn't exist"""
    cache = zk_cache
    entry = cache._load_cache_entry("test_key")
    assert entry is None


@pytest.mark.unit
def test_save_and_load_cache_entry(zk_cache, tmp_path):
    """Test saving and loading cache entry"""
    cache = zk_cache

    test_entry = {
        "circuit_file": "/test.circom",
        "output_dir": "/build",
        "circuit_hash": "abc123",
        "dependencies": {},
        "output_files": [],
        "compilation_time": 1.5,
        "cached_at": 1234567890,
    }

    cache._save_cache_entry("test_key", test_entry)
    loaded = cache._load_cache_entry("test_key")

    assert loaded is not None
    assert loaded["circuit_file"] == "/test.circom"
    assert loaded["compilation_time"] == 1.5


@pytest.mark.unit
def test_get_cache_stats_empty(zk_cache, tmp_path):
    """Test cache stats with empty cache"""
    cache = zk_cache
    cache.clear_cache()  # Clear any existing entries
    stats = cache.get_cache_stats()
    assert stats["entries"] == 0
    assert stats["total_size_mb"] == 0


@pytest.mark.unit
def test_clear_cache(zk_cache, tmp_path):
    """Test clearing cache"""
    cache = zk_cache

    # Add a test entry
    test_entry = {"circuit_file": "/test.circom"}
    cache._save_cache_entry("test_key", test_entry)

    # Clear cache
    cache.clear_cache()

    # Verify cache is empty
    stats = cache.get_cache_stats()
    assert stats["entries"] == 0
