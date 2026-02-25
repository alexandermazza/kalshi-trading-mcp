"""Configuration for Kalshi Trading MCP Server.

All settings are read from environment variables with sensible defaults.
Create a .env file or pass env vars via .mcp.json configuration.
"""
import os
from pathlib import Path
from dotenv import load_dotenv

# Load .env file if it exists
load_dotenv()


class Config:
    """Configuration container loaded from environment variables."""

    # === Kalshi API (Required) ===
    KALSHI_API_KEY_ID = os.getenv('KALSHI_API_KEY_ID', '')
    KALSHI_PRIVATE_KEY_PATH = os.getenv('KALSHI_PRIVATE_KEY_PATH', '')
    KALSHI_ENV = os.getenv('KALSHI_ENV', 'demo')

    @property
    def KALSHI_BASE_URL(self):
        if self.KALSHI_ENV == 'prod':
            return 'https://trading-api.kalshi.com'
        return 'https://demo-trading-api.kalshi.com'

    # === Safety Limits ===
    MCP_MAX_ORDER_SIZE = float(os.getenv('MCP_MAX_ORDER_SIZE', '20.0'))
    MCP_DAILY_LIMIT = float(os.getenv('MCP_DAILY_LIMIT', '500.0'))
    MCP_MAX_CONTRACTS = int(os.getenv('MCP_MAX_CONTRACTS', '15'))
    CASH_RESERVE = float(os.getenv('CASH_RESERVE', '20.0'))
    MAX_NO_PRICE = int(os.getenv('MAX_NO_PRICE', '65'))
    MAX_ENTRIES_PER_TICKER = int(os.getenv('MAX_ENTRIES_PER_TICKER', '1'))

    # === Weather Analysis ===
    WEATHER_MIN_EDGE = float(os.getenv('WEATHER_MIN_EDGE', '0.10'))
    WEATHER_MAX_EDGE = float(os.getenv('WEATHER_MAX_EDGE', '0.18'))
    NO_ONLY_STRATEGY = os.getenv('NO_ONLY_STRATEGY', 'true').lower() == 'true'

    # Disabled cities (comma-separated)
    @property
    def DISABLED_CITIES(self):
        raw = os.getenv('DISABLED_CITIES', '')
        return {c.strip().upper() for c in raw.split(',') if c.strip()}

    # City-specific forecast standard deviations (calibrated from historical accuracy)
    # Override individual cities: CITY_STD_DEV_NYC=5.2, CITY_STD_DEV_CHI=6.6, etc.
    DEFAULT_CITY_STD_DEVS = {
        'NYC': 5.2, 'CHI': 6.6, 'MIA': 4.6, 'AUS': 6.2,
        'LAX': 4.8, 'DEN': 8.5, 'PHL': 6.3, 'HOU': 5.5
    }

    @property
    def CITY_STD_DEVS(self):
        result = dict(self.DEFAULT_CITY_STD_DEVS)
        for city in result:
            env_val = os.getenv(f'CITY_STD_DEV_{city}')
            if env_val:
                result[city] = float(env_val)
        return result

    # Edge dampening (edges above threshold are increasingly unreliable)
    DAMPENING_THRESHOLD = float(os.getenv('DAMPENING_THRESHOLD', '0.18'))
    DAMPENING_FACTOR = float(os.getenv('DAMPENING_FACTOR', '0.50'))

    # === Weather API Keys (Optional - improves forecast accuracy) ===
    OPENWEATHER_API_KEY = os.getenv('OPENWEATHER_API_KEY', '')
    WEATHERAPI_KEY = os.getenv('WEATHERAPI_KEY', '')
    TOMORROWIO_API_KEY = os.getenv('TOMORROWIO_API_KEY', '')
    VISUAL_CROSSING_API_KEY = os.getenv('VISUAL_CROSSING_API_KEY', '')

    # Weather source options
    WEATHER_USE_TOMORROWIO = os.getenv('WEATHER_USE_TOMORROWIO', 'true').lower() == 'true'
    WEATHER_USE_VISUAL_CROSSING = os.getenv('WEATHER_USE_VISUAL_CROSSING', 'false').lower() == 'true'
    WEATHER_NWS_ONLY = os.getenv('WEATHER_NWS_ONLY', 'false').lower() == 'true'
    WEATHER_USE_HRRR = os.getenv('WEATHER_USE_HRRR', 'true').lower() == 'true'
    WEATHER_USE_ECMWF_ENSEMBLE = os.getenv('WEATHER_USE_ECMWF_ENSEMBLE', 'true').lower() == 'true'
    WEATHER_FORECAST_UPDATE_TRADING = os.getenv('WEATHER_FORECAST_UPDATE_TRADING', 'false').lower() == 'true'
    WEATHER_FORECAST_UPDATE_MIN_CHANGE = float(os.getenv('WEATHER_FORECAST_UPDATE_MIN_CHANGE', '2.0'))

    # Consensus weights for multi-source averaging
    WEATHER_CONSENSUS_WEIGHTS = {
        'NWS': 0.40, 'Open-Meteo': 0.12, 'OpenWeather': 0.12,
        'WeatherAPI': 0.12, 'Tomorrow.io': 0.12, 'VisualCrossing': 0.12,
    }
    WEATHER_MODEL_WEIGHTS_SAME_DAY = {
        'nws': 0.20, 'hrrr': 0.60, 'gfs_ensemble': 0.15, 'ecmwf': 0.05
    }
    WEATHER_MODEL_WEIGHTS_FUTURE = {
        'nws': 0.35, 'gfs_ensemble': 0.25, 'ecmwf': 0.20, 'openmeteo': 0.10, 'tomorrowio': 0.10
    }

    # === Logging ===
    LOG_DIR = Path(os.getenv('KALSHI_MCP_LOG_DIR', str(Path.home() / '.kalshi-mcp' / 'logs')))


config = Config()
