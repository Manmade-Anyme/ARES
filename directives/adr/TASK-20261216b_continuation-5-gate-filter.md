# ADR-20261216b: Trend Continuation 5-Gate Quality Filter

- **Status:** Implemented & Verified
- **Date:** 2026-12-16
- **Task ID:** TASK-20261216b
- **Author:** Software Architect Agent
- **Target Branch:** `feature/TASK-20261216b-continuation-5-gate-filter` -> `staging`
- **Directive:** `directives/TASK-20261216b_continuation-5-gate-filter.md` (Approved)

---

## 1. Context & Architectural Principles

`TrendContinuationDetector` (`detectors/continuation.py`) currently runs a 1m EMA9/EMA15 state machine (`regime_candles -> armed -> in_pullback -> 1-bar EMA9 resumption`) with a 4-factor score (`continuation_min_score = 2`) where two factors are unconditionally `True`. As established in `TASK-20261216b` PM Directive, we preserve the 1m EMA9/15 core state machine and gate final signal emission behind five deterministic trend-quality filters.

Design constraints:
- **Re-use platform helpers:** Use `normalize_ist_timestamp` and `parse_ist_time` from `oi_watch_context` for IST bucket/cutoff calculations instead of duplicating time normalization.
- **Observer continuity (`engine.tick`):** Cooldown and higher-priority preemption call `continuation_detector.observe(...)` (`allow_signal=False`). All session/rolling/5m/leg state must stay updated during `observe()` while never emitting or consuming a leg lock.
- **Engine rollback symmetry:** When `AresEngine` rejects an emitted `TREND_CONTINUATION` signal downstream (R:R or IV gate), `_release_suppressed_detector_quota` must release the detector's directional leg lock so suppressed signals do not burn the leg.

---

## 2. Exact Contracts & Changes

### 2.1 Configuration (`config_profiles.py` -> `TuningConfig`)

Add seven explicit fields to `TuningConfig` (inherited by `NON_EXPIRY_CONFIG` and `EXPIRY_CONFIG`):

```python
continuation_min_session_efficiency: float = 0.35
continuation_chop_er_window: int = 30
continuation_min_chop_er: float = 0.15
continuation_require_vwap_alignment: bool = True
continuation_require_5m_ema_alignment: bool = True
continuation_one_trade_per_leg: bool = True
continuation_latest_entry_ist: str = "14:15"
```

Keep `continuation_enabled`, `continuation_regime_min_candles`, `continuation_pullback_max_candles`, `continuation_resume_volume_ratio`, and `continuation_min_score` intact.

---

### 2.2 Detector State & Gates (`detectors/continuation.py` -> `TrendContinuationDetector`)

#### A. New Internal State Fields (`__init__` + session reset)
- `_session_open: Optional[float] = None`
- `_session_high: Optional[float] = None`
- `_session_low: Optional[float] = None`
- `_recent_closes: List[float] = []` (trimmed to last `max(120, continuation_chop_er_window)` session closes)
- `_5m_bucket_key: Optional[tuple[int, int, int, int, int]] = None`
- `_5m_bucket_close: Optional[float] = None`
- `_ema9_5m: Optional[float] = None`
- `_ema15_5m: Optional[float] = None`
- `_leg_traded_bull: bool = False`
- `_leg_traded_bear: bool = False`

On session date rollover (`isinstance(candle.timestamp, datetime)` and `candle_date != self._session_date`), reset all of the above alongside `_ema9`, `_ema15`, and `self.state`.

#### B. Per-Bar Updates inside `_step(..., allow_signal: bool)`
Executed unconditionally on every bar (`update()` and `observe()`):
1. **Session range tracking:** Seed `_session_open`, `_session_high`, `_session_low` from the session's first candle (`open`, `high`, `low`); update `_session_high = max(...)` and `_session_low = min(...)` on subsequent candles.
2. **Rolling close buffer:** Append `float(candle.close)` to `_recent_closes`.
3. **5-minute aggregation & 5m EMAs (`_update_5m_ema(candle)`):**
   - If `isinstance(candle.timestamp, datetime)`:
     - `ts_ist = normalize_ist_timestamp(candle.timestamp)`
     - `bucket_key = (ts_ist.year, ts_ist.month, ts_ist.day, ts_ist.hour, ts_ist.minute // 5)`
     - If `_5m_bucket_key is not None and bucket_key != _5m_bucket_key and _5m_bucket_close is not None`:
       push `_5m_bucket_close` into 5m EMAs (`k9 = 2/10`, `k15 = 2/16`) so skipped `:04/:09` closes never lose the prior 5m bar.
     - Set `_5m_bucket_key = bucket_key`, `_5m_bucket_close = candle.close`.
     - If `ts_ist.minute % 5 == 4`: push `candle.close` immediately into 5m EMAs and clear `_5m_bucket_close = None` to prevent double-counting when the next bucket begins.
4. **1m EMA9/EMA15 update & leg lock reset:**
   - Update `_ema9` and `_ema15` (existing alpha `2/10`, `2/16`).
   - Reset leg lock when that direction's 1m stack breaks:
     - If `_ema9 <= _ema15`: `_leg_traded_bull = False`
     - If `_ema9 >= _ema15`: `_leg_traded_bear = False`

#### C. Entry Gate Evaluation at Resumption (`_passes_entry_gates(candle, direction)`)
Called only when `allow_signal=True` and `state.in_pullback` transitions to 1-bar EMA9 resumption, right before `_build_signal()`:

