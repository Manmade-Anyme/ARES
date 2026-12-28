# ADR-20261209: Decoupled Shadow Market Regime Monitor (5m ADX + Efficiency Hysteresis)

- **Status:** Proposed — Pending Human Approval (Documentation Only; No Code Implemented)
- **Date:** 2026-12-09
- **Task ID:** TASK-20261209
- **Author:** Software Architect Agent
- **Target Branch:** `feature/TASK-20261209-shadow-regime-monitor` → `staging` → `main`
- **Directive:** [`directives/TASK-20261209_shadow-market-regime-monitor.md`](../TASK-20261209_shadow-market-regime-monitor.md)
- **Audit Evidence:** [`docs/ARES_Market_Regime_Audit_2026-12-09.md`](../../docs/ARES_Market_Regime_Audit_2026-12-09.md)

---

## 1. Context & Constraints

1. **Empirical Problem (`Nov 12 – Dec 09, 2026`):** Across `67` live trades in the last 3 weeks (`2026-11-18` – `2026-12-09`), ARES suffered `42` `SL_HIT`s (`63%`), yielding `-77.10` spot pts / `-107.26` executed option pts / `-239.75` 1-lot reference option pts. Flat and slow-grind sessions produced `0` big winners (`ATR_SL_HIT` / `T2_HIT`) across `25` trades (`-99.1` spot / `-94.9` option pts).
2. **Existing Predictors Fail to Separate Flat vs. Trending:**
   - **XGBoost (`ml_predictions`)**: `SL_HIT` median `0.329` vs. `BigWin` median `0.319`.
   - **TypeSafe Jev (`llm_predictions`)**: Single-snapshot context without multi-bar path structure (`trending` calls lost `-114.3` option pts).
   - **Raw IV / Volume / Greeks** (evaluated from `3,459` `ml_collection` rows vs. `75` live trades): `iv_level` (`AUC 0.508`), `gamma_theta_ratio` (`AUC 0.510`), and 1-minute `vol_ratio` (`AUC 0.523`) do not separate flat chop from directional trends (`2026-11-20` had lowest IV `10.36` and surged `+463` pts; `2026-12-07` had high IV `16.62` and bled `-50.6` option pts inside a 107-pt box).
   - **Prior Kairos Monitor**: Unsmoothed 5m momentum and 15m IV triggers flickered `7.0–29.2` times/day.
   - **Legacy `speed_filter` (`engine.py:424-435`)**: `15-candle < 15 pts` triggered on only `1/75` trades (`0.1%` of cycles).
3. **Strict Architectural Mandate (Shadow Observation First):**
   - Must live in a **standalone, decoupled package (`market_regime/`)** — zero imports or entanglement with `AresEngine`, `detectors/*`, `PositionManager`, or `SignalDispatcher`.
   - Must act strictly as a **third observational alert indicator** alongside XGBoost `ML Prediction` and `Jev` forward predictions — **zero trade blocking or signal mutation** during Phase 1 observation.
   - Must use **DhanAPI data already fetched by ARES** (`PriceFetcher`) with zero new third-party API dependencies and zero SQL DDL migrations.

---

## 2. Design Decision

### 2.1 Macro Architecture: Zero-Coupling Shadow Observer

```mermaid
flowchart LR
    PF["PriceFetcher<br/>(Completed 1m Bars + PDH/PDL)"] -->|"Startup 5d Seed<br/>+ Live 1m Tick"| AGG["market_regime.aggregator<br/>(1m -> 5m OHLC Resampler)"]
    AGG -->|"Completed 5m Bars"| CLS["market_regime.classifier<br/>(ADX14 + sER + ER30 + Hysteresis)"]
    CLS -->|"Read-Only RegimeAssessment"| MAIN["main.py Signal Dispatch<br/>(Non-Blocking Attach)"]
    ENG["AresEngine.tick()<br/>(100% Untouched)"] -->|"AresSignal"| MAIN
    ML["SignalPredictor<br/>(XGBoost)"] -->|"ml_prediction"| MAIN
    MAIN -->|"signal.market_context['regime_assessment']"| DB["Supabase trade_analytics"]
    MAIN -->|"3rd Observational Field"| ALERTS["alerts.py / telegram_alerts.py<br/>(Discord + Telegram + Console)"]
```

**Isolation Guarantees:**
- `market_regime/` imports **only** Python stdlib (`collections`, `dataclasses`, `datetime`, `math`, `statistics`, `typing`) and `OHLCVCandle` / `IST` (or structural duck-typing on `timestamp, open, high, low, close`). It **never** imports `engine`, `detectors`, `position_manager`, `execution`, `storage`, or `system_one`.
- `AresEngine`, all detectors (`detectors/*.py`), `PositionManager`, and `SignalDispatcher` **never** import or reference `market_regime`.
- `system_one` (`Jev`) remains completely independent of `market_regime` so the operator can evaluate **1) ML Prediction**, **2) Jev**, and **3) Regime Monitor** side-by-side without cross-contamination.

