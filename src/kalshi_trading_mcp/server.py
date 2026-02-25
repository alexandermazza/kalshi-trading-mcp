"""Kalshi Trading MCP Server.

Thin orchestrator that creates the FastMCP instance, provides lazy-loaded
singletons, and imports tool modules to register them.
"""
import logging
from functools import lru_cache

from fastmcp import FastMCP

from kalshi_trading_mcp.config import config

logger = logging.getLogger(__name__)

# === MCP Server Instance ===
mcp = FastMCP(
    "kalshi-trading",
    description="Full-featured Kalshi trading MCP server with weather forecasting, "
                "ensemble analysis, safety controls, and position management."
)


# === Lazy-loaded Singletons ===

@lru_cache(maxsize=1)
def get_config():
    """Return the global config instance."""
    return config


@lru_cache(maxsize=1)
def get_client():
    """Return a configured Kalshi API client."""
    from kalshi_trading_mcp.client import KalshiClient, KalshiAuth

    if not config.KALSHI_API_KEY_ID or not config.KALSHI_PRIVATE_KEY_PATH:
        raise RuntimeError(
            "Kalshi API credentials not configured. "
            "Set KALSHI_API_KEY_ID and KALSHI_PRIVATE_KEY_PATH in your environment or .env file."
        )

    auth = KalshiAuth(config.KALSHI_API_KEY_ID, config.KALSHI_PRIVATE_KEY_PATH)
    client = KalshiClient(base_url=config.KALSHI_BASE_URL, auth=auth)
    logger.info(f"Kalshi client initialized ({config.KALSHI_ENV})")
    return client


@lru_cache(maxsize=1)
def get_forecaster():
    """Return a configured MultiSourceForecaster."""
    from kalshi_trading_mcp.forecasting.multisource import MultiSourceForecaster

    forecaster = MultiSourceForecaster()
    logger.info("MultiSourceForecaster initialized")
    return forecaster


@lru_cache(maxsize=1)
def get_nbm():
    """Return a configured NBMForecaster."""
    from kalshi_trading_mcp.forecasting.nbm import NBMForecaster

    nbm = NBMForecaster()
    logger.info("NBMForecaster initialized")
    return nbm


@lru_cache(maxsize=1)
def get_safety_manager():
    """Return the trade safety manager."""
    from kalshi_trading_mcp.safety import TradeSafetyManager

    safety = TradeSafetyManager()
    logger.info("TradeSafetyManager initialized")
    return safety


def main():
    """Run the MCP server (stdio transport)."""
    logging.basicConfig(level=logging.INFO, format="%(name)s - %(levelname)s - %(message)s")

    # Import tools to register them with the MCP instance
    import kalshi_trading_mcp.tools  # noqa: F401

    logger.info("Starting Kalshi Trading MCP server...")
    mcp.run(transport="stdio")