| Gate | Check | Telemetry key (`signal.market_context`) |
| :--- | :--- | :--- |
| **5b. Time cutoff** | If `cutoff = parse_ist_time(settings.continuation_latest_entry_ist)` is set and `ts_ist.time() >= cutoff`: block | `"entry_time_ist"` |
| **5a. Leg lock** | If `settings.continuation_one_trade_per_leg` and (`_leg_traded_bull` if bull else `_leg_traded_bear`): block | `"one_trade_per_leg"` |
| **3. Hard VWAP** | If `settings.continuation_require_vwap_alignment` and not (`candle.vwap > 0` and `(candle.close > candle.vwap if bull else candle.close < candle.vwap)`): block | `"vwap_aligned"` |
| **1. Session efficiency** | `rng = (_session_high - _session_low) if (_session_high is not None and _session_low is not None) else 0.0`; `day_eff = abs(candle.close - _session_open) / rng if (rng > 0 and _session_open is not None) else 0.0`; require `day_eff >= settings.continuation_min_session_efficiency` | `"session_efficiency"` |
| **2. Local chop ER** | `window = max(2, int(settings.continuation_chop_er_window))`; `closes = list(self._recent_closes)[-window:]`; if `len(closes) < 2`: block (`0.0`); else `path = sum(abs(closes[k] - closes[k-1]) for k in range(1, len(closes)))`; `er = abs(closes[-1] - closes[0]) / path if path > 0 else 0.0`; require `er >= settings.continuation_min_chop_er` | `"chop_er"` |
| **4. 5m EMA9/15 stack** | If `settings.continuation_require_5m_ema_alignment`: require `_ema9_5m is not None and _ema15_5m is not None` and (`_ema9_5m > _ema15_5m` if bull else `_ema9_5m < _ema15_5m`) | `"ema9_5m"`, `"ema15_5m"` |

#### D. Blocked Resumption vs Emitted Signal State Transitions
- If **any** of Gates 1–5 blocks the resumption candle:
  - Drop pullback only: `state.in_pullback = False`, `state.pullback_candles = 0`.
  - Keep `state.armed = True` and keep leg lock unchanged (`False`) per approved Directive Decision 3 (Option A).
  - Return `None`.
- If Gates 1–5 pass, call `_build_signal(...)`:
  - If `score < settings.continuation_min_score`: `self.state = None`, return `None` (preserves existing score-suppression state contract).
  - If signal is constructed:
    - Set leg lock (`_leg_traded_bull = True` if `bull` else `_leg_traded_bear = True`).
    - Clear `self.state = None` and return `signal`.

#### E. Rollback Helper (`release_leg_lock(direction: Direction) -> None`)
- Clears `_leg_traded_bull = False` for `Direction.BULLISH`, `_leg_traded_bear = False` for `Direction.BEARISH`.

---

### 2.3 Engine Quota Rollback (`engine.py`)

In `AresEngine._release_suppressed_detector_quota(self, signal: AresSignal)`:
```python
elif signal.setup_type == SetupType.TREND_CONTINUATION:
    self.continuation_detector.release_leg_lock(signal.direction)
```

---

## 3. TDD Verification Plan

1. **Config defaults test (`tests/unit/test_continuation.py`):** Assert all 7 new `TuningConfig` continuation gate defaults (`0.35`, `30`, `0.15`, `True`, `True`, `True`, `"14:15"`).
2. **Gate 1–5 unit tests (`tests/unit/test_continuation.py`):**
   - Session efficiency (`day_eff < 0.35`) blocks and keeps `armed=True, in_pullback=False`, allowing later retry in same leg once `day_eff >= 0.35`.
   - Local chop `ER` (`< 0.15` over up to 30 bars, plus `< 30` morning partial-window pass when directional) blocks choppy sequence and passes clean morning sequence.
   - Hard VWAP gate blocks counter-VWAP resumption (`close < vwap` on bull) while still allowing mid-pullback dips without aborting state; update `test_allows_counter_vwap_afternoon_recovery` -> verify blocked by default and allowed only when `continuation_require_vwap_alignment=False`; adjust `test_low_score_resumption_suppressed` to test VWAP-aligned low-volume (`score=3 < 4`).
   - 5m EMA9/15 gate aggregates 1m bars properly (both `:04/:09` closes and skipped-minute bucket rollovers), blocks when `< 2` completed 5m bars (`_ema9_5m == _ema15_5m`) or 5m stack opposes direction, and passes when 5m stack agrees.
   - One-trade-per-leg blocks second resumption on same 1m EMA9/15 leg, resets on opposite 1m cross (`_ema9 <= _ema15`) or session change, and releases cleanly via `release_leg_lock()`.
   - IST cutoff (`>= 14:15`) blocks resumption at `14:15` IST and allows `14:14` IST.
   - Preemption/cooldown `observe()` updates 5m EMAs, session range, rolling closes, and leg resets without emitting or locking leg.
3. **Engine quota rollback test (`tests/unit/test_task20261203b_enable_setups_and_continuity.py` or `test_continuation.py`):** Verify `_release_suppressed_detector_quota` on `TREND_CONTINUATION` releases the leg lock when R:R or IV gate vetoes emission.
4. **Full suite + `system_one` coverage + diff review.**

---

## 4. Risks & Mitigations

- **Cold-start mid-day restart without backfill:** If live engine starts mid-day without historical bars in buffer, `session_open` initializes from the first received bar and `5m EMAs` require 2 completed 5m bars (`~10` mins) before arming continuation. Fails safe (conservative skip rather than blind chop entry).
- **Pre-existing synthetic test fixtures:** `test_continuation.py` and `test_task20261203b_enable_setups_and_continuity.py` start monotonic regimes at `09:15`/`09:59`, yielding `3+` completed 5m bars and high `day_eff`/`ER` before resumption; verified in full test run after edits.
