"""Weather scan: find trading opportunities across all cities.

This script demonstrates the weather analysis pipeline.
In practice, these are available as MCP tools via Claude.
"""
from kalshi_trading_mcp.config import config
from kalshi_trading_mcp.client import KalshiClient, KalshiAuth
from kalshi_trading_mcp.forecasting.multisource import MultiSourceForecaster
from kalshi_trading_mcp.forecasting.cities import CITIES
from kalshi_trading_mcp.analysis.probability import norm_cdf, apply_dampening, maker_fee_impact
from kalshi_trading_mcp.analysis.ticker_parser import parse_ticker


def main():
    auth = KalshiAuth(config.KALSHI_API_KEY_ID, config.KALSHI_PRIVATE_KEY_PATH)
    client = KalshiClient(base_url=config.KALSHI_BASE_URL, auth=auth)
    forecaster = MultiSourceForecaster()

    print("Scanning weather markets for opportunities...\n")

    for city_code, city_data in CITIES.items():
        if city_code in config.DISABLED_CITIES:
            continue

        for series in city_data.get('series', []):
            if 'RAIN' in series:
                continue

            markets = client.get_markets(series_ticker=series, status='open', limit=20)

            for market in markets:
                parsed = parse_ticker(market.ticker)
                if "error" in parsed:
                    continue

                forecast = forecaster.get_consensus_forecast(
                    city_code=city_code, lat=city_data['lat'], lon=city_data['lon'],
                    target_date=parsed['date']
                )
                if not forecast:
                    continue

                temp_type = parsed['temp_type']
                forecast_temp = forecast.get('high' if temp_type == 'high' else 'low')
                if forecast_temp is None:
                    continue

                std_dev = config.CITY_STD_DEVS.get(city_code, 5.0)
                threshold = parsed['threshold']

                # Calculate probability
                if parsed['is_bucket']:
                    lower = threshold - 0.5
                    upper = threshold + 1.5
                    z_lower = (lower - forecast_temp) / std_dev
                    z_upper = (upper - forecast_temp) / std_dev
                    our_prob = norm_cdf(z_upper) - norm_cdf(z_lower)
                else:
                    z = (threshold - forecast_temp) / std_dev
                    our_prob = (1 - norm_cdf(z)) if parsed['direction'] == 'above' else norm_cdf(z)

                market_implied = (market.yes_ask or 50) / 100
                no_bid = market.no_bid or 50

                if market_implied > our_prob:
                    raw_edge = market_implied - our_prob
                    side = "NO"
                    entry = no_bid
                else:
                    continue  # NO-only strategy

                edge = apply_dampening(raw_edge, config.DAMPENING_THRESHOLD, config.DAMPENING_FACTOR)
                fee = maker_fee_impact(entry)
                net_edge = edge - fee

                if 0.10 <= net_edge <= 0.22:
                    print(f"  {market.ticker}")
                    print(f"    Forecast: {forecast_temp:.0f}F | Threshold: {threshold}F | Margin: {abs(forecast_temp - threshold):.1f}F")
                    print(f"    Edge: {net_edge:.1%} (raw {raw_edge:.1%}, fee {fee:.2%})")
                    print(f"    NO bid: {no_bid}c | Side: {side}")
                    print()

    print("Scan complete.")


if __name__ == "__main__":
    main()