---

### 2.2 Standalone Package Layout & Contracts (`market_regime/`)

#### A. `market_regime/config.py`
```python
@dataclass(frozen=True)
class RegimeMonitorConfig:
    enabled: bool = True
    shadow_only: bool = True          # Phase 1 invariant: never gates signals or trades
    bar_minutes: int = 5
    adx_period: int = 14
    adx_enter: float = 20.0           # Entry ADX floor
    adx_exit: float = 16.0            # Exit ADX deadband
    session_er_enter: float = 0.50    # |Spot - DayOpen| / (DayHigh - DayLow)
    session_er_exit: float = 0.35
    session_er_pause_shield: float = 0.60  # Prevents ADX-dip false exits during clean trends
    rolling_er_bars: int = 6          # 6 x 5m = 30m path efficiency window
    rolling_er_enter: float = 0.40
    rolling_er_exit: float = 0.25
    min_session_range_pts: float = 80.0
    opening_range_minutes: int = 15   # OR15 = first 3 x 5m bars (09:15–09:30 IST)
    enter_confirm_bars: int = 1       # 5m bars confirming entry
    exit_confirm_bars: int = 3        # 3 consecutive 5m bars (15m) confirming exit
    exit_min_dwell_bars: int = 2      # Minimum 5m bars in TRENDING before exit checks start
    startup_seed_days: int = 5        # Calendar lookback for PriceFetcher.fetch_spot_range
```
Validation in `__post_init__` enforces `adx_exit < adx_enter`, `session_er_exit < session_er_enter <= session_er_pause_shield <= 1.0`, `rolling_er_exit < rolling_er_enter <= 1.0`, positive finite bounds, and integer bar counts `>= 1`.

#### B. `market_regime/aggregator.py`
```python
@dataclass(frozen=True)
class FiveMinuteBar:
    start_time: datetime   # IST-aware bar open boundary (minute % 5 == 0, >= 09:15)
    end_time: datetime     # start_time + 5 minutes
    open: float
    high: float
    low: float
    close: float
    volume: int
    complete: bool
```
```python
class FiveMinuteCandleAggregator:
    def ingest_1m(self, candle: OHLCVCandle) -> Optional[FiveMinuteBar]:
        """Accept completed 1m IST candles; emit a newly completed FiveMinuteBar when a 5m bucket closes."""
    def ingest_history(self, candles: Iterable[OHLCVCandle]) -> List[FiveMinuteBar]:
        """Sort, deduplicate by 1m timestamp, and replay historical 1m bars for ADX warmup."""
```
**Boundary Rules:**
- Every 1m timestamp is normalized via `normalize_ist_timestamp()` (`oi_watch_context.py`). Bars outside `[09:15, 15:40)` IST are ignored.
- Bucket start = `ts` floored to 5-minute grid (`minute - (minute % 5)`).
- A 5m bar becomes `complete=True` either when a bar from a **later** 5m bucket arrives (closing the prior bucket even if Dhan dropped an intervening 1m minute) **or** when the `xx:x4` / `xx:x9` final minute of that 5m bucket is ingested. Duplicate 1m timestamps are idempotent no-ops.
- Retains a bounded deque of completed `FiveMinuteBar`s (`maxlen=250`, ~3+ trading days) for `ADX(14)` continuity across session boundaries while tracking `current_session_date` separately for session open/high/low/OR15 reset.

#### C. `market_regime/classifier.py`
```python
@dataclass(frozen=True)
class RegimeAssessment:
    regime: str                        # "TRENDING" | "FLAT" | "WARMING_UP"
    shadow_only: bool                  # True in Phase 1
    adx14_5m: Optional[float]
    session_er: float                  # |close - session_open| / (session_high - session_low)
    er_30m: float                      # 6-bar 5m path efficiency
    session_range_pts: float
    outside_pdhl: bool
    outside_or15: bool
    or15_ready: bool
    state_since_ist: Optional[str]     # ISO timestamp when current state entered
    exit_confirm_streak: int           # 0..3 consecutive exit bars observed
    bars_observed_5m: int
    evaluated_bar_end_ist: Optional[str]
    reason_summary: str

    def to_dict(self) -> Dict[str, Any]: ...
```
```python
class MarketRegimeClassifier:
    def __init__(self, config: RegimeMonitorConfig = RegimeMonitorConfig()): ...
    def seed_1m_history(self, candles: Iterable[OHLCVCandle], pdh: Optional[float] = None, pdl: Optional[float] = None) -> None: ...
    def observe_1m(self, candle: OHLCVCandle, *, pdh: Optional[float] = None, pdl: Optional[float] = None) -> RegimeAssessment: ...
    def current_assessment(self) -> RegimeAssessment: ...
```

