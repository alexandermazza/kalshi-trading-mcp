"""Weather analysis tools: forecast, analyze, scan, ensemble."""
import math
import logging
from datetime import datetime

from kalshi_trading_mcp.server import mcp, get_client, get_forecaster, get_nbm, get_config
from kalshi_trading_mcp.forecasting.cities import CITIES
from kalshi_trading_mcp.analysis.probability import norm_cdf, apply_dampening, maker_fee_impact
from kalshi_trading_mcp.analysis.ticker_parser import parse_ticker
from kalshi_trading_mcp.analysis.timing import get_timing_context

logger = logging.getLogger(__name__)


def _analyze_opportunity_internal(ticker: str) -> dict:
    """
    Internal function to analyze a weather market.
    Used by both the MCP tool and the scan/order functions.
    """
    config = get_config()
    client = get_client()
    forecaster = get_forecaster()

    CITY_STD_DEVS = config.CITY_STD_DEVS
    DAMPENING_THRESHOLD = config.DAMPENING_THRESHOLD
    DAMPENING_FACTOR = config.DAMPENING_FACTOR
    MAX_NO_PRICE = config.MAX_NO_PRICE
    MIN_MARGIN_F = 1.5
    MIN_NO_WIN_PROB = 0.50

    market = client.get_market(ticker)
    if not market:
        return {"error": f"Market {ticker} not found"}

    parsed = parse_ticker(ticker)
    if "error" in parsed:
        return parsed

    city_code = parsed.get("city")
    target_date = parsed.get("date")
    threshold = parsed.get("threshold")

    coords = CITIES.get(city_code)
    if not coords:
        return {"error": f"City {city_code} not supported"}

    forecast = forecaster.get_consensus_forecast(
        city_code=city_code, lat=coords['lat'], lon=coords['lon'],
        target_date=target_date
    )

    if not forecast:
        return {"error": "Could not fetch forecast"}

    if parsed['temp_type'] == 'high':
        forecast_temp = forecast.get('high')
        forecaster_std = forecast.get('high_std_dev', 0)
    else:
        forecast_temp = forecast.get('low')
        forecaster_std = forecast.get('low_std_dev', 0)

    city_std = CITY_STD_DEVS.get(city_code, 5.0)
    std_dev = max(forecaster_std if forecaster_std and forecaster_std > 0 else 0, city_std)
    std_dev_source = "calibrated" if std_dev == city_std else "forecaster"

    # NBM integration
    nbm_data = None
    try:
        nbm = get_nbm()
        if nbm:
            nbm_result = nbm.get_nbm_percentiles(
                lat=coords['lat'], lon=coords['lon'],
                target_date=target_date, temp_type=parsed['temp_type']
            )
            if nbm_result and nbm_result.get('spread'):
                nbm_std = nbm_result['spread'] / 2.56
                blended_std = max(nbm_std, city_std * 0.8)
                if blended_std != std_dev:
                    std_dev = blended_std
                    std_dev_source = "nbm" if blended_std == nbm_std else "nbm_blended"
                nbm_data = {
                    "p50": round(nbm_result.get('p50', 0), 1),
                    "spread": round(nbm_result['spread'], 1),
                    "nbm_std": round(nbm_std, 2),
                    "source": nbm_result.get('source', 'unknown')
                }
    except Exception as e:
        logger.debug(f"NBM integration skipped: {e}")

    # Same-day uncertainty reduction
    from zoneinfo import ZoneInfo
    same_day_reduction = 1.0
    is_same_day = False
    try:
        target_dt = datetime.strptime(parsed['date'], '%Y-%m-%d')
        is_same_day = target_dt.date() == datetime.now().date()
        if is_same_day:
            city_tz = CITIES[city_code].get('tz', 'America/New_York')
            local_hour = datetime.now(ZoneInfo(city_tz)).hour
            if parsed['temp_type'] == 'low':
                if local_hour >= 10:    same_day_reduction = 0.25
                elif local_hour >= 7:   same_day_reduction = 0.50
            else:
                if local_hour >= 17:    same_day_reduction = 0.25
                elif local_hour >= 14:  same_day_reduction = 0.50
                elif local_hour >= 12:  same_day_reduction = 0.70
            std_dev *= same_day_reduction
    except Exception:
        pass

    if forecast_temp is None:
        return {"error": "Missing forecast temperature"}

    # Probability calculation (bucket width = 2F)
    if parsed['is_bucket']:
        lower = threshold - 0.5
        upper = threshold + 1.5
        z_lower = (lower - forecast_temp) / std_dev
        z_upper = (upper - forecast_temp) / std_dev
        our_prob = norm_cdf(z_upper) - norm_cdf(z_lower)
    else:
        z = (threshold - forecast_temp) / std_dev
        if parsed['direction'] == 'above':
            our_prob = 1 - norm_cdf(z)
        else:
            our_prob = norm_cdf(z)

    # Margin calculation
    if parsed['is_bucket']:
        lower = threshold - 0.5
        upper = threshold + 1.5
        if forecast_temp < lower:
            margin_f = lower - forecast_temp
        elif forecast_temp > upper:
            margin_f = forecast_temp - upper
        else:
            margin_f = 0.0
    else:
        margin_f = abs(forecast_temp - threshold)

    # Market implied probability
    market_yes = market.yes_ask or 50
    market_no_bid = market.no_bid or market.no_ask or 50
    market_no_ask = market.no_ask or 50
    market_implied = market_yes / 100

    # Edge calculation
    if our_prob > market_implied:
        raw_edge = our_prob - market_implied
        side = "YES"
        entry_price = market_yes
    else:
        raw_edge = market_implied - our_prob
        side = "NO"
        entry_price = market_no_bid

    edge = apply_dampening(raw_edge, DAMPENING_THRESHOLD, DAMPENING_FACTOR)

    # Fee-aware edge
    fee_impact = maker_fee_impact(entry_price)
    net_edge = edge - fee_impact

    # Recommendation
    min_edge = config.WEATHER_MIN_EDGE
    max_edge = config.WEATHER_MAX_EDGE
    no_win_prob = 1 - our_prob if side == "NO" else None

    if side == "NO" and entry_price > MAX_NO_PRICE:
        recommendation = "PASS"
        reason = f"NO price {entry_price}c exceeds max {MAX_NO_PRICE}c (payoff asymmetry)"
    elif margin_f < MIN_MARGIN_F:
        recommendation = "PASS"
        reason = f"Margin {margin_f:.1f}F below minimum {MIN_MARGIN_F:.1f}F"
    elif side == "NO" and no_win_prob is not None and no_win_prob < MIN_NO_WIN_PROB:
        recommendation = "PASS"
        reason = f"NO win prob {no_win_prob:.0%} below {MIN_NO_WIN_PROB:.0%} floor"
    elif min_edge <= net_edge <= max_edge:
        recommendation = f"BUY {side}"
        reason = f"Net edge {net_edge:.1%} in optimal range (fees {fee_impact:.2%})"
    elif net_edge > max_edge:
        recommendation = "CAUTION"
        reason = f"Net edge {net_edge:.1%} exceeds max - edge paradox warning"
    else:
        recommendation = "PASS"
        reason = f"Net edge {net_edge:.1%} below minimum {min_edge:.0%}"

    return {
        "ticker": ticker,
        "market": {
            "title": market.title, "close_time": market.close_time,
            "yes_ask": market_yes, "no_bid": market_no_bid,
            "no_ask": market_no_ask, "volume_24h": market.volume_24h
        },
        "parsed": parsed,
        "forecast": {
            "temp": forecast_temp, "std_dev": std_dev,
            "std_dev_source": std_dev_source,
            "sources": forecast.get('sources', []), "nbm": nbm_data
        },
        "analysis": {
            "our_probability": round(our_prob, 3),
            "market_implied": round(market_implied, 3),
            "raw_edge": round(raw_edge, 3), "edge": round(edge, 3),
            "net_edge": round(net_edge, 3),
            "maker_fee_impact": round(fee_impact, 4),
            "total_fee_impact": round(fee_impact, 4),
            "edge_dampened": raw_edge > DAMPENING_THRESHOLD,
            "margin_f": round(margin_f, 1), "side": side,
            "entry_price": entry_price,
            "recommendation": recommendation, "reason": reason,
            "no_bid": market_no_bid, "no_ask": market_no_ask,
            "no_win_prob": round(no_win_prob, 3) if no_win_prob is not None else None,
            "same_day_reduction": same_day_reduction, "is_same_day": is_same_day
        }
    }


