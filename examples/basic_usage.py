"""Basic usage: check balance and list markets.

This script demonstrates direct Python usage of the Kalshi client.
In practice, you'll interact with the tools via Claude (MCP protocol).
"""
from kalshi_trading_mcp.config import config
from kalshi_trading_mcp.client import KalshiClient, KalshiAuth


def main():
    # Initialize client
    auth = KalshiAuth(config.KALSHI_API_KEY_ID, config.KALSHI_PRIVATE_KEY_PATH)
    client = KalshiClient(base_url=config.KALSHI_BASE_URL, auth=auth)

    # Check balance
    balance = client.get_balance()
    print(f"Cash balance: ${balance:.2f}")

    portfolio = client.get_portfolio_value()
    print(f"Portfolio value: ${portfolio:.2f}")

    # List open weather markets for NYC
    markets = client.get_markets(series_ticker="KXHIGHNY", status="open", limit=5)
    print(f"\nOpen NYC high temp markets ({len(markets)}):")
    for m in markets:
        print(f"  {m.ticker}: YES {m.yes_bid}/{m.yes_ask}  NO {m.no_bid}/{m.no_ask}")

    # Get positions
    positions = client.get_positions()
    if positions:
        print(f"\nOpen positions ({len(positions)}):")
        for p in positions:
            print(f"  {p['ticker']}: {p['position']} contracts")
    else:
        print("\nNo open positions")


if __name__ == "__main__":
    main()
