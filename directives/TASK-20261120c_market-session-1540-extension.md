# Directive: Extend Market Session Close Time to 15:40 IST

**Task ID**: TASK-20261120c  
**Feature Branch**: `feature/TASK-20261120c-market-session-1540-extension`  
**Status**: IN_PROGRESS  
**Type**: Enhancement / Market Mechanics Alignment  

---

## 1. Problem Statement
The Indian equity derivatives / cash market session boundaries currently extend through 15:40 IST.
In ARES, market session close is hardcoded to 15:30 IST across multiple subsystems:
- `main.py` halts monitoring and session processing at `time(15, 30)` IST.
- `options_candles.py` rejects 1-minute and 5-minute candles stamped after 15:30.
- `atr_trailing.py` drops completed bars past 15:30.
- `price_fetcher.py` and `oi_watch_context.py` fence valid candle timestamps to `< time(15, 30)`.
- `reports.py` schedules the EOD / weekly report window strictly in `[15:28, 15:30)`.
- `detectors/trend_expansion.py` and `options_math.py` enforce `time(15, 30)`.

Consequently, active trades (such as trade `#4806` on 2026-11-20) stop receiving ticks, quotes, and ATR evaluation at 15:30, missing late-session volatility, ATR trailing stops, or exits occurring between 15:30 and 15:40.

---

## 2. Scope & Technical Plan
Update regular market session boundaries from 09:15–15:30 IST to 09:15–15:40 IST:
1. `config.py`:
   - Update `SESSION_DISPLAY = "09:15 to 15:40 IST"`.
2. `options_candles.py`:
   - Allow candle timestamps within `09:15 <= start_time < 15:40` and `end_time <= 15:40`.
   - Update overnight boundary check (`previous.end_time.time() == time(15, 40)`).
   - Update `expected_completed_option_bar_end` to `time(15, 40, 59)`.
3. `atr_trailing.py`:
   - Allow minute bars within `time(9, 15) <= at.time() < time(15, 40)`.
4. `fetchers/price_fetcher.py`:
   - Allow candles within `time(9, 15) <= timestamp.time() < time(15, 40)`.
5. `oi_watch_context.py`:
   - Allow candles within `time(9, 15) <= at.time() < time(15, 40)`.
   - Update `session_close` to `time(15, 40)`.
6. `options_math.py`:
   - Expiry session close time updated to `time(15, 40)`.
7. `detectors/trend_expansion.py`:
   - Update `SESSION_END = time(15, 40)`.
8. `reports.py`:
   - Update performance report window to `time(15, 38) <= current_time_ist < time(15, 40)`.
9. `main.py`:
   - Update session gate checks from `15:30` to `15:40`.
   - Update finalization window to `15:40`–`15:41` (checking final `15:39` bar).
   - Update in-session report scheduler to `time(15, 38)` to `time(15, 40)`.

---

## 3. Verification & Acceptance Criteria
- Unit tests written verifying candle parsing, ATR generation, and session gating through 15:40 IST.
- Full pytest test suite passes (2750+ tests).
- Pre-commit documentation sync (`CHANGELOG.md`, `directives/`, Obsidian vault).
