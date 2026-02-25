"""Position recovery tools: drift analysis for early exit decisions."""
import logging
from datetime import datetime

from kalshi_trading_mcp.server import mcp, get_client, get_forecaster, get_config
from kalshi_trading_mcp.forecasting.cities import CITIES
from kalshi_trading_mcp.analysis.probability import norm_cdf
from kalshi_trading_mcp.analysis.ticker_parser import parse_ticker, source_predicts_danger
from kalshi_trading_mcp.tools.weather_signals import kalshi_metar_current

logger = logging.getLogger(__name__)


@mcp.tool
def kalshi_position_drift_analysis(ticker: str) -> dict:
    """
    Analyze position drift for early exit decision.

    Returns comprehensive data for position recovery agent including:
    - Entry conditions (from trade log)
    - Current forecast conditions
    - Drift magnitude and direction
    - Exit recommendation with reasoning

    Args:
        ticker: Market ticker (e.g., 'KXHIGHNY-26FEB04-B34.5')
    """
    client = get_client()
    forecaster = get_forecaster()
    config = get_config()

    parsed = parse_ticker(ticker)
    if "error" in parsed:
        return parsed

    city_code = parsed.get("city")
    target_date = parsed.get("date")
    threshold = parsed.get("threshold")
    temp_type = parsed.get("temp_type")
    is_bucket = parsed.get("is_bucket")

    if not city_code or city_code not in CITIES:
        return {"error": f"Could not parse city from ticker: {ticker}"}

    try:
        target_dt = datetime.strptime(target_date, '%Y-%m-%d')
        is_same_day = target_dt.date() == datetime.now().date()
    except ValueError:
        return {"error": f"Invalid date format: {target_date}"}

    # Get entry data from trade log
    from kalshi_trading_mcp.logging.trade_log import TradeLogger
    trade_logger = TradeLogger(config.LOG_DIR)
    entry_log = trade_logger.get_entry_data(ticker)

    entry_temp = None
    entry_price = None
    entry_side = None
    entry_win_prob = None
    entry_timestamp = None

    if entry_log:
        entry_price = entry_log.get('price_cents')
        entry_side = entry_log.get('side')
        entry_win_prob = entry_log.get('forecast_probability')
        entry_timestamp = entry_log.get('timestamp')

    # Get current forecast
    coords = CITIES[city_code]
    current_forecast = forecaster.get_consensus_forecast(
        city_code=city_code, lat=coords['lat'], lon=coords['lon'],
        target_date=target_date
    )

    if not current_forecast:
        return {"error": f"Could not fetch current forecast for {city_code}"}

    if temp_type == 'high':
        current_temp = current_forecast.get('high')
        std_dev = current_forecast.get('high_std_dev', 3.0)
    else:
        current_temp = current_forecast.get('low')
        std_dev = current_forecast.get('low_std_dev', 3.0)

    if std_dev <= 0:
        std_dev = 3.0

    source_temps = current_forecast.get(f'source_{temp_type}_temps', {})
    num_sources = current_forecast.get('num_sources', 1)

    # Look up position from Kalshi API
    abs_position = 0
    try:
        positions = client.get_positions()
        for pos in positions:
            if pos.get('ticker') == ticker:
                position_count = pos.get('position', 0)
                abs_position = abs(position_count)
                if entry_side is None:
                    entry_side = 'no' if position_count < 0 else ('yes' if position_count > 0 else None)
                break
    except Exception as e:
        logger.warning(f"Could not determine position from API: {e}")

    # Calculate drift
    drift = None
    drift_direction = None
    if entry_temp is not None and current_temp is not None:
        drift = round(current_temp - entry_temp, 1)
        if is_bucket:
            bucket_low = threshold - 0.5
            bucket_high = threshold + 1.5
            if entry_side == 'no':
                if entry_temp < bucket_low:
                    drift_direction = "toward_danger" if drift > 0 else "favorable"
                elif entry_temp > bucket_high:
                    drift_direction = "toward_danger" if drift < 0 else "favorable"
                else:
                    drift_direction = "already_danger"
            else:
                if entry_temp < bucket_low:
                    drift_direction = "favorable" if drift > 0 else "away_from_target"
                elif entry_temp > bucket_high:
                    drift_direction = "favorable" if drift < 0 else "away_from_target"
                else:
                    drift_direction = "favorable"

    # Calculate current win probability
    current_win_prob = None
    if current_temp is not None:
        if is_bucket:
            lower = threshold - 0.5
            upper = threshold + 1.5
            z_lower = (lower - current_temp) / std_dev
            z_upper = (upper - current_temp) / std_dev
            bucket_prob = norm_cdf(z_upper) - norm_cdf(z_lower)
            current_win_prob = round(1 - bucket_prob, 3) if entry_side == 'no' else round(bucket_prob, 3)
        else:
            z = (threshold - current_temp) / std_dev
            if parsed['direction'] == 'above':
                above_prob = 1 - norm_cdf(z)
                current_win_prob = round(above_prob, 3) if entry_side == 'yes' else round(1 - above_prob, 3)
            else:
                below_prob = norm_cdf(z)
                current_win_prob = round(below_prob, 3) if entry_side == 'yes' else round(1 - below_prob, 3)

    prob_drop = None
    if entry_win_prob is not None and current_win_prob is not None:
        prob_drop = round(entry_win_prob - current_win_prob, 3)

    # Same-day METAR check
    observed_temp = None
    observed_exceeded = False
    if is_same_day:
        try:
            metar = kalshi_metar_current(city_code)
            if "temperature_f" in metar:
                observed_temp = metar.get("temperature_f")
                if is_bucket and observed_temp:
                    if threshold <= observed_temp <= threshold + 1:
                        if entry_side == 'no':
                            observed_exceeded = True
        except Exception:
            pass

    # Current market prices
    current_bid = None
    market_data = None
    try:
        market = client.get_market(ticker)
        if market:
            current_bid = market.no_bid if entry_side == 'no' else market.yes_bid
            market_data = {
                "yes_bid": market.yes_bid, "yes_ask": market.yes_ask,
                "no_bid": market.no_bid, "no_ask": market.no_ask
            }
    except Exception:
        pass

    # Hours until close
    hours_until_close = None
    try:
        market = client.get_market(ticker)
        if market and market.close_time:
            close_dt = datetime.fromisoformat(market.close_time.replace('Z', '+00:00'))
            now = datetime.now(close_dt.tzinfo) if close_dt.tzinfo else datetime.utcnow()
            hours_until_close = round((close_dt - now).total_seconds() / 3600, 1)
    except Exception:
        pass

    # Generate recommendation
    recommendation = "HOLD"
    reasoning = []
    reduce_to = None

    if observed_exceeded:
        recommendation = "EXIT"
        reasoning.append(f"Observed temp {observed_temp}F already in bucket - position losing")

    elif drift is not None and drift_direction == "toward_danger":
        # Size-scaled drift thresholds
        if abs_position >= 20:
            sd_drift, nd_drift = 1.0, 2.0
        elif abs_position >= 12:
            sd_drift, nd_drift = 1.25, 2.5
        else:
            sd_drift, nd_drift = 1.5, 3.0

        if is_same_day and abs(drift) >= sd_drift:
            recommendation = "EXIT"
            reasoning.append(f"Same-day drift {drift:+.1f}F toward threshold")
        elif not is_same_day and abs(drift) >= nd_drift:
            recommendation = "EXIT"
            reasoning.append(f"Next-day drift {drift:+.1f}F toward danger")

    if prob_drop is not None and current_win_prob is not None:
        if not is_same_day and current_win_prob < 0.35 and prob_drop > 0.30:
            if recommendation != "EXIT":
                recommendation = "EXIT"
            reasoning.append(f"Win probability dropped {prob_drop:.0%} to {current_win_prob:.0%}")
        elif is_same_day and current_win_prob < 0.50 and prob_drop > 0.15:
            if recommendation != "EXIT":
                recommendation = "EXIT"
            reasoning.append(f"Same-day win prob dropped to {current_win_prob:.0%}")

    # Source disagreement
    danger_count = 0
    if num_sources >= 2 and source_temps and entry_side:
        for src, temp in source_temps.items():
            if source_predicts_danger(temp, threshold, is_bucket, entry_side, parsed.get('direction')):
                danger_count += 1
        danger_ratio = danger_count / len(source_temps) if source_temps else 0
        margin = abs(current_temp - threshold) if current_temp is not None else None
        if danger_ratio >= 0.5 and margin is not None and margin < 2.0:
            if recommendation != "EXIT":
                recommendation = "EXIT"
            reasoning.append(f"Source disagreement: {danger_count}/{len(source_temps)} sources predict danger")

    # REDUCE for large positions
    if recommendation == "HOLD" and abs_position >= 15:
        if current_win_prob is not None and current_win_prob < 0.60 and prob_drop is not None and prob_drop > 0.10:
            reduce_to = max(10, abs_position // 2)
            recommendation = "REDUCE"
            reasoning.append(f"Large position ({abs_position}) with yellow signals - reduce to {reduce_to}")

    # Safety overrides
    if current_bid is not None and current_bid < 5 and recommendation in ("EXIT", "REDUCE"):
        recommendation = "HOLD"
        reduce_to = None
        reasoning.append(f"Bid too low ({current_bid}c) - would get terrible fill")

    if hours_until_close is not None and hours_until_close < 1 and recommendation in ("EXIT", "REDUCE"):
        recommendation = "HOLD"
        reduce_to = None
        reasoning.append(f"Only {hours_until_close:.1f}h until close")

    if not reasoning:
        reasoning.append("No exit triggers met - position healthy")

    return {
        "ticker": ticker, "city": city_code, "market_date": target_date,
        "is_same_day": is_same_day, "temp_type": temp_type,
        "threshold": threshold, "is_bucket": is_bucket,
        "position_side": entry_side,
        "entry": {"forecast_temp": entry_temp, "price": entry_price, "win_probability": entry_win_prob},
        "current": {"forecast_temp": current_temp, "win_probability": current_win_prob,
                     "bid_price": current_bid, "market": market_data},
        "drift": {"magnitude": drift, "direction": drift_direction},
        "same_day": {"observed_temp": observed_temp, "observed_exceeded": observed_exceeded} if is_same_day else None,
        "probability_change": {"drop": prob_drop, "entry_prob": entry_win_prob, "current_prob": current_win_prob},
        "timing": {"hours_until_close": hours_until_close},
        "source_analysis": {"num_sources": num_sources, "danger_count": danger_count},
        "position_size": abs_position,
        "reduce_to": reduce_to if recommendation == "REDUCE" else None,
        "recommendation": recommendation,
        "reasoning": "; ".join(reasoning)
    }
