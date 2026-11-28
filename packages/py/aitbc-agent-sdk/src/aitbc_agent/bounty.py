"""Bounty operations using CLI commands"""

from decimal import Decimal
from aitbc.aitbc_logging import get_logger

from .command_executor import CommandExecutor

logger = get_logger(__name__)


class BountyOperations:
    """Bounty operations via CLI"""

    def __init__(self, cli_path: str | None = None):
        self.executor = CommandExecutor(cli_path)

    def create_bounty(self, title: str, description: str, reward: Decimal) -> str:
        """Create bounty"""
        try:
            memo = f"{title} — {description}" if description else title
            result = self.executor.execute_command(
                ["bounty", "deploy"],
                ["--amount", str(reward), "--memo", memo, "--json"],
            )
            if result["success"]:
                data = result["data"]
                return str(data.get("bounty_id") or data.get("id") or "")
            else:
                logger.error("Bounty create failed: %s", result.get("error"))
                raise Exception(result.get("error"))
        except Exception as e:
            logger.error("create_bounty failed: %s", e)
            raise

    def submit_bounty_solution(self, bounty_id: str, solution: str) -> str:
        """Submit bounty solution"""
        try:
            result = self.executor.execute_command(
                ["bounty", "submit"],
                ["--bounty-id", bounty_id, "--memo", solution, "--json"],
            )
            if result["success"]:
                data = result["data"]
                return str(data.get("submission_id") or data.get("id") or "")
            else:
                logger.error("Bounty submit failed: %s", result.get("error"))
                raise Exception(result.get("error"))
        except Exception as e:
            logger.error("submit_bounty_solution failed: %s", e)
            raise