@mcp.tool
def kalshi_analyze_opportunity(ticker: str) -> dict:
    """
    Analyze a weather market by comparing forecast vs market price.

    Calculates edge, probability estimates, and provides recommendation.

    Args:
        ticker: Market ticker (e.g., 'KXHIGHNY-26FEB02-B48')
    """
    return _analyze_opportunity_internal(ticker)


@mcp.tool
def kalshi_forecast(city: str, target_date: str = None) -> dict:
    """
    Get weather forecast for a city.

    Args:
        city: City code (NYC, CHI, MIA, AUS, HOU, LAX, DEN, PHL)
        target_date: Date in YYYY-MM-DD format (default: today)
    """
    city = city.upper()
    if city not in CITIES:
        return {"error": f"Unknown city: {city}", "valid_cities": list(CITIES.keys())}

    if target_date is None:
        target_date = datetime.now().strftime('%Y-%m-%d')

    coords = CITIES[city]
    forecaster = get_forecaster()

    forecast = forecaster.get_consensus_forecast(
        city_code=city, lat=coords['lat'], lon=coords['lon'],
        target_date=target_date
    )

    if forecast is None:
        return {"error": f"Could not fetch forecast for {city}"}

    return {
        "city": city, "target_date": target_date,
        "high": forecast.get('high'), "low": forecast.get('low'),
        "high_std_dev": forecast.get('high_std_dev'),
        "low_std_dev": forecast.get('low_std_dev'),
        "disagreement": forecast.get('disagreement'),
        "sources": forecast.get('sources', []),
        "num_sources": forecast.get('num_sources', 0),
        "coordinates": {"lat": coords['lat'], "lon": coords['lon']},
        "source_temps": {
            "high": forecast.get('source_high_temps', {}),
            "low": forecast.get('source_low_temps', {}),
        },
        "consensus_method": forecast.get('consensus_method', 'mean'),
    }


