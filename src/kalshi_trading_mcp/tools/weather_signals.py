"""Weather signal tools: forecast timing, METAR, cross-city signals, AFD change detection."""
import json
import logging
from datetime import datetime
from pathlib import Path

from kalshi_trading_mcp.server import mcp, get_client, get_forecaster, get_config
from kalshi_trading_mcp.forecasting.cities import CITIES, AIRPORT_CODES, CITY_CORRELATIONS
from kalshi_trading_mcp.forecasting.metar import get_metar_observer
from kalshi_trading_mcp.analysis.ticker_parser import parse_ticker

logger = logging.getLogger(__name__)


@mcp.tool
def kalshi_forecast_timing(city: str = None) -> dict:
    """
    Check when NWS forecasts were last updated for trading timing optimization.

    Markets are most inefficient right after NWS updates (~4x daily).
    This tool helps identify fresh forecasts where edge may exist.

    Args:
        city: Optional city code to check (default: all cities)
    """
    forecaster = get_forecaster()
    cities_to_check = [city.upper()] if city else list(CITIES.keys())

    results = []
    fresh_updates = []

    for city_code in cities_to_check:
        if city_code not in CITIES:
            continue

        coords = CITIES[city_code]

        try:
            points_url = f'https://api.weather.gov/points/{coords["lat"]},{coords["lon"]}'
            response = forecaster.session.get(points_url, timeout=10)
            response.raise_for_status()
            data = response.json()

            forecast_url = data['properties']['forecast']
            forecast_response = forecaster.session.get(forecast_url, timeout=10)
            forecast_response.raise_for_status()
            forecast_data = forecast_response.json()

            update_time_str = forecast_data['properties'].get('updateTime') or \
                              forecast_data['properties'].get('generatedAt')

            if update_time_str:
                update_time = datetime.fromisoformat(update_time_str.replace('Z', '+00:00'))
                now = datetime.now(update_time.tzinfo) if update_time.tzinfo else datetime.utcnow()
                age_minutes = int((now - update_time).total_seconds() / 60)

                is_fresh = age_minutes < 30
                status = "FRESH" if is_fresh else ("RECENT" if age_minutes < 120 else "STALE")

                results.append({
                    "city": city_code,
                    "update_time": update_time_str,
                    "minutes_since_update": age_minutes,
                    "is_fresh": is_fresh,
                    "status": status
                })

                if is_fresh:
                    fresh_updates.append(city_code)

        except Exception as e:
            results.append({"city": city_code, "error": str(e), "status": "ERROR"})

    # GFS freshness (pure clock math)
    now = datetime.utcnow()
    gfs_availability_minutes = [3*60+30, 9*60+30, 15*60+30, 21*60+30]
    now_utc_minutes = now.hour * 60 + now.minute

    past_avail = [m for m in gfs_availability_minutes if m <= now_utc_minutes]
    if past_avail:
        minutes_since_gfs = now_utc_minutes - max(past_avail)
    else:
        minutes_since_gfs = now_utc_minutes + (24*60 - max(gfs_availability_minutes))

    gfs_is_fresh = minutes_since_gfs < 60
    nws_is_fresh = len(fresh_updates) > 0

    if nws_is_fresh and gfs_is_fresh:
        freshness_score = "HIGH"
    elif nws_is_fresh or gfs_is_fresh:
        freshness_score = "MODERATE"
    else:
        freshness_score = "LOW"

    return {
        "timestamp": datetime.now().isoformat(),
        "results": results,
        "fresh_updates": fresh_updates,
        "summary": {
            "total_checked": len(results),
            "fresh_count": len(fresh_updates),
            "recommendation": f"Priority scan: {', '.join(fresh_updates)}" if fresh_updates else "No fresh updates",
        },
        "gfs_freshness": {
            "minutes_since_gfs": minutes_since_gfs,
            "gfs_is_fresh": gfs_is_fresh,
        },
        "model_freshness": {
            "score": freshness_score,
            "nws_fresh": nws_is_fresh,
            "gfs_fresh": gfs_is_fresh,
        },
    }


@mcp.tool
def kalshi_metar_current(city: str) -> dict:
    """
    Get current METAR observation data for same-day trading validation.

    METAR provides actual observed temperatures to validate forecasts
    and track temperature trends for same-day markets.

    Args:
        city: City code (NYC, CHI, MIA, AUS, HOU, LAX, DEN, PHL)
    """
    city = city.upper()
    if city not in CITIES:
        return {"error": f"Unknown city: {city}", "valid_cities": list(CITIES.keys())}

    icao = AIRPORT_CODES.get(city)
    if not icao:
        return {"error": f"No airport code for {city}"}

    forecaster = get_forecaster()

    try:
        url = f'https://aviationweather.gov/api/data/metar?ids={icao}&format=json'
        response = forecaster.session.get(url, timeout=10)
        response.raise_for_status()
        data = response.json()

        if not data or len(data) == 0:
            return {"error": f"No METAR data for {icao}"}

        metar = data[0]

        temp_c = metar.get('temp')
        temp_f = round(temp_c * 9/5 + 32, 1) if temp_c is not None else None

        dewpoint_c = metar.get('dewp')
        dewpoint_f = round(dewpoint_c * 9/5 + 32, 1) if dewpoint_c is not None else None

        return {
            "city": city,
            "airport": icao,
            "observation_time": metar.get('obsTime'),
            "temperature_f": temp_f,
            "temperature_c": temp_c,
            "dewpoint_f": dewpoint_f,
            "wind_direction": metar.get('wdir'),
            "wind_speed_kt": metar.get('wspd'),
            "visibility_miles": metar.get('visib'),
            "cloud_cover": metar.get('cover'),
            "raw_metar": metar.get('rawOb'),
        }

    except Exception as e:
        return {"error": f"Could not fetch METAR: {e}"}


