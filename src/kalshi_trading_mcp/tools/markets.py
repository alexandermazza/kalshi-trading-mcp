"""Market tools: listing, details, and orderbook."""
from kalshi_trading_mcp.server import mcp, get_client
from kalshi_trading_mcp.forecasting.cities import CITIES


@mcp.tool
def kalshi_markets(
    series_ticker: str = None,
    status: str = "open",
    limit: int = 50
) -> dict:
    """
    List Kalshi markets with optional filtering.

    Args:
        series_ticker: Filter by series (e.g., 'KXHIGHNY' for NYC high temps)
        status: Market status ('open', 'closed', 'settled')
        limit: Maximum markets to return (default 50)
    """
    client = get_client()
    markets = client.get_markets(
        series_ticker=series_ticker,
        status=status,
        limit=limit
    )

    formatted = []
    for m in markets:
        formatted.append({
            "ticker": m.ticker,
            "title": m.title,
            "series_ticker": m.series_ticker,
            "status": m.status,
            "close_time": m.close_time,
            "yes_bid": m.yes_bid,
            "yes_ask": m.yes_ask,
            "no_bid": m.no_bid,
            "no_ask": m.no_ask,
            "volume_24h": m.volume_24h
        })

    return {
        "markets": formatted,
        "count": len(formatted),
        "filters": {"series_ticker": series_ticker, "status": status}
    }


@mcp.tool
def kalshi_market(ticker: str) -> dict:
    """
    Get detailed info about a single market including orderbook.

    Args:
        ticker: Market ticker (e.g., 'KXHIGHNY-26FEB02-B48')
    """
    client = get_client()
    market = client.get_market(ticker)
    orderbook = client.get_orderbook(ticker)

    if not market:
        return {"error": f"Market {ticker} not found"}

    return {
        "ticker": market.ticker,
        "title": market.title,
        "series_ticker": market.series_ticker,
        "status": market.status,
        "close_time": market.close_time,
        "expiration_time": market.expiration_time,
        "result": market.result,
        "pricing": {
            "yes_bid": market.yes_bid,
            "yes_ask": market.yes_ask,
            "no_bid": market.no_bid,
            "no_ask": market.no_ask
        },
        "volume": {"total": market.volume, "24h": market.volume_24h},
        "orderbook": {
            "yes_orders": orderbook.get('yes', [])[:5],
            "no_orders": orderbook.get('no', [])[:5]
        }
    }


@mcp.tool
def kalshi_cities() -> dict:
    """
    List all supported cities for weather forecasting.

    Returns city codes with coordinates and series tickers.
    """
    result = {}
    for code, data in CITIES.items():
        result[code] = {
            "lat": data['lat'],
            "lon": data['lon'],
            "series": data.get('series', []),
            "timezone": data.get('tz', 'America/New_York')
        }
    return {"cities": result, "count": len(result)}
