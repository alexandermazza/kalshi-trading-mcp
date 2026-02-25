"""Probability calculations for weather market analysis."""
import math


def norm_cdf(z: float) -> float:
    """Approximate normal CDF using error function."""
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))


def bucket_probability(forecast_temp: float, threshold: float, std_dev: float) -> float:
    """
    Calculate probability of temperature falling in a 2F bucket.

    Kalshi bucket markets: B34.5 = "34-35F" = [34, 36)
    The threshold is the center label; actual range is [threshold-0.5, threshold+1.5).

    Args:
        forecast_temp: Forecasted temperature
        threshold: Bucket threshold (e.g., 34.5)
        std_dev: Standard deviation of forecast uncertainty
    """
    lower = threshold - 0.5
    upper = threshold + 1.5
    z_lower = (lower - forecast_temp) / std_dev
    z_upper = (upper - forecast_temp) / std_dev
    return norm_cdf(z_upper) - norm_cdf(z_lower)


def threshold_probability(forecast_temp: float, threshold: float, std_dev: float,
                          direction: str = "above") -> float:
    """
    Calculate probability of temperature being above/below a threshold.

    Args:
        forecast_temp: Forecasted temperature
        threshold: Temperature threshold
        std_dev: Standard deviation of forecast uncertainty
        direction: "above" or "below"
    """
    z = (threshold - forecast_temp) / std_dev
    if direction == 'above':
        return 1 - norm_cdf(z)
    return norm_cdf(z)


def calculate_edge(our_prob: float, market_implied: float) -> tuple:
    """
    Calculate raw edge between our probability and market implied.

    Returns:
        (edge, side) where side is "YES" or "NO"
    """
    if our_prob > market_implied:
        return (our_prob - market_implied, "YES")
    return (market_implied - our_prob, "NO")


def apply_dampening(raw_edge: float, threshold: float = 0.18, factor: float = 0.50) -> float:
    """
    Apply edge dampening for high-edge trades.

    Edges above the threshold are dampened because they're increasingly unreliable
    (edge paradox: >20% calculated edge correlates with lower win rate).

    Args:
        raw_edge: Raw calculated edge
        threshold: Edge level above which dampening kicks in
        factor: Dampening factor (0.5 = 50% of excess edge counts)
    """
    if raw_edge > threshold:
        return threshold + (raw_edge - threshold) * factor
    return raw_edge


def maker_fee_impact(price_cents: int) -> float:
    """
    Calculate Kalshi maker fee impact on edge.

    Kalshi maker fee = round_up(0.0175 * P * (1-P)) per contract.
    No settlement fee exists.

    Args:
        price_cents: Order price in cents (1-99)
    """
    p = price_cents / 100.0
    return 0.0175 * p * (1 - p)
