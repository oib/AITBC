"""
Market GPU Resource Optimizer
Optimizes GPU acceleration and resource utilization specifically for market AI power trading
"""

import asyncio
import threading
import time
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from aitbc.aitbc_logging import get_logger

_cuda: Any = None
_cuda_checked = False

logger = get_logger(__name__)


def _gpu_probe_errors(cuda: Any) -> tuple[type[BaseException], ...]:
    """Exception tuple for the CUDA probe/init fallbacks.

    ``pycuda.driver.Error`` only exists once the driver module imports, so the
    tuple is built per call site: the base ops errors plus the driver error
    class when ``cuda`` is the real module (``None`` before a successful
    import).
    """
    errors: list[type[BaseException]] = [
        ImportError,
        OSError,
        RuntimeError,
        AttributeError,
        TypeError,
        ValueError,
    ]
    driver_error = getattr(cuda, "Error", None)
    if isinstance(driver_error, type) and issubclass(driver_error, BaseException):
        errors.append(driver_error)
    return tuple(errors)


def _ensure_cuda() -> Any:
    """Import and initialise PyCUDA on first GPU use, not at module import.

    This module sits in coordinator-api's startup import graph, where the
    top-level ``import pycuda.driver`` pulled numpy in transitively (~9.4s
    of import time plus RSS) and ran ``cuda.init()`` — a real driver call —
    on every service start, GPU or not. First call performs the same
    import+init; the result is memoised for later calls.
    """
    global _cuda, _cuda_checked
    if not _cuda_checked:
        _cuda_checked = True
        cuda_mod: Any = None
        try:
            import pycuda.driver as _cuda_drv

            # Bind before init() so a driver Error raised there is still
            # matched by _gpu_probe_errors(cuda_mod) below.
            cuda_mod = _cuda_drv
            _cuda_drv.init()
            import pycuda.autoinit  # noqa: F401
            from pycuda.compiler import SourceModule  # noqa: F401

            _cuda = _cuda_drv
        except _gpu_probe_errors(cuda_mod) as e:
            logger.debug(
                "PyCUDA not available or no CUDA-capable device detected: %s. GPU optimization will run in simulation mode",
                e,
            )
    return _cuda


