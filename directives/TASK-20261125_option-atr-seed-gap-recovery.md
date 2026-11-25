# TASK-20261125: Option ATR Seed & Contiguity Recovery Across Prior-Session Illiquid Gaps

**Date:** 2026-11-25  
**Status:** Implemented & Verified  
**Priority:** P0 (Production Fix)  
**Assigned:** PM / Code Generator / QA / PR Reviewer  

## Problem Statement

During live trading on 2026-11-25, Trade `#667` (`#9433`, `25950 PE`, `security_id=47894`, `expiry=2026-12-01`) entered at `12:28 IST` (`entry_limit=237.30`, `original_option_sl=229.85`) and hit `T1` (`250.55`) at `12:30:15 IST`. After the `12:30–12:35` 5-minute candle closed (`raw_line = 242.61 > 237.30`), ARES did not activate option ATR trailing and remained stuck in `BREAK_EVEN_COST` at `237.30` with `monitoring_status = "UNAVAILABLE"` (`OPTION_HISTORY`) and `raw_line = None`.

## Root Cause

1. `PositionManager.register_trade` initializes `indicator_history_from` to `signal_date - 10 days` (`2026-11-15`).
2. Dhan returned 5-minute history starting `2026-11-16 12:10 IST`, containing 4 illiquid market-open gaps across prior sessions (`2026-11-16 → 2026-11-17`, `11-17 → 11-18`, `11-18 → 11-19`, `11-19 → 11-20`) before a completely contiguous 193-bar run from `2026-11-20 09:20` through `2026-11-25`.
3. `PositionManager._prepare_option_history` called `contiguous_option_candles(normalized)` from the oldest bar forward, breaking at `2026-11-16 15:40` and discarding all bars from `2026-11-17` through `2026-11-25`. It then pinned `indicator_seed_start = "2026-11-16T12:10:00+05:30"`, trapping subsequent polls on the same dead 2026-11-16 prefix.
4. `PriceFetcher.fetch_option_candles` checked contiguity across the entire multi-day response before caching, preventing caching on every 2-second poll cycle whenever an old session had an illiquid open gap.

## Solution

1. **Single-Pass Contiguous Segment Partitioning** (`options_candles.py`):
   - Added `contiguous_option_segments(candles)` and reused it from `contiguous_option_candles(candles)` to partition sorted option candles in one pass.
2. **Trade-Anchored Contiguous Segment Selection & Stale Pre-Trade Seed Recovery** (`position_manager.py`):
   - Added `_select_option_seed_segment(normalized, opt, anchor_raw=...)` to select the contiguous segment covering `last_processed_option_bar_end` / `last_valid_option_bar_end`, or (when unseeded) the latest contiguous segment starting at or before `entry_timestamp` / `activated_at` / `t1_at`.
   - Updated `_prepare_option_history` to re-anchor a persisted or cached `indicator_seed_start` only when zero bars have been validated or processed (`last_processed_option_bar_end` and `last_valid_option_bar_end` are both unset) and the seed's contiguous run ended strictly before the trade's anchor timestamp.
   - Preserved strict rejection for truncated warmup prefixes (`test_truncated_seed_*`), post-watermark gaps, pre-`09:20` open gaps, and post-entry gaps.
3. **Active-Session Cache Eligibility** (`fetchers/price_fetcher.py`):
   - Updated `fetch_option_candles` to cache once `session_bars` on `expected_end.date()` open at `09:15` and stay contiguous with the immediately preceding session (when present) through `expected_end`, keeping opening, prior-close, and intraday gaps uncached for immediate retry.

## Verification

- Regression tests added in `tests/unit/test_option_indicator_seed.py` and `tests/unit/test_option_runtime_ingestion.py`.
- Full test suite and diff branch/line coverage verified prior to PR submission.
