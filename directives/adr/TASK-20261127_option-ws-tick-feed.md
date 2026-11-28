# ADR-20261127: Multiplexed Option WebSocket Streaming in ARES TickFeed

- **Status:** Implemented & Verified
- **Date:** 2026-11-27
- **Task ID:** TASK-20261127
- **Author:** Software Architect Agent
- **Target Branch:** `feature/TASK-20261127-option-ws-tick-feed` -> `main`
- **Directive:** `directives/TASK-20261127_option-ws-tick-feed.md`

---

## 1. Context & Constraints

1. `dhanhq.MarketFeed` (v2) runs on a dedicated background daemon thread (`self.loop`) and supports live `subscribe_symbols(symbols)` / `unsubscribe_symbols(symbols)` via `asyncio.run_coroutine_threadsafe(self.ws.send(...), self.loop)`.
2. `MarketFeed.subscribe_symbols` mutates `self.instruments` before sending; on any WebSocket reconnect (`_run_async -> connect -> subscribe_instruments`), `MarketFeed` automatically re-subscribes every tuple currently in `self.instruments`.
3. `MarketFeed.process_ticker` unpacks binary Ticker packets into:
   ```python
   {
       "type": "Ticker Data",
       "exchange_segment": 0 | 2,   # 0 = IDX_I, 2 = NSE_FNO
       "security_id": 13 | 47838,   # int in binary unpack
       "LTP": "183.80",             # formatted str
       "LTT": "06:08:12",           # UTC HH:MM:SS
   }
   ```
4. **Critical Existing Hazard:** `TickFeed._on_ticks` currently ignores `exchange_segment` and `security_id`. Adding FNO subscriptions without strict demultiplexing would corrupt NIFTY Spot price with option premiums.
5. **PositionManager Contract (`position_manager.py:4980-5050`)**:
   - `update_option_market_events(..., option_quotes=..., quote_freshness_at=...)` expects each quote dict to contain:
     - `contract`: `{"security_id", "exchange_segment", "expiry", "strike", "option_type"}`
     - `price`: positive finite `float`
     - `observed_at`: ISO timestamp (within `[0, 5]` seconds of `received_at`)
     - `received_at`: ISO timestamp (within `[0, 5]` seconds of optional per-quote `freshness_at` or batch `quote_freshness_at`)
     - `freshness_at` *(optional)*: ISO timestamp override used on mixed WS+REST batches so REST HTTP latency cannot expire already-drained WS ticks
     - `source`: `"dhan_last_trade"` (validated by `SignalDispatcher.on_option_observations` and `PositionManager._retain_fill_overlapping_quote_ambiguity`)
   - Note: `MarketFeed` Ticker mode supplies `LTP` + `LTT` (no bid/ask depth). Paper execution exits that require `bid` continue to receive REST `quote_data` depth when `pending_execution` is active.

---

## 2. Design Decision

### 2.1 Strict Instrument Demultiplexing (`fetchers/tick_feed.py`)

In `TickFeed.__init__`:
- Track active option subscriptions under `self._lock`:
  - `self._option_contracts: dict[str, dict]` — `security_id -> pinned contract metadata`
  - `self._option_ticks: deque` (`maxlen=50000`) + `_option_tick_sequence` / `_option_read_sequence`
  - `self._option_latest: dict[str, tuple[float, datetime, Optional[datetime]]]` — latest tick per `security_id` for freshness checks.

In `TickFeed._on_ticks(self, feed, data)`:
1. Parse `LTP`, `received_at`, `market_at` exactly as today.
2. Inspect `raw_sec_id = data.get("security_id")` and `raw_seg = data.get("exchange_segment")`:
   - Normalize `sec_id = str(raw_sec_id).strip()` when present.
   - **Option route**: If `sec_id` is in `self._option_contracts` (and `raw_seg` is `None`, `2`, `"2"`, or `"NSE_FNO"`):
     - Update `self._option_latest[sec_id]` (when `_normalize_option_observed_at` is valid) and append `{sequence, security_id, price, received_at, exchange_at}` to `self._option_ticks`.
     - **Return immediately** — never touch spot `_latest_price` or `_ticks`.
   - **Drop unknown non-spot instruments**: If `raw_seg` is explicitly non-spot (e.g., `2` / `"NSE_FNO"`) OR `raw_sec_id` is present and does not match `str(settings.security_id)`:
     - Ignore safely (e.g., stray tick arriving right after `unsubscribe_symbols`).
   - **Spot route**: Otherwise (`raw_sec_id` absent for legacy unit tests, or matches `str(settings.security_id)`):
     - Existing spot buffer behavior unchanged.

### 2.2 Dynamic Subscription Management (`fetchers/tick_feed.py`)

```python
def sync_option_subscriptions(self, contracts: dict[str, dict]) -> None:
    """Reconcile active NSE_FNO Ticker subscriptions with currently open trades."""
```
- Normalizes desired map `{str(sid): dict(contract)}` for valid digit `security_id`s with `exchange_segment == "NSE_FNO"`.
- Computes `to_add = desired - current` and `to_remove = current - desired`.
- Updates `self._option_contracts` atomically under `self._lock` (cleaning `_option_latest` for removed IDs).
- If `self._feed is not None`:
  - Calls `self._feed.subscribe_symbols([(MarketFeed.NSE_FNO, sid, MarketFeed.Ticker) for sid in to_add])`; rolls back `to_add` from `_option_contracts` on exception so the next poll retries automatically and REST fallback remains active.
  - Calls `self._feed.unsubscribe_symbols([(MarketFeed.NSE_FNO, sid, MarketFeed.Ticker) for sid in to_remove])`.
