"""City data for Kalshi weather markets.

Coordinates match the NWS stations that Kalshi uses for settlement.
See: https://help.kalshi.com/markets/popular-markets/weather-markets
"""

# City coordinates and series tickers
CITIES = {
    'NYC': {'lat': 40.78333, 'lon': -73.96667, 'series': ['KXHIGHNY', 'KXLOWTNYC', 'KXRAINNYC'], 'tz': 'America/New_York'},
    'CHI': {'lat': 41.97972, 'lon': -87.90444, 'series': ['KXHIGHCHI', 'KXLOWTCHI'], 'tz': 'America/Chicago'},
    'MIA': {'lat': 25.79056, 'lon': -80.31639, 'series': ['KXHIGHMIA', 'KXLOWTMIA'], 'tz': 'America/New_York'},
    'AUS': {'lat': 30.18304, 'lon': -97.67987, 'series': ['KXHIGHAUS', 'KXLOWTAUS'], 'tz': 'America/Chicago'},
    'HOU': {'lat': 29.9844, 'lon': -95.36074, 'series': ['KXHIGHHOU', 'KXLOWTHOU', 'KXRAINHOU'], 'tz': 'America/Chicago'},
    'LAX': {'lat': 33.93806, 'lon': -118.38889, 'series': ['KXHIGHLAX', 'KXLOWTLAX'], 'tz': 'America/Los_Angeles'},
    'DEN': {'lat': 39.84658, 'lon': -104.65622, 'series': ['KXHIGHDEN', 'KXLOWTDEN'], 'tz': 'America/Denver'},
    'PHL': {'lat': 39.87327, 'lon': -75.22678, 'series': ['KXHIGHPHIL', 'KXLOWTPHIL'], 'tz': 'America/New_York'},
}

# Airport METAR stations for each city
# Primary station (first in list) = Kalshi resolution station
CITY_STATIONS = {
    'NYC': ['KNYC', 'KJFK', 'KLGA'],
    'CHI': ['KORD', 'KMDW'],
    'MIA': ['KMIA', 'KFLL'],
    'AUS': ['KAUS', 'KATT'],
    'HOU': ['KIAH', 'KHOU'],
    'LAX': ['KLAX', 'KBUR'],
    'DEN': ['KDEN', 'KAPA'],
    'PHL': ['KPHL', 'KPNE'],
}

# Airport ICAO codes for METAR lookups (primary station per city)
AIRPORT_CODES = {
    'NYC': 'KNYC',
    'CHI': 'KORD',
    'MIA': 'KMIA',
    'AUS': 'KAUS',
    'HOU': 'KIAH',
    'LAX': 'KLAX',
    'DEN': 'KDEN',
    'PHL': 'KPHL',
}

# City timezones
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

# City correlations for cross-city forecast error signals
CITY_CORRELATIONS = {
    'NYC': ['PHL'],
    'PHL': ['NYC'],
    'CHI': ['DEN'],
    'DEN': ['CHI'],
    'MIA': ['HOU'],
    'HOU': ['MIA', 'AUS'],
    'AUS': ['HOU'],
    'LAX': [],
}

# Default forecast standard deviations (calibrated from historical accuracy)
# Override via CITY_STD_DEV_<CITY> environment variables
DEFAULT_CITY_STD_DEVS = {
    'NYC': 5.2, 'CHI': 6.6, 'MIA': 4.6, 'AUS': 6.2,
    'LAX': 4.8, 'DEN': 8.5, 'PHL': 6.3, 'HOU': 5.5
}
