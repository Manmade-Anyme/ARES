"""
ARES Expiry Day Detection

Determines whether today is an expiry day by fetching the
expiry list from the Dhan API and comparing against today's date (IST).

Fallback: If the API call fails (e.g., before market hours or on weekends),
defaults to Tuesday as the standard weekly expiry day.
"""

import asyncio
from datetime import datetime, date, timezone, timedelta
from typing import Optional

# IST = UTC+5:30
IST = timezone(timedelta(hours=5, minutes=30))


def _today_ist() -> date:
    """Get today's date in IST."""
    return datetime.now(IST).date()


def is_expiry_day_simple() -> bool:
    """
    Simple fallback: Tuesday (weekday=1) is expiry day.
    Used when the API-based check isn't available.
    """
    return _today_ist().weekday() == 1  # Monday=0, Tuesday=1


def _normalize_expiry_date(expiry: str) -> Optional[date]:
    """Parse Dhan expiry date or datetime into its exchange-local calendar date.

    Accepts "YYYY-MM-DD", a trailing time component, ISO "T" separators,
    surrounding whitespace and the non-zero-padded "YYYY-M-D" shape some
    responses use. Aware timestamps are converted to IST before taking the date,
    so a UTC-stamped expiry cannot land on the previous day.
    """
    s = str(expiry).strip()
    try:
        parsed = datetime.fromisoformat(s)
    except (ValueError, TypeError):
        parsed = None
    if parsed is not None:
        return parsed.astimezone(IST).date() if parsed.tzinfo is not None else parsed.date()
    try:
        return datetime.strptime(s.replace("T", " ").split(" ")[0], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


def days_to_expiry(expiry: str) -> Optional[int]:
    """
    Calendar days from today (IST) to the given expiry date.

    Args:
        expiry: Expiry date as "YYYY-MM-DD" (the shape OIFetcher.get_nearest_expiry
            returns). Some Dhan responses carry a trailing time component, so only
            the date part is parsed.

    Returns:
        Days remaining — 0 on expiry day itself — or None if `expiry` is missing or
        unparseable, so the caller falls back rather than recording a wrong number.
    """
    if not expiry:
        return None
    expiry_date = _normalize_expiry_date(expiry)
    if expiry_date is None:
        return None
    return (expiry_date - _today_ist()).days


async def is_expiry_day_from_api() -> bool:
    """
    Check if today is an expiry day by fetching the expiry list from Dhan API.
    
    Returns True if today's date appears in the expiry list.
    Falls back to the simple Tuesday check if the API call fails.
    """
    try:
        from config import settings
        from dhanhq import dhanhq

        try:
            from dhanhq import DhanContext
            context = DhanContext(settings.dhan_client_id, settings.dhan_access_token)
            dhan = dhanhq(context)
        except ImportError:
            dhan = dhanhq(settings.dhan_client_id, settings.dhan_access_token)

        loop = asyncio.get_running_loop()
        response = await loop.run_in_executor(
            None,
            lambda: dhan.expiry_list(
                under_security_id=int(settings.security_id),
                under_exchange_segment=settings.exchange_segment
            )
        )

        if response and response.get("status") == "success":
            data = response.get("data")
            expirations = data.get("data") if isinstance(data, dict) else None
            expiry_dates = set()
            if isinstance(expirations, list):
                for expiry in expirations:
                    expiry_date = _normalize_expiry_date(expiry)
                    if expiry_date is not None:
                        expiry_dates.add(expiry_date)

            if not expiry_dates:
                print("\033[93m[ARES] ⚠️ Expiry API returned no valid expiry dates, falling back to Tuesday rule.\033[0m")
                return is_expiry_day_simple()
            return _today_ist() in expiry_dates

        # API responded but not with success (e.g., auth failure) — fall back
        print("\033[93m[ARES] ⚠️ Expiry API returned non-success, falling back to Tuesday rule.\033[0m")
        return is_expiry_day_simple()

    except Exception as e:
        print(f"\033[93m[ARES] ⚠️ Expiry API check failed ({e}), falling back to Tuesday rule.\033[0m")
        return is_expiry_day_simple()