---

### 2.3 Hysteresis State Machine Specification

Evaluated strictly once per **completed 5-minute bar**:

```mermaid
stateDiagram-v2
    [*] --> WARMING_UP: "< 28 completed 5m bars"
    WARMING_UP --> FLAT: ">= 28 completed 5m bars (session start default)"
    FLAT --> TRENDING: "All 4 entry gates pass for enter_confirm_bars (1 bar)"
    TRENDING --> FLAT: "Exit rule holds for exit_confirm_bars (3 consecutive bars) after min dwell (2 bars)"
```

1. **Cold-Start (`WARMING_UP`):** Requires `2 * adx_period = 28` completed 5m bars (`~2h 20m` across prior+current sessions, satisfied immediately at `09:15` when seeded with `>= 1` prior trading day). Once `>= 28` bars exist, initializes `state = "FLAT"`.
2. **Entry Rule (`FLAT -> TRENDING`):**
   - `breakout = outside_pdhl or outside_or15` (where `outside_pdhl` checks `close > pdh or close < pdl` when `pdh/pdl` valid, and `outside_or15` checks `close > or15_high or close < or15_low` once first 3 session 5m bars `09:15–09:30` exist).
   - `expansion = session_range_pts >= config.min_session_range_pts` (`80.0` pts).
   - `strength = adx14_5m >= config.adx_enter` (`20.0`).
   - `efficiency = (session_er >= config.session_er_enter) or (er_30m >= config.rolling_er_enter)` (`0.50` / `0.40`).
   - Transitions when `breakout and expansion and strength and efficiency` holds for `enter_confirm_bars` (`1` bar).
3. **Exit Rule (`TRENDING -> FLAT`):**
   - Evaluated only after `dwell_bars >= exit_min_dwell_bars` (`2` bars = `10m` minimum dwell).
   - `path_degraded = (session_er < config.session_er_exit) and (er_30m < config.rolling_er_exit)` (`< 0.35` and `< 0.25`).
   - `trend_lost = (adx14_5m < config.adx_exit) and (session_er < config.session_er_pause_shield)` (`ADX < 16.0` AND `sER < 0.60`).
   - Transitions to `FLAT` only after `(path_degraded or trend_lost)` holds for **`3` consecutive 5m bars (`15` minutes)**. Any single healthy bar resets `exit_confirm_streak = 0`.
4. **Session Boundary Reset:** When `candle_date != session_date`, `session_open/high/low`, `or15` bounds, `state = "FLAT"`, `dwell_bars = 0`, and `exit_confirm_streak = 0` reset for the new trading day, while the `FiveMinuteCandleAggregator` bar deque and Wilder `ADX(14)` history carry seamlessly across days.

---

### 2.4 Runtime Wiring, Alerts & Storage Contracts

