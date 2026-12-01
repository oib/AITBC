#!/usr/bin/env python3
"""
Cached ZK Circuit Compiler

Uses the ZK cache system to speed up iterative circuit development.
Only recompiles when source files have changed.
"""

import subprocess
import sys
import time
from pathlib import Path

from aitbc.aitbc_logging import configure_logging, get_logger
from aitbc.utils.env import subprocess_env
from zk_cache import CIRCOM_LIBRARY_PATHS, ZKCircuitCache

logger = get_logger(__name__)


def compile_circuit_cached(circuit_file: str, output_dir: str | None = None, use_cache: bool = True) -> dict:
    """
    Compile a ZK circuit with caching support

    Args:
        circuit_file: Path to the .circom circuit file
        output_dir: Output directory for compiled artifacts (auto-generated if None)
        use_cache: Whether to use caching

    Returns:
        Dict with compilation results
    """
    circuit_path = Path(circuit_file)
    if not circuit_path.exists():
        raise FileNotFoundError(f"Circuit file not found: {circuit_file}")

    # Auto-generate output directory if not specified
    if output_dir is None:
        circuit_name = circuit_path.stem
        output_dir = f"build/{circuit_name}"

    output_path = Path(output_dir)

    cache = ZKCircuitCache(library_paths=CIRCOM_LIBRARY_PATHS)
    result = {
        "succeeded": False,
        "compilation_time": 0.0,
        "cache_hit": False,
        "circuit_file": str(circuit_path),
        "output_dir": str(output_path),
    }

    # Check cache first
    if use_cache:
        cached_result = cache.get_cached_artifacts(circuit_path, output_path)
        if cached_result:
            logger.info(f"✅ Cache hit for {circuit_file} - skipping compilation")
            result["cache_hit"] = True
            result["succeeded"] = True
            result["compilation_time"] = cached_result.get("compilation_time", 0.0)
            return result

    logger.info(f"🔧 Compiling {circuit_file}...")

    # Create output directory
    output_path.mkdir(parents=True, exist_ok=True)

    # Build circom command
    cmd = ["circom", str(circuit_path), "--r1cs", "--wasm", "--sym", "--c", "-o", str(output_path)]
    for library_path in CIRCOM_LIBRARY_PATHS:
        cmd.extend(("-l", str(library_path)))

    # Execute compilation
    start_time = time.time()
    try:
        subprocess.run(cmd, check=True, capture_output=True, text=True, env=subprocess_env())
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip()
        if len(detail) > 4096:
            detail = detail[:4096] + " [truncated]"
        result["error"] = detail or str(exc)
        logger.error("Compilation failed: %s", result["error"])
        return result
    except FileNotFoundError:
        result["error"] = "circom 2.x not found on PATH; install it and retry"
        logger.error("Compilation failed: %s", result["error"])
        return result

    compilation_time = time.time() - start_time
    if use_cache:
        cache.cache_artifacts(circuit_path, output_path, compilation_time)
    result["succeeded"] = True
    result["compilation_time"] = compilation_time
    return result


def main():
    """CLI interface for cached circuit compilation"""
    import argparse

    parser = argparse.ArgumentParser(description="Cached ZK Circuit Compiler")
    parser.add_argument("circuit_file", help="Path to the .circom circuit file")
    parser.add_argument("--output-dir", "-o", help="Output directory for compiled artifacts")
    parser.add_argument("--no-cache", action="store_true", help="Disable caching")
    parser.add_argument("--stats", action="store_true", help="Show cache statistics")

    args = parser.parse_args()

    if args.stats:
        cache = ZKCircuitCache()
        stats = cache.get_cache_stats()
        logger.info("Cache Statistics:")
        logger.info(f"  Entries: {stats['entries']}")
        logger.info(f"  Total Size: {stats['total_size_mb']:.2f} MB")
        logger.info(f"  Cache Directory: {stats['cache_dir']}")
        return

    # Compile circuit
    result = compile_circuit_cached(args.circuit_file, args.output_dir, not args.no_cache)

    if result["succeeded"]:
        if result.get("cache_hit"):
            logger.info("🎯 Used cached compilation")
        else:
            logger.info(f"✅ Compiled successfully in {result['compilation_time']:.3f}s")
    else:
        logger.error("❌ Compilation failed")
        sys.exit(1)


if __name__ == "__main__":
    configure_logging(level="INFO")
    main()
