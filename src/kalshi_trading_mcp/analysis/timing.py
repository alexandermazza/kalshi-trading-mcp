"""Trading timing context based on forecast update cycles."""
from datetime import datetime
from zoneinfo import ZoneInfo


def get_timing_context() -> dict:
    """
    Get current trading timing context based on Chicago CT clock.

    Returns timing window, size multiplier, and notes about
    optimal trading times relative to NWS/GFS update cycles.
    """
    ct_now = datetime.now(ZoneInfo("America/Chicago"))
    ct_hour = ct_now.hour

    if 6 <= ct_hour < 8:
        window, mult, note = "PRIME", 1.3, "Post-12Z NWS cycle - fresh model data"
    elif 10 <= ct_hour < 12:
        window, mult, note = "GOOD", 1.15, "Market open, early HRRR available"
    elif 12 <= ct_hour < 14:
        window, mult, note = "PRIME", 1.3, "Post-18Z NWS cycle"
    elif 14 <= ct_hour < 18:
        window, mult, note = "GOOD", 1.15, "HRRR propagated, afternoon window"
    elif 18 <= ct_hour < 23:
        window, mult, note = "PRIME", 1.3, "Evening - NWS models converged for next-day"
    elif 23 <= ct_hour or ct_hour < 5:
        window, mult, note = "OFF_PEAK", 0.85, "Low liquidity, stale data"
    else:
        window, mult, note = "STANDARD", 1.0, "No special timing signal"

    return {
        "chicago_hour": ct_hour,
        "chicago_time": ct_now.strftime("%I:%M %p CT"),
        "window": window,
        "multiplier": mult,
        "note": note
    }