#### A. Startup Warmup (`main.py`, after `fetch_previous_day_context` at lines 1354–1366)
- Instantiate `regime_monitor = MarketRegimeClassifier()`.
- Fetch historical 1m bars in `asyncio.to_thread` via existing [`PriceFetcher.fetch_spot_range`](file:///Users/manmadeanyme/Documents/Work/ARES/fetchers/price_fetcher.py#L347-L386) for `[now - 5 days, now]` (also replay any completed `price_fetcher.watch_candles` from today if already open mid-day).
- Wrap completely in `try/except`: on timeout or Dhan error, log warning and proceed (`WARMING_UP` warms automatically from live session bars).
- Pass `regime_active=True` status line to startup banner.

#### B. Per-Cycle Update & Signal Attachment (`main.py`)
- After `candle` is received and `engine.tick(...)` runs:
  - Call `regime_assessment = regime_monitor.observe_1m(candle, pdh=pdh, pdl=pdl)` inside `try/except`.
- When `signal` is emitted (alongside `ml_predictor.predict_from_raw` at `main.py:1631-1662`):
  - Attach `signal.regime_assessment = regime_assessment.to_dict()` (`AresSignal.regime_assessment: Optional[Dict[str, Any]] = None` in `models.py`).
  - Copy into `signal.market_context["regime_assessment"] = dict(signal.regime_assessment)` — **do NOT modify `execution_eligible`, `confidence`, `stop_loss`, `target_1`, `target_2`, or `PositionManager`**.
  - `AnalyticsLogger.log_entry` (`storage.py:291`) automatically persists `signal.market_context` into `trade_analytics.market_context` JSONB with **zero database migration**.

#### C. Alert Formatting (3rd Observational Indicator)
1. **Discord Signal Embed (`alerts.py:_send_discord_signal_raw` right after `🤖 ML Prediction` at lines 267–272):**
   - Field name: `🧭 Regime Monitor` (`inline=False`)
   - Value format:
     - `TRENDING`: `**TRENDING** (Shadow — does not block trades)` + `\nADX14(5m): {adx:.1f} | sER: {ser:.2f} | ER30: {er30:.2f} | Range: {rng:.0f} pts | Breakout: {brk}`
     - `FLAT`: `**FLAT** (Shadow — does not block trades)` + same metric line (`Inside PDHL & OR15` / `Low ADX/ER`)
     - `WARMING_UP`: `**WARMING_UP** ({bars}/28 5m bars — Shadow only)`
2. **Discord Text (`alerts.py:format_signal` lines 159–175) & Console (`main.py:format_signal_console`):**
   - Append single compact `🧭 Regime Monitor: {regime} (Shadow | ADX {adx:.1f} | sER {ser:.2f} | ER30 {er30:.2f})` line alongside `🤖 ML Prediction`.
3. **Telegram Signal Alert (`telegram_alerts.py:format_telegram_signal` lines 215–226):**
   - Append `🧭 <b>Regime (Shadow):</b> <b>{_esc(regime)}</b> ({_esc(summary)})` with full HTML escaping (`_esc`).
4. **Startup Banner (`alerts.py:_send_startup_discord_raw`):**
   - Add `+ [+] Regime Monitor : SHADOW (5m ADX/ER, non-blocking)`.

---

## 3. Alternatives Considered & Rejected

| Alternative | Why Rejected |
|---|---|
| **Kairos-style 1m/5m threshold alerts** | Empirical replay on `3,459` `ml_collection` rows flipped `7.0/day` (5m momentum) and `29.2/day` (15m IV). |
| **09:30 / 09:45 ORACLE one-shot day classifier** | `2026-11-19` looked flat at `09:45` (`ER 0.25`) before rallying `+327` pts; `2026-11-26`, `Dec 04`, `Dec 09` looked directional at `09:45` (`ER 0.72–0.86`) before dying flat; `Dec 08` flipped mid-day. |
| **Pure IV / VIX / Greeks / OI-box gate (`POC_Session_Volatility_Regime_Gate`)** | `iv_level` (`AUC 0.508`) and `gamma_theta` (`AUC 0.510`) failed on `Nov 20` (lowest IV `10.36`, big winner) vs. `Dec 07` (high IV `16.62`, `-50.6` opt bleed), and standing OI walls sit every 50 pts post-`TASK-20261202b`. |
| **Wiring directly inside `AresEngine.tick()`** | Mixes experimental observation state into detector engine and risks unintended regressions before multi-day live validation. |
| **Immediate hard trade blocking before live observation** | Operator explicitly requested multi-day shadow observation alongside ML & Jev first. |

---

## 4. Risks & Mitigations

| Risk | Mitigation |
|---|---|
| **Startup `fetch_spot_range` fails (Dhan 429 / expired token / network)** | Wrapped in non-blocking `try/except`; falls back to `WARMING_UP` using live session 1m bars, never crashes startup. |
| **Mid-day restart wipes in-memory 5m history** | Re-seeds `fetch_spot_range` + `price_fetcher.watch_candles` on startup, reconstructing exact `session_open/high/low/OR15` and `ADX(14)` state deterministically. |
| **Dhan 1m gap drops an `xx:x4` bar** | `FiveMinuteCandleAggregator` auto-closes the prior 5m bucket whenever any candle from a later 5m bucket arrives. |
| **Alert formatting regression (Discord embed limit / Telegram HTML)** | Pure formatters tested with existing and edge-case `regime_assessment` payloads (including `None` and malformed dicts). |
| **Accidental signal blocking or mutation** | Integration test verifies byte-for-byte / field-for-field parity of emitted signals and paper trades with `market_regime` enabled vs. disabled. |

---

## 5. Verification Plan (For Phase 1 Implementation After Approval)

1. **Unit Tests (`tests/unit/test_market_regime_classifier.py`):** 1m->5m resampling, duplicate bar handling, Wilder `ADX(14)` accuracy, `WARMING_UP` transition, `FLAT <-> TRENDING` hysteresis, `sER >= 0.60` pause shield, session-rollover reset, and multi-day replay assertions (`Dec 07`, `Dec 08`, `Dec 09` fixtures).
2. **Runtime Isolation Tests (`tests/unit/test_market_regime_runtime.py`):** Startup seed failure resilience, non-blocking `observe_1m` fault injection, and strict signal/trade parity when `regime == "FLAT"`.
3. **Alert & Persistence Tests (`tests/unit/test_market_regime_alerts.py`):** Discord embed/text, Telegram HTML, console output, and `AnalyticsLogger` `market_context.regime_assessment` persistence.
4. **Gate:** Full `python -m pytest tests/ -q` (`100%` pass) and `system_one` `100.00%` branch+line coverage preserved.
