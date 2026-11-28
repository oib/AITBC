"""Dispute operations using CLI commands"""

from aitbc.aitbc_logging import get_logger

from .command_executor import CommandExecutor

logger = get_logger(__name__)


class DisputeOperations:
    """Dispute operations via CLI"""

    def __init__(self, cli_path: str | None = None):
        self.executor = CommandExecutor(cli_path)

    def file_dispute(self, agreement_id: str, respondent: str, dispute_type: str, reason: str, evidence_hash: str) -> str:
        """File dispute"""
        try:
            result = self.executor.execute_command(
                ["dispute", "file"],
                [
                    "--agreement-id",
                    agreement_id,
                    "--respondent",
                    respondent,
                    "--dispute-type",
                    dispute_type,
                    "--reason",
                    reason,
                    "--evidence-hash",
                    evidence_hash,
                    "--format",
                    "json",
                ],
            )
            if result["success"]:
                return result["data"].get("dispute_id", "")
            else:
                logger.error("Dispute file failed: %s", result.get("error"))
                raise Exception(result.get("error"))
        except Exception as e:
            logger.error("file_dispute failed: %s", e)
            raise

    def register_arbitrator(self, arbitrator_address: str) -> bool:
        """Authorize an arbitrator address (dispute arbitrator authorize)"""
        try:
            result = self.executor.execute_command(
                ["dispute", "arbitrator", "authorize"],
                [arbitrator_address, "--format", "json"],
            )
            if result["success"]:
                return result["data"].get("registered", result["data"].get("authorized", False))
            else:
                logger.error("Dispute register-arbitrator failed: %s", result.get("error"))
                raise Exception(result.get("error"))
        except Exception as e:
            logger.error("register_arbitrator failed: %s", e)
            raise

    def submit_dispute_evidence(self, dispute_id: str, evidence_hash: str, evidence_type: str, description: str) -> bool:
        """Submit dispute evidence"""
        try:
            result = self.executor.execute_command(
                ["dispute", "evidence", "add"],
                [
                    "--dispute-id",
                    dispute_id,
                    "--evidence-hash",
                    evidence_hash,
                    "--evidence-type",
                    evidence_type,
                    "--description",
                    description,
                    "--format",
                    "json",
                ],
            )
            if result["success"]:
                return result["data"].get("submitted", True)
            else:
                logger.error("Dispute evidence failed: %s", result.get("error"))
                raise Exception(result.get("error"))
        except Exception as e:
            logger.error("submit_dispute_evidence failed: %s", e)
            raise

    def vote_dispute(self, dispute_id: str, vote: str, reason: str = "") -> bool:
        """Vote on dispute — ``vote`` must be ``"plaintiff"`` or ``"defendant"``."""
        try:
            result = self.executor.execute_command(
                ["dispute", "vote"],
                ["--dispute-id", dispute_id, "--vote", vote, "--reasoning", reason, "--format", "json"],
            )
            if result["success"]:
                return result["data"].get("accepted", True)
            else:
                logger.error("Dispute vote failed: %s", result.get("error"))
                raise Exception(result.get("error"))
        except Exception as e:
            logger.error("vote_dispute failed: %s", e)
            raise
