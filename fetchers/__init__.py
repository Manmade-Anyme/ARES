"""Shared fetcher package utilities, including the bounded Dhan executor."""
from concurrent.futures import ThreadPoolExecutor
import threading
import time
from typing import Any, Optional

_DHAN_EXECUTOR: Optional[ThreadPoolExecutor] = None
_DHAN_PACE_LOCK = threading.Lock()
_DHAN_LAST_REQUEST_AT: Optional[float] = None


def get_dhan_executor() -> ThreadPoolExecutor:
    """Return a dedicated bounded executor for synchronous Dhan API calls."""
    global _DHAN_EXECUTOR
    if _DHAN_EXECUTOR is None:
        _DHAN_EXECUTOR = ThreadPoolExecutor(
            max_workers=4,
            thread_name_prefix="ares-dhan",
        )
    return _DHAN_EXECUTOR


def note_dhan_request(now_mono: Optional[float] = None) -> None:
    """Record a Dhan REST call timestamp so subsequent calls can pace cleanly."""
    global _DHAN_LAST_REQUEST_AT
    stamp = time.monotonic() if now_mono is None else float(now_mono)
    with _DHAN_PACE_LOCK:
        if _DHAN_LAST_REQUEST_AT is None or stamp > _DHAN_LAST_REQUEST_AT:
            _DHAN_LAST_REQUEST_AT = stamp


def remaining_dhan_pace(min_interval: float = 1.05, now_mono: Optional[float] = None) -> float:
    """Return seconds remaining until `min_interval` has elapsed since the last Dhan call."""
    if min_interval <= 0:
        return 0.0
    now = time.monotonic() if now_mono is None else float(now_mono)
    with _DHAN_PACE_LOCK:
        if _DHAN_LAST_REQUEST_AT is None:
            return 0.0
        return max(0.0, _DHAN_LAST_REQUEST_AT + min_interval - now)


def is_auth_dhan_response(response: Any) -> bool:
    """Return True when a failed Dhan payload explicitly indicates an auth/token error."""
    if not isinstance(response, dict) or response.get("status") == "success":
        data = response.get("data") if isinstance(response, dict) else None
        if not (isinstance(data, dict) and "errorType" in data):
            return False
    text = format_dhan_api_error(response).lower()
    return any(marker in text for marker in ("401", "invalid token", "token expired", "unauthorized", "auth"))


def format_dhan_api_error(
    response: Any,
    *,
    empty_fallback_prefix: str = "Unknown API error",
) -> str:
    """Extract a normalized error message from a failed Dhan API response."""
    error_msg = "Unknown API error"
    error_type = ""

    if isinstance(response, dict):
        remarks = response.get("remarks")
        if isinstance(remarks, dict):
            error_msg = (
                remarks.get("error_message")
                or remarks.get("errorMessage")
                or error_msg
            )
            error_type = (
                remarks.get("error_type")
                or remarks.get("errorType")
                or error_type
            )
        elif isinstance(remarks, str) and remarks:
            error_msg = remarks

        if error_msg == "Unknown API error":
            data_field = response.get("data")
            if isinstance(data_field, dict):
                error_msg = (
                    data_field.get("errorMessage")
                    or data_field.get("error_message")
                    or data_field.get("message")
                    or data_field.get("error")
                    or error_msg
                )
                error_type = (
                    data_field.get("errorType")
                    or data_field.get("error_type")
                    or error_type
                )
            elif isinstance(data_field, str) and data_field:
                error_msg = data_field

    if error_msg == "Unknown API error":
        error_msg = f"{empty_fallback_prefix}. Raw response: {response}"

    return f"Dhan API Error ({error_type}): {error_msg}"