class MarketGPUOptimizer:
    """Optimizes GPU resources for market AI power trading"""

    def __init__(self, simulation_mode: bool | None = None):
        self.simulation_mode = _ensure_cuda() is None if simulation_mode is None else simulation_mode
        self.gpu_devices: list[dict[str, Any]] = []
        self.gpu_memory_pools: dict[int, dict[str, Any]] = {}
        self.active_jobs: dict[str, dict[str, Any]] = {}
        self.resource_metrics = {
            "total_utilization": 0.0,
            "memory_utilization": 0.0,
            "compute_utilization": 0.0,
            "energy_efficiency": 0.0,
            "jobs_processed": 0,
            "failed_jobs": 0,
        }
        self.config = {
            "memory_fragmentation_threshold": 0.15,
            "dynamic_batching_enabled": True,
            "max_batch_size": 128,
            "idle_power_state": "P8",
            "active_power_state": "P0",
            "thermal_throttle_threshold": 85.0,
        }
        self.lock = threading.Lock()
        self._initialize_gpu_devices()

    def _initialize_gpu_devices(self) -> None:
        """Initialize available GPU devices.

        In simulation mode, creates simulated RTX 4090 devices for testing.
        A warning is logged — simulated devices do not represent real hardware.
        """
        if self.simulation_mode:
            logger.warning(
                "GPU optimizer running in SIMULATION MODE — using simulated RTX 4090 devices, "
                "not real hardware. Do not use in production."
            )
            self.gpu_devices = [
                {
                    "id": 0,
                    "name": "Simulated RTX 4090",
                    "total_memory": 24 * 1024 * 1024 * 1024,
                    "free_memory": 24 * 1024 * 1024 * 1024,
                    "compute_capability": (8, 9),
                    "utilization": 0.0,
                    "temperature": 45.0,
                    "power_draw": 30.0,
                    "power_limit": 450.0,
                    "status": "idle",
                },
                {
                    "id": 1,
                    "name": "Simulated RTX 4090",
                    "total_memory": 24 * 1024 * 1024 * 1024,
                    "free_memory": 24 * 1024 * 1024 * 1024,
                    "compute_capability": (8, 9),
                    "utilization": 0.0,
                    "temperature": 42.0,
                    "power_draw": 28.0,
                    "power_limit": 450.0,
                    "status": "idle",
                },
            ]
            logger.debug("Initialized %s simulated GPU devices", len(self.gpu_devices))
        else:
            cuda = _ensure_cuda()
            try:
                if cuda is None:
                    raise RuntimeError("PyCUDA unavailable")
                num_devices = cuda.Device.count()
                for i in range(num_devices):
                    dev = cuda.Device(i)
                    free_mem, total_mem = cuda.mem_get_info()
                    self.gpu_devices.append(
                        {
                            "id": i,
                            "name": dev.name(),
                            "total_memory": total_mem,
                            "free_memory": free_mem,
                            "compute_capability": dev.compute_capability(),
                            "utilization": 0.0,
                            "temperature": 0.0,
                            "power_draw": 0.0,
                            "power_limit": 0.0,
                            "status": "idle",
                        }
                    )
                logger.info("Initialized %s real GPU devices", len(self.gpu_devices))
            except _gpu_probe_errors(cuda) as e:
                logger.error("Error initializing GPUs: %s", e)
                self.simulation_mode = True
                self._initialize_gpu_devices()
        for gpu in self.gpu_devices:
            self.gpu_memory_pools[gpu["id"]] = {
                "allocated_blocks": [],
                "free_blocks": [{"start": 0, "size": gpu["total_memory"]}],
                "fragmentation": 0.0,
            }

    def _select_best_gpu(self, required_memory: int, priority: int) -> int:
        """Return the id of the best-scoring GPU that can fit the job, or -1."""
        best_gpu_id = -1
        best_score = -1.0
        for gpu in self.gpu_devices:
            if gpu["free_memory"] < required_memory:
                continue
            if gpu["temperature"] > self.config["thermal_throttle_threshold"] and priority < 8:
                continue
            1.0 - gpu["free_memory"] / gpu["total_memory"]
            comp_utilization = gpu["utilization"]
            score = 100.0
            score -= comp_utilization * 40.0
            score -= (gpu["temperature"] - 40.0) * 1.5
            mem_fit_ratio = required_memory / gpu["free_memory"]
            score += mem_fit_ratio * 20.0
            if score > best_score:
                best_score = score
                best_gpu_id = gpu["id"]
        return best_gpu_id

    async def _no_gpu_result(self, job_requirements: dict[str, Any], priority: int, required_memory: int) -> dict[str, Any]:
        """Handle the case where no GPU can fit the job: retry after
        defragmentation or preemption, else report the job as queued."""
        if await self._attempt_memory_defragmentation():
            return await self.optimize_resource_allocation(job_requirements)
        if await self._preempt_low_priority_jobs(priority, required_memory):
            return await self.optimize_resource_allocation(job_requirements)
        return {
            "success": False,
            "reason": "Insufficient GPU resources available even after optimization",
            "queued": True,
            "estimated_wait_ms": 5000,
        }

    async def optimize_resource_allocation(self, job_requirements: dict[str, Any]) -> dict[str, Any]:
        """
        Optimize GPU resource allocation for a new market job
        Returns the allocation plan or rejection if resources unavailable
        """
        required_memory = job_requirements.get("memory_bytes", 1024 * 1024 * 1024)
        required_compute = job_requirements.get("compute_units", 1.0)
        # dict.get
        job_requirements.get("max_latency_ms", 1000)  # ratchet: unawaited-async
        priority = job_requirements.get("priority", 1)
        with self.lock:
            best_gpu_id = self._select_best_gpu(required_memory, priority)
            if best_gpu_id == -1:
                return await self._no_gpu_result(job_requirements, priority, required_memory)
            job_id = f"job_{uuid4().hex[:8]}" if "job_id" not in job_requirements else job_requirements["job_id"]
            allocation = self._allocate_memory(best_gpu_id, required_memory, job_id)
            if not allocation["success"]:
                return {"success": False, "reason": "Memory allocation failed due to fragmentation", "queued": True}
            for i, gpu in enumerate(self.gpu_devices):
                if gpu["id"] == best_gpu_id:
                    self.gpu_devices[i]["free_memory"] -= required_memory
                    self.gpu_devices[i]["utilization"] = min(1.0, self.gpu_devices[i]["utilization"] + required_compute * 0.1)
                    self.gpu_devices[i]["status"] = "active"
                    break
            self.active_jobs[job_id] = {
                "gpu_id": best_gpu_id,
                "memory_allocated": required_memory,
                "compute_allocated": required_compute,
                "priority": priority,
                "start_time": time.time(),
                "status": "running",
            }
            self._update_metrics()
            return {
                "success": True,
                "job_id": job_id,
                "gpu_id": best_gpu_id,
                "allocation_plan": {
                    "memory_blocks": allocation["blocks"],
                    "dynamic_batching": self.config["dynamic_batching_enabled"],
                    "power_state_enforced": self.config["active_power_state"],
                },
                "estimated_completion_ms": int(required_compute * 100),
            }

    def _allocate_memory(self, gpu_id: int, size: int, job_id: str) -> dict[str, Any]:
        """Custom memory allocator designed to minimize fragmentation"""
        pool = self.gpu_memory_pools[gpu_id]
        pool["free_blocks"].sort(key=lambda x: x["size"])
        allocated_blocks = []
        remaining_size = size
        for i, block in enumerate(pool["free_blocks"]):
            if block["size"] >= size:
                allocated_block = {"job_id": job_id, "start": block["start"], "size": size}
                allocated_blocks.append(allocated_block)
                pool["allocated_blocks"].append(allocated_block)
                if block["size"] == size:
                    pool["free_blocks"].pop(i)
                else:
                    block["start"] += size
                    block["size"] -= size
                self._recalculate_fragmentation(gpu_id)
                return {"success": True, "blocks": allocated_blocks}
        if sum(b["size"] for b in pool["free_blocks"]) >= size:
            blocks_to_remove = []
            for i, block in enumerate(pool["free_blocks"]):
                if remaining_size <= 0:
                    break
                take_size = min(block["size"], remaining_size)
                allocated_block = {"job_id": job_id, "start": block["start"], "size": take_size}
                allocated_blocks.append(allocated_block)
                pool["allocated_blocks"].append(allocated_block)
                if take_size == block["size"]:
                    blocks_to_remove.append(i)
                else:
                    block["start"] += take_size
                    block["size"] -= take_size
                remaining_size -= take_size
            for i in reversed(blocks_to_remove):
                pool["free_blocks"].pop(i)
            self._recalculate_fragmentation(gpu_id)
            return {"success": True, "blocks": allocated_blocks, "fragmented": True}
        return {"success": False}

    def release_resources(self, job_id: str) -> bool:
        """Release resources when a job is complete"""
        with self.lock:
            if job_id not in self.active_jobs:
                return False
            job = self.active_jobs[job_id]
            gpu_id = job["gpu_id"]
            pool = self.gpu_memory_pools[gpu_id]
            blocks_to_free = []
            new_allocated = []
            for block in pool["allocated_blocks"]:
                if block["job_id"] == job_id:
                    blocks_to_free.append({"start": block["start"], "size": block["size"]})
                else:
                    new_allocated.append(block)
            pool["allocated_blocks"] = new_allocated
            pool["free_blocks"].extend(blocks_to_free)
            self._merge_free_blocks(gpu_id)
            for i, gpu in enumerate(self.gpu_devices):
                if gpu["id"] == gpu_id:
                    self.gpu_devices[i]["free_memory"] += job["memory_allocated"]
                    self.gpu_devices[i]["utilization"] = max(
                        0.0, self.gpu_devices[i]["utilization"] - job["compute_allocated"] * 0.1
                    )
                    if self.gpu_devices[i]["utilization"] <= 0.05:
                        self.gpu_devices[i]["status"] = "idle"
                    break
            self.resource_metrics["jobs_processed"] += 1
            if job["status"] == "failed":
                self.resource_metrics["failed_jobs"] += 1
            del self.active_jobs[job_id]
            self._update_metrics()
            return True

    def _merge_free_blocks(self, gpu_id: int) -> None:
        """Merge adjacent free memory blocks to reduce fragmentation"""
        pool = self.gpu_memory_pools[gpu_id]
        if len(pool["free_blocks"]) <= 1:
            return
        pool["free_blocks"].sort(key=lambda x: x["start"])
        merged = [pool["free_blocks"][0]]
        for current in pool["free_blocks"][1:]:
            previous = merged[-1]
            if previous["start"] + previous["size"] == current["start"]:
                previous["size"] += current["size"]
            else:
                merged.append(current)
        pool["free_blocks"] = merged
        self._recalculate_fragmentation(gpu_id)

    def _recalculate_fragmentation(self, gpu_id: int) -> None:
        """Calculate memory fragmentation index (0.0 to 1.0)"""
        pool = self.gpu_memory_pools[gpu_id]
        if not pool["free_blocks"]:
            pool["fragmentation"] = 0.0
            return
        total_free = sum(b["size"] for b in pool["free_blocks"])
        if total_free == 0:
            pool["fragmentation"] = 0.0
            return
        max_block = max(b["size"] for b in pool["free_blocks"])
        pool["fragmentation"] = 1.0 - max_block / total_free

    async def _attempt_memory_defragmentation(self) -> bool:
        """Attempt to defragment GPU memory by moving active allocations"""
        defrag_occurred = False
        for gpu_id, pool in self.gpu_memory_pools.items():
            if pool["fragmentation"] > self.config["memory_fragmentation_threshold"]:
                logger.info("Defragmenting GPU %s (frag: %s)", gpu_id, pool["fragmentation"])
                await asyncio.sleep(0.1)
                total_allocated = sum(b["size"] for b in pool["allocated_blocks"])
                new_allocated = []
                current_ptr = 0
                for block in pool["allocated_blocks"]:
                    new_allocated.append({"job_id": block["job_id"], "start": current_ptr, "size": block["size"]})
                    current_ptr += block["size"]
                pool["allocated_blocks"] = new_allocated
                gpu = next((g for g in self.gpu_devices if g["id"] == gpu_id), None)
                if gpu:
                    pool["free_blocks"] = [{"start": total_allocated, "size": gpu["total_memory"] - total_allocated}]
                pool["fragmentation"] = 0.0
                defrag_occurred = True
        return defrag_occurred

    async def schedule_job(self, job_id: str, priority: int, memory_required: int, computation_complexity: float) -> bool:
        """Dynamic Priority Queue: Schedule a job and potentially preempt running jobs"""
        job_data = {
            "job_id": job_id,
            "priority": priority,
            "memory_required": memory_required,
            "computation_complexity": computation_complexity,
            "status": "queued",
            "submitted_at": datetime.now(UTC).isoformat(),
        }
        best_gpu = -1
        best_score = -float("inf")
        for gpu in self.gpu_devices:
            gpu_id = gpu["id"]
            available_mem = gpu["free_memory"]
            if available_mem >= memory_required:
                # #1367: total_memory lives on the device dict, not the pool.
                score = available_mem / gpu["total_memory"] * 100
                if score > best_score:
                    best_score = score
                    best_gpu = gpu_id
        if best_gpu >= 0:
            alloc_result = self._allocate_memory(best_gpu, memory_required, job_id)
            if alloc_result["success"]:
                return self._commit_scheduled_job(job_data, best_gpu, memory_required, job_id)
        logger.info("No GPU has %sMB free for job %s. Attempting preemption...", memory_required, job_id)
        preempt_success = await self._preempt_low_priority_jobs(priority, memory_required)
        if preempt_success:
            for gpu_id, pool in self.gpu_memory_pools.items():
                # #1367: pools carry free_blocks, not total/allocated_memory.
                if sum(b["size"] for b in pool["free_blocks"]) >= memory_required:
                    alloc_result = self._allocate_memory(gpu_id, memory_required, job_id)
                    if alloc_result["success"]:
                        return self._commit_scheduled_job(job_data, gpu_id, memory_required, job_id)
        logger.warning("Job %s remains queued. Insufficient resources even after preemption.", job_id)
        return False

    def _commit_scheduled_job(self, job_data: dict[str, Any], gpu_id: int, memory_required: int, job_id: str) -> bool:
        """Register a successfully allocated job and sync device free_memory.

        #1367: _allocate_memory only consumes pool blocks; the device-level
        # free_memory counter must be decremented here to stay consistent.
        """
        job_data["status"] = "running"
        job_data["gpu_id"] = gpu_id
        job_data["memory_allocated"] = memory_required
        self.active_jobs[job_id] = job_data
        target = {g["id"]: g for g in self.gpu_devices}.get(gpu_id)
        if target is not None:
            target["free_memory"] -= memory_required
        return True

    async def _preempt_low_priority_jobs(self, incoming_priority: int, required_memory: int) -> bool:
        """Preempt lower priority jobs to make room for higher priority ones"""
        preemptable_jobs = []
        for job_id, job in self.active_jobs.items():
            if job["priority"] < incoming_priority:
                preemptable_jobs.append((job_id, job))
        preemptable_jobs.sort(key=lambda x: (x[1]["priority"], -x[1]["memory_allocated"]))
        freed_memory = 0
        jobs_to_preempt = []
        for job_id, job in preemptable_jobs:
            jobs_to_preempt.append(job_id)
            freed_memory += job["memory_allocated"]
            if freed_memory >= required_memory:
                break
        if freed_memory >= required_memory:
            for job_id in jobs_to_preempt:
                logger.info("Preempting low priority job %s for higher priority request", job_id)
                self.release_resources(job_id)
            return True
        return False

    def _update_metrics(self) -> None:
        """Update overall system metrics"""
        total_util = 0.0
        total_mem_util = 0.0
        for gpu in self.gpu_devices:
            mem_util = 1.0 - gpu["free_memory"] / gpu["total_memory"]
            total_mem_util += mem_util
            total_util += gpu["utilization"]
            if self.simulation_mode:
                target_temp = 35.0 + gpu["utilization"] * 50.0
                gpu["temperature"] = gpu["temperature"] * 0.9 + target_temp * 0.1
                target_power = 20.0 + gpu["utilization"] * (gpu["power_limit"] - 20.0)
                gpu["power_draw"] = gpu["power_draw"] * 0.8 + target_power * 0.2
        n_gpus = len(self.gpu_devices)
        if n_gpus > 0:
            self.resource_metrics["compute_utilization"] = total_util / n_gpus
            self.resource_metrics["memory_utilization"] = total_mem_util / n_gpus
            self.resource_metrics["total_utilization"] = (
                self.resource_metrics["compute_utilization"] + self.resource_metrics["memory_utilization"]
            ) / 2
            total_power = sum(g["power_draw"] for g in self.gpu_devices)
            if total_power > 0:
                self.resource_metrics["energy_efficiency"] = self.resource_metrics["compute_utilization"] * 100 / total_power

    def get_system_status(self) -> dict[str, Any]:
        """Get current system status and metrics"""
        with self.lock:
            self._update_metrics()
            devices_info = []
            for gpu in self.gpu_devices:
                pool = self.gpu_memory_pools[gpu["id"]]
                devices_info.append(
                    {
                        "id": gpu["id"],
                        "name": gpu["name"],
                        "utilization": round(gpu["utilization"] * 100, 2),
                        "memory_used_gb": round((gpu["total_memory"] - gpu["free_memory"]) / 1024**3, 2),
                        "memory_total_gb": round(gpu["total_memory"] / 1024**3, 2),
                        "temperature_c": round(gpu["temperature"], 1),
                        "power_draw_w": round(gpu["power_draw"], 1),
                        "status": gpu["status"],
                        "fragmentation": round(pool["fragmentation"] * 100, 2),
                    }
                )
            return {
                "timestamp": datetime.now(UTC).isoformat(),
                "active_jobs": len(self.active_jobs),
                "metrics": {
                    "overall_utilization_pct": round(self.resource_metrics["total_utilization"] * 100, 2),
                    "compute_utilization_pct": round(self.resource_metrics["compute_utilization"] * 100, 2),
                    "memory_utilization_pct": round(self.resource_metrics["memory_utilization"] * 100, 2),
                    "energy_efficiency_score": round(self.resource_metrics["energy_efficiency"], 4),
                    "jobs_processed_total": self.resource_metrics["jobs_processed"],
                },
                "devices": devices_info,
            }


async def optimize_market_batch(jobs: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Process a batch of market jobs through the optimizer"""
    optimizer = MarketGPUOptimizer()
    results = []
    for job in jobs:
        res = await optimizer.optimize_resource_allocation(job)
        results.append(res)
    return (results, optimizer.get_system_status())
