"""ZK operations using CLI commands"""

from aitbc.aitbc_logging import get_logger

from .command_executor import CommandExecutor

logger = get_logger(__name__)


class ZKOperations:
    """Zero-knowledge operations via CLI"""

    def __init__(self, cli_path: str | None = None):
        self.executor = CommandExecutor(cli_path)

    def verify_proof(self, proof: str, public_inputs: str) -> bool:
        """Verify ZK proof"""
        try:
            result = self.executor.execute_command(
                ["zk", "verify"],
                ["--proof", proof, "--public-signals", public_inputs, "--format", "json"],
            )
            if result["success"]:
                data = result["data"]
                return bool(data.get("verified", data.get("valid", False)))
            else:
                logger.error("ZK verify_proof failed: %s", result.get("error"))
                raise Exception(result.get("error"))
        except Exception as e:
            logger.error("verify_proof failed: %s", e)
            raise