@mcp.tool
def kalshi_metar_trend(ticker: str) -> dict:
    """
    Get METAR temperature trend for an open same-day position.

    Analyzes temperature trajectory over recent hours to determine if
    forecast is tracking correctly. Returns trajectory status and trading signal.

    Args:
        ticker: Market ticker (e.g., 'KXHIGHNY-26FEB04-B34.5')
    """
    parsed = parse_ticker(ticker)
    if "error" in parsed:
        return parsed

    city_code = parsed.get("city")
    target_date = parsed.get("date")
    threshold = parsed.get("threshold")
    temp_type = parsed.get("temp_type")

    if not city_code or city_code not in CITIES:
        return {"error": f"Could not parse city from ticker: {ticker}"}

    try:
        target_dt = datetime.strptime(target_date, '%Y-%m-%d')
        is_same_day = target_dt.date() == datetime.now().date()
    except ValueError:
        return {"error": f"Invalid date format: {target_date}"}

    if not is_same_day:
        return {"error": "METAR trend only applicable for same-day markets", "is_same_day": False}

    if temp_type == 'low':
        return {
            "ticker": ticker, "city": city_code, "is_same_day": True,
            "temp_type": "low", "trading_signal": "NOT_APPLICABLE",
            "trajectory_status": "NOT_APPLICABLE", "multiplier": 1.0,
            "note": "METAR trend not applicable for LOW markets"
        }

    coords = CITIES[city_code]
    forecaster = get_forecaster()
    forecast = forecaster.get_consensus_forecast(
        city_code=city_code, lat=coords['lat'], lon=coords['lon'],
        target_date=target_date
    )

    if not forecast:
        return {"error": f"Could not fetch forecast for {city_code}"}

    forecast_high = forecast.get('high')
    if forecast_high is None:
        return {"error": "Missing forecast high temperature"}

    metar_observer = get_metar_observer()
    trend = metar_observer.get_trend_analysis(
        city=city_code, forecast_high=forecast_high,
        hours=6, threshold=threshold
    )

    if not trend:
        return {"error": f"Could not analyze METAR trend for {city_code}"}

    position_signal = trend['trading_signal']
    multiplier = 1.0

    if trend['trajectory_status'] == "ON_TRACK":
        multiplier = 1.0
        position_signal = "HOLD"
    elif trend['trajectory_status'] == "UNDERSHOOTING":
        multiplier = 1.1
        position_signal = "FAVORABLE"
    elif trend['trajectory_status'] == "OVERSHOOTING":
        rate = trend.get('rate_of_change_f_per_hour', 0)
        if rate > 2.0:
            multiplier = 0.7
            position_signal = "EXIT"
        else:
            multiplier = 0.85
            position_signal = "CAUTION"

    return {
        "ticker": ticker, "city": city_code, "is_same_day": True,
        "current_temp_f": trend['current_temp_f'],
        "forecast_high_f": trend['forecast_high_f'],
        "readings_count": trend['readings_count'],
        "rate_of_change_f_per_hour": trend['rate_of_change_f_per_hour'],
        "hours_remaining": trend['hours_remaining'],
        "projected_high_f": trend['projected_high_f'],
        "trajectory_status": trend['trajectory_status'],
        "trading_signal": position_signal,
        "multiplier": multiplier,
        "threshold": threshold
    }


