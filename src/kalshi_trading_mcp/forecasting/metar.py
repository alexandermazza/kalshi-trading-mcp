"""
METAR/ASOS Real-time Weather Observations

Fetches real-time temperature observations from airport weather stations.
METAR data is updated every 5-20 minutes and is more reliable than NWS
for same-day market trading.

Sources:
1. Aviation Weather API (aviationweather.gov) - Free, official NOAA data
2. CheckWX API - Free tier available
"""

import requests
import logging
import re
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

# Airport stations for each city
# CRITICAL: These MUST match the stations Kalshi uses for market resolution!
# Kalshi uses NWS Daily Climate Reports (CF6) from specific stations.
# Using wrong stations causes 2-4°F discrepancy and systematic losses.
#
# Primary station (first in list) = Kalshi resolution station
# Secondary stations = fallback only if primary fails
CITY_STATIONS = {
    # NYC: Central Park is Kalshi's resolution station (NOT airports!)
    # Central Park ASOS station ID is KNYC
    'NYC': ['KNYC', 'KJFK', 'KLGA'],          # Central Park (primary!), JFK, LaGuardia

    # CHI: O'Hare is the official NWS climate station for Chicago
    'CHI': ['KORD', 'KMDW'],                  # O'Hare (primary), Midway

    # MIA: Miami International is the official station
    'MIA': ['KMIA', 'KFLL'],                  # Miami Int'l (primary), Ft Lauderdale

    # AUS: Camp Mabry is the official NWS climate station for Austin
    # But KAUS (Bergstrom) has METAR data, Camp Mabry doesn't always
    'AUS': ['KAUS', 'KATT'],                  # Austin-Bergstrom, Camp Mabry

    # HOU: Bush Intercontinental is the official station
    'HOU': ['KIAH', 'KHOU'],                  # Bush (primary), Hobby

    # LAX: LAX Airport is the official station
    'LAX': ['KLAX', 'KBUR'],                  # LAX (primary), Burbank

    # DEN: Denver International is the official station
    'DEN': ['KDEN', 'KAPA'],                  # Denver Int'l (primary), Centennial

    # PHL: Philadelphia International is the official station
    'PHL': ['KPHL', 'KPNE'],                  # Philadelphia Int'l (primary), NE Philadelphia
}

# City timezones for correct hours_remaining calculation
CITY_TIMEZONES = {
    'NYC': 'America/New_York',
    'PHL': 'America/New_York',
    'MIA': 'America/New_York',
    'CHI': 'America/Chicago',
    'AUS': 'America/Chicago',
    'HOU': 'America/Chicago',
    'DEN': 'America/Denver',
    'LAX': 'America/Los_Angeles',
}


