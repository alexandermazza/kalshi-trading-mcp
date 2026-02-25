"""Weather ticker parsing utilities."""


def parse_ticker(ticker: str) -> dict:
    """
    Parse a Kalshi weather ticker to extract components.

    Examples:
        KXHIGHNY-26FEB02-B48 -> NYC, high, 2026-02-02, bucket 48
        KXLOWTCHI-26FEB07-T9 -> CHI, low, 2026-02-07, threshold 9
    """
    try:
        parts = ticker.split('-')
        series_part = parts[0]
        date_part = parts[1]
        spec_part = parts[2] if len(parts) > 2 else ''

        is_high = 'HIGH' in series_part
        temp_type = 'high' if is_high else 'low'

        # Map Kalshi ticker suffixes to city codes
        TICKER_CITY_MAP = {
            'NY': 'NYC', 'CH': 'CHI', 'MI': 'MIA', 'AT': 'AUS',
            'HO': 'HOU', 'LA': 'LAX', 'DE': 'DEN', 'PH': 'PHL',
        }

        # Extract suffix after HIGH/LOWT
        city = None
        upper = series_part.upper()
        for prefix in ('KXHIGH', 'KXLOWT'):
            if upper.startswith(prefix):
                suffix = upper[len(prefix):]
                city = TICKER_CITY_MAP.get(suffix)
                break

        is_bucket = spec_part.startswith('B') if spec_part else False
        threshold = float(spec_part[1:]) if spec_part and spec_part[0] in 'BT' else 0

        # Parse date: 26FEB02 -> 2026-02-02
        months = {'JAN': '01', 'FEB': '02', 'MAR': '03', 'APR': '04',
                  'MAY': '05', 'JUN': '06', 'JUL': '07', 'AUG': '08',
                  'SEP': '09', 'OCT': '10', 'NOV': '11', 'DEC': '12'}
        year = f"20{date_part[:2]}"
        month = months.get(date_part[2:5].upper(), '01')
        day = date_part[5:]

        return {
            "city": city,
            "date": f"{year}-{month}-{day}",
            "temp_type": temp_type,
            "is_bucket": is_bucket,
            "threshold": threshold,
            "direction": "above"
        }
    except Exception as e:
        return {"error": f"Could not parse ticker: {e}"}


def source_predicts_danger(temp: float, threshold: float, is_bucket: bool,
                           entry_side: str, direction: str) -> bool:
    """Check if a single source's forecast predicts the position is losing."""
    if is_bucket:
        bucket_low = threshold - 0.5
        bucket_high = threshold + 1.5
        if entry_side == 'no':
            return bucket_low <= temp <= bucket_high
        else:
            return temp < bucket_low or temp > bucket_high
    else:
        if direction == 'above':
            if entry_side == 'no':
                return temp >= threshold
            else:
                return temp < threshold
        else:
            if entry_side == 'no':
                return temp <= threshold
            else:
                return temp > threshold