@mcp.tool
def kalshi_cross_city_signal(city: str) -> dict:
    """
    Check if correlated cities had forecast errors today.

    When a correlated city's forecast busts (actual differs from forecast
    by >2F), this suggests increased uncertainty for tomorrow's trades
    in the target city.

    Args:
        city: City code (NYC, CHI, MIA, AUS, HOU, LAX, DEN, PHL)
    """
    city = city.upper()
    if city not in CITIES:
        return {"error": f"Unknown city: {city}", "valid_cities": list(CITIES.keys())}

    correlated = CITY_CORRELATIONS.get(city, [])
    if not correlated:
        return {
            "city": city, "correlated_cities": [], "today_errors": [],
            "signal": "NO_CORRELATION", "multiplier": 1.0,
            "reason": f"{city} has no correlated cities defined"
        }

    config = get_config()
    data_dir = config.LOG_DIR
    errors_file = data_dir / 'city_forecast_errors.jsonl'

    today_str = datetime.now().strftime('%Y-%m-%d')
    today_errors = []

    try:
        if errors_file.exists():
            with open(errors_file, 'r') as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                        if entry.get('date') == today_str and entry.get('city') in correlated:
                            today_errors.append({
                                "city": entry['city'],
                                "forecast_high": entry.get('forecast_high'),
                                "actual_high": entry.get('actual_high'),
                                "error_f": entry.get('error_f')
                            })
                    except json.JSONDecodeError:
                        continue
    except Exception as e:
        logger.warning(f"Could not read forecast errors: {e}")

    if not today_errors:
        return {
            "city": city, "correlated_cities": correlated, "today_errors": [],
            "signal": "NO_DATA", "multiplier": 1.0,
            "reason": "No forecast error data from correlated cities today"
        }

    max_error = max(abs(e.get('error_f', 0) or 0) for e in today_errors)
    max_error_city = next((e['city'] for e in today_errors if abs(e.get('error_f', 0) or 0) == max_error), None)

    if max_error > 4:
        signal, multiplier = "CORRELATED_BUST", 0.7
        reason = f"{max_error_city} busted {max_error:.1f}F today - high uncertainty"
    elif max_error > 2:
        signal, multiplier = "CORRELATED_MISS", 0.85
        reason = f"{max_error_city} missed by {max_error:.1f}F - moderate concern"
    else:
        signal, multiplier = "CORRELATED_ACCURATE", 1.0
        reason = "Correlated cities accurate (<=2F error)"

    return {
        "city": city, "correlated_cities": correlated, "today_errors": today_errors,
        "signal": signal, "multiplier": multiplier, "reason": reason
    }


@mcp.tool
def kalshi_afd_change_detection(city: str) -> dict:
    """
    Compare current AFD to cached version (4-6 hours ago).

    Detects meaningful shifts in forecaster guidance that should
    affect trading confidence. A 3+F shift in temp guidance is significant.

    Args:
        city: City code (NYC, CHI, MIA, AUS, HOU, LAX, DEN, PHL)
    """
    city = city.upper()
    if city not in CITIES:
        return {"error": f"Unknown city: {city}", "valid_cities": list(CITIES.keys())}

    config = get_config()
    data_dir = config.LOG_DIR
    cache_file = data_dir / 'afd_cache.jsonl'

    previous_afd = None
    now = datetime.now()

    try:
        if cache_file.exists():
            with open(cache_file, 'r') as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                        if entry.get('city') != city:
                            continue
                        entry_time = datetime.fromisoformat(entry['timestamp'])
                        age_hours = (now - entry_time).total_seconds() / 3600
                        if 4 <= age_hours <= 12:
                            if previous_afd is None:
                                previous_afd = entry
                            else:
                                prev_time = datetime.fromisoformat(previous_afd['timestamp'])
                                if entry_time > prev_time:
                                    previous_afd = entry
                    except (json.JSONDecodeError, KeyError, ValueError):
                        continue
    except Exception as e:
        logger.warning(f"Could not read AFD cache: {e}")

    if not previous_afd:
        return {
            "city": city, "change_detected": False, "trading_signal": "NO_BASELINE",
            "multiplier": 1.0, "reason": "No cached AFD found (4-12 hours old)"
        }

    previous_high_mean = previous_afd.get('temp_guidance_high_mean')
    if previous_high_mean is None:
        return {
            "city": city, "change_detected": False, "trading_signal": "INCOMPLETE_DATA",
            "multiplier": 1.0, "reason": "Previous AFD missing temperature guidance"
        }

    coords = CITIES[city]
    forecaster = get_forecaster()
    target_date = datetime.now().strftime('%Y-%m-%d')

    current_forecast = forecaster.get_consensus_forecast(
        city_code=city, lat=coords['lat'], lon=coords['lon'],
        target_date=target_date
    )

    if not current_forecast or current_forecast.get('high') is None:
        return {
            "city": city, "change_detected": False, "trading_signal": "NO_CURRENT_FORECAST",
            "multiplier": 1.0, "reason": "Could not fetch current forecast"
        }

    current_high = current_forecast['high']
    temp_shift = current_high - previous_high_mean

    significant_change = abs(temp_shift) >= 3.0
    change_detected = abs(temp_shift) >= 2.0

    if significant_change:
        trading_signal = "WARMING_SHIFT" if temp_shift > 0 else "COOLING_SHIFT"
        reason = f"Forecast shifted {temp_shift:+.1f}F since {previous_afd.get('timestamp')}"
        multiplier = 0.7
    elif change_detected:
        trading_signal = "MINOR_SHIFT"
        reason = f"Forecast shifted {temp_shift:+.1f}F"
        multiplier = 0.85
    else:
        trading_signal = "STABLE"
        reason = f"Forecast stable ({temp_shift:+.1f}F change)"
        multiplier = 1.0

    return {
        "city": city, "change_detected": change_detected,
        "temp_shift_f": round(temp_shift, 1),
        "previous_high_mean": previous_high_mean,
        "current_high": current_high,
        "trading_signal": trading_signal,
        "multiplier": multiplier, "reason": reason
    }
