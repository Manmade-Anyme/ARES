# TASK-20261127: Real-Time Option WebSocket Tick Feed for ARES

**Date:** 2026-11-27  
**Status:** Implemented & Verified  
**Priority:** P0 (Execution Sync & Stop Fidelity)  
**Target Branch:** `feature/TASK-20261127-option-ws-tick-feed` -> `main`  
**Assigned:** PM / Architect / Code Generator / QA / PR Reviewer

---

## 1. Problem Statement

On 2026-11-27, Trade `#2034` (`signal_id=675`, `NIFTY 25750 PE`, `security_id=47838`, `expiry=2026-12-01`) exposed two production flaws in ARES's `option_premium_protection_v2` quote pipeline:

1. **2-Second REST Polling Blind Spot:** ARES monitors pinned option premiums solely via `dhan.quote_data()` HTTP snapshots every `2.0s` (`tick_exit_check_interval_seconds`). Each snapshot returns only the instantaneous `last_price` at request time and misses intrabar wicks occurring between polls. At `11:38 IST` (`L=₹182.85`) and `11:39 IST` (`L=₹183.45`), `25750 PE` wicked below the Break-Even stop (`₹183.80`), which would immediately fill a resting Dhan broker `STOP_LOSS` order while ARES remained open for 22 minutes — causing severe ARES/TALOS desync.
2. **REST Quote Stall & 5-Minute Close Slippage:** Live REST quotes for `47838` stopped updating after `11:52:58 IST` (`₹193.30`), leaving ARES blind until the `11:55–12:00` 5m historical bar closed at `₹179.65` (detected at `12:06:59 IST`), when the next minute traded down to `₹170.80` (`C=₹173.55`).

Meanwhile, `fetchers/tick_feed.py` already maintains an active DhanHQ v2 `MarketFeed` WebSocket connection subscribed only to NIFTY Spot (`IDX_I`, `13`).

## 2. Goal

Eliminate the 2-second REST blind spot and REST quote stalls by streaming live option ticks for active pinned contracts over the existing DhanHQ `MarketFeed` v2 WebSocket, while retaining REST `fetch_option_observations` strictly as an automatic fallback when WebSocket option ticks are absent or stale.

## 3. Scope

### In-Scope
1. **Multi-Instrument Demultiplexing (`fetchers/tick_feed.py`)**:
   - Demultiplex incoming `MarketFeed` Ticker packets by `(exchange_segment, security_id)` so NIFTY Spot (`IDX_I` / `0`, `settings.security_id`) and `NSE_FNO` (`2`) option ticks never collide.
   - Maintain backward compatibility for legacy unit tests that omit `security_id`/`exchange_segment` in spot tick payloads (defaulting to spot only when no option subscriptions are active or when `security_id` matches spot / is omitted without FNO segment).
2. **Dynamic Option Contract Subscription (`fetchers/tick_feed.py`)**:
   - Add `sync_option_subscriptions(contracts)` to dynamically call `MarketFeed.subscribe_symbols` for newly active pinned contracts and `MarketFeed.unsubscribe_symbols` for closed/removed contracts.
   - Buffer per-contract option ticks in arrival order and expose `get_option_observations_since(contracts)` returning `PositionManager`-compatible quote dicts (`contract`, `price`, `observed_at`, `received_at`, `source="dhan_last_trade"`).
3. **Runtime Wiring (`main.py` & `position_manager.py`)**:
   - Wire `tick_feed` into `_monitor_completed_atr` (across `_sleep_with_tick_exits`, `_fetch_candle_with_protection`, and `_monitor_rest_without_candle`) so active pinned contracts stay subscribed on the WebSocket, buffered option WS ticks feed directly into `PositionManager.update_option_market_events()` (with optional per-quote `freshness_at` override so backup REST latency never expires already-drained WS ticks), and REST `fetch_option_observations` is called only for contracts lacking fresh WS observations (preserving full failover resilience and reducing Dhan Quote API load).
   - Unsubscribe contracts automatically once trades reach terminal state and no pending execution routes remain.

### Out-of-Scope
- No changes to stop-loss geometry, Break-Even buffer (`₹0.00` exact BE retained per 13-trade Supabase audit), ATR formula, or Supabase schema.
- No live broker order submission from ARES (TALOS owns broker execution).

## 4. Acceptance Criteria

1. Option ticks (`exchange_segment=2`/`NSE_FNO`) never overwrite NIFTY Spot `_latest_price` or spot `_ticks`.
2. Subscribing a pinned contract calls `MarketFeed.subscribe_symbols([(MarketFeed.NSE_FNO, security_id, MarketFeed.Ticker)])`; closing the trade calls `unsubscribe_symbols(...)`.
3. Every buffered WS option tick arriving between 2s wakeups (including sub-second wicks like `11:38` `₹182.85`) is replayed in arrival order into `PositionManager.update_option_market_events()` and triggers `STOPPED_OUT_AT_BE` / `SL_HIT` / `ATR_SL_HIT` / `T1_HIT` / `T2_HIT` immediately.
4. If WebSocket is inactive, disconnects, or delivers no fresh tick for a contract, `_monitor_completed_atr` transparently falls back to REST `fetch_option_observations` with zero regression.
5. `100%` pass rate across existing and new unit tests; full branch/line coverage of modified code.
