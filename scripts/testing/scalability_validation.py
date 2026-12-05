#!/usr/bin/env python3
"""
Scalability Validation for AITBC Platform
Tests system performance under load and validates scalability
"""

import asyncio
import os
import statistics
import sys
import time

import aiohttp


# Where the load is aimed. The old default was a deployment-internal /api/v1 URL whose
# host no public AITBC node resolves; deployment hubs answer /api/ on their own hostnames.
# Aiming load at a deployment is a decision, so this is overridable and the caller has to mean it.
DEFAULT_BASE_URL = os.environ.get("AITBC_BASE_URL", "http://localhost:8203/v1")


class ScalabilityValidator:
    def __init__(self, base_url=DEFAULT_BASE_URL):
        self.base_url = base_url
        self.api_key = os.environ.get("AITBC_API_KEY")
        if not self.api_key:
            raise RuntimeError("AITBC_API_KEY not set; aborting.")
        self.results = []

    async def measure_endpoint_performance(self, session, endpoint, method="GET", **kwargs):
        """Measure performance of a single endpoint"""
        start_time = time.time()

        headers = kwargs.pop("headers", {})
        headers["X-Api-Key"] = self.api_key

        try:
            async with session.request(
                method, f"{self.base_url}{endpoint}", headers=headers, timeout=30, **kwargs
            ) as response:
                content = await response.text()
                end_time = time.time()

                return {
                    "endpoint": endpoint,
                    "method": method,
                    "status_code": response.status,
                    "response_time": end_time - start_time,
                    "content_length": len(content),
                    "success": response.status < 400,
                }
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError, TypeError, RuntimeError) as e:
            end_time = time.time()
            return {
                "endpoint": endpoint,
                "method": method,
                "status_code": 0,
                "response_time": end_time - start_time,
                "content_length": 0,
                "success": False,
                "error": str(e),
            }

    async def load_test_endpoint(
        self, endpoint, method="GET", concurrent_users=10, requests_per_user=5, ramp_up_time=5, **kwargs
    ):
        """Perform load testing with gradual ramp-up"""
        print(f"🧪 Load Testing {method} {endpoint}")
        print(f"   Users: {concurrent_users}, Requests/User: {requests_per_user}")
        print(f"   Total Requests: {concurrent_users * requests_per_user}")

        connector = aiohttp.TCPConnector(limit=100, limit_per_host=100)
        timeout = aiohttp.ClientTimeout(total=30)

        async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
            tasks = []
            cpu_start = _read_proc_stat()
            wall_start = time.monotonic()

            # Gradual ramp-up
            for user in range(concurrent_users):
                # Add delay for ramp-up
                if user > 0:
                    await asyncio.sleep(ramp_up_time / concurrent_users)

                # Create requests for this user
                for _req in range(requests_per_user):
                    task = asyncio.create_task(self.measure_endpoint_performance(session, endpoint, method, **kwargs))
                    tasks.append(task)

            # Wait for all tasks to complete
            results = await asyncio.gather(*tasks, return_exceptions=True)
            wall_elapsed = time.monotonic() - wall_start
            cpu_delta = _cpu_percent_delta(cpu_start, _read_proc_stat())

            # Filter valid results
            valid_results = [r for r in results if isinstance(r, dict)]
            successful_results = [r for r in valid_results if r["success"]]

            # Calculate metrics
            response_times = [r["response_time"] for r in successful_results]

            return {
                "endpoint": endpoint,
                "total_requests": len(valid_results),
                "successful_requests": len(successful_results),
                "failed_requests": len(valid_results) - len(successful_results),
                "success_rate": len(successful_results) / len(valid_results) * 100 if valid_results else 0,
                "avg_response_time": statistics.mean(response_times) if response_times else 0,
                "min_response_time": min(response_times) if response_times else 0,
                "max_response_time": max(response_times) if response_times else 0,
                "median_response_time": statistics.median(response_times) if response_times else 0,
                "p95_response_time": statistics.quantiles(response_times, n=20)[18] if len(response_times) > 20 else 0,
                "p99_response_time": statistics.quantiles(response_times, n=100)[98] if len(response_times) > 100 else 0,
                "requests_per_second": len(valid_results) / wall_elapsed if wall_elapsed > 0 else 0,
                "wall_time_s": wall_elapsed,
                "cpu_percent_delta": cpu_delta,
            }

    def get_system_metrics(self):
        """Get current system metrics"""
        try:
            # CPU usage (parse /proc/stat)
            cpu_usage = 0.0
            try:
                with open("/proc/stat") as f:
                    line = f.readline()
                    fields = line.split()
                    if fields[0] == "cpu" and len(fields) >= 5:
                        user, nice, system, idle = int(fields[1]), int(fields[2]), int(fields[3]), int(fields[4])
                        total = user + nice + system + idle
                        if total > 0:
                            cpu_usage = round((user + nice + system) / total * 100, 1)
            except (OSError, ValueError, TypeError, IndexError):
                pass

            # Memory usage (parse /proc/meminfo)
            memory_usage = 0.0
            try:
                meminfo = {}
                with open("/proc/meminfo") as f:
                    for line in f:
                        key, value = line.split(":")
                        meminfo[key.strip()] = int(value.split()[0])
                total = meminfo.get("MemTotal", 0)
                available = meminfo.get("MemAvailable", meminfo.get("MemFree", 0))
                if total > 0:
                    memory_usage = round((total - available) / total * 100, 1)
            except (OSError, ValueError, TypeError, IndexError):
                pass

            # Disk usage (shutil.disk_usage)
            disk_usage = 0.0
            try:
                import shutil

                usage = shutil.disk_usage("/")
                if usage.total > 0:
                    disk_usage = round((usage.total - usage.free) / usage.total * 100, 1)
            except OSError:
                pass

            return {
                "cpu_usage": float(cpu_usage) if cpu_usage else 0,
                "memory_usage": float(memory_usage) if memory_usage else 0,
                "disk_usage": float(disk_usage) if disk_usage else 0,
            }
        except (OSError, ValueError, TypeError, AttributeError, RuntimeError) as e:
            print(f"⚠️  Could not get system metrics: {e}")
            return {"cpu_usage": 0, "memory_usage": 0, "disk_usage": 0}

    async def run_scalability_tests(self):
        """Run comprehensive scalability tests"""
        print("🚀 AITBC Platform Scalability Validation")
        print("=" * 60)

        # Record initial system metrics
        initial_metrics = self.get_system_metrics()
        print("📊 Initial System Metrics:")
        print(f"   CPU: {initial_metrics['cpu_usage']:.1f}%")
        print(f"   Memory: {initial_metrics['memory_usage']:.1f}%")
        print(f"   Disk: {initial_metrics['disk_usage']:.1f}%")
        print()

        # Test scenarios with increasing load
        test_scenarios = [
            # Light load
            {"endpoint": "/health", "method": "GET", "users": 5, "requests": 5, "name": "Light Load"},
            # Medium load
            {"endpoint": "/health", "method": "GET", "users": 20, "requests": 10, "name": "Medium Load"},
            # Heavy load
            {"endpoint": "/health", "method": "GET", "users": 50, "requests": 10, "name": "Heavy Load"},
            # Stress test
            {"endpoint": "/health", "method": "GET", "users": 100, "requests": 5, "name": "Stress Test"},
        ]

        results = []

        for scenario in test_scenarios:
            print(f"🎯 Scenario: {scenario['name']}")

            endpoint = scenario["endpoint"]
            method = scenario["method"]
            users = scenario["users"]
            requests = scenario["requests"]

            # Get metrics before test
            before_metrics = self.get_system_metrics()

            # Run load test
            result = await self.load_test_endpoint(endpoint, method, users, requests)
            result["scenario"] = scenario["name"]
            result["concurrent_users"] = users
            result["requests_per_user"] = requests

            # Get metrics after test
            after_metrics = self.get_system_metrics()

            # Calculate resource impact
            result["cpu_impact"] = after_metrics["cpu_usage"] - before_metrics["cpu_usage"]
            result["memory_impact"] = after_metrics["memory_usage"] - before_metrics["memory_usage"]

            results.append(result)

            # Print scenario results
            self.print_scenario_results(result)

            # Wait between tests
            await asyncio.sleep(2)

        return results

    def print_scenario_results(self, result):
        """Print results for a single scenario"""
        status = "✅" if result["success_rate"] >= 95 else "⚠️" if result["success_rate"] >= 80 else "❌"

        print(f"   {status} {result['scenario']}:")
        print(f"      Success Rate: {result['success_rate']:.1f}%")
        print(f"      Avg Response: {result['avg_response_time']:.3f}s")
        print(f"      P95 Response: {result['p95_response_time']:.3f}s")
        print(f"      P99 Response: {result['p99_response_time']:.3f}s")
        print(f"      Requests/Second: {result['requests_per_second']:.1f}")
        print(f"      CPU Impact: +{result['cpu_impact']:.1f}%")
        print(f"      Memory Impact: +{result['memory_impact']:.1f}%")
        print()

    def generate_scalability_report(self, results):
        """Generate comprehensive scalability report"""
        print("📋 SCALABILITY VALIDATION REPORT")
        print("=" * 60)

        # Overall statistics
        total_requests = sum(r["total_requests"] for r in results)
        total_successful = sum(r["successful_requests"] for r in results)
        overall_success_rate = (total_successful / total_requests * 100) if total_requests > 0 else 0

        print("📊 Overall Performance:")
        print(f"   Total Requests: {total_requests}")
        print(f"   Successful Requests: {total_successful}")
        print(f"   Overall Success Rate: {overall_success_rate:.1f}%")
        print()

        # Performance by scenario
        print("🎯 Performance by Scenario:")
        for result in results:
            status = "✅" if result["success_rate"] >= 95 else "⚠️" if result["success_rate"] >= 80 else "❌"
            print(f"   {status} {result['scenario']} ({result['concurrent_users']} users)")
            print(
                f"      Success: {result['success_rate']:.1f}% | "
                f"Avg: {result['avg_response_time']:.3f}s | "
                f"P95: {result['p95_response_time']:.3f}s | "
                f"RPS: {result['requests_per_second']:.1f}"
            )
        print()

        # Scalability analysis
        print("📈 Scalability Analysis:")

        # Response time scalability
        response_times = [(r["concurrent_users"], r["avg_response_time"]) for r in results]
        print("   Response Time Scalability:")
        for users, avg_time in response_times:
            print(f"      {users} users: {avg_time:.3f}s avg")

        # Success rate scalability
        success_rates = [(r["concurrent_users"], r["success_rate"]) for r in results]
        print("   Success Rate Scalability:")
        for users, success_rate in success_rates:
            print(f"      {users} users: {success_rate:.1f}% success")

        # Resource impact analysis
        cpu_impacts = [r["cpu_impact"] for r in results]
        memory_impacts = [r["memory_impact"] for r in results]

        print("   Resource Impact:")
        print(f"      Max CPU Impact: +{max(cpu_impacts):.1f}%")
        print(f"      Max Memory Impact: +{max(memory_impacts):.1f}%")
        print()

        # Recommendations
        print("💡 Scalability Recommendations:")

        # Check if performance degrades significantly
        max_response_time = max(r["avg_response_time"] for r in results)
        min_success_rate = min(r["success_rate"] for r in results)

        if max_response_time < 0.5 and min_success_rate >= 95:
            print("   🎉 Excellent scalability - system handles load well!")
            print("   ✅ Ready for production deployment")
        elif max_response_time < 1.0 and min_success_rate >= 90:
            print("   ✅ Good scalability - suitable for production")
            print("   💡 Consider optimization for higher loads")
        else:
            print("   ⚠️  Scalability concerns detected:")
            if max_response_time >= 1.0:
                print("      - Response times exceed 1s under load")
            if min_success_rate < 90:
                print("      - Success rate drops below 90% under load")
            print("   🔧 Performance optimization recommended before production")

        print()
        print("🏆 Scalability Benchmarks:")
        print("   ✅ Excellent: <500ms response, >95% success at 100+ users")
        print("   ⚠️  Good: <1s response, >90% success at 50+ users")
        print("   ❌ Needs Work: >1s response or <90% success rate")