class METARObserver:
    """
    Fetches real-time weather observations from METAR/ASOS stations.

    METAR (Meteorological Terminal Air Report) is the standard format
    for reporting weather observations at airports. Updates every 20 min
    routinely, and as often as every 5 min during significant weather.
    """

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': 'KalshiWeatherBot/2.0',
            'Accept': 'application/json'
        })
        self.cache = {}
        self.cache_ttl = 300  # 5 minutes - METAR updates frequently

        logger.info("METARObserver initialized")

    def get_current_observation(self, city: str) -> Optional[Dict]:
        """
        Get current weather observation for a city.

        Fetches METAR from multiple airport stations and returns the most
        recent observation with consensus temperature.

        Args:
            city: City code (NYC, CHI, MIA, etc.)

        Returns:
            Dict with:
                - current_temp: Current temperature in °F
                - station: Station ID that reported
                - observation_time: When observation was taken
                - today_high: Highest observed today (if available)
                - today_low: Lowest observed today (if available)
                - raw_metar: Raw METAR string
        """
        if city not in CITY_STATIONS:
            logger.warning(f"No METAR stations configured for city: {city}")
            return None

        # Check cache
        cache_key = f"metar_{city}"
        if cache_key in self.cache:
            cached_data, cached_time = self.cache[cache_key]
            if (datetime.now() - cached_time).total_seconds() < self.cache_ttl:
                return cached_data

        stations = CITY_STATIONS[city]
        observations = []

        for station in stations:
            obs = self._fetch_metar(station)
            if obs:
                observations.append(obs)

        if not observations:
            logger.warning(f"No METAR observations available for {city}")
            return None

        # Use the most recent observation
        observations.sort(key=lambda x: x['observation_time'], reverse=True)
        best_obs = observations[0]

        # Try to get today's high/low from multiple observations
        all_temps = [o['temperature'] for o in observations if o.get('temperature')]
        if all_temps:
            # This is just a snapshot - actual high/low needs historical data
            best_obs['snapshot_high'] = max(all_temps)
            best_obs['snapshot_low'] = min(all_temps)

        # Cache result
        self.cache[cache_key] = (best_obs, datetime.now())

        logger.info(
            f"METAR {city}: {best_obs['temperature']}°F at {best_obs['station']} "
            f"({best_obs['observation_time'].strftime('%H:%M')})"
        )

        return best_obs

    def get_todays_extremes(self, city: str) -> Optional[Dict]:
        """
        Get today's high and low temperatures from METAR observations.

        Fetches historical METAR data for today to find the actual
        recorded high and low temperatures.

        Args:
            city: City code (NYC, CHI, MIA, etc.)

        Returns:
            Dict with:
                - today_high: Highest temperature recorded today
                - today_low: Lowest temperature recorded today
                - high_time: Time when high was recorded
                - low_time: Time when low was recorded
                - num_observations: Number of observations today
        """
        if city not in CITY_STATIONS:
            return None

        # Check cache
        cache_key = f"metar_extremes_{city}"
        if cache_key in self.cache:
            cached_data, cached_time = self.cache[cache_key]
            # Shorter cache for extremes - want fresh data
            if (datetime.now() - cached_time).total_seconds() < 180:  # 3 min
                return cached_data

        # Use the primary station for historical data
        station = CITY_STATIONS[city][0]

        # Fetch last 24 hours of METAR data
        observations = self._fetch_metar_history(station, hours=24)

        if not observations:
            return None

        # Filter to today only
        today = datetime.now().date()
        today_obs = [
            obs for obs in observations
            if obs['observation_time'].date() == today
        ]

        if not today_obs:
            return None

        temps_with_times = [
            (obs['temperature'], obs['observation_time'])
            for obs in today_obs
            if obs.get('temperature') is not None
        ]

        if not temps_with_times:
            return None

        # Find high and low
        high_temp, high_time = max(temps_with_times, key=lambda x: x[0])
        low_temp, low_time = min(temps_with_times, key=lambda x: x[0])

        result = {
            'city': city,
            'station': station,
            'today_high': high_temp,
            'today_low': low_temp,
            'high_time': high_time,
            'low_time': low_time,
            'num_observations': len(temps_with_times),
            'observation_times': [t[1] for t in temps_with_times]
        }

        # Cache result
        self.cache[cache_key] = (result, datetime.now())

        logger.info(
            f"METAR extremes {city}: High={high_temp}°F at {high_time.strftime('%H:%M')}, "
            f"Low={low_temp}°F at {low_time.strftime('%H:%M')} "
            f"({len(temps_with_times)} observations)"
        )

        return result

    def get_trend_analysis(
        self,
        city: str,
        forecast_high: float,
        hours: int = 6,
        threshold: float = None
    ) -> Optional[Dict]:
        """
        Analyze temperature trend from recent METAR history.

        Calculates rate of change (°F/hour) and determines if temperature
        trajectory is on track to meet forecast high.

        Args:
            city: City code (NYC, CHI, MIA, etc.)
            forecast_high: Forecasted high temperature for today
            hours: Hours of METAR history to analyze (default 6)
            threshold: Market threshold temp (e.g., 19.5°F). If provided,
                       OVERSHOOTING is downgraded when projected high is
                       still safely below threshold.

        Returns:
            Dict with:
                - current_temp: Latest temperature reading
                - rate_of_change_f_per_hour: Temperature change rate
                - readings_count: Number of METAR readings used
                - trajectory_status: ON_TRACK, UNDERSHOOTING, OVERSHOOTING
                - hours_remaining: Hours until typical high (usually 2-4 PM)
                - trading_signal: HOLD, EXIT, or FAVORABLE
        """
        if city not in CITY_STATIONS:
            logger.warning(f"No METAR stations configured for city: {city}")
            return None

        # Check cache for recent trend analysis
        cache_key = f"metar_trend_{city}"
        if cache_key in self.cache:
            cached_data, cached_time = self.cache[cache_key]
            # Shorter cache for trend - 5 minutes
            if (datetime.now() - cached_time).total_seconds() < 300:
                return cached_data

        # Validate forecast_high
        if forecast_high is None:
            logger.warning(f"forecast_high is None for {city}, cannot calculate trajectory")
            return None

        station = CITY_STATIONS[city][0]  # Use primary station
        observations = self._fetch_metar_history(station, hours=hours)

        if not observations or len(observations) < 2:
            logger.warning(f"Insufficient METAR data for trend analysis: {city}")
            return None

        # Filter to today only
        today = datetime.now().date()
        today_obs = [
            obs for obs in observations
            if obs['observation_time'].date() == today
        ]

        if len(today_obs) < 2:
            logger.warning(f"Insufficient today's METAR data for {city}")
            return None

        # Sort by time (oldest first)
        today_obs.sort(key=lambda x: x['observation_time'])

        # Calculate rate of change using linear regression
        temps = [obs['temperature'] for obs in today_obs]
        times = [(obs['observation_time'] - today_obs[0]['observation_time']).total_seconds() / 3600
                 for obs in today_obs]

        # Simple linear regression for rate
        n = len(temps)
        if n < 2 or max(times) == 0:
            rate_of_change = 0.0
        else:
            mean_t = sum(times) / n
            mean_temp = sum(temps) / n
            numerator = sum((times[i] - mean_t) * (temps[i] - mean_temp) for i in range(n))
            denominator = sum((times[i] - mean_t) ** 2 for i in range(n))
            rate_of_change = numerator / denominator if denominator > 0 else 0.0

        current_temp = today_obs[-1]['temperature']

        # Use city-specific timezone for hours_remaining (not system local time)
        tz_name = CITY_TIMEZONES.get(city, 'America/New_York')
        city_now = datetime.now(ZoneInfo(tz_name))
        city_hour = city_now.hour + city_now.minute / 60.0

        # Estimate hours remaining until daily high (typically 2-4 PM local)
        # Assume high occurs around 3 PM (15:00) city local time
        peak_hour = 15
        hours_remaining = max(0, peak_hour - city_hour)

        # Project temperature at peak hour
        projected_high = current_temp + (rate_of_change * hours_remaining)

        # Determine trajectory status
        difference = projected_high - forecast_high

        if abs(difference) <= 2.0:
            trajectory_status = "ON_TRACK"
        elif difference < -2.0:
            trajectory_status = "UNDERSHOOTING"
        else:
            trajectory_status = "OVERSHOOTING"

        # If threshold provided, check if projected high is still safely below it.
        # OVERSHOOTING the forecast doesn't matter if we're nowhere near the threshold.
        threshold_margin = None
        if threshold is not None:
            threshold_margin = threshold - projected_high
            if trajectory_status == "OVERSHOOTING" and threshold_margin > 1.0:
                # Projected high is still >1°F below threshold — not actually dangerous
                trajectory_status = "ON_TRACK"
                logger.info(
                    f"METAR {city}: downgraded OVERSHOOTING→ON_TRACK "
                    f"(projected {projected_high:.1f}°F still {threshold_margin:.1f}°F below threshold {threshold}°F)"
                )

        # Determine trading signal based on trajectory
        # For position recovery use
        trading_signal = "HOLD"
        if trajectory_status == "UNDERSHOOTING" and rate_of_change < 1.0:
            # Temperature not warming fast enough - good for NO bets on high markets
            trading_signal = "FAVORABLE"
        elif trajectory_status == "OVERSHOOTING" and rate_of_change > 2.0:
            # Temperature warming too fast - concerning for NO bets
            trading_signal = "EXIT"

        result = {
            'city': city,
            'station': station,
            'current_temp_f': current_temp,
            'forecast_high_f': forecast_high,
            'readings_count': len(today_obs),
            'rate_of_change_f_per_hour': round(rate_of_change, 2),
            'hours_remaining': round(hours_remaining, 1),
            'projected_high_f': round(projected_high, 1),
            'trajectory_status': trajectory_status,
            'trading_signal': trading_signal,
            'threshold_margin_f': round(threshold_margin, 1) if threshold_margin is not None else None,
            'analysis_time': datetime.now().isoformat()
        }

        # Cache result
        self.cache[cache_key] = (result, datetime.now())

        logger.info(
            f"METAR trend {city}: {current_temp}°F, rate={rate_of_change:+.1f}°F/hr, "
            f"projected={projected_high:.0f}°F vs forecast={forecast_high}°F -> {trajectory_status}"
        )

        return result

    def _fetch_metar(self, station: str) -> Optional[Dict]:
        """
        Fetch current METAR from Aviation Weather API.
        """
        try:
            url = 'https://aviationweather.gov/api/data/metar'
            params = {
                'ids': station,
                'format': 'json',
                'taf': 'false'
            }

            response = self.session.get(url, params=params, timeout=10)
            response.raise_for_status()
            data = response.json()

            if not data or len(data) == 0:
                return None

            metar = data[0]

            # Parse temperature (in Celsius from API)
            temp_c = metar.get('temp')
            if temp_c is None:
                return None

            temp_f = round(temp_c * 9/5 + 32)

            # Parse observation time
            # API returns obsTime as Unix timestamp (integer)
            obs_time_val = metar.get('obsTime')
            if obs_time_val:
                if isinstance(obs_time_val, (int, float)):
                    obs_time = datetime.fromtimestamp(obs_time_val)
                else:
                    # Fallback for string format
                    obs_time = datetime.fromisoformat(str(obs_time_val).replace('Z', '+00:00'))
            else:
                obs_time = datetime.now()

            # Extract weather phenomena (wx_string)
            # Common codes: HZ=haze, FU=smoke, FG=fog, BR=mist, RA=rain, SN=snow
            wx_string = metar.get('wxString', '')

            # Extract flight category (VFR, MVFR, IFR, LIFR)
            flight_cat = metar.get('fltcat', 'VFR')

            # Extract cloud layers
            # Format from API: [{'cover': 'SCT', 'base': 2500}, ...]
            clouds = metar.get('clouds', [])
            if clouds is None:
                clouds = []

            # Extract visibility in statute miles
            visibility = metar.get('visib')

            return {
                'station': station,
                'temperature': temp_f,
                'temp_celsius': temp_c,
                'dewpoint': metar.get('dewp'),
                'wind_speed': metar.get('wspd'),
                'wind_direction': metar.get('wdir'),
                'visibility': visibility,
                'altimeter': metar.get('altim'),
                'observation_time': obs_time,
                'raw_metar': metar.get('rawOb', ''),
                # New fields for trend spotting
                'wx_string': wx_string,
                'flight_cat': flight_cat,
                'clouds': clouds,
            }

        except Exception as e:
            logger.debug(f"METAR fetch error for {station}: {e}")
            return None

    def _fetch_metar_history(self, station: str, hours: int = 24) -> List[Dict]:
        """
        Fetch historical METAR observations.
        """
        try:
            url = 'https://aviationweather.gov/api/data/metar'
            params = {
                'ids': station,
                'format': 'json',
                'taf': 'false',
                'hours': hours
            }

            response = self.session.get(url, params=params, timeout=15)
            response.raise_for_status()
            data = response.json()

            observations = []
            for metar in data:
                temp_c = metar.get('temp')
                if temp_c is None:
                    continue

                temp_f = round(temp_c * 9/5 + 32)

                # API returns obsTime as Unix timestamp (integer)
                obs_time_val = metar.get('obsTime')
                if obs_time_val:
                    if isinstance(obs_time_val, (int, float)):
                        obs_time = datetime.fromtimestamp(obs_time_val)
                    else:
                        obs_time = datetime.fromisoformat(str(obs_time_val).replace('Z', '+00:00'))
                else:
                    continue

                observations.append({
                    'station': station,
                    'temperature': temp_f,
                    'observation_time': obs_time,
                    'raw_metar': metar.get('rawOb', ''),
                    'wx_string': metar.get('wxString', ''),
                    'flight_cat': metar.get('fltcat', 'VFR'),
                    'clouds': metar.get('clouds', []) or [],
                    'visibility': metar.get('visib'),
                    'dewpoint': metar.get('dewp'),
                })

            return observations

        except Exception as e:
            logger.debug(f"METAR history fetch error for {station}: {e}")
            return []


def parse_metar_temp(metar_string: str) -> Optional[int]:
    """
    Parse temperature from raw METAR string.

    METAR format: M05/M10 means -5°C temp, -10°C dewpoint
    25/20 means 25°C temp, 20°C dewpoint

    Returns temperature in Fahrenheit.
    """
    try:
        # Pattern: temp/dewpoint where M prefix = negative
        pattern = r'(M?\d{2})/(M?\d{2})'
        match = re.search(pattern, metar_string)

        if match:
            temp_str = match.group(1)

            # Handle negative temps (M prefix)
            if temp_str.startswith('M'):
                temp_c = -int(temp_str[1:])
            else:
                temp_c = int(temp_str)

            # Convert to Fahrenheit
            temp_f = round(temp_c * 9/5 + 32)
            return temp_f

        return None

    except Exception:
        return None


# Singleton instance
_metar_observer = None

def get_metar_observer() -> METARObserver:
    """Get or create the singleton METARObserver instance."""
    global _metar_observer
    if _metar_observer is None:
        _metar_observer = METARObserver()
    return _metar_observer
