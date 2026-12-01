"""Shared fetcher package utilities, including the bounded Dhan executor."""
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

_DHAN_EXECUTOR: Optional[ThreadPoolExecutor] = None


def get_dhan_executor() -> ThreadPoolExecutor:
    """Return a dedicated bounded executor for synchronous Dhan API calls."""
    global _DHAN_EXECUTOR
    if _DHAN_EXECUTOR is None:
        _DHAN_EXECUTOR = ThreadPoolExecutor(
            max_workers=4,
            thread_name_prefix="ares-dhan",
        )
    return _DHAN_EXECUTOR