async def main():
    """Main scalability validation"""
    validator = ScalabilityValidator()

    try:
        results = await validator.run_scalability_tests()
        validator.generate_scalability_report(results)

        # Determine if system is production-ready
        min_success_rate = min(r["success_rate"] for r in results)
        max_response_time = max(r["avg_response_time"] for r in results)

        if min_success_rate >= 90 and max_response_time < 1.0:
            print("\n✅ SCALABILITY VALIDATION PASSED")
            print("🚀 System is ready for production deployment!")
            return 0
        else:
            print("\n⚠️  SCALABILITY VALIDATION NEEDS REVIEW")
            print("🔧 Performance optimization recommended")
            return 1
    # top-level validation boundary: report any failure and exit non-zero

    except Exception as e:  # noqa: BLE001
        print(f"❌ Scalability validation failed: {e}")
        return 1


if __name__ == "__main__":
    exit_code = asyncio.run(main())
    sys.exit(exit_code)


def _read_proc_stat():
    """(user, nice, system, idle) jiffies from the first /proc/stat line, or None."""
    try:
        with open("/proc/stat") as f:
            fields = f.readline().split()
        return tuple(int(x) for x in fields[1:5])
    except OSError:
        return None


def _cpu_percent_delta(start, end):
    """CPU busy % between two _read_proc_stat snapshots; None when not computable."""
    if start is None or end is None:
        return None
    busy = (end[0] + end[1] + end[2]) - (start[0] + start[1] + start[2])
    total = sum(end) - sum(start)
    return round(busy / total * 100, 1) if total > 0 else None
