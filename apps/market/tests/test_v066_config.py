"""Integration tests for v0.6.6 Market + GPU config (B1 + B2).

Tests cover:
- B1: Market config fields (blockchain_rpc_url, default_chain_id, agent_coordinator_url)
- B2: GPU service config fields (blockchain_rpc_url, default_chain_id)

B3-B7 (OfferFSM, BlockchainRPCClient, edge schema fixes, matching) are skipped
until Agent A delivers A1-A3.
"""

from __future__ import annotations

import sys
from pathlib import Path

# Add src directories to path
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))


# ---------------------------------------------------------------------------
# B1: Market config
# ---------------------------------------------------------------------------


class TestMarketConfig:
    """Test v0.6.6 market config fields exist with correct defaults."""

    def test_market_config_blockchain_rpc_url(self):
        """Config has blockchain_rpc_url defaulting to 8202 (not stale 8006)."""
        from market_service.config import settings

        assert hasattr(settings, "blockchain_rpc_url")
        assert "8202" in settings.blockchain_rpc_url
        assert "8006" not in settings.blockchain_rpc_url

    def test_market_config_default_chain_id(self):
        """Config has default_chain_id field."""
        from market_service.config import settings

        assert hasattr(settings, "default_chain_id")
        assert settings.default_chain_id == ""

    def test_market_config_agent_coordinator_url(self):
        """Config has agent_coordinator_url field."""
        from market_service.config import settings

        assert hasattr(settings, "agent_coordinator_url")
        assert settings.agent_coordinator_url.startswith("http://")

    def test_market_config_bind_host(self):
        """Config has market_bind_host field."""
        from market_service.config import settings

        assert hasattr(settings, "market_bind_host")

    def test_market_config_bind_port(self):
        """Config has market_bind_port field."""
        from market_service.config import settings

        assert hasattr(settings, "market_bind_port")
        assert isinstance(settings.market_bind_port, int)

    def test_market_main_uses_settings_not_hardcoded(self):
        """main.py imports settings from config.py (not just os.getenv)."""
        import inspect

        from market_service import main

        source = inspect.getsource(main)
        assert "from .config import settings" in source

    def test_market_service_uses_8202_not_8006(self):
        """market_service.py uses settings.blockchain_rpc_url, not stale 8006."""
        import inspect

        from market_service.services import market_service

        # #1867: the monolith is now a package of mixin modules — scan them all.
        import importlib
        import pkgutil

        source = inspect.getsource(market_service)
        for _, name, _ in pkgutil.iter_modules(market_service.__path__):
            source += "\n" + inspect.getsource(importlib.import_module(f"market_service.services.market_service.{name}"))
        assert "8006" not in source  # no stale 8006 anywhere
        # v0.6.6: uses settings.blockchain_rpc_url (not hardcoded port)
        assert "settings.blockchain_rpc_url" in source


# ---------------------------------------------------------------------------
# B2: GPU service config
# ---------------------------------------------------------------------------


class TestGpuConfig:
    """Test v0.6.6 GPU service config fields exist with correct defaults."""

    def test_gpu_config_blockchain_rpc_url(self):
        """Config has blockchain_rpc_url defaulting to 8202."""
        gpu_src = Path(__file__).parent.parent.parent / "gpu" / "src"
        sys.path.insert(0, str(gpu_src))
        from gpu_service.config import settings

        assert hasattr(settings, "blockchain_rpc_url")
        assert "8202" in settings.blockchain_rpc_url
        assert "8006" not in settings.blockchain_rpc_url

    def test_gpu_config_default_chain_id(self):
        """Config has default_chain_id with a non-empty declared default.

        #3921: ``settings`` is a live-env singleton — node2's env resolves
        ``bc-2`` while other hosts resolve ``ait-hub``, so the assertion
        must target the declared field default, not the env-resolved value.
        """
        gpu_src = Path(__file__).parent.parent.parent / "gpu" / "src"
        sys.path.insert(0, str(gpu_src))
        from gpu_service.config import Settings, settings

        assert hasattr(settings, "default_chain_id")
        assert Settings.model_fields["default_chain_id"].default == "bc-2"
        assert settings.default_chain_id != ""

    def test_gpu_config_bind_host(self):
        """Config has gpu_bind_host field."""
        gpu_src = Path(__file__).parent.parent.parent / "gpu" / "src"
        sys.path.insert(0, str(gpu_src))
        from gpu_service.config import settings

        assert hasattr(settings, "gpu_bind_host")

    def test_gpu_config_bind_port(self):
        """Config has gpu_bind_port field."""
        gpu_src = Path(__file__).parent.parent.parent / "gpu" / "src"
        sys.path.insert(0, str(gpu_src))
        from gpu_service.config import settings

        assert hasattr(settings, "gpu_bind_port")
        assert isinstance(settings.gpu_bind_port, int)

    def test_gpu_main_uses_settings_not_empty_chain_id(self):
        """main.py uses settings.default_chain_id, not os.getenv('CHAIN_ID', '')."""
        gpu_src = Path(__file__).parent.parent.parent / "gpu" / "src"
        sys.path.insert(0, str(gpu_src))
        import inspect

        from gpu_service import main

        source = inspect.getsource(main)
        assert "from .config import settings" in source
        assert "settings.default_chain_id" in source
        # The old pattern os.getenv("CHAIN_ID", "") should not be in the chain_id line
        assert 'os.getenv("CHAIN_ID", "")' not in source

    def test_gpu_main_uses_settings_blockchain_rpc_url(self):
        """main.py uses settings.blockchain_rpc_url, not os.getenv."""
        gpu_src = Path(__file__).parent.parent.parent / "gpu" / "src"
        sys.path.insert(0, str(gpu_src))
        import inspect

        from gpu_service import main

        source = inspect.getsource(main)
        assert "settings.blockchain_rpc_url" in source