@mcp.tool
def kalshi_scan_opportunities(
    city: str = None,
    min_edge: float = 0.10,
    max_edge: float = 0.22
) -> dict:
    """
    Scan for trading opportunities across weather markets.

    Args:
        city: Optional city code to filter (scans all if not provided)
        min_edge: Minimum edge threshold (default 10%)
        max_edge: Maximum edge threshold (default 22%)
    """
    config = get_config()
    client = get_client()
    opportunities = []
    cities_to_scan = [city.upper()] if city else list(CITIES.keys())

    disabled = config.DISABLED_CITIES

    for city_code in cities_to_scan:
        if city_code in disabled:
            continue

        city_data = CITIES.get(city_code)
        if not city_data:
            continue

        for series in city_data.get('series', []):
            if 'RAIN' in series:
                continue

            markets = client.get_markets(series_ticker=series, status='open', limit=30)

            for market in markets:
                try:
                    analysis = _analyze_opportunity_internal(market.ticker)
                    if "error" in analysis or "analysis" not in analysis:
                        continue
                    net_edge = analysis["analysis"].get("net_edge", 0)
                    side = analysis["analysis"].get("side", "")
                    rec = analysis["analysis"].get("recommendation", "")
                    if config.NO_ONLY_STRATEGY and side == "YES":
                        continue
                    if rec == "PASS":
                        continue
                    if min_edge <= net_edge <= max_edge:
                        margin_f = analysis["analysis"].get("margin_f", 0)
                        entry_price = analysis["analysis"].get("entry_price", 0)
                        is_sweet_spot = (
                            0.12 <= net_edge <= 0.16
                            and margin_f >= 3.0
                            and entry_price <= 55
                        )
                        opportunities.append({
                            "ticker": market.ticker,
                            "city": city_code,
                            "edge": round(net_edge, 3),
                            "raw_edge": analysis["analysis"].get("edge", 0),
                            "total_fee_impact": analysis["analysis"].get("total_fee_impact", 0),
                            "probability": analysis["analysis"].get("our_probability"),
                            "market_price": entry_price,
                            "side": side,
                            "recommendation": rec,
                            "no_bid": analysis["analysis"].get("no_bid"),
                            "no_ask": analysis["analysis"].get("no_ask"),
                            "margin_f": round(margin_f, 1),
                            "is_sweet_spot": is_sweet_spot,
                            "is_same_day": analysis["analysis"].get("is_same_day", False),
                        })
                except Exception as e:
                    logger.warning(f"Error analyzing {market.ticker}: {e}")
                    continue

    opportunities.sort(key=lambda x: x["edge"], reverse=True)
    timing = get_timing_context()
    sweet_spot_count = sum(1 for o in opportunities if o.get("is_sweet_spot"))

    return {
        "opportunities": opportunities[:15],
        "total_found": len(opportunities),
        "sweet_spot_count": sweet_spot_count,
        "timing": timing,
        "strategy": "NO-only (YES filtered)" if config.NO_ONLY_STRATEGY else "Both sides",
        "filters": {"city": city, "min_edge": min_edge, "max_edge": max_edge}
    }


