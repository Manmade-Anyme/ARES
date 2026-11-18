# TASK-20261118 — Zero-Lag Execution Path for All Milestones and Exits

Date: 2026-11-18. Status: In Progress. Branch: `feature/TASK-20261118-zero-lag-t1-sl`.

## 1. Goal

Eliminate all artificial latency, deferrals, and batch-replay bottlenecks for trade milestone and exit evaluations across all setup types and tracking modes. Ensure that **Target 1 (T1)**, **Initial Stop Loss (SL)**, **Break-Even (BE)**, **Target 2 (T2)**, and **Option SL** execute immediately in real time ($\le 1$ second) upon price touch (via 1-minute candle wicks or live WebSocket ticks), completely decoupled from Dhan 5-minute historical option candle API latency.

## 2. Root Cause & Evidence

1. **Suppression in `main.py`**:
   - `main.py` lines 1264 and 1544 passed `include_option_policy=False` to `position_manager.update_trades()` whenever `_has_option_policy_trades()` was True.
   - `position_manager.py` line 952 skipped versioned trades when `include_option_policy` was False.
   - Result: Live 1-minute candles completely ignored active option-policy trades.
2. **Timeline Deferral in `position_manager.py`**:
   - Post-T1 touches for Break-Even and Target 2 were gated behind `_option_available_until` (line 1048) and queued as `AWAITING_OPTION_BACKFILL` into `pending_index_observations`.
   - Minute-boundary touches were marked `ORDER_UNKNOWN` and deferred.
3. **Historical Bar Polling Latency**:
   - The system waited for Dhan REST API's 5-minute completed option candles (`fetch_option_candles`) before replaying events in `_replay_option_timeline`.
   - On 2026-11-18, Trade #2297 (`25300 PE`) hit T1 at 11:46 IST, but updates and Discord notifications were delayed by 16 minutes until 12:02 IST when the 5m option bar was finally retrieved and replayed.

## 3. Architecture Specification

1. **Live 1-Minute Candle Loop (`main.py`)**:
   - Remove `include_option_policy=False` suppression on 1-minute candle evaluation.
   - Every completed 1-minute candle passes `candle.close`, `candle.high`, `candle.low`, and `candle.timestamp` directly into `position_manager.update_trades()`.
   - All active trades (whether spot-only or option-policy) evaluate intrabar wick touches immediately on the 1-minute close.

2. **Sub-Second Tick Feed Loop (`main.py` / `_sleep_with_tick_exits`)**:
   - Direct live ticks into `position_manager.update_trades(price, event_time=...)` for instant intrabar milestone and exit execution without buffering into delayed option-timeline routines.

3. **Instant Pre-T1 & Post-T1 Evaluation (`position_manager.py`)**:
   - **T1 Touch**: Upon Spot touching `target_1`, immediately transition `state = "T1_HIT"`, move Spot SL to cost (`entry_price`), set option locked SL to entry premium (`original_option_entry`), book 50%, and dispatch Discord alert immediately.
   - **Initial SL Touch**: Upon Spot touching initial `stop_loss` or option quote $\le$ initial option SL, transition `state = "CLOSED"`, exit reason `SL_HIT`, and dispatch Discord alert immediately.
   - **Break-Even Touch**: In `POST_T1`, upon Spot returning to `entry_price` or option quote dropping to entry premium basis, transition `state = "CLOSED"`, exit reason `STOPPED_OUT_AT_BE`, and dispatch Discord alert immediately.
   - **Target 2 Touch**: In `POST_T1`, upon Spot touching `target_2`, transition `state = "T2_REACHED"`, book 80%, and dispatch Discord alert immediately.
   - Remove `AWAITING_OPTION_BACKFILL` and `ORDER_UNKNOWN` execution gates.

4. **Preservation of Intrabar Wick Detection (TASK-172)**:
   - Full candlestick high and low wicks (`candle_high`, `candle_low`) are tested for touch levels, preserving intrabar precision.
   - Optimistic target resolution rule (wicks touching targets win if both target and stop are touched) remains 100% active.
   - Entry-minute wick safeguards remain active.

5. **Decoupled Asynchronous Option ATR Update**:
   - Dhan 5-minute historical option candle retrieval runs as a background maintenance task solely to update the numerical trailing floor `locked_option_sl`.
   - Option ATR calculations **never** block or delay live Spot or live Quote exit processing.

## 4. Acceptance Criteria

- [x] Pre-T1 trades detect T1 hit immediately on 1-minute candle close or tick without option bar delay.
- [x] Pre-T1 trades detect SL hit immediately on 1-minute candle close, tick, or live quote.
- [x] Post-T1 trades detect Break-Even exit immediately on Spot entry touch or quote drop below cost without awaiting option backfill.
- [x] Post-T1 trades detect T2 hit immediately on Spot target 2 touch.
- [x] Intrabar wick detection (TASK-172) functions on all 1-minute candles.
- [x] 100% test pass rate across existing unit and regression suites.
