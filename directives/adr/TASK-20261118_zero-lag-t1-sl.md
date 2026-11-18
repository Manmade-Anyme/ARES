# Architecture Decision Record — TASK-20261118 Zero-Lag Execution Path

- **Date:** 2026-11-18
- **Decision Status:** APPROVED; IN IMPLEMENTATION
- **Scope:** Execution loop latency elimination and decoupling of live trade monitoring from historical option bar APIs.
- **Supersedes:** The execution-blocking aspects of `directives/adr/TASK-20261104_option-premium-stop-protection.md` and `directives/adr/TASK-20261023_option-atr-trailing-lifecycle.md` where trade milestone evaluations were deferred into historical timeline replays, gated behind `_option_available_until`, or suppressed via `include_option_policy=False`.

## 1. Problem Statement

In production on 2026-11-18, Trade #2297 (`25300 PE`) hit Target 1 (T1) at 11:46:00 IST and subsequent Break-Even (BE) at 11:50:00 IST. However, the trading system did not process either event or send Discord alerts until 12:02:16 IST—a catastrophic 16-minute delay that prevented real-time trade management and caused financial loss.

Investigation revealed that:
1. `main.py` explicitly passed `include_option_policy=False` to `PositionManager.update_trades` during the regular 1-minute candle cycle, causing the live 1-minute candle evaluation to completely ignore option-policy trades.
2. `PositionManager.update_trades` in Post-T1 gated Spot touches behind `_option_available_until`, queuing touches as `AWAITING_OPTION_BACKFILL` in `pending_index_observations`.
3. All milestone and exit evaluations were diverted to `_monitor_completed_atr`, which waited for Dhan's REST API to deliver completed 5-minute historical option bars before replaying events in an offline `_replay_option_timeline`.

In a live trading system, waiting for delayed historical REST APIs before acting on live price action is unacceptable. Live risk management must be immediate and deterministic.

## 2. Decisions

### 2.1 Unconditional Live 1-Minute Candle & Tick Evaluation

- The `include_option_policy=False` suppression flag in `main.py` is removed for all live candle and tick processing.
- `PositionManager.update_trades` evaluates all active trades unconditionally on every 1-minute candle close and live WebSocket tick.
- The state machine (`OPEN` $\rightarrow$ `T1_HIT` $\rightarrow$ `T2_REACHED` / `CLOSED`) guarantees idempotency: once a transition occurs, subsequent ticks or candles cannot duplicate or corrupt the state.

### 2.2 Immediate Pre-T1 & Post-T1 Touch Execution

- **Target 1 (T1)**: Evaluated on Spot extremes (`trade_high` / `trade_low` from candle wicks or ticks). When touched:
  - `state = "T1_HIT"`
  - `stop_loss = entry_price` (Spot Cost)
  - `locked_option_sl = original_option_entry` (Option Entry Premium Cost)
  - `phase = "POST_T1"`, `booked_fraction = 0.5`, `remaining_fraction = 0.5`
  - Alert emitted immediately.
- **Initial Stop Loss (SL)**: Evaluated on Spot extremes and live option quotes. When breached:
  - `state = "CLOSED"`, `update_type = "SL_HIT"`
  - Alert emitted immediately.
- **Break-Even (BE)**: Evaluated on Spot entry price return and live option quote drop to cost. When breached:
  - `state = "CLOSED"`, `update_type = "STOPPED_OUT_AT_BE"`
  - Alert emitted immediately.
- **Target 2 (T2)**: Evaluated on Spot target 2 touch. When touched:
  - `state = "T2_REACHED"`
  - Alert emitted immediately.

### 2.3 Elimination of Awaiting Backfill & Ambiguity Execution Gates

- The `AWAITING_OPTION_BACKFILL` deferral gate in `position_manager.py` (which checked `available < expected` and queued touches into `pending_index_observations`) is eliminated from live execution.
- Ambiguity flags (`ORDER_UNKNOWN`, `t1_premium_ambiguity`, `ambiguous_index_touch`) must never defer or suppress real-time execution when price touches a valid protective level. In live trading, price touch is definitive evidence of an event.

### 2.4 Complete Preservation of Intrabar Wick Detection (TASK-172)

- Candlestick wicks (`candle_high`, `candle_low`) continue to drive intrabar touch detection on every 1-minute candle.
- The optimistic resolution rule (wicks touching targets win if both target and stop are touched on the same candle) is preserved.
- The entry-minute wick safeguard (protecting positions filled intrabar from retroactive pre-fill wicks) is preserved.

### 2.5 Decoupled Asynchronous Option ATR Calculations

- Dhan 5-minute historical option candle polling (`fetch_option_candles`) is decoupled from the live trade execution path.
- 5-minute option bars are processed strictly to update the numerical trailing stop floor (`locked_option_sl`).
- Missing, delayed, or rate-limited Dhan 5-minute option bars can never prevent or delay live Spot or Option Quote milestone execution.

## 3. Consequences

### Positive
- Sub-second / 1-minute maximum latency for all trade events and Discord alerts.
- Live capital risk management is fully autonomous and resilient to Dhan historical candle API delays.
- Elimination of complex deferred queueing and offline timeline replay deadlocks in live trading.

### Backward Compatibility
- Database schemas and accounting columns (`trade_analytics`, `active_trades`, `ares_signals`) remain completely unchanged.
- Historical data replay and unit test harnesses maintain consistent execution semantics without regression.