@mcp.tool
def kalshi_ensemble_forecast(city: str, target_date: str = None, temp_type: str = "high") -> dict:
    """
    Get multi-model ensemble forecast data for a city.

    Returns forecasts from HRRR, GFS, ECMWF models with spread analysis.
    Useful for understanding model agreement and forecast uncertainty.

    Args:
        city: City code (NYC, CHI, MIA, AUS, HOU, LAX, DEN, PHL)
        target_date: Date in YYYY-MM-DD format (default: today)
        temp_type: 'high' or 'low' (default: 'high')
    """
    city = city.upper()
    if city not in CITIES:
        return {"error": f"Unknown city: {city}", "valid_cities": list(CITIES.keys())}

    if target_date is None:
        target_date = datetime.now().strftime('%Y-%m-%d')

    coords = CITIES[city]
    forecaster = get_forecaster()

    try:
        target_dt = datetime.strptime(target_date, '%Y-%m-%d')
        is_same_day = target_dt.date() == datetime.now().date()
    except ValueError:
        return {"error": f"Invalid date format: {target_date}"}

    result = forecaster.get_multi_model_forecast(
        city_code=city, lat=coords['lat'], lon=coords['lon'],
        target_date=target_date, temp_type=temp_type, is_same_day=is_same_day
    )

    if result is None:
        return {"error": f"Could not fetch ensemble forecast for {city}"}

    models = {}
    model_forecasts = result.get('model_forecasts', {})

    if 'nws' in model_forecasts:
        models['nws'] = {"temp": model_forecasts['nws'], "source": "NWS (settlement)"}
    if 'hrrr' in model_forecasts:
        models['hrrr'] = {"temp": model_forecasts['hrrr'], "source": "HRRR (same-day best)"}
    if 'gfs_ensemble' in model_forecasts:
        models['gfs'] = {
            "temp": round(model_forecasts['gfs_ensemble'], 1),
            "std": round(model_forecasts.get('gfs_std', 0), 1),
            "members": model_forecasts.get('gfs_members', 0),
            "source": "GFS Ensemble"
        }
    if 'ecmwf' in model_forecasts:
        models['ecmwf'] = {
            "temp": round(model_forecasts['ecmwf'], 1),
            "std": round(model_forecasts.get('ecmwf_std', 0), 1),
            "members": model_forecasts.get('ecmwf_members', 0),
            "source": "ECMWF (Euro)"
        }
    if 'openmeteo' in model_forecasts:
        models['openmeteo'] = {"temp": model_forecasts['openmeteo'], "source": "Open-Meteo blend"}
    if 'tomorrowio' in model_forecasts:
        models['tomorrowio'] = {"temp": model_forecasts['tomorrowio'], "source": "Tomorrow.io"}

    temps = [m.get('temp') for m in models.values() if isinstance(m.get('temp'), (int, float))]
    if len(temps) >= 2:
        spread = max(temps) - min(temps)
        agreement = "HIGH" if spread <= 2 else ("MODERATE" if spread <= 4 else "LOW")
    else:
        spread = 0
        agreement = "UNKNOWN"

    return {
        "city": city, "target_date": target_date,
        "temp_type": temp_type, "is_same_day": is_same_day,
        "weighted_forecast": result.get('weighted_forecast'),
        "models": models,
        "analysis": {
            "model_spread": round(result.get('model_disagreement', 0), 1),
            "ensemble_std": round(result.get('ensemble_std', 0), 1),
            "uncertainty": round(result.get('uncertainty', 0), 1),
            "model_agreement": agreement,
            "recommended_std_dev": round(max(result.get('uncertainty', 3), 2.5), 1)
        },
        "weights_used": result.get('weights_used', {})
    }
