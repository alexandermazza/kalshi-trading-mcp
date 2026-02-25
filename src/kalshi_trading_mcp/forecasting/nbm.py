"""
NWS National Blend of Models (NBM) forecaster for probabilistic temperature forecasts.

The NBM provides percentile-based temperature forecasts (P10, P25, P50, P75, P90)
which are critical for estimating tail probabilities for longshot YES bets.

For a "HIGH > 85°F" market:
- If P90 >= 85°F → at least 10% probability of exceeding threshold
- If P75 >= 85°F → at least 25% probability
- Interpolation gives finer probability estimates

This complements ensemble member counting with official NWS probabilistic forecasts.
"""

import logging
import requests
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple
import math

logger = logging.getLogger(__name__)


class NBMForecaster:
    """
    Fetches probabilistic forecasts from NWS National Blend of Models.

    NBM combines forecasts from multiple numerical weather models into a
    single probabilistic forecast with percentiles.

    Primary endpoint: https://api.weather.gov/gridpoints/{wfo}/{x},{y}
    """

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': 'KalshiWeatherBot/2.0 (contact@example.com)',
            'Accept': 'application/geo+json'
        })
        self.cache = {}
        self.cache_ttl = 1800  # 30 minutes

        # WFO (Weather Forecast Office) and grid point cache
        # Maps (lat, lon) -> (wfo, gridX, gridY)
        self.grid_cache = {}

        logger.info("NBMForecaster initialized")

    def get_nbm_percentiles(
        self,
        lat: float,
        lon: float,
        target_date: str,
        temp_type: str = 'high'
    ) -> Optional[Dict]:
        """
        Get NBM percentile forecasts for a specific date.

        Args:
            lat: Latitude
            lon: Longitude
            target_date: Date in format 'YYYY-MM-DD' or '26JAN15'
            temp_type: 'high' or 'low'

        Returns:
            Dict with:
                - p10, p25, p50, p75, p90: Percentile temperatures
                - spread: P90 - P10 (uncertainty range)
                - source: 'nbm' or 'estimated'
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
        cache_key = f"nbm_{lat}_{lon}_{target_date_str}_{temp_type}"
        if cache_key in self.cache:
            cached_data, cached_time = self.cache[cache_key]
            if (datetime.now() - cached_time).total_seconds() < self.cache_ttl:
                return cached_data

        # Get grid coordinates
        grid_info = self._get_grid_info(lat, lon)
        if not grid_info:
            logger.warning(f"Could not get grid info for {lat}, {lon}")
            return None

        wfo, grid_x, grid_y = grid_info

        # Try to fetch NBM probabilistic data
        result = self._fetch_nbm_data(wfo, grid_x, grid_y, target_dt, temp_type, lat=lat, lon=lon)

        if result:
            self.cache[cache_key] = (result, datetime.now())
            logger.info(
                f"NBM {temp_type} {target_date_str}: "
                f"P10={result['p10']:.0f}, P50={result['p50']:.0f}, P90={result['p90']:.0f}°F"
            )
            return result

        # Fallback: Estimate percentiles from deterministic forecast + climatology
        fallback = self._estimate_percentiles(lat, lon, target_dt, temp_type)
        if fallback:
            self.cache[cache_key] = (fallback, datetime.now())
            return fallback

        return None

    def _get_ensemble_std(
        self,
        lat: float,
        lon: float,
        target_date: str,
        temp_type: str
    ) -> Optional[float]:
        """
        Get actual ensemble standard deviation from GFS/ECMWF.

        Uses MultiSourceForecaster to fetch ensemble data and calculate
        the actual spread, replacing the fixed 4°F assumption.

        Args:
            lat: Latitude
            lon: Longitude
            target_date: Date in format 'YYYY-MM-DD'
            temp_type: 'high' or 'low'

        Returns:
            Standard deviation across ensemble members, or None if unavailable
        """
        try:
            from kalshi_trading_mcp.forecasting.multisource import MultiSourceForecaster

            forecaster = MultiSourceForecaster()

            # Try to get ensemble data
            # Parse date for forecaster
            target_dt = datetime.strptime(target_date, '%Y-%m-%d')

            # Get GFS ensemble
            gfs_members = forecaster._get_gefs_ensemble(
                lat, lon, target_date, temp_type, 'America/New_York'
            )

            if gfs_members and len(gfs_members) >= 10:
                import statistics
                std_dev = statistics.stdev(gfs_members)
                logger.debug(f"Using ensemble std_dev={std_dev:.1f}°F from {len(gfs_members)} GFS members")
                return std_dev

            # Try ECMWF as fallback
            if forecaster.use_ecmwf:
                ecmwf_members = forecaster._get_ecmwf_ensemble(
                    lat, lon, target_dt, temp_type
                )
                if ecmwf_members and len(ecmwf_members) >= 10:
                    import statistics
                    std_dev = statistics.stdev(ecmwf_members)
                    logger.debug(f"Using ensemble std_dev={std_dev:.1f}°F from {len(ecmwf_members)} ECMWF members")
                    return std_dev

            return None

        except Exception as e:
            logger.debug(f"Could not get ensemble std: {e}")
            return None

    def _get_grid_info(self, lat: float, lon: float) -> Optional[Tuple[str, int, int]]:
        """Get NWS grid coordinates for a lat/lon point."""
        cache_key = f"{lat:.4f}_{lon:.4f}"
        if cache_key in self.grid_cache:
            return self.grid_cache[cache_key]

        try:
            url = f'https://api.weather.gov/points/{lat},{lon}'
            response = self.session.get(url, timeout=10)
            response.raise_for_status()
            data = response.json()

            props = data.get('properties', {})
            wfo = props.get('gridId')
            grid_x = props.get('gridX')
            grid_y = props.get('gridY')

            if wfo and grid_x is not None and grid_y is not None:
                result = (wfo, grid_x, grid_y)
                self.grid_cache[cache_key] = result
                return result

        except Exception as e:
            logger.debug(f"Error getting grid info: {e}")

        return None

    def _fetch_nbm_data(
        self,
        wfo: str,
        grid_x: int,
        grid_y: int,
        target_dt: datetime,
        temp_type: str,
        lat: float = None,
        lon: float = None
    ) -> Optional[Dict]:
        """
        Fetch NBM probabilistic forecast data from NWS API.

        The NWS gridpoints endpoint includes probabilistic temperature data
        when available.
        """
        try:
            url = f'https://api.weather.gov/gridpoints/{wfo}/{grid_x},{grid_y}'
            response = self.session.get(url, timeout=15)
            response.raise_for_status()
            data = response.json()

            props = data.get('properties', {})

            # Try to get temperature percentiles
            # NWS may provide these as separate fields or in a probability grid
            # The exact field names vary by product type

            # First, try the standard max/min temperature
            if temp_type == 'high':
                temp_data = props.get('maxTemperature', {})
            else:
                temp_data = props.get('minTemperature', {})

            values = temp_data.get('values', [])
            if not values:
                return None

            # Find the value for our target date
            target_date_str = target_dt.strftime('%Y-%m-%d')
            temp_value = None

            for v in values:
                valid_time = v.get('validTime', '')
                if target_date_str in valid_time:
                    temp_value = v.get('value')
                    break

            if temp_value is None:
                return None

            # Convert Celsius to Fahrenheit if needed
            # NWS API typically returns Celsius
            if temp_value < 50:  # Likely Celsius
                temp_value = temp_value * 9/5 + 32

            # NWS doesn't always provide full percentile distribution
            # Try to get actual ensemble std from MultiSourceForecaster
            typical_std = self._get_ensemble_std(lat, lon, target_date_str, temp_type) if lat and lon else None
            if typical_std is None:
                # Fallback to fixed estimate based on typical forecast error
                typical_std = 4.0  # Typical 1-day forecast std dev

            result = {
                'p10': temp_value - 1.28 * typical_std,
                'p25': temp_value - 0.67 * typical_std,
                'p50': temp_value,
                'p75': temp_value + 0.67 * typical_std,
                'p90': temp_value + 1.28 * typical_std,
                'spread': 2.56 * typical_std,
                'source': 'nbm_with_ensemble' if typical_std != 4.0 else 'nbm_estimated',
                'raw_temp': temp_value,
                'std_dev_used': typical_std
            }

            return result

        except Exception as e:
            logger.debug(f"Error fetching NBM data: {e}")
            return None

    def _estimate_percentiles(
        self,
        lat: float,
        lon: float,
        target_dt: datetime,
        temp_type: str
    ) -> Optional[Dict]:
        """
        Estimate percentiles when NBM data is not available.

        Uses Open-Meteo forecast as base and applies climatological uncertainty.
        """
        try:
            # Fetch deterministic forecast from Open-Meteo
            url = 'https://api.open-meteo.com/v1/forecast'
            target_date_str = target_dt.strftime('%Y-%m-%d')

            params = {
                'latitude': lat,
                'longitude': lon,
                'daily': 'temperature_2m_max,temperature_2m_min',
                'temperature_unit': 'fahrenheit',
                'timezone': 'America/New_York',
                'start_date': target_date_str,
                'end_date': target_date_str
            }

            response = self.session.get(url, params=params, timeout=10)
            response.raise_for_status()
            data = response.json()

            daily = data.get('daily', {})
            if temp_type == 'high':
                temps = daily.get('temperature_2m_max', [])
            else:
                temps = daily.get('temperature_2m_min', [])

            if not temps or temps[0] is None:
                return None

            base_temp = temps[0]
            target_date_str = target_dt.strftime('%Y-%m-%d')

            # Try to get actual ensemble std
            ensemble_std = self._get_ensemble_std(lat, lon, target_date_str, temp_type)

            if ensemble_std is not None:
                typical_std = ensemble_std
                source = 'estimated_with_ensemble'
            else:
                # Apply typical forecast uncertainty
                # Increases with lead time
                days_ahead = (target_dt.date() - datetime.now().date()).days
                typical_std = 3.0 + (0.5 * max(0, days_ahead))  # Base 3°F + 0.5°F per day
                source = 'estimated'

            result = {
                'p10': base_temp - 1.28 * typical_std,
                'p25': base_temp - 0.67 * typical_std,
                'p50': base_temp,
                'p75': base_temp + 0.67 * typical_std,
                'p90': base_temp + 1.28 * typical_std,
                'spread': 2.56 * typical_std,
                'source': source,
                'raw_temp': base_temp,
                'std_dev_used': typical_std
            }

            return result

        except Exception as e:
            logger.debug(f"Error estimating percentiles: {e}")
            return None

    def calculate_tail_probability(
        self,
        percentiles: Dict,
        threshold: float,
        direction: str = 'above'
    ) -> float:
        """
        Calculate probability of exceeding/falling below threshold from percentiles.

        Uses linear interpolation between percentile points.

        Args:
            percentiles: Dict with p10, p25, p50, p75, p90
            threshold: Temperature threshold to calculate probability for
            direction: 'above' (temp > threshold) or 'below' (temp < threshold)

        Returns:
            Probability (0.0 to 1.0)
        """
        if not percentiles:
            return 0.0

        p10 = percentiles.get('p10')
        p25 = percentiles.get('p25')
        p50 = percentiles.get('p50')
        p75 = percentiles.get('p75')
        p90 = percentiles.get('p90')

        if None in [p10, p25, p50, p75, p90]:
            return 0.0

        # Build CDF points: (temperature, cumulative_probability)
        cdf_points = [
            (p10, 0.10),
            (p25, 0.25),
            (p50, 0.50),
            (p75, 0.75),
            (p90, 0.90)
        ]

        if direction == 'above':
            # P(temp > threshold) = 1 - CDF(threshold)
            cdf_value = self._interpolate_cdf(cdf_points, threshold)
            return 1.0 - cdf_value
        else:
            # P(temp < threshold) = CDF(threshold)
            return self._interpolate_cdf(cdf_points, threshold)

    def _interpolate_cdf(self, cdf_points: List[Tuple[float, float]], value: float) -> float:
        """
        Interpolate CDF value at a given temperature.

        Args:
            cdf_points: List of (temperature, probability) pairs
            value: Temperature to interpolate

        Returns:
            Interpolated cumulative probability
        """
        # Sort by temperature
        sorted_points = sorted(cdf_points, key=lambda x: x[0])

        # Handle edge cases
        if value <= sorted_points[0][0]:
            # Below P10, extrapolate assuming normal distribution tail
            p10_temp, _ = sorted_points[0]
            p50_temp = sorted_points[2][0]  # P50 is middle point
            std_est = (p50_temp - p10_temp) / 1.28  # Estimate std from P10-P50 range

            if std_est > 0:
                z = (value - p50_temp) / std_est
                return 0.5 * (1 + math.erf(z / math.sqrt(2)))
            return 0.05  # Default very low

        if value >= sorted_points[-1][0]:
            # Above P90, extrapolate
            p90_temp, _ = sorted_points[-1]
            p50_temp = sorted_points[2][0]
            std_est = (p90_temp - p50_temp) / 1.28

            if std_est > 0:
                z = (value - p50_temp) / std_est
                return 0.5 * (1 + math.erf(z / math.sqrt(2)))
            return 0.95  # Default very high

        # Linear interpolation between bracketing points
        for i in range(len(sorted_points) - 1):
            t1, p1 = sorted_points[i]
            t2, p2 = sorted_points[i + 1]

            if t1 <= value <= t2:
                if t2 - t1 == 0:
                    return p1
                fraction = (value - t1) / (t2 - t1)
                return p1 + fraction * (p2 - p1)

        return 0.5  # Fallback to median probability


# Singleton instance
_nbm_forecaster = None


def get_nbm_forecaster() -> NBMForecaster:
    """Get or create the singleton NBMForecaster instance."""
    global _nbm_forecaster
    if _nbm_forecaster is None:
        _nbm_forecaster = NBMForecaster()
    return _nbm_forecaster