- On `start()`: passes `[(MarketFeed.IDX, str(settings.security_id), MarketFeed.Ticker), *((MarketFeed.NSE_FNO, sid, MarketFeed.Ticker) for sid in self._option_contracts)]` so restarts/token reloads automatically re-subscribe already-active trades.

### 2.3 Buffered Option Observation Drainage (`fetchers/tick_feed.py`)

```python
def get_option_observations_since(
    self, contracts: dict[str, dict], *, max_age_seconds: float = 5.0, as_of: Optional[datetime] = None,
) -> list[dict]:
    """Drain buffered option WS ticks once in arrival order as PositionManager quote dicts."""
```
- Iterates `reversed(self._option_ticks)` with early stop at `_option_read_sequence` (`O(unread)` under lock) and reverses back to chronological arrival order. When `as_of is None`, captures `now = self._now_utc()` inside `self._lock`; any tick with `received_at > now` is left unread without advancing `_option_read_sequence`.
- Normalizes `observed_at` via `_normalize_option_observed_at(received_at, exchange_at)` so stale LTT (`> 5s` source lag) is rejected consistently with `PositionManager`, while sub-second clock skew is clamped to `received_at`.
- Emits normalized dicts:
  ```python
  {
      "contract": dict(contracts[sid]),
      "price": tick["price"],
      "observed_at": observed_at.isoformat(),
      "received_at": tick["received_at"].isoformat(),
      "source": "dhan_last_trade",
  }
  ```
- Exposes `has_fresh_option_ticks(security_id: str, max_age_seconds: float = 5.0, *, as_of: Optional[datetime] = None) -> bool` using identical `as_of` clock anchoring.

### 2.4 Runtime Integration (`main.py`)

In `_monitor_completed_atr(..., tick_feed=None)`:
1. After building `quote_contracts` (`security_id -> contract` for active v2 trades + pending paper execution routes):
   - If `tick_feed is not None` and callable `sync_option_subscriptions`: call `tick_feed.sync_option_subscriptions(quote_contracts)` (when `quote_contracts` is empty, unsubscribes all prior option tokens).
2. Collect WebSocket option quotes first:
   - If `tick_feed is not None` and `tick_feed.is_active`:
     - Call `ws_quotes = tick_feed.get_option_observations_since(quote_contracts, as_of=current_time)`, then capture `observed_at = current_time or datetime.now(IST)` so `observed_at >= received_at` holds for every drained WS tick.
     - Determine `skip_rest_ws_ids` via `has_fresh_option_ticks(sid, max_age_seconds=ws_fresh_max_age, as_of=observed_at)` where `ws_fresh_max_age` is `3.0s` when multi-contract or `pending_execution_sids` is non-empty (else `5.0s`), falling back to `ws_ids` if `has_fresh_option_ticks` is absent.
     - Track `valid_ws_ids` at the full `5.0s` validity window (`| ws_ids`) so valid 3–5s WS contracts are not falsely flagged unavailable if backup REST fails.
3. Fetch REST `fetch_option_observations(list(rest_contracts.values()))` only for `sid in pending_execution_sids or sid not in skip_rest_ws_ids`.
4. Merge `option_quotes = [*ws_quotes, *rest_quotes]` with `quote_freshness_at = (current_time or datetime.now(IST)) if rest_quotes else observed_at`, and pass `pm_option_quotes` to `position_manager.update_option_market_events(...)` (anchoring `ws_quotes` items to `freshness_at = observed_at` whenever `rest_quotes` is also present so REST HTTP latency cannot expire already-drained WS ticks).
5. Keep `mark_option_quote_unavailable` intact: flag only contracts missing from both `valid_ws_ids` and `rest_ids`.
6. Thread `tick_feed=tick_feed` from `_sleep_with_tick_exits`, `_fetch_candle_with_protection`, and `_monitor_rest_without_candle` call sites (`main.run()`).

---

## 3. Risks & Mitigations

| Risk | Mitigation |
|---|---|
| Option tick corrupting Spot LTP | Strict demux on `(exchange_segment, security_id)`; unknown FNO ticks dropped; dedicated regression tests |
| Reconnect dropping dynamic option subscriptions | `MarketFeed.subscribe_symbols` appends to `self.instruments` which `connect()` replays; `TickFeed.start()` also seeds from `self._option_contracts` |
| Duplicate or out-of-order WS + REST quotes | `PositionManager._option_quote_is_replay` and monotonic `quote_watermark` already deduplicate and enforce ordering |
| Paper execution requiring bid/ask depth | Contracts with `pending_execution` always include REST snapshot in `rest_needed` |
| WebSocket thread exception during subscribe | Wrapped in `try/except`; falls back automatically to REST polling |

---

## 4. Verification Plan (TDD)

1. Unit tests in `tests/unit/test_tick_feed.py`:
   - Demux isolation (spot vs option ticks; stray/unsubscribed FNO ticks ignored; legacy no-`security_id` spot ticks preserved).
   - Dynamic `sync_option_subscriptions` (add, idempotent no-op, remove, start re-seeding, error resilience).
   - `get_option_observations_since` arrival order, single-delivery sequence cursor, LTT fallback to receipt time, `has_fresh_option_ticks`.
2. Integration/runtime tests in `tests/unit/test_option_ws_runtime.py`:
   - Sub-2s wick below BE delivered via WS buffer closes trade even when REST snapshot shows price bounced back.
   - REST fallback triggers cleanly when WS is inactive or stale.
   - Trade closure unsubscribes option `security_id`.
3. Full existing ARES test suite (`pytest`) must remain 100% green.
