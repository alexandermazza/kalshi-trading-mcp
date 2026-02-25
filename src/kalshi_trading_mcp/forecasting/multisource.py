"""
Multi-source weather forecasting system.

Combines multiple weather APIs to improve forecast accuracy and measure uncertainty.
"""

import requests
import logging
import statistics
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple
import os

logger = logging.getLogger(__name__)


class MultiSourceForecaster:
    """
    Fetches weather forecasts from multiple sources and combines them.

    Sources:
    1. NWS (api.weather.gov) - Free, no key required - PRIMARY SOURCE
       Kalshi uses NWS for market resolution, so this is our source of truth!
    2. Open-Meteo (open-meteo.com) - Free, no key required (fallback only)
    3. OpenWeatherMap - Free tier with API key
    4. WeatherAPI.com - Free tier with API key (optional)

    Forecast Update Trading:
    - Tracks when NWS updates forecasts (roughly 4x daily: 00Z, 06Z, 12Z, 18Z)
    - Detects significant forecast changes (>2°F)
    - Signals when fresh forecast may create edge vs stale market prices
    """

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({'User-Agent': 'KalshiWeatherBot/2.0'})
        self.cache = {}
        self.cache_ttl = 1800  # 30 minutes

        # Forecast history for update detection
        # Key: "{city}_{date}_{type}" -> Value: {"temp": float, "timestamp": datetime}
        self.forecast_history = {}

        # Callbacks for forecast update notifications (e.g., position monitor)
        # Each callback: fn(city_code, target_date, temp_type, old_temp, new_temp, change)
        self.forecast_update_callbacks = []

        # API keys (optional, from config)
        from kalshi_trading_mcp.config import config
        self.openweather_key = config.OPENWEATHER_API_KEY
        self.weatherapi_key = config.WEATHERAPI_KEY
        self.tomorrowio_key = config.TOMORROWIO_API_KEY or None
        self.use_tomorrowio = config.WEATHER_USE_TOMORROWIO
        self.visual_crossing_key = config.VISUAL_CROSSING_API_KEY or None
        self.use_visual_crossing = config.WEATHER_USE_VISUAL_CROSSING
        self.nws_only = config.WEATHER_NWS_ONLY
        self.forecast_update_trading = config.WEATHER_FORECAST_UPDATE_TRADING
        self.min_forecast_change = config.WEATHER_FORECAST_UPDATE_MIN_CHANGE

        # Consensus weights for multi-source averaging
        self.consensus_weights = config.WEATHER_CONSENSUS_WEIGHTS

        # Multi-model enhancements
        self.use_hrrr = config.WEATHER_USE_HRRR
        self.use_ecmwf = config.WEATHER_USE_ECMWF_ENSEMBLE
        self.model_weights_same_day = config.WEATHER_MODEL_WEIGHTS_SAME_DAY
        self.model_weights_future = config.WEATHER_MODEL_WEIGHTS_FUTURE

        mode = "NWS-ONLY" if self.nws_only else "Multi-Source"
        logger.info(f"MultiSourceForecaster initialized - Mode: {mode}, "
                   f"Update Trading: {'✓' if self.forecast_update_trading else '✗'}, "
                   f"HRRR: {'✓' if self.use_hrrr else '✗'}, "
                   f"ECMWF: {'✓' if self.use_ecmwf else '✗'}, "
                   f"Tomorrow.io: {'✓' if self.tomorrowio_key and self.use_tomorrowio else '✗'}, "
                   f"VisualCrossing: {'✓' if self.visual_crossing_key and self.use_visual_crossing else '✗'}, "
                   f"OpenWeather: {'✓' if self.openweather_key else '✗'}, "
                   f"WeatherAPI: {'✓' if self.weatherapi_key else '✗'}")

    def register_forecast_update_callback(self, callback):
        """
        Register a callback to be notified when forecast updates are detected.

        The callback will be called with:
            callback(city_code, target_date, temp_type, old_temp, new_temp, change)

        This allows the position monitor to immediately re-check positions when
        NWS updates a forecast that might affect open positions.

        Args:
            callback: Function to call when forecast updates are detected
        """
        if callback not in self.forecast_update_callbacks:
            self.forecast_update_callbacks.append(callback)
            logger.info(f"Registered forecast update callback: {callback.__name__ if hasattr(callback, '__name__') else callback}")

    def unregister_forecast_update_callback(self, callback):
        """Remove a previously registered callback."""
        if callback in self.forecast_update_callbacks:
            self.forecast_update_callbacks.remove(callback)

    def get_consensus_forecast(
        self,
        city_code: str,
        lat: float,
        lon: float,
        target_date: str
    ) -> Dict:
        """
        Get consensus forecast from all available sources.

        Args:
            city_code: City code (NYC, CHI, etc.)
            lat: Latitude
            lon: Longitude
            target_date: Date in format '26JAN15' or '2026-01-15'

        Returns:
            Dict with:
                - high: Consensus high temperature
                - low: Consensus low temperature
                - high_sources: List of sources for high
                - low_sources: List of sources for low
                - high_std_dev: Standard deviation between sources for high
                - low_std_dev: Standard deviation between sources for low
                - disagreement: Overall disagreement level (avg std dev)
        """
        # Parse target date
        try:
            if len(target_date) == 7:  # Format: 26JAN15
                target_dt = datetime.strptime(target_date, '%y%b%d')
            else:
                target_dt = datetime.strptime(target_date, '%Y-%m-%d')
        except ValueError:
            logger.error(f"Invalid date format: {target_date}")
            return None

        # Check cache
        cache_key = f"{city_code}_{target_date}"
        if cache_key in self.cache:
            cached_data, cached_time = self.cache[cache_key]
            if (datetime.now() - cached_time).total_seconds() < self.cache_ttl:
                return cached_data

        high_forecasts = []
        low_forecasts = []
        sources_used = []
        # Per-source tracking for weighted consensus and MCP exposure
        source_high_temps = {}
        source_low_temps = {}

        # Helper to record a source's forecast
        def _record_source(name, data):
            if not data:
                return
            if data.get('high') is not None:
                high_forecasts.append(data['high'])
                source_high_temps[name] = data['high']
            if data.get('low') is not None:
                low_forecasts.append(data['low'])
                source_low_temps[name] = data['low']
            if data.get('high') is not None or data.get('low') is not None:
                sources_used.append(name)

        # Check if NWS-only mode is enabled
        from kalshi_trading_mcp.config import config
        nws_only = getattr(config, 'WEATHER_NWS_ONLY', False)

        # Source 1: NWS (always try this - it's the source Kalshi uses for resolution!)
        nws_data = self._get_nws_forecast(lat, lon, target_dt)
        _record_source('NWS', nws_data)

        # If NWS-only mode is enabled, skip other sources
        # This is CRITICAL: Open-Meteo differs from NWS by 2-4°F on average
        # causing systematic losses when betting on bucket markets
        if nws_only:
            if sources_used:
                logger.info(f"NWS-ONLY mode: Using NWS forecast exclusively (skipping Open-Meteo, etc.)")
            else:
                logger.warning(f"NWS-ONLY mode: NWS failed, falling back to Open-Meteo")
                openmeteo_data = self._get_openmeteo_forecast(lat, lon, target_dt)
                _record_source('Open-Meteo', openmeteo_data)
        else:
            # Multi-source mode: Weighted average of all available sources
            # Source 2: Open-Meteo (no key required)
            openmeteo_data = self._get_openmeteo_forecast(lat, lon, target_dt)
            _record_source('Open-Meteo', openmeteo_data)

            # Source 3: OpenWeatherMap (if key available)
            if self.openweather_key:
                openweather_data = self._get_openweather_forecast(lat, lon, target_dt)
                _record_source('OpenWeather', openweather_data)

            # Source 4: WeatherAPI.com (if key available)
            if self.weatherapi_key:
                weatherapi_data = self._get_weatherapi_forecast(lat, lon, target_dt)
                _record_source('WeatherAPI', weatherapi_data)

            # Source 5: Tomorrow.io (if key available)
            if self.tomorrowio_key and self.use_tomorrowio:
                tomorrowio_data = self._get_tomorrowio_forecast(lat, lon, target_dt)
                _record_source('Tomorrow.io', tomorrowio_data)

            # Source 6: Visual Crossing (if key available)
            if self.visual_crossing_key and self.use_visual_crossing:
                vc_data = self._get_visual_crossing_forecast(lat, lon, target_dt)
                _record_source('VisualCrossing', vc_data)

        if not high_forecasts and not low_forecasts:
            logger.warning(f"No forecasts available for {city_code} on {target_date}")
            return None

        # Calculate weighted consensus (re-normalize for available sources)
        def _weighted_avg(source_temps_dict):
            """Compute weighted average, re-normalizing for available sources."""
            if not source_temps_dict:
                return None
            total_w = 0.0
            weighted_sum = 0.0
            for src, temp in source_temps_dict.items():
                w = self.consensus_weights.get(src, 0.10)  # default 0.10 for unknown
                weighted_sum += temp * w
                total_w += w
            return weighted_sum / total_w if total_w > 0 else None

        consensus_high = _weighted_avg(source_high_temps)
        consensus_low = _weighted_avg(source_low_temps)

        # Calculate disagreement (std dev between sources)
        high_std = statistics.stdev(high_forecasts) if len(high_forecasts) > 1 else 0.0
        low_std = statistics.stdev(low_forecasts) if len(low_forecasts) > 1 else 0.0

        result = {
            'city': city_code,
            'target_date': target_date,
            'high': consensus_high,
            'low': consensus_low,
            'high_sources': high_forecasts,
            'low_sources': low_forecasts,
            'source_high_temps': source_high_temps,
            'source_low_temps': source_low_temps,
            'consensus_method': 'weighted',
            'high_std_dev': high_std,
            'low_std_dev': low_std,
            'disagreement': (high_std + low_std) / 2 if high_std and low_std else max(high_std, low_std),
            'num_sources': len(sources_used),
            'sources': sources_used,
            'nws_forecast_age_minutes': nws_data.get('forecast_age_minutes') if nws_data else None
        }

        # Cache the result
        self.cache[cache_key] = (result, datetime.now())

        # Log forecast summary (handle None values)
        high_str = f"{consensus_high:.1f}°F (±{high_std:.1f}°F)" if consensus_high else "N/A"
        low_str = f"{consensus_low:.1f}°F (±{low_std:.1f}°F)" if consensus_low else "N/A"
        logger.info(
            f"{city_code} {target_date}: High={high_str}, Low={low_str}, "
            f"Sources: {', '.join(sources_used)}"
        )

        # Track forecast updates for edge detection
        if self.forecast_update_trading:
            result['forecast_updates'] = self._check_forecast_updates(
                city_code, target_date, consensus_high, consensus_low
            )

        return result

    def _check_forecast_updates(
        self,
        city_code: str,
        target_date: str,
        new_high: Optional[float],
        new_low: Optional[float]
    ) -> Dict:
        """
        Check if the forecast has changed significantly since last check.

        This detects when NWS updates their forecast, which creates potential edge:
        - If forecast just changed by 3°F, market prices may still reflect old forecast
        - We can trade before market adjusts to new information

        Returns:
            Dict with:
                - high_changed: True if high forecast changed significantly
                - low_changed: True if low forecast changed significantly
                - high_change: Amount of change in high forecast (°F)
                - low_change: Amount of change in low forecast (°F)
                - is_fresh_update: True if this looks like a fresh NWS update
                - edge_opportunity: True if significant change suggests edge exists
        """
        result = {
            'high_changed': False,
            'low_changed': False,
            'high_change': 0.0,
            'low_change': 0.0,
            'is_fresh_update': False,
            'edge_opportunity': False,
            'previous_high': None,
            'previous_low': None
        }

        now = datetime.now()

        # Check high temperature
        high_key = f"{city_code}_{target_date}_high"
        if new_high is not None:
            if high_key in self.forecast_history:
                prev_data = self.forecast_history[high_key]
                prev_temp = prev_data['temp']
                prev_time = prev_data['timestamp']
                change = abs(new_high - prev_temp)

                result['previous_high'] = prev_temp
                result['high_change'] = new_high - prev_temp

                if change >= self.min_forecast_change:
                    result['high_changed'] = True
                    time_since_update = (now - prev_time).total_seconds() / 60  # minutes

                    # If forecast changed in last 30 minutes, it's probably fresh
                    if time_since_update < 30:
                        result['is_fresh_update'] = True

                    logger.info(
                        f"FORECAST UPDATE DETECTED: {city_code} {target_date} HIGH "
                        f"changed {result['high_change']:+.1f}°F ({prev_temp}→{new_high}°F)"
                    )

                    # Notify registered callbacks (e.g., position monitor)
                    self._notify_forecast_update_callbacks(
                        city_code, target_date, 'high', prev_temp, new_high, result['high_change']
                    )

            # Update history
            self.forecast_history[high_key] = {'temp': new_high, 'timestamp': now}

        # Check low temperature
        low_key = f"{city_code}_{target_date}_low"
        if new_low is not None:
            if low_key in self.forecast_history:
                prev_data = self.forecast_history[low_key]
                prev_temp = prev_data['temp']
                prev_time = prev_data['timestamp']
                change = abs(new_low - prev_temp)

                result['previous_low'] = prev_temp
                result['low_change'] = new_low - prev_temp

                if change >= self.min_forecast_change:
                    result['low_changed'] = True
                    time_since_update = (now - prev_time).total_seconds() / 60

                    if time_since_update < 30:
                        result['is_fresh_update'] = True

                    logger.info(
                        f"FORECAST UPDATE DETECTED: {city_code} {target_date} LOW "
                        f"changed {result['low_change']:+.1f}°F ({prev_temp}→{new_low}°F)"
                    )

                    # Notify registered callbacks (e.g., position monitor)
                    self._notify_forecast_update_callbacks(
                        city_code, target_date, 'low', prev_temp, new_low, result['low_change']
                    )

            # Update history
            self.forecast_history[low_key] = {'temp': new_low, 'timestamp': now}

        # Determine if this is an edge opportunity
        # Edge exists when forecast just changed and market may not have adjusted
        if (result['high_changed'] or result['low_changed']) and result['is_fresh_update']:
            result['edge_opportunity'] = True
            logger.info(
                f"EDGE OPPORTUNITY: {city_code} {target_date} - Fresh NWS update detected! "
                f"Market may not have adjusted yet."
            )

        return result

    def _notify_forecast_update_callbacks(
        self,
        city_code: str,
        target_date: str,
        temp_type: str,
        old_temp: float,
        new_temp: float,
        change: float
    ):
        """
        Notify all registered callbacks about a forecast update.

        This allows the position monitor to immediately re-check positions
        when NWS shifts a forecast significantly.
        """
        if not self.forecast_update_callbacks:
            return

        logger.info(
            f"🔔 Notifying {len(self.forecast_update_callbacks)} callbacks about "
            f"{city_code} {target_date} {temp_type} forecast change"
        )

        for callback in self.forecast_update_callbacks:
            try:
                callback(city_code, target_date, temp_type, old_temp, new_temp, change)
            except Exception as e:
                logger.error(f"Error in forecast update callback: {e}")
                import traceback
                logger.debug(traceback.format_exc())

    def get_forecast_update_opportunities(self) -> List[Dict]:
        """
        Scan all tracked forecasts for recent updates that may create edge.

        Call this periodically (e.g., every 5-15 minutes) to detect when
        NWS has updated forecasts and market prices may be stale.

        Returns:
            List of opportunities where fresh forecast updates may create edge
        """
        opportunities = []

        for key, data in self.forecast_history.items():
            # Parse key: "{city}_{date}_{type}"
            parts = key.rsplit('_', 2)
            if len(parts) != 3:
                continue

            city_code, target_date, temp_type = parts

            # Check if this was updated recently (within 30 minutes)
            age_minutes = (datetime.now() - data['timestamp']).total_seconds() / 60
            if age_minutes < 30:
                opportunities.append({
                    'city': city_code,
                    'date': target_date,
                    'type': temp_type,
                    'forecast': data['temp'],
                    'age_minutes': age_minutes,
                    'is_fresh': True
                })

        return opportunities

    def _get_nws_forecast(self, lat: float, lon: float, target_dt: datetime) -> Optional[Dict]:
        """Get forecast from National Weather Service."""
        try:
            # Get grid endpoint
            points_url = f'https://api.weather.gov/points/{lat},{lon}'
            response = self.session.get(points_url, timeout=10)
            response.raise_for_status()

            data = response.json()
            forecast_url = data['properties']['forecast']

            # Get forecast
            forecast_response = self.session.get(forecast_url, timeout=10)
            forecast_response.raise_for_status()
            forecast_data = forecast_response.json()

            # Find matching periods
            high_temp = None
            low_temp = None

            for period in forecast_data['properties']['periods']:
                period_time = datetime.fromisoformat(period['startTime'].replace('Z', '+00:00'))

                if period_time.date() == target_dt.date():
                    temp = period['temperature']
                    if period['isDaytime']:
                        if high_temp is None or temp > high_temp:
                            high_temp = temp
                    else:
                        if low_temp is None or temp < low_temp:
                            low_temp = temp

            result = {'high': high_temp, 'low': low_temp}

            # Extract forecast age from updateTime or generatedAt
            update_time_str = forecast_data['properties'].get('updateTime') or \
                              forecast_data['properties'].get('generatedAt')
            if update_time_str:
                try:
                    update_time = datetime.fromisoformat(update_time_str.replace('Z', '+00:00'))
                    now = datetime.now(update_time.tzinfo) if update_time.tzinfo else datetime.utcnow()
                    age_minutes = int((now - update_time).total_seconds() / 60)
                    result['forecast_age_minutes'] = age_minutes
                except Exception as e:
                    logger.debug(f"Could not parse NWS updateTime: {e}")

            return result

        except Exception as e:
            logger.debug(f"NWS forecast error: {e}")
            return None

    def _get_openmeteo_forecast(self, lat: float, lon: float, target_dt: datetime) -> Optional[Dict]:
        """Get forecast from Open-Meteo (free, no key required)."""
        try:
            url = 'https://api.open-meteo.com/v1/forecast'
            params = {
                'latitude': lat,
                'longitude': lon,
                'daily': 'temperature_2m_max,temperature_2m_min',
                'temperature_unit': 'fahrenheit',
                'timezone': 'America/New_York'
            }

            response = self.session.get(url, params=params, timeout=10)
            response.raise_for_status()
            data = response.json()

            # Find matching date
            daily = data.get('daily', {})
            dates = daily.get('time', [])

            target_date_str = target_dt.strftime('%Y-%m-%d')
            if target_date_str in dates:
                idx = dates.index(target_date_str)
                high = daily['temperature_2m_max'][idx]
                low = daily['temperature_2m_min'][idx]
                return {'high': round(high), 'low': round(low)}

            return None

        except Exception as e:
            logger.debug(f"Open-Meteo forecast error: {e}")
            return None

    def _get_openweather_forecast(self, lat: float, lon: float, target_dt: datetime) -> Optional[Dict]:
        """Get forecast from OpenWeatherMap (requires API key)."""
        if not self.openweather_key:
            return None

        try:
            url = 'https://api.openweathermap.org/data/2.5/forecast/daily'
            params = {
                'lat': lat,
                'lon': lon,
                'cnt': 7,  # 7 days
                'units': 'imperial',
                'appid': self.openweather_key
            }

            response = self.session.get(url, params=params, timeout=10)
            response.raise_for_status()
            data = response.json()

            # Find matching date
            for day in data.get('list', []):
                forecast_time = datetime.fromtimestamp(day['dt'])
                if forecast_time.date() == target_dt.date():
                    high = day['temp']['max']
                    low = day['temp']['min']
                    return {'high': round(high), 'low': round(low)}

            return None

        except Exception as e:
            logger.debug(f"OpenWeather forecast error: {e}")
            return None

    def _get_weatherapi_forecast(self, lat: float, lon: float, target_dt: datetime) -> Optional[Dict]:
        """Get forecast from WeatherAPI.com (requires API key)."""
        if not self.weatherapi_key:
            return None

        try:
            url = 'http://api.weatherapi.com/v1/forecast.json'
            params = {
                'key': self.weatherapi_key,
                'q': f'{lat},{lon}',
                'days': 7
            }

            response = self.session.get(url, params=params, timeout=10)
            response.raise_for_status()
            data = response.json()

            # Find matching date
            target_date_str = target_dt.strftime('%Y-%m-%d')
            for day in data.get('forecast', {}).get('forecastday', []):
                if day['date'] == target_date_str:
                    high = day['day']['maxtemp_f']
                    low = day['day']['mintemp_f']
                    return {'high': round(high), 'low': round(low)}

            return None

        except Exception as e:
            logger.debug(f"WeatherAPI forecast error: {e}")
            return None

    def _get_hrrr_forecast(
        self,
        lat: float,
        lon: float,
        target_dt: datetime,
        timezone: str = 'America/New_York'
    ) -> Optional[Dict]:
        """
        Get forecast from HRRR (High-Resolution Rapid Refresh) via Open-Meteo.

        HRRR is a 3km resolution model that updates hourly with 15-minute data.
        It excels at short-range (0-18 hour) forecasts, making it ideal for
        same-day trading.

        Note: HRRR is US-only. Returns None for non-US locations.

        Args:
            lat: Latitude (must be in CONUS)
            lon: Longitude (must be in CONUS)
            target_dt: Target date for forecast
            timezone: Timezone for the location

        Returns:
            Dict with 'high' and 'low' temperatures, or None if unavailable
        """
        if not self.use_hrrr:
            return None

        # HRRR only covers CONUS (roughly 21N to 53N, 130W to 60W)
        if not (21 <= lat <= 53 and -130 <= lon <= -60):
            logger.debug(f"HRRR: Location ({lat}, {lon}) outside CONUS coverage")
            return None

        try:
            # Open-Meteo provides HRRR data via their forecast API
            url = 'https://api.open-meteo.com/v1/forecast'
            target_date_str = target_dt.strftime('%Y-%m-%d')

            params = {
                'latitude': lat,
                'longitude': lon,
                'hourly': 'temperature_2m',
                'temperature_unit': 'fahrenheit',
                'timezone': timezone,
                'start_date': target_date_str,
                'end_date': target_date_str,
                'models': 'hrrr_conus'  # Specifically request HRRR
            }

            response = self.session.get(url, params=params, timeout=15)
            response.raise_for_status()
            data = response.json()

            hourly = data.get('hourly', {})
            temps = hourly.get('temperature_2m', [])

            if temps:
                valid_temps = [t for t in temps if t is not None]
                if valid_temps:
                    high = max(valid_temps)
                    low = min(valid_temps)
                    logger.debug(f"HRRR forecast: High={high}°F, Low={low}°F (from {len(valid_temps)} hours)")
                    return {'high': round(high), 'low': round(low), 'hourly': valid_temps}

            return None

        except Exception as e:
            logger.debug(f"HRRR forecast error: {e}")
            return None

    def _get_hrrr_subhourly(
        self,
        lat: float,
        lon: float,
        hours_ahead: int = 6,
        timezone: str = 'America/New_York'
    ) -> Optional[Dict]:
        """
        Get HRRR 15-minute resolution data for near-term forecasting.

        This provides very high temporal resolution for same-day temperature
        projections. HRRR updates hourly, so this captures the most recent
        model run.

        Args:
            lat: Latitude
            lon: Longitude
            hours_ahead: How many hours ahead to fetch (max 18 for HRRR)
            timezone: Timezone

        Returns:
            Dict with 15-min temperature data
        """
        if not self.use_hrrr:
            return None

        # HRRR CONUS check
        if not (21 <= lat <= 53 and -130 <= lon <= -60):
            return None

        try:
            url = 'https://api.open-meteo.com/v1/forecast'
            params = {
                'latitude': lat,
                'longitude': lon,
                'minutely_15': 'temperature_2m',
                'temperature_unit': 'fahrenheit',
                'timezone': timezone,
                'forecast_hours': min(hours_ahead, 18),  # HRRR max range
                'models': 'hrrr_conus'
            }

            response = self.session.get(url, params=params, timeout=15)
            response.raise_for_status()
            data = response.json()

            minutely = data.get('minutely_15', {})
            times = minutely.get('time', [])
            temps = minutely.get('temperature_2m', [])

            if temps and times:
                valid_data = [(t, temp) for t, temp in zip(times, temps) if temp is not None]
                if valid_data:
                    return {
                        'times': [d[0] for d in valid_data],
                        'temps': [d[1] for d in valid_data],
                        'high': max(d[1] for d in valid_data),
                        'low': min(d[1] for d in valid_data),
                        'resolution': '15min',
                        'source': 'HRRR'
                    }

            return None

        except Exception as e:
            logger.debug(f"HRRR subhourly error: {e}")
            return None

    def _get_ecmwf_ensemble(
        self,
        lat: float,
        lon: float,
        target_dt: datetime,
        temp_type: str,
        timezone: str = 'America/New_York'
    ) -> Optional[List[float]]:
        """
        Fetch ECMWF IFS ensemble forecasts (51 members).

        ECMWF (European Centre for Medium-Range Weather Forecasts) runs
        51 ensemble members vs 31 for GFS. This provides better uncertainty
        estimation for probability calculations.

        Args:
            lat: Latitude
            lon: Longitude
            target_dt: Target date
            temp_type: 'high' or 'low'
            timezone: Timezone

        Returns:
            List of temperature forecasts from each ensemble member
        """
        if not self.use_ecmwf:
            return None

        try:
            url = 'https://ensemble-api.open-meteo.com/v1/ensemble'
            target_date_str = target_dt.strftime('%Y-%m-%d')

            # Request ECMWF IFS ensemble
            variable = 'temperature_2m_max' if temp_type == 'high' else 'temperature_2m_min'

            params = {
                'latitude': lat,
                'longitude': lon,
                'daily': variable,
                'temperature_unit': 'fahrenheit',
                'timezone': timezone,
                'start_date': target_date_str,
                'end_date': target_date_str,
                'models': 'ecmwf_ifs'  # ECMWF IFS ensemble (51 members)
            }

            response = self.session.get(url, params=params, timeout=15)
            response.raise_for_status()
            data = response.json()

            daily = data.get('daily', {})

            # Extract temperatures from all ensemble members
            member_temps = []
            for i in range(1, 52):  # ECMWF has 51 members
                member_key = f'{variable}_member{i:02d}'
                if member_key in daily and daily[member_key]:
                    val = daily[member_key][0] if isinstance(daily[member_key], list) else daily[member_key]
                    if val is not None:
                        member_temps.append(val)

            if member_temps:
                logger.debug(
                    f"ECMWF ensemble: {len(member_temps)} members, "
                    f"range {min(member_temps):.1f}-{max(member_temps):.1f}°F, "
                    f"mean {statistics.mean(member_temps):.1f}°F"
                )
                return member_temps

            return None

        except Exception as e:
            logger.debug(f"ECMWF ensemble error: {e}")
            return None

    def get_multi_model_forecast(
        self,
        city_code: str,
        lat: float,
        lon: float,
        target_date: str,
        temp_type: str = 'high',
        is_same_day: bool = False
    ) -> Optional[Dict]:
        """
        Get weighted forecast combining multiple models.

        This method combines forecasts from NWS, HRRR, GFS ensemble, and ECMWF
        using configurable weights that differ for same-day vs future markets.

        Same-day markets weight HRRR heavily (best short-range accuracy).
        Future markets weight ECMWF and GFS equally (better extended range).

        Args:
            city_code: City code (NYC, CHI, etc.)
            lat: Latitude
            lon: Longitude
            target_date: Target date (YYYY-MM-DD or 26JAN15)
            temp_type: 'high' or 'low'
            is_same_day: Whether this is a same-day market

        Returns:
            Dict with weighted forecast and individual model forecasts
        """
        # Parse target date
        try:
            if len(target_date) == 7:  # Format: 26JAN15
                target_dt = datetime.strptime(target_date, '%y%b%d')
            else:
                target_dt = datetime.strptime(target_date, '%Y-%m-%d')
        except ValueError:
            logger.error(f"Invalid date format: {target_date}")
            return None

        # Select weights based on market timing
        weights = self.model_weights_same_day if is_same_day else self.model_weights_future

        forecasts = {}
        weighted_sum = 0.0
        total_weight = 0.0

        # Get NWS forecast (always try, it's the resolution source)
        nws_data = self._get_nws_forecast(lat, lon, target_dt)
        if nws_data and nws_data.get(temp_type):
            forecasts['nws'] = nws_data[temp_type]
            weight = weights.get('nws', 0.35)
            weighted_sum += forecasts['nws'] * weight
            total_weight += weight

        # Get HRRR forecast (same-day only, US only)
        if is_same_day and self.use_hrrr:
            hrrr_data = self._get_hrrr_forecast(lat, lon, target_dt)
            if hrrr_data and hrrr_data.get(temp_type):
                forecasts['hrrr'] = hrrr_data[temp_type]
                weight = weights.get('hrrr', 0.40)
                weighted_sum += forecasts['hrrr'] * weight
                total_weight += weight

        # Get GFS ensemble (always)
        gfs_members = self._get_gefs_ensemble(lat, lon, target_dt.strftime('%Y-%m-%d'), temp_type, 'America/New_York')
        if gfs_members and len(gfs_members) >= 5:
            forecasts['gfs_ensemble'] = statistics.mean(gfs_members)
            forecasts['gfs_std'] = statistics.stdev(gfs_members) if len(gfs_members) > 1 else 0
            forecasts['gfs_members'] = len(gfs_members)
            weight = weights.get('gfs_ensemble', 0.25)
            weighted_sum += forecasts['gfs_ensemble'] * weight
            total_weight += weight

        # Get ECMWF ensemble
        if self.use_ecmwf:
            ecmwf_members = self._get_ecmwf_ensemble(lat, lon, target_dt, temp_type)
            if ecmwf_members and len(ecmwf_members) >= 5:
                forecasts['ecmwf'] = statistics.mean(ecmwf_members)
                forecasts['ecmwf_std'] = statistics.stdev(ecmwf_members) if len(ecmwf_members) > 1 else 0
                forecasts['ecmwf_members'] = len(ecmwf_members)
                weight = weights.get('ecmwf', 0.25)
                weighted_sum += forecasts['ecmwf'] * weight
                total_weight += weight

        # Get Open-Meteo (future markets fallback)
        if not is_same_day:
            openmeteo_data = self._get_openmeteo_forecast(lat, lon, target_dt)
            if openmeteo_data and openmeteo_data.get(temp_type):
                forecasts['openmeteo'] = openmeteo_data[temp_type]
                weight = weights.get('openmeteo', 0.10)
                weighted_sum += forecasts['openmeteo'] * weight
                total_weight += weight

        # Get Tomorrow.io (future markets)
        if not is_same_day and self.tomorrowio_key and self.use_tomorrowio:
            tio_data = self._get_tomorrowio_forecast(lat, lon, target_dt)
            if tio_data and tio_data.get(temp_type):
                forecasts['tomorrowio'] = tio_data[temp_type]
                weight = weights.get('tomorrowio', 0.10)
                weighted_sum += forecasts['tomorrowio'] * weight
                total_weight += weight

        if total_weight == 0:
            logger.warning(f"No model forecasts available for {city_code} {target_date}")
            return None

        # Calculate weighted average
        weighted_forecast = weighted_sum / total_weight

        # Calculate overall uncertainty (max of model disagreement and ensemble spread)
        model_temps = [v for k, v in forecasts.items() if isinstance(v, (int, float)) and not k.endswith('_std') and not k.endswith('_members')]
        model_disagreement = max(model_temps) - min(model_temps) if len(model_temps) > 1 else 0

        ensemble_std = max(
            forecasts.get('gfs_std', 0),
            forecasts.get('ecmwf_std', 0)
        )

        result = {
            'city': city_code,
            'target_date': target_date,
            'temp_type': temp_type,
            'weighted_forecast': round(weighted_forecast, 1),
            'model_forecasts': forecasts,
            'model_disagreement': model_disagreement,
            'ensemble_std': ensemble_std,
            'uncertainty': max(model_disagreement, ensemble_std),
            'weights_used': weights,
            'is_same_day': is_same_day,
            'total_weight': total_weight
        }

        logger.info(
            f"MULTI-MODEL {city_code} {temp_type} {target_date}: "
            f"Weighted={weighted_forecast:.1f}°F, "
            f"Models: {', '.join(f'{k}={v:.0f}' for k, v in forecasts.items() if isinstance(v, (int, float)) and not k.endswith('_std') and not k.endswith('_members'))}, "
            f"Uncertainty={result['uncertainty']:.1f}°F"
        )

        return result

    def get_hourly_forecast(
        self,
        city_code: str,
        lat: float,
        lon: float,
        target_date: str,
        timezone: str = 'America/New_York'
    ) -> Optional[Dict]:
        """
        Get hourly temperature data for a specific date.

        Combines historical observations (already occurred hours) with forecasts
        (remaining hours) to calculate the TRUE 24-hour high and low.

        This is critical for same-day markets where midnight temperatures can
        exceed daytime forecasts due to warm fronts passing through.

        Args:
            city_code: City code (NYC, CHI, etc.)
            lat: Latitude
            lon: Longitude
            target_date: Date in format '26JAN15' or 'YYYY-MM-DD'
            timezone: Timezone for the city (default: America/New_York)

        Returns:
            Dict with:
                - hourly_high: Maximum temperature across all 24 hours
                - hourly_low: Minimum temperature across all 24 hours
                - hourly_temps: List of all 24 hourly temperatures
                - observed_hours: Number of hours with actual observations
                - forecast_hours: Number of hours with forecasted temps
                - high_hour: Hour (0-23) when high occurs
                - low_hour: Hour (0-23) when low occurs
        """
        # Parse target date
        try:
            if len(target_date) == 7:  # Format: 26JAN15
                target_dt = datetime.strptime(target_date, '%y%b%d')
            else:
                target_dt = datetime.strptime(target_date, '%Y-%m-%d')
        except ValueError:
            logger.error(f"Invalid date format: {target_date}")
            return None

        target_date_str = target_dt.strftime('%Y-%m-%d')

        # Check cache
        cache_key = f"hourly_{city_code}_{target_date_str}"
        if cache_key in self.cache:
            cached_data, cached_time = self.cache[cache_key]
            # Shorter cache for hourly data (10 minutes) since it updates frequently for same-day
            if (datetime.now() - cached_time).total_seconds() < 600:
                return cached_data

        # Determine if this is today, past, or future
        today = datetime.now().date()
        is_today = target_dt.date() == today
        is_past = target_dt.date() < today

        hourly_temps = []
        observed_hours = 0
        forecast_hours = 0

        # PRIMARY SOURCE: NWS hourly forecast (matches Kalshi settlement source, no API limits)
        result = self._get_nws_hourly_forecast(lat, lon, target_date_str, is_today)

        # FALLBACK: Open-Meteo if NWS fails (may hit API limits)
        if result is None:
            logger.debug(f"NWS hourly failed for {city_code}, trying Open-Meteo fallback")
            if is_past:
                # Use historical archive API for past dates
                result = self._get_openmeteo_hourly_archive(lat, lon, target_date_str, timezone)
            elif is_today:
                # Combine historical + forecast for today
                result = self._get_openmeteo_hourly_combined(lat, lon, target_date_str, timezone)
            else:
                # Use forecast API for future dates
                result = self._get_openmeteo_hourly_forecast(lat, lon, target_date_str, timezone)

        if result is None:
            logger.warning(f"Could not fetch hourly data for {city_code} on {target_date_str}")
            return None

        hourly_temps = result.get('temps', [])
        observed_hours = result.get('observed', 0)
        forecast_hours = result.get('forecast', 0)

        if not hourly_temps:
            return None

        # Calculate true 24-hour high and low
        hourly_high = max(hourly_temps)
        hourly_low = min(hourly_temps)
        high_hour = hourly_temps.index(hourly_high)
        low_hour = hourly_temps.index(hourly_low)

        result = {
            'city': city_code,
            'target_date': target_date_str,
            'hourly_high': hourly_high,
            'hourly_low': hourly_low,
            'hourly_temps': hourly_temps,
            'observed_hours': observed_hours,
            'forecast_hours': forecast_hours,
            'high_hour': high_hour,
            'low_hour': low_hour,
            'is_today': is_today,
            'is_complete': len(hourly_temps) == 24
        }

        # Cache the result
        self.cache[cache_key] = (result, datetime.now())

        logger.info(
            f"{city_code} {target_date_str} hourly: High={hourly_high:.1f}°F (hr {high_hour}), "
            f"Low={hourly_low:.1f}°F (hr {low_hour}), "
            f"Observed={observed_hours}h, Forecast={forecast_hours}h"
        )

        return result

    def _get_nws_hourly_forecast(
        self,
        lat: float,
        lon: float,
        target_date: str,
        is_today: bool = False
    ) -> Optional[Dict]:
        """
        Fetch hourly forecast data from NWS API.

        NWS is the source Kalshi uses for settlement, so this provides the most
        accurate hourly data for trading decisions. No API limits.

        Args:
            lat: Latitude
            lon: Longitude
            target_date: Date in format 'YYYY-MM-DD'
            is_today: Whether this is today's date (affects observed vs forecast classification)

        Returns:
            Dict with:
                - temps: List of hourly temperatures
                - observed: Number of observed hours (past hours today)
                - forecast: Number of forecasted hours
        """
        try:
            # Get grid endpoint
            points_url = f'https://api.weather.gov/points/{lat},{lon}'
            response = self.session.get(points_url, timeout=10)
            response.raise_for_status()

            data = response.json()
            hourly_url = data['properties']['forecastHourly']

            # Get hourly forecast
            hourly_response = self.session.get(hourly_url, timeout=10)
            hourly_response.raise_for_status()
            hourly_data = hourly_response.json()

            periods = hourly_data.get('properties', {}).get('periods', [])
            if not periods:
                return None

            # Filter to just the target date and extract temperatures
            target_temps = []
            current_hour = datetime.now().hour if is_today else 0

            for period in periods:
                start_time = period.get('startTime', '')
                if start_time.startswith(target_date):
                    temp = period.get('temperature')
                    if temp is not None:
                        target_temps.append(temp)

            if not target_temps:
                return None

            # Determine observed vs forecast hours
            if is_today:
                # Hours before current hour are "observed" (already happened)
                observed = min(current_hour, len(target_temps))
                forecast = len(target_temps) - observed
            else:
                # Future dates are all forecast
                observed = 0
                forecast = len(target_temps)

            logger.debug(
                f"NWS hourly for {target_date}: {len(target_temps)} temps, "
                f"observed={observed}, forecast={forecast}"
            )

            return {
                'temps': target_temps,
                'observed': observed,
                'forecast': forecast,
                'source': 'NWS'
            }

        except Exception as e:
            logger.debug(f"NWS hourly forecast error: {e}")
            return None

    def _get_openmeteo_hourly_archive(
        self,
        lat: float,
        lon: float,
        target_date: str,
        timezone: str
    ) -> Optional[Dict]:
        """Fetch historical hourly data from Open-Meteo Archive API."""
        try:
            url = 'https://archive-api.open-meteo.com/v1/archive'
            params = {
                'latitude': lat,
                'longitude': lon,
                'start_date': target_date,
                'end_date': target_date,
                'hourly': 'temperature_2m',
                'temperature_unit': 'fahrenheit',
                'timezone': timezone
            }

            response = self.session.get(url, params=params, timeout=10)
            response.raise_for_status()
            data = response.json()

            hourly = data.get('hourly', {})
            temps = hourly.get('temperature_2m', [])

            if temps:
                # Filter out None values but track their positions
                valid_temps = [t for t in temps if t is not None]
                return {
                    'temps': valid_temps,
                    'observed': len(valid_temps),
                    'forecast': 0
                }

            return None

        except Exception as e:
            logger.debug(f"Open-Meteo archive hourly error: {e}")
            return None

    def _get_openmeteo_hourly_forecast(
        self,
        lat: float,
        lon: float,
        target_date: str,
        timezone: str
    ) -> Optional[Dict]:
        """Fetch forecast hourly data from Open-Meteo Forecast API."""
        try:
            url = 'https://api.open-meteo.com/v1/forecast'
            params = {
                'latitude': lat,
                'longitude': lon,
                'hourly': 'temperature_2m',
                'temperature_unit': 'fahrenheit',
                'timezone': timezone,
                'start_date': target_date,
                'end_date': target_date
            }

            response = self.session.get(url, params=params, timeout=10)
            response.raise_for_status()
            data = response.json()

            hourly = data.get('hourly', {})
            temps = hourly.get('temperature_2m', [])

            if temps:
                valid_temps = [t for t in temps if t is not None]
                return {
                    'temps': valid_temps,
                    'observed': 0,
                    'forecast': len(valid_temps)
                }

            return None

        except Exception as e:
            logger.debug(f"Open-Meteo forecast hourly error: {e}")
            return None

    def _get_openmeteo_hourly_combined(
        self,
        lat: float,
        lon: float,
        target_date: str,
        timezone: str
    ) -> Optional[Dict]:
        """
        For same-day markets: combine historical observations with forecast.

        Uses Open-Meteo's forecast API which includes recent observations
        along with forecasted temperatures for the rest of the day.
        """
        try:
            url = 'https://api.open-meteo.com/v1/forecast'
            params = {
                'latitude': lat,
                'longitude': lon,
                'hourly': 'temperature_2m',
                'temperature_unit': 'fahrenheit',
                'timezone': timezone,
                'past_hours': 24,  # Include past observations
                'forecast_hours': 48  # Include forecast
            }

            response = self.session.get(url, params=params, timeout=10)
            response.raise_for_status()
            data = response.json()

            hourly = data.get('hourly', {})
            times = hourly.get('time', [])
            temps = hourly.get('temperature_2m', [])

            if not times or not temps:
                return None

            # Filter to just the target date
            target_temps = []
            current_hour = datetime.now().hour
            observed_count = 0

            for i, time_str in enumerate(times):
                if target_date in time_str and temps[i] is not None:
                    target_temps.append(temps[i])
                    # Count hours that have already passed as observed
                    hour = int(time_str.split('T')[1].split(':')[0])
                    if hour <= current_hour:
                        observed_count += 1

            if target_temps:
                return {
                    'temps': target_temps,
                    'observed': observed_count,
                    'forecast': len(target_temps) - observed_count
                }

            return None

        except Exception as e:
            logger.debug(f"Open-Meteo combined hourly error: {e}")
            return None

    def get_running_extremes(
        self,
        city_code: str,
        lat: float,
        lon: float,
        target_date: str,
        timezone: str = 'America/New_York'
    ) -> Optional[Dict]:
        """
        Get running high/low so far today plus forecasted max/min for remaining hours.

        This is the key method for same-day trading - it tells you:
        1. What's the highest temp we've seen so far today?
        2. What's the forecasted max for the remaining hours?
        3. What's the expected 24-hour max (max of observed and forecasted)?

        Same logic applies for lows.

        Args:
            city_code: City code (NYC, CHI, etc.)
            lat: Latitude
            lon: Longitude
            target_date: Date in format 'YYYY-MM-DD'
            timezone: Timezone for the city

        Returns:
            Dict with:
                - observed_high: Highest temp observed so far
                - observed_low: Lowest temp observed so far
                - forecast_remaining_high: Forecasted high for remaining hours
                - forecast_remaining_low: Forecasted low for remaining hours
                - expected_24h_high: Max of observed and forecasted high
                - expected_24h_low: Min of observed and forecasted low
                - hours_observed: Number of hours with observations
                - hours_remaining: Number of hours left in day
        """
        hourly_data = self.get_hourly_forecast(
            city_code, lat, lon, target_date, timezone
        )

        if not hourly_data or not hourly_data.get('hourly_temps'):
            return None

        temps = hourly_data['hourly_temps']
        observed_hours = hourly_data['observed_hours']

        if observed_hours == 0:
            # No observations yet - return forecast only
            return {
                'observed_high': None,
                'observed_low': None,
                'forecast_remaining_high': max(temps),
                'forecast_remaining_low': min(temps),
                'expected_24h_high': max(temps),
                'expected_24h_low': min(temps),
                'hours_observed': 0,
                'hours_remaining': len(temps)
            }

        # Split into observed vs remaining
        observed_temps = temps[:observed_hours]
        remaining_temps = temps[observed_hours:] if observed_hours < len(temps) else []

        observed_high = max(observed_temps)
        observed_low = min(observed_temps)

        if remaining_temps:
            forecast_remaining_high = max(remaining_temps)
            forecast_remaining_low = min(remaining_temps)
            expected_24h_high = max(observed_high, forecast_remaining_high)
            expected_24h_low = min(observed_low, forecast_remaining_low)
        else:
            # Day is complete
            forecast_remaining_high = None
            forecast_remaining_low = None
            expected_24h_high = observed_high
            expected_24h_low = observed_low

        return {
            'observed_high': observed_high,
            'observed_low': observed_low,
            'forecast_remaining_high': forecast_remaining_high,
            'forecast_remaining_low': forecast_remaining_low,
            'expected_24h_high': expected_24h_high,
            'expected_24h_low': expected_24h_low,
            'hours_observed': observed_hours,
            'hours_remaining': len(remaining_temps),
            'all_temps': temps
        }

    def analyze_temperature_trajectory(
        self,
        city_code: str,
        lat: float,
        lon: float,
        target_date: str,
        temp_type: str = 'high',
        timezone: str = 'America/New_York'
    ) -> Optional[Dict]:
        """
        Analyze temperature trajectory for same-day markets.

        Compare observed temps vs forecast at each hour to detect systematic
        deviations. If running 3°F hot at noon, expect to stay hot.

        This is crucial for same-day trading - if actual temps are consistently
        deviating from forecast, we should adjust our expectations accordingly.

        Args:
            city_code: City code (NYC, CHI, etc.)
            lat: Latitude
            lon: Longitude
            target_date: Target date (YYYY-MM-DD)
            temp_type: 'high' or 'low' (which extreme we're tracking)
            timezone: Timezone for the location

        Returns:
            Dict with:
                - trajectory_trend: 'hot', 'cold', 'on_track'
                - deviation_from_forecast: Average deviation in °F
                - projected_extreme: Adjusted projection based on trajectory
                - projection_confidence: 0.5 to 0.95 based on hours observed
                - hourly_deviations: List of (hour, observed, forecast, deviation)
        """
        # Parse target date
        try:
            target_dt = datetime.strptime(target_date, '%Y-%m-%d')
        except ValueError:
            logger.error(f"Invalid date format: {target_date}")
            return None

        # Check if this is today
        today = datetime.now().date()
        if target_dt.date() != today:
            logger.debug(f"Trajectory analysis only for same-day markets, {target_date} is not today")
            return None

        # Get running extremes (which includes hourly data)
        running = self.get_running_extremes(city_code, lat, lon, target_date, timezone)
        if not running or not running.get('all_temps'):
            return None

        hours_observed = running.get('hours_observed', 0)
        if hours_observed < 4:
            logger.debug(f"Insufficient observations for trajectory analysis: {hours_observed}h < 4h required")
            return None

        all_temps = running['all_temps']

        # Get the original forecast for comparison using NWS hourly data
        # NWS is our primary source since Kalshi uses it for settlement
        forecast_data = self._get_nws_hourly_forecast(lat, lon, target_date, is_today=True)
        if not forecast_data or not forecast_data.get('temps'):
            # Fallback to Open-Meteo if NWS fails
            forecast_data = self._get_openmeteo_hourly_forecast(lat, lon, target_date, timezone)
            if not forecast_data or not forecast_data.get('temps'):
                return None

        forecast_temps = forecast_data['temps']

        # Calculate hourly deviations for observed hours
        hourly_deviations = []
        deviations = []

        for hour in range(min(hours_observed, len(all_temps), len(forecast_temps))):
            observed = all_temps[hour]
            forecasted = forecast_temps[hour]

            if observed is not None and forecasted is not None:
                deviation = observed - forecasted
                deviations.append(deviation)
                hourly_deviations.append({
                    'hour': hour,
                    'observed': observed,
                    'forecast': forecasted,
                    'deviation': deviation
                })

        if not deviations:
            return None

        # Calculate trajectory metrics
        avg_deviation = statistics.mean(deviations)
        recent_deviations = deviations[-4:] if len(deviations) >= 4 else deviations
        recent_avg_deviation = statistics.mean(recent_deviations)

        # Determine trend
        if recent_avg_deviation > 2.0:
            trajectory_trend = 'hot'
        elif recent_avg_deviation < -2.0:
            trajectory_trend = 'cold'
        else:
            trajectory_trend = 'on_track'

        # Project the extreme based on trajectory
        hours_remaining = running.get('hours_remaining', 0)
        original_extreme = running.get('expected_24h_high' if temp_type == 'high' else 'expected_24h_low')

        if original_extreme is None:
            return None

        # Adjust projection based on consistent deviation
        # If we've been running 3°F hot, add that to the forecast
        projected_extreme = original_extreme + recent_avg_deviation

        # Calculate confidence based on hours observed
        # More hours = more confident in the trajectory
        # Formula: 0.5 base + (hours_observed / 24) * 0.45, capped at 0.95
        projection_confidence = min(0.95, 0.5 + (hours_observed / 24) * 0.45)

        # If trajectory is very consistent (low variance), boost confidence
        if len(deviations) > 3:
            deviation_std = statistics.stdev(deviations)
            if deviation_std < 1.5:  # Very consistent trajectory
                projection_confidence = min(0.95, projection_confidence + 0.1)

        result = {
            'city': city_code,
            'target_date': target_date,
            'temp_type': temp_type,
            'trajectory_trend': trajectory_trend,
            'deviation_from_forecast': round(avg_deviation, 1),
            'recent_deviation': round(recent_avg_deviation, 1),
            'original_forecast': round(original_extreme, 1),
            'projected_extreme': round(projected_extreme, 1),
            'projection_confidence': round(projection_confidence, 2),
            'hours_observed': hours_observed,
            'hours_remaining': hours_remaining,
            'hourly_deviations': hourly_deviations
        }

        logger.info(
            f"TRAJECTORY {city_code} {temp_type}: {trajectory_trend.upper()} "
            f"(avg {avg_deviation:+.1f}°F, recent {recent_avg_deviation:+.1f}°F). "
            f"Original={original_extreme:.0f}°F → Projected={projected_extreme:.0f}°F "
            f"(confidence={projection_confidence:.0%}, {hours_observed}h observed)"
        )

        return result

    def get_enhanced_running_extremes(
        self,
        city_code: str,
        lat: float,
        lon: float,
        target_date: str,
        temp_type: str = 'high',
        timezone: str = 'America/New_York'
    ) -> Optional[Dict]:
        """
        Enhanced running extremes with HRRR 15-min projection.

        Combines observed data with high-resolution HRRR forecast for
        remaining hours. This provides the most accurate same-day projection.

        Args:
            city_code: City code
            lat: Latitude
            lon: Longitude
            target_date: Target date (YYYY-MM-DD)
            temp_type: 'high' or 'low'
            timezone: Timezone

        Returns:
            Enhanced running extremes with HRRR projection
        """
        # Get base running extremes
        base = self.get_running_extremes(city_code, lat, lon, target_date, timezone)
        if not base:
            return None

        hours_observed = base.get('hours_observed', 0)
        hours_remaining = base.get('hours_remaining', 0)

        # If day is mostly done, no need for enhanced projection
        if hours_remaining < 4:
            return base

        # Try to get HRRR subhourly data for enhanced projection
        hrrr_data = self._get_hrrr_subhourly(lat, lon, hours_ahead=min(hours_remaining, 18), timezone=timezone)

        if hrrr_data:
            hrrr_temps = hrrr_data.get('temps', [])
            if hrrr_temps:
                # Update the forecast remaining values with HRRR
                if temp_type == 'high':
                    hrrr_remaining_high = max(hrrr_temps)
                    base['hrrr_remaining_high'] = hrrr_remaining_high
                    # Update expected 24h high if HRRR predicts higher
                    observed_high = base.get('observed_high', 0) or 0
                    base['hrrr_expected_24h_high'] = max(observed_high, hrrr_remaining_high)
                else:
                    hrrr_remaining_low = min(hrrr_temps)
                    base['hrrr_remaining_low'] = hrrr_remaining_low
                    # Update expected 24h low if HRRR predicts lower
                    observed_low = base.get('observed_low', 100) or 100
                    base['hrrr_expected_24h_low'] = min(observed_low, hrrr_remaining_low)

                base['hrrr_data'] = hrrr_data
                base['hrrr_resolution'] = '15min'

                logger.info(
                    f"ENHANCED {city_code} {temp_type}: Added HRRR 15-min projection. "
                    f"HRRR remaining {'high' if temp_type == 'high' else 'low'}="
                    f"{hrrr_remaining_high if temp_type == 'high' else hrrr_remaining_low:.1f}°F"
                )

        # Get trajectory analysis
        trajectory = self.analyze_temperature_trajectory(
            city_code, lat, lon, target_date, temp_type, timezone
        )
        if trajectory:
            base['trajectory'] = trajectory

        return base

    def get_ensemble_probability(
        self,
        city_code: str,
        lat: float,
        lon: float,
        target_date: str,
        threshold: float,
        temp_type: str = 'high',
        direction: str = 'above',
        timezone: str = 'America/New_York'
    ) -> Optional[Dict]:
        """
        Calculate probability using GEFS ensemble model runs.

        Instead of assuming a normal distribution with fixed std_dev, this uses
        actual ensemble member forecasts to compute the probability directly.

        Open-Meteo provides access to multiple ensemble models:
        - GFS Ensemble (GEFS) - 31 members
        - ECMWF IFS - 51 members (if available)
        - Icon Ensemble - 40 members

        Args:
            city_code: City code (NYC, CHI, etc.)
            lat: Latitude
            lon: Longitude
            target_date: Date in format 'YYYY-MM-DD' or '26JAN15'
            threshold: Temperature threshold to calculate probability for
            temp_type: 'high' or 'low' (which daily extreme)
            direction: 'above' (temp > threshold) or 'below' (temp < threshold)
            timezone: Timezone for the location

        Returns:
            Dict with:
                - probability: Ensemble-based probability (0.0-1.0)
                - num_members: Total ensemble members used
                - members_above: Count of members predicting above threshold
                - members_below: Count below threshold
                - member_temps: List of all member forecasts
                - mean_temp: Mean of ensemble members
                - std_dev: Standard deviation of ensemble members
                - confidence: Confidence level based on ensemble spread
        """
        from kalshi_trading_mcp.config import config
        if not config.WEATHER_USE_ENSEMBLE:
            return None

        # Parse target date
        try:
            if len(target_date) == 7:  # Format: 26JAN15
                target_dt = datetime.strptime(target_date, '%y%b%d')
            else:
                target_dt = datetime.strptime(target_date, '%Y-%m-%d')
        except ValueError:
            logger.error(f"Invalid date format: {target_date}")
            return None

        target_date_str = target_dt.strftime('%Y-%m-%d')

        # Check cache
        cache_key = f"ensemble_{city_code}_{target_date_str}_{temp_type}_{threshold}_{direction}"
        if cache_key in self.cache:
            cached_data, cached_time = self.cache[cache_key]
            if (datetime.now() - cached_time).total_seconds() < self.cache_ttl:
                return cached_data

        # Fetch ensemble data from Open-Meteo
        member_temps = self._get_gefs_ensemble(lat, lon, target_date_str, temp_type, timezone)

        if not member_temps or len(member_temps) < 5:
            logger.warning(f"Insufficient ensemble data for {city_code} on {target_date_str}")
            return None

        # Calculate probability
        num_members = len(member_temps)

        if direction == 'above':
            members_above = sum(1 for t in member_temps if t > threshold)
            members_below = num_members - members_above
            raw_probability = members_above / num_members
        else:  # below
            members_below = sum(1 for t in member_temps if t < threshold)
            members_above = num_members - members_below
            raw_probability = members_below / num_members

        # Calculate statistics
        mean_temp = statistics.mean(member_temps)
        std_dev = statistics.stdev(member_temps) if len(member_temps) > 1 else 0.0

        # Confidence based on ensemble spread (tighter = more confident)
        # Low std_dev = high confidence, high std_dev = low confidence
        confidence = max(0.0, 1.0 - (std_dev / 10.0))  # Normalize: 10°F spread = 0 confidence

        # =====================================================================
        # THRESHOLD PROBABILITY SMOOTHING (Feb 2, 2026)
        # Problem: When 31/31 or 0/31 members cross threshold, we get 100% or 0%
        # probability. This creates artificially inflated edge when threshold is
        # close to the mean (within 1-2 std devs).
        #
        # Solution: Blend with CDF-based probability when at extremes (0% or 100%)
        # and threshold is relatively close to mean.
        # =====================================================================
        distance_from_mean = abs(threshold - mean_temp)

        # Calculate CDF-based probability for comparison
        if std_dev > 0:
            import math
            z_score = (threshold - mean_temp) / std_dev
            cdf_below = 0.5 * (1 + math.erf(z_score / math.sqrt(2)))
            cdf_probability = (1 - cdf_below) if direction == 'above' else cdf_below
        else:
            cdf_probability = raw_probability

        # Apply smoothing when at extremes and threshold is within reasonable range
        if raw_probability in (0.0, 1.0) and distance_from_mean <= std_dev * 2.5:
            # Blend: 70% raw, 30% CDF to avoid artificial certainty
            probability = (raw_probability * 0.7) + (cdf_probability * 0.3)
            logger.debug(
                f"Threshold smoothing applied: raw={raw_probability:.1%}, cdf={cdf_probability:.1%}, "
                f"blended={probability:.1%} (distance={distance_from_mean:.1f}°F, std={std_dev:.1f}°F)"
            )
        else:
            probability = raw_probability

        result = {
            'city': city_code,
            'target_date': target_date_str,
            'threshold': threshold,
            'temp_type': temp_type,
            'direction': direction,
            'probability': probability,
            'num_members': num_members,
            'members_above': members_above,
            'members_below': members_below,
            'member_temps': member_temps,
            'mean_temp': mean_temp,
            'std_dev': std_dev,
            'confidence': confidence
        }

        # Cache the result
        self.cache[cache_key] = (result, datetime.now())

        logger.info(
            f"ENSEMBLE {city_code} {target_date_str}: P({temp_type}{'>' if direction == 'above' else '<'}{threshold}°F) = "
            f"{probability:.1%} ({members_above if direction == 'above' else members_below}/{num_members} members), "
            f"mean={mean_temp:.1f}°F, std={std_dev:.1f}°F"
        )

        return result

    def get_ensemble_bucket_probability(
        self,
        city_code: str,
        lat: float,
        lon: float,
        target_date: str,
        bucket_floor: float,
        temp_type: str = 'high',
        timezone: str = 'America/New_York'
    ) -> Optional[Dict]:
        """
        Calculate probability that temperature falls within a bucket range using ensemble.

        For bucket B56.5, calculates P(56 <= temp < 57) directly from ensemble members.
        This is more accurate than using normal CDF with fixed std_dev.

        Jan 28, 2026: Added to replace fixed std_dev approach for bucket markets.

        Args:
            city_code: City code (NYC, CHI, etc.)
            lat: Latitude
            lon: Longitude
            target_date: Date in format 'YYYY-MM-DD' or '26JAN15'
            bucket_floor: Lower bound of bucket (e.g., 56 for B56.5)
            temp_type: 'high' or 'low'
            timezone: Timezone for the location

        Returns:
            Dict with probability, num_members, members_in_bucket, etc.
        """
        from kalshi_trading_mcp.config import config
        if not config.WEATHER_USE_ENSEMBLE:
            return None

        # Parse target date
        try:
            if len(target_date) == 7:  # Format: 26JAN15
                target_dt = datetime.strptime(target_date, '%y%b%d')
            else:
                target_dt = datetime.strptime(target_date, '%Y-%m-%d')
        except ValueError:
            logger.error(f"Invalid date format: {target_date}")
            return None

        target_date_str = target_dt.strftime('%Y-%m-%d')
        bucket_ceil = bucket_floor + 1

        # Check cache
        cache_key = f"ensemble_bucket_{city_code}_{target_date_str}_{temp_type}_{bucket_floor}"
        if cache_key in self.cache:
            cached_data, cached_time = self.cache[cache_key]
            if (datetime.now() - cached_time).total_seconds() < self.cache_ttl:
                return cached_data

        # Fetch ensemble data
        member_temps = self._get_gefs_ensemble(lat, lon, target_date_str, temp_type, timezone)

        if not member_temps or len(member_temps) < 5:
            logger.debug(f"Insufficient ensemble data for bucket probability")
            return None

        # Calculate bucket probability: P(floor <= temp < ceil)
        num_members = len(member_temps)
        members_in_bucket = sum(1 for t in member_temps if bucket_floor <= t < bucket_ceil)
        raw_probability = members_in_bucket / num_members

        # Calculate statistics
        mean_temp = statistics.mean(member_temps)
        std_dev = statistics.stdev(member_temps) if len(member_temps) > 1 else 0.0
        confidence = max(0.0, 1.0 - (std_dev / 10.0))

        # =====================================================================
        # BUCKET-SPECIFIC PROBABILITY ADJUSTMENT (Feb 2, 2026)
        # Problem: With 31 members and 1°F buckets, often get 0/31 in bucket
        # even when bucket is only 2-3°F from mean. This causes:
        # - 0% raw probability -> 3% floor applied -> artificially high NO edge
        # - No distinction between "bucket 2°F away" vs "bucket 10°F away"
        #
        # Solution: Use smoothed probability that blends:
        # 1. Raw member count (good when members land in bucket)
        # 2. Normal CDF-based probability (good when few/no members in bucket)
        #
        # The blend weights more toward CDF when:
        # - Few members in bucket (discretization problem)
        # - Bucket is close to mean (should have non-trivial probability)
        # =====================================================================
        bucket_center = bucket_floor + 0.5
        distance_from_mean = abs(bucket_center - mean_temp)

        # Calculate CDF-based probability: P(floor <= temp < ceil) using normal distribution
        if std_dev > 0:
            import math
            z_low = (bucket_floor - mean_temp) / std_dev
            z_high = (bucket_ceil - mean_temp) / std_dev
            cdf_low = 0.5 * (1 + math.erf(z_low / math.sqrt(2)))
            cdf_high = 0.5 * (1 + math.erf(z_high / math.sqrt(2)))
            cdf_probability = cdf_high - cdf_low
        else:
            cdf_probability = 1.0 if bucket_floor <= mean_temp < bucket_ceil else 0.0

        # Blend raw and CDF probabilities based on member count and distance
        # - More CDF weight when few members in bucket and bucket is close to mean
        # - More raw weight when many members land in bucket (clear signal)
        if members_in_bucket <= 2 and distance_from_mean <= std_dev * 2:
            # Discretization problem: bucket is within 2 std devs but few/no members
            # Weight CDF more heavily
            cdf_weight = 0.7 if members_in_bucket == 0 else 0.5
            raw_weight = 1.0 - cdf_weight
            probability = (raw_probability * raw_weight) + (cdf_probability * cdf_weight)
            logger.debug(
                f"Bucket smoothing applied: raw={raw_probability:.1%}, cdf={cdf_probability:.1%}, "
                f"blended={probability:.1%} (distance={distance_from_mean:.1f}°F, std={std_dev:.1f}°F)"
            )
        else:
            # Enough members or bucket far from mean - trust raw count
            probability = raw_probability

        result = {
            'city': city_code,
            'target_date': target_date_str,
            'bucket_floor': bucket_floor,
            'bucket_ceil': bucket_ceil,
            'temp_type': temp_type,
            'probability': probability,
            'num_members': num_members,
            'members_in_bucket': members_in_bucket,
            'member_temps': member_temps,
            'mean_temp': mean_temp,
            'std_dev': std_dev,
            'confidence': confidence
        }

        # Cache the result
        self.cache[cache_key] = (result, datetime.now())

        logger.info(
            f"ENSEMBLE BUCKET {city_code} {target_date_str}: P({bucket_floor}°F <= {temp_type} < {bucket_ceil}°F) = "
            f"{probability:.1%} ({members_in_bucket}/{num_members} members), "
            f"mean={mean_temp:.1f}°F, std={std_dev:.1f}°F"
        )

        return result

    def _get_gefs_ensemble(
        self,
        lat: float,
        lon: float,
        target_date: str,
        temp_type: str,
        timezone: str
    ) -> Optional[List[float]]:
        """
        Fetch GEFS ensemble forecasts from Open-Meteo.

        Returns a list of temperature forecasts, one for each ensemble member.
        """
        try:
            # Open-Meteo ensemble endpoint
            url = 'https://ensemble-api.open-meteo.com/v1/ensemble'

            # Request all ensemble members
            if temp_type == 'high':
                variable = 'temperature_2m_max'
            else:
                variable = 'temperature_2m_min'

            params = {
                'latitude': lat,
                'longitude': lon,
                'daily': variable,
                'temperature_unit': 'fahrenheit',
                'timezone': timezone,
                'start_date': target_date,
                'end_date': target_date,
                'models': 'gfs_seamless'  # GFS ensemble (31 members)
            }

            response = self.session.get(url, params=params, timeout=15)
            response.raise_for_status()
            data = response.json()

            # Extract temperatures from all ensemble members
            daily = data.get('daily', {})

            # Open-Meteo returns ensemble members in individual keys:
            # temperature_2m_max_member01, temperature_2m_max_member02, etc.
            # The base key (temperature_2m_max) contains only the ensemble mean
            member_temps = []
            for i in range(1, 51):  # Up to 50 members (GEFS has 31, ECMWF has 51)
                member_key = f'{variable}_member{i:02d}'
                if member_key in daily and daily[member_key]:
                    # Each member value is a list with one entry per day
                    val = daily[member_key][0] if isinstance(daily[member_key], list) else daily[member_key]
                    if val is not None:
                        member_temps.append(val)

            if member_temps:
                logger.debug(f"GEFS ensemble: {len(member_temps)} members, range {min(member_temps):.1f}-{max(member_temps):.1f}°F")
                return member_temps

            # Fallback: try the base variable key (old format, unlikely to work)
            temps = daily.get(variable, [])
            if temps and isinstance(temps, list) and len(temps) > 1:
                member_temps = [t for t in temps if t is not None]
                if member_temps:
                    logger.debug(f"GEFS ensemble (fallback): {len(member_temps)} members")
                    return member_temps

            return None

        except Exception as e:
            logger.debug(f"GEFS ensemble fetch error: {e}")
            # Try fallback to hourly ensemble data
            return self._get_gefs_ensemble_hourly(lat, lon, target_date, temp_type, timezone)

    def _get_gefs_ensemble_hourly(
        self,
        lat: float,
        lon: float,
        target_date: str,
        temp_type: str,
        timezone: str
    ) -> Optional[List[float]]:
        """
        Fallback: Get ensemble data from hourly forecasts and calculate daily high/low.
        """
        try:
            url = 'https://ensemble-api.open-meteo.com/v1/ensemble'

            params = {
                'latitude': lat,
                'longitude': lon,
                'hourly': 'temperature_2m',
                'temperature_unit': 'fahrenheit',
                'timezone': timezone,
                'start_date': target_date,
                'end_date': target_date,
                'models': 'gfs_seamless'
            }

            response = self.session.get(url, params=params, timeout=15)
            response.raise_for_status()
            data = response.json()

            # Hourly data contains 24 hours x N members
            hourly = data.get('hourly', {})
            temps_by_time = hourly.get('temperature_2m', [])

            if not temps_by_time:
                return None

            # temps_by_time is organized by member, then by hour
            # Calculate high/low for each member
            member_extremes = []

            # Check if it's organized as [member][hour] or [hour][member]
            if isinstance(temps_by_time[0], list):
                # Organized as [member][hour]
                for member_hourly in temps_by_time:
                    valid_temps = [t for t in member_hourly if t is not None]
                    if valid_temps:
                        if temp_type == 'high':
                            member_extremes.append(max(valid_temps))
                        else:
                            member_extremes.append(min(valid_temps))
            else:
                # Might be a single member or flat structure
                # Just return None and let caller handle it
                return None

            if member_extremes:
                logger.debug(f"GEFS hourly ensemble: {len(member_extremes)} members computed")
                return member_extremes

            return None

        except Exception as e:
            logger.debug(f"GEFS hourly ensemble fetch error: {e}")
            return None

    def get_model_divergence(
        self,
        city_code: str,
        lat: float,
        lon: float,
        target_date: str,
        temp_type: str = 'high'
    ) -> Dict:
        """
        Compare forecasts from multiple models and detect divergence.

        When models disagree significantly, the market may be following the wrong model.
        This creates potential edge opportunities or warns of high uncertainty.

        Args:
            city_code: City code (NYC, CHI, etc.)
            lat: Latitude
            lon: Longitude
            target_date: Date in format 'YYYY-MM-DD' or '26JAN15'
            temp_type: 'high' or 'low'

        Returns:
            Dict with:
                - nws_temp: NWS forecast temperature
                - openmeteo_temp: Open-Meteo forecast temperature
                - divergence: Absolute difference between primary models
                - max_divergence: Max spread across all available models
                - is_high_divergence: True if divergence exceeds threshold
                - recommendation: 'skip', 'caution', or 'proceed'
                - all_forecasts: Dict of all model forecasts
        """
        from kalshi_trading_mcp.config import config
        divergence_threshold = getattr(config, 'WEATHER_MODEL_DIVERGENCE_THRESHOLD', 3.0)

        # Parse target date
        try:
            if len(target_date) == 7:  # Format: 26JAN15
                target_dt = datetime.strptime(target_date, '%y%b%d')
            else:
                target_dt = datetime.strptime(target_date, '%Y-%m-%d')
        except ValueError:
            logger.error(f"Invalid date format: {target_date}")
            return {
                'divergence': 0.0,
                'is_high_divergence': False,
                'recommendation': 'proceed',
                'all_forecasts': {}
            }

        forecasts = {}

        # Get NWS forecast
        nws_data = self._get_nws_forecast(lat, lon, target_dt)
        if nws_data:
            nws_temp = nws_data.get(temp_type)
            if nws_temp is not None:
                forecasts['nws'] = nws_temp

        # Get Open-Meteo forecast
        openmeteo_data = self._get_openmeteo_forecast(lat, lon, target_dt)
        if openmeteo_data:
            openmeteo_temp = openmeteo_data.get(temp_type)
            if openmeteo_temp is not None:
                forecasts['openmeteo'] = openmeteo_temp

        # Get OpenWeather forecast if available
        if self.openweather_key:
            openweather_data = self._get_openweather_forecast(lat, lon, target_dt)
            if openweather_data:
                openweather_temp = openweather_data.get(temp_type)
                if openweather_temp is not None:
                    forecasts['openweather'] = openweather_temp

        # Get WeatherAPI forecast if available
        if self.weatherapi_key:
            weatherapi_data = self._get_weatherapi_forecast(lat, lon, target_dt)
            if weatherapi_data:
                weatherapi_temp = weatherapi_data.get(temp_type)
                if weatherapi_temp is not None:
                    forecasts['weatherapi'] = weatherapi_temp

        # Calculate divergence
        if len(forecasts) < 2:
            return {
                'city': city_code,
                'target_date': target_date,
                'temp_type': temp_type,
                'nws_temp': forecasts.get('nws'),
                'openmeteo_temp': forecasts.get('openmeteo'),
                'divergence': 0.0,
                'max_divergence': 0.0,
                'is_high_divergence': False,
                'recommendation': 'proceed',
                'all_forecasts': forecasts
            }

        temps = list(forecasts.values())
        max_divergence = max(temps) - min(temps)

        # Primary divergence is NWS vs Open-Meteo (most common case)
        nws_temp = forecasts.get('nws')
        openmeteo_temp = forecasts.get('openmeteo')

        if nws_temp is not None and openmeteo_temp is not None:
            primary_divergence = abs(nws_temp - openmeteo_temp)
        else:
            primary_divergence = max_divergence

        is_high_divergence = max_divergence >= divergence_threshold

        # Determine recommendation
        skip_high_divergence = getattr(config, 'WEATHER_SKIP_HIGH_DIVERGENCE', False)
        if is_high_divergence:
            if skip_high_divergence:
                recommendation = 'skip'
            else:
                recommendation = 'caution'
            logger.warning(
                f"MODEL DIVERGENCE DETECTED: {city_code} {target_date} {temp_type} - "
                f"NWS: {nws_temp}°F, Open-Meteo: {openmeteo_temp}°F, "
                f"Max spread: {max_divergence:.1f}°F"
            )
        else:
            recommendation = 'proceed'

        return {
            'city': city_code,
            'target_date': target_date,
            'temp_type': temp_type,
            'nws_temp': nws_temp,
            'openmeteo_temp': openmeteo_temp,
            'divergence': primary_divergence,
            'max_divergence': max_divergence,
            'is_high_divergence': is_high_divergence,
            'recommendation': recommendation,
            'all_forecasts': forecasts
        }

    def get_tail_support(
        self,
        city_code: str,
        lat: float,
        lon: float,
        target_date: str,
        threshold: float,
        temp_type: str = 'high',
        direction: str = 'above',
        timezone: str = 'America/New_York'
    ) -> Optional[Dict]:
        """
        Count ensemble members predicting the extreme (tail) outcome.

        KEY INSIGHT FOR LONGSHOTS: High ensemble spread = OPPORTUNITY, not uncertainty!

        For a "HIGH > 85°F" market priced at 8¢ (8% implied probability):
        - If 5 of 31 ensemble members predict > 85°F
        - That's 16% probability vs 8% market implied = 8% edge
        - The spread across members indicates some models see this as likely

        This is the core signal for longshot YES betting. Traditional systems penalize
        high spread as "uncertainty", but for tail events, some members predicting
        the extreme outcome is the signal we want.

        Args:
            city_code: City code (NYC, CHI, etc.)
            lat: Latitude
            lon: Longitude
            target_date: Date in format 'YYYY-MM-DD' or '26JAN15'
            threshold: Temperature threshold
            temp_type: 'high' or 'low'
            direction: 'above' (temp > threshold) or 'below' (temp < threshold)
            timezone: Timezone for the location

        Returns:
            Dict with:
                - members_supporting: Count predicting YES outcome
                - total_members: Total ensemble members
                - tail_probability: members_supporting / total_members
                - spread: Max - min across members (°F)
                - is_high_spread: True if spread > threshold (opportunity indicator)
                - mean_temp: Mean of all members
                - min_temp: Minimum across members
                - max_temp: Maximum across members
                - member_temps: Full list of member forecasts
        """
        # Parse target date
        try:
            if len(target_date) == 7:  # Format: 26JAN15
                target_dt = datetime.strptime(target_date, '%y%b%d')
            else:
                target_dt = datetime.strptime(target_date, '%Y-%m-%d')
        except ValueError:
            logger.error(f"Invalid date format: {target_date}")
            return None

        target_date_str = target_dt.strftime('%Y-%m-%d')

        # Check cache
        cache_key = f"tail_{city_code}_{target_date_str}_{threshold}_{temp_type}_{direction}"
        if cache_key in self.cache:
            cached_data, cached_time = self.cache[cache_key]
            if (datetime.now() - cached_time).total_seconds() < self.cache_ttl:
                return cached_data

        # Fetch ensemble member temperatures
        member_temps = self._get_gefs_ensemble(lat, lon, target_date_str, temp_type, timezone)

        if not member_temps or len(member_temps) < 3:
            logger.warning(f"Insufficient ensemble data for tail support: {city_code} {target_date_str}")
            return None

        # Count members predicting the tail outcome
        total_members = len(member_temps)

        if direction == 'above':
            members_supporting = sum(1 for t in member_temps if t > threshold)
        else:  # below
            members_supporting = sum(1 for t in member_temps if t < threshold)

        # Calculate statistics
        mean_temp = statistics.mean(member_temps)
        min_temp = min(member_temps)
        max_temp = max(member_temps)
        spread = max_temp - min_temp
        std_dev = statistics.stdev(member_temps) if len(member_temps) > 1 else 0.0

        # Tail probability = fraction of members predicting the outcome
        tail_probability = members_supporting / total_members

        # Get minimum spread threshold from config (default 4°F)
        from kalshi_trading_mcp.config import config
        min_spread = getattr(config, 'LONGSHOT_MIN_ENSEMBLE_SPREAD', 4.0)
        is_high_spread = spread >= min_spread

        result = {
            'city': city_code,
            'target_date': target_date_str,
            'threshold': threshold,
            'temp_type': temp_type,
            'direction': direction,
            'members_supporting': members_supporting,
            'total_members': total_members,
            'tail_probability': tail_probability,
            'spread': spread,
            'is_high_spread': is_high_spread,
            'mean_temp': mean_temp,
            'min_temp': min_temp,
            'max_temp': max_temp,
            'std_dev': std_dev,
            'member_temps': member_temps
        }

        # Cache result
        self.cache[cache_key] = (result, datetime.now())

        # Log the tail support finding
        logger.info(
            f"TAIL SUPPORT {city_code} {target_date_str}: "
            f"P({temp_type}{'>' if direction == 'above' else '<'}{threshold}°F) = "
            f"{tail_probability:.1%} ({members_supporting}/{total_members} members), "
            f"spread={spread:.1f}°F {'🔥 HIGH SPREAD' if is_high_spread else ''}"
        )

        return result

    def get_forecast_with_confidence(
        self,
        city_code: str,
        lat: float,
        lon: float,
        target_date: str,
        temp_type: str = 'high',
        timezone: str = 'America/New_York'
    ) -> Optional[Dict]:
        """
        Get NWS forecast with ensemble-derived confidence intervals.

        Combines NWS point forecast (primary) with GFS/ECMWF ensemble spread
        to provide P10/P50/P90 percentiles and a confidence level.

        This is useful for understanding forecast uncertainty - when ensembles
        agree closely, confidence is high. When they diverge, confidence is low.

        Args:
            city_code: City code (NYC, CHI, etc.)
            lat: Latitude
            lon: Longitude
            target_date: Date in format 'YYYY-MM-DD' or '26JAN15'
            temp_type: 'high' or 'low'
            timezone: Timezone for the location

        Returns:
            Dict with:
                - nws_forecast: NWS point forecast (primary)
                - p10, p50, p90: Ensemble-derived percentiles
                - ensemble_mean: Mean of all ensemble members
                - ensemble_std: Standard deviation across members
                - confidence: 'high', 'medium', or 'low'
                - confidence_score: 0.0-1.0 numerical confidence
                - gfs_members: Number of GFS ensemble members
                - ecmwf_members: Number of ECMWF ensemble members
        """
        from kalshi_trading_mcp.config import config

        # Parse target date
        try:
            if len(target_date) == 7:  # Format: 26JAN15
                target_dt = datetime.strptime(target_date, '%y%b%d')
            else:
                target_dt = datetime.strptime(target_date, '%Y-%m-%d')
        except ValueError:
            logger.error(f"Invalid date format: {target_date}")
            return None

        target_date_str = target_dt.strftime('%Y-%m-%d')

        # Check cache
        cache_key = f"confidence_{city_code}_{target_date_str}_{temp_type}"
        if cache_key in self.cache:
            cached_data, cached_time = self.cache[cache_key]
            if (datetime.now() - cached_time).total_seconds() < self.cache_ttl:
                return cached_data

        # Get NWS forecast (primary source - Kalshi uses NWS for resolution)
        nws_data = self._get_nws_forecast(lat, lon, target_dt)
        nws_forecast = None
        if nws_data:
            nws_forecast = nws_data.get(temp_type)

        # Collect all ensemble members from GFS and ECMWF
        all_members = []
        gfs_count = 0
        ecmwf_count = 0

        # Get GFS ensemble (31 members)
        gfs_members = self._get_gefs_ensemble(lat, lon, target_date_str, temp_type, timezone)
        if gfs_members:
            all_members.extend(gfs_members)
            gfs_count = len(gfs_members)

        # Get ECMWF ensemble (51 members)
        if self.use_ecmwf:
            ecmwf_members = self._get_ecmwf_ensemble(lat, lon, target_dt, temp_type)
            if ecmwf_members:
                all_members.extend(ecmwf_members)
                ecmwf_count = len(ecmwf_members)

        if not all_members:
            logger.warning(f"No ensemble data for confidence calculation: {city_code} {target_date_str}")
            # Return with NWS only, unknown confidence
            if nws_forecast is not None:
                return {
                    'city': city_code,
                    'target_date': target_date_str,
                    'temp_type': temp_type,
                    'nws_forecast': nws_forecast,
                    'p10': None,
                    'p50': nws_forecast,
                    'p90': None,
                    'ensemble_mean': None,
                    'ensemble_std': None,
                    'confidence': 'unknown',
                    'confidence_score': 0.5,
                    'gfs_members': 0,
                    'ecmwf_members': 0
                }
            return None

        # Calculate percentiles from combined ensemble
        all_members.sort()
        n = len(all_members)

        # Percentile calculation
        p10_idx = int(0.10 * n)
        p50_idx = int(0.50 * n)
        p90_idx = int(0.90 * n)

        p10 = all_members[min(p10_idx, n - 1)]
        p50 = all_members[min(p50_idx, n - 1)]
        p90 = all_members[min(p90_idx, n - 1)]

        # Statistics
        ensemble_mean = statistics.mean(all_members)
        ensemble_std = statistics.stdev(all_members) if len(all_members) > 1 else 0.0

        # Determine confidence level based on spread
        high_std_threshold = getattr(config, 'WEATHER_ENSEMBLE_HIGH_CONFIDENCE_STD', 3.0)
        medium_std_threshold = getattr(config, 'WEATHER_ENSEMBLE_MEDIUM_CONFIDENCE_STD', 5.0)

        if ensemble_std <= high_std_threshold:
            confidence = 'high'
            confidence_score = 0.85 + 0.15 * (1 - ensemble_std / high_std_threshold)
        elif ensemble_std <= medium_std_threshold:
            confidence = 'medium'
            confidence_score = 0.60 + 0.25 * (1 - (ensemble_std - high_std_threshold) / (medium_std_threshold - high_std_threshold))
        else:
            confidence = 'low'
            confidence_score = max(0.30, 0.60 - 0.05 * (ensemble_std - medium_std_threshold))

        result = {
            'city': city_code,
            'target_date': target_date_str,
            'temp_type': temp_type,
            'nws_forecast': nws_forecast,
            'p10': round(p10, 1),
            'p50': round(p50, 1),
            'p90': round(p90, 1),
            'ensemble_mean': round(ensemble_mean, 1),
            'ensemble_std': round(ensemble_std, 1),
            'confidence': confidence,
            'confidence_score': round(confidence_score, 2),
            'gfs_members': gfs_count,
            'ecmwf_members': ecmwf_count,
            'total_members': n
        }

        # Cache the result
        self.cache[cache_key] = (result, datetime.now())

        logger.info(
            f"FORECAST CONFIDENCE {city_code} {temp_type} {target_date_str}: "
            f"NWS={nws_forecast}°F, P10/P50/P90={p10:.0f}/{p50:.0f}/{p90:.0f}°F, "
            f"std={ensemble_std:.1f}°F, confidence={confidence.upper()}"
        )

        return result

    def _get_tomorrowio_forecast(
        self,
        lat: float,
        lon: float,
        target_dt: datetime
    ) -> Optional[Dict]:
        """
        Get daily forecast from Tomorrow.io API.

        Tomorrow.io provides accurate short-term forecasts that can be used
        as a validation signal alongside NWS for longshot probability estimation.

        Args:
            lat: Latitude
            lon: Longitude
            target_dt: Target datetime for the forecast

        Returns:
            Dict with 'high' and 'low' temperatures, or None if unavailable
        """
        if not self.tomorrowio_key or not self.use_tomorrowio:
            return None

        try:
            url = 'https://api.tomorrow.io/v4/weather/forecast'
            params = {
                'location': f'{lat},{lon}',
                'apikey': self.tomorrowio_key,
                'timesteps': '1d',
                'units': 'imperial'
            }

            response = self.session.get(url, params=params, timeout=15)
            response.raise_for_status()
            data = response.json()

            # Parse daily timelines
            timelines = data.get('timelines', {})
            daily = timelines.get('daily', [])

            target_date_str = target_dt.strftime('%Y-%m-%d')

            for day in daily:
                # Tomorrow.io returns ISO format times
                day_time = day.get('time', '')
                if target_date_str in day_time:
                    values = day.get('values', {})
                    high = values.get('temperatureMax')
                    low = values.get('temperatureMin')

                    if high is not None and low is not None:
                        logger.debug(
                            f"Tomorrow.io forecast: High={high:.1f}°F, Low={low:.1f}°F "
                            f"for {target_date_str}"
                        )
                        return {
                            'high': round(high, 1),
                            'low': round(low, 1),
                            'source': 'Tomorrow.io'
                        }

            logger.debug(f"Tomorrow.io: No data for {target_date_str}")
            return None

        except Exception as e:
            logger.debug(f"Tomorrow.io forecast error: {e}")
            return None

    def _get_visual_crossing_forecast(
        self,
        lat: float,
        lon: float,
        target_dt: datetime
    ) -> Optional[Dict]:
        """
        Get daily forecast from Visual Crossing API via existing client.

        Args:
            lat: Latitude
            lon: Longitude
            target_dt: Target datetime for the forecast

        Returns:
            Dict with 'high' and 'low' temperatures, or None if unavailable
        """
        if not self.visual_crossing_key or not self.use_visual_crossing:
            return None

        try:
            # Visual Crossing integration (optional)
            raise ImportError("Visual Crossing client not bundled")
            client = get_visual_crossing_client()
            target_date_str = target_dt.strftime('%Y-%m-%d')
            result = client.get_forecast(lat, lon, target_date_str)
            if result and result.get('high') is not None and result.get('low') is not None:
                return {
                    'high': round(result['high'], 1),
                    'low': round(result['low'], 1),
                    'source': 'VisualCrossing'
                }
            return None
        except Exception as e:
            logger.debug(f"Visual Crossing forecast error: {e}")
            return None

    def _get_tomorrowio_hourly(
        self,
        lat: float,
        lon: float,
        target_date: str,
        timezone: str = 'America/New_York'
    ) -> Optional[Dict]:
        """
        Get hourly forecast from Tomorrow.io API.

        Provides hourly temperature data for more granular analysis.

        Args:
            lat: Latitude
            lon: Longitude
            target_date: Date in format 'YYYY-MM-DD'
            timezone: Timezone for the location

        Returns:
            Dict with hourly temps, high, low, and source, or None if unavailable
        """
        if not self.tomorrowio_key or not self.use_tomorrowio:
            return None

        try:
            url = 'https://api.tomorrow.io/v4/weather/forecast'
            params = {
                'location': f'{lat},{lon}',
                'apikey': self.tomorrowio_key,
                'timesteps': '1h',
                'units': 'imperial'
            }

            response = self.session.get(url, params=params, timeout=15)
            response.raise_for_status()
            data = response.json()

            # Parse hourly timelines
            timelines = data.get('timelines', {})
            hourly = timelines.get('hourly', [])

            # Filter to the target date
            target_temps = []
            for hour in hourly:
                hour_time = hour.get('time', '')
                if target_date in hour_time:
                    values = hour.get('values', {})
                    temp = values.get('temperature')
                    if temp is not None:
                        target_temps.append(temp)

            if target_temps:
                return {
                    'temps': target_temps,
                    'high': max(target_temps),
                    'low': min(target_temps),
                    'source': 'Tomorrow.io'
                }

            return None

        except Exception as e:
            logger.debug(f"Tomorrow.io hourly error: {e}")
            return None

    def get_tomorrowio_probability(
        self,
        city_code: str,
        lat: float,
        lon: float,
        target_date: str,
        threshold: float,
        temp_type: str = 'high',
        direction: str = 'above',
        std_dev: Optional[float] = None
    ) -> Optional[Dict]:
        """
        Calculate probability using Tomorrow.io forecast with normal CDF.

        This provides an alternative probability estimate to compare/combine
        with the NWS ensemble-based probability.

        Args:
            city_code: City code (NYC, CHI, etc.)
            lat: Latitude
            lon: Longitude
            target_date: Date in format 'YYYY-MM-DD'
            threshold: Temperature threshold
            temp_type: 'high' or 'low'
            direction: 'above' or 'below'
            std_dev: Standard deviation to use (None = use city-specific)

        Returns:
            Dict with probability and forecast data, or None if unavailable
        """
        import math
        from kalshi_trading_mcp.config import config

        def normal_cdf(x: float) -> float:
            """Standard normal CDF using math.erf."""
            return 0.5 * (1 + math.erf(x / math.sqrt(2)))

        # Parse target date
        try:
            if len(target_date) == 7:  # Format: 26JAN15
                target_dt = datetime.strptime(target_date, '%y%b%d')
            else:
                target_dt = datetime.strptime(target_date, '%Y-%m-%d')
        except ValueError:
            logger.error(f"Invalid date format: {target_date}")
            return None

        # Get Tomorrow.io forecast
        tio_data = self._get_tomorrowio_forecast(lat, lon, target_dt)
        if not tio_data:
            return None

        forecast_temp = tio_data.get(temp_type)
        if forecast_temp is None:
            return None

        # Determine std_dev to use
        if std_dev is not None:
            effective_std_dev = std_dev
        elif getattr(config, 'LONGSHOT_USE_FIXED_STD_DEV', False):
            effective_std_dev = getattr(config, 'LONGSHOT_FIXED_STD_DEV', 3.5)
        else:
            effective_std_dev = config.CITY_STD_DEV.get(city_code, 4.0)

        # Calculate probability using normal CDF
        # P(temp > threshold) = 1 - CDF(threshold)
        # P(temp < threshold) = CDF(threshold)
        z_score = (threshold - forecast_temp) / effective_std_dev

        if direction == 'above':
            probability = 1 - normal_cdf(z_score)
        else:  # below
            probability = normal_cdf(z_score)

        result = {
            'city': city_code,
            'target_date': target_date,
            'temp_type': temp_type,
            'direction': direction,
            'threshold': threshold,
            'tomorrowio_forecast': forecast_temp,
            'std_dev_used': effective_std_dev,
            'probability': probability,
            'source': 'Tomorrow.io'
        }

        logger.debug(
            f"Tomorrow.io probability {city_code}: "
            f"P({temp_type}{'>' if direction == 'above' else '<'}{threshold}°F) = {probability:.1%}, "
            f"forecast={forecast_temp}°F, std_dev={effective_std_dev}°F"
        )

        return result
