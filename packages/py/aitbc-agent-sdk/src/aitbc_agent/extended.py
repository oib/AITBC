"""Extended Agent SDK operations using CLI commands"""

from aitbc.aitbc_logging import get_logger

from .command_executor import CommandExecutor

logger = get_logger(__name__)

# Filter keys accepted by ``aitbc market gpu list`` and their CLI flags.
_GPU_LIST_FILTERS = {
    "status": "--status",
    "price_max": "--price-max",
    "region": "--region",
    "model": "--model",
    "limit": "--limit",
}


class ExtendedOperations:
    """Extended operations via CLI commands"""

    def __init__(self, cli_path: str | None = None):
        self.executor = CommandExecutor(cli_path)

    def submit_ai_test(self, model_id: str, test_data: str) -> str:
        """Submit AI test job"""
        try:
            result = self.executor.execute_command(
                ["ai", "submit"],
                ["--type", "inference", "--model", model_id, "--prompt", test_data, "--format", "json"],
            )
            if result["success"]:
                data = result["data"]
                return str(data.get("job_id") or data.get("id") or "")
            else:
                logger.error("AI submit failed: %s", result.get("error"))
                raise Exception(result.get("error"))
        except Exception as e:
            logger.error("submit_ai_test failed: %s", e)
            raise

    def list_gpu(self, filters: dict = None) -> list[dict]:
        """List available GPU resources"""
        try:
            args = ["--json-output"]
            for key, value in (filters or {}).items():
                flag = _GPU_LIST_FILTERS.get(key)
                if flag is None:
                    raise ValueError(f"unsupported GPU list filter: {key!r} (allowed: {sorted(_GPU_LIST_FILTERS)})")
                args.extend([flag, str(value)])
            result = self.executor.execute_command(["market", "gpu", "list"], args)
            if result["success"]:
                data = result["data"]
                if isinstance(data, list):
                    return data
                if isinstance(data, dict):
                    return data.get("listings", data.get("gpus", []))
                return []
            else:
                logger.error("GPU list failed: %s", result.get("error"))
                raise Exception(result.get("error"))
        except Exception as e:
            logger.error("list_gpu failed: %s", e)
            raise

    def submit_training_job(self, model_id: str, dataset: str) -> str:
        """Submit training job"""
        try:
            result = self.executor.execute_command(
                ["ai", "submit"],
                ["--type", "training", "--model", model_id, "--prompt", dataset, "--format", "json"],
            )
            if result["success"]:
                data = result["data"]
                return str(data.get("job_id") or data.get("id") or "")
            else:
                logger.error("Training submit failed: %s", result.get("error"))
                raise Exception(result.get("error"))
        except Exception as e:
            logger.error("submit_training_job failed: %s", e)
            raise
