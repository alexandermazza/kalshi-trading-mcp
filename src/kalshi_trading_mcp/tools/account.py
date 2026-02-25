"""Account tools: balance and positions."""
from datetime import datetime
from kalshi_trading_mcp.server import mcp, get_client, get_config


@mcp.tool
def kalshi_balance() -> dict:
    """
    Get current Kalshi account balance.

    Returns cash balance, portfolio value, and environment (demo/prod).
    """
    client = get_client()
    config = get_config()
    cash = client.get_balance()
    portfolio = client.get_portfolio_value()

    return {
        "cash": cash,
        "portfolio_value": portfolio,
        "environment": config.KALSHI_ENV,
        "timestamp": datetime.now().isoformat()
    }


@mcp.tool
def kalshi_positions() -> dict:
    """
    Get all current positions.

    Returns list of open positions with ticker, count, and exposure.
    """
    client = get_client()
    positions = client.get_positions()

    formatted = []
    total_exposure = 0

    for pos in positions:
        exposure = pos.get('market_exposure', 0) / 100.0
        total_exposure += abs(exposure)
        formatted.append({
            "ticker": pos.get('ticker'),
            "position": pos.get('position'),
            "market_exposure": round(exposure, 2),
            "resting_orders_count": pos.get('resting_orders_count', 0)
        })

    return {
        "positions": formatted,
        "total_count": len(formatted),
        "total_exposure": round(total_exposure, 2)
    }
