<div align="center">

<a name="top"></a>
<a name="ares-adaptive-reversal--entry-signal-"></a>

# ARES

### Adaptive Reversal and Entry Signal

![Python](https://img.shields.io/badge/Python-3.10%2B-blue?style=for-the-badge&logo=python&logoColor=white)
![CI](https://github.com/Manmade-Anyme/ARES/actions/workflows/deploy.yml/badge.svg)
![Broker](https://img.shields.io/badge/Broker-DhanHQ%20v2-orange?style=for-the-badge)
![Database](https://img.shields.io/badge/Database-Supabase%20PostgreSQL-emerald?style=for-the-badge&logo=supabase&logoColor=white)
![ML Engine](https://img.shields.io/badge/ML%20Engine-XGBoost%203.0.5-purple?style=for-the-badge)
![Deployment](https://img.shields.io/badge/Deployment-Fly.io%20%7C%20Docker-informational?style=for-the-badge&logo=docker&logoColor=white)

**Asynchronous NIFTY 50 spot-signal research, manual options references, dual-channel alerts, and ML-assisted market analysis**

<p><kbd>1m signals</kbd> &nbsp; <kbd>5m ATR</kbd> &nbsp; <kbd>IV + Option Gate</kbd> &nbsp; <kbd>Discord + Telegram</kbd> &nbsp; <kbd>XGBoost + Jev</kbd></p>

[Recent Updates](#recent-updates) | [Architecture](#architecture) | [Detection](#detection-strategies-and-confidence) | [Options](#option-pricing-and-lot-suggestions) | [Trade Tracking](#trade-tracking-and-post-t1-atr) | [Alerts](#dual-channel-alerts) | [Predictions](#machine-learning-and-jev-predictions) | [Setup](#setup-and-local-execution) | [Deployment](#deployment)

</div>

---

ARES evaluates completed one-minute NIFTY spot candles alongside open interest (OI), implied volatility (IV), Greeks, and structural levels. It applies a real-time IV and option-responsiveness gate across all setups, broadcasts signals to **Discord** and **Telegram**, calculates Delta/Gamma option entry/SL/target references, and tracks the spot and option lifecycle in Supabase. XGBoost adds in-process probabilities; a separate TypeSafe Jev worker (`jev-1.16.0`) provides advisory assessments from persisted observations.

> [!IMPORTANT]
> The current `main.py` signal path registers manual `SIGNAL_REFERENCE` trades and publishes signals/updates for downstream consumers (such as TALOS and SpanQuant). It submits no new paper or broker entry orders directly. Tracking continues independently of capital, suggested lots, or whether an option bracket is executable. Retained paper-execution APIs have separate observed-fill requirements, and new live order dispatch inside ARES remains blocked.

<a name="recent-updates"></a>

## Recent Updates

This README reflects **`origin/main` through 22 December 2026** (`de5fb64`, PR #262). Earlier [CHANGELOG.md](CHANGELOG.md) entries preserve implementation-time history and audit metrics.

### December 2026 Highlights

| Date / Task | What changed |
|---|---|
| `TASK-20261222-log-usage` (PR #261/#262) | Clears `OPTION:SELECTED` at startup and when selected quotes are removed/replaced without redundant empty Supabase deletes. OI Watch skips inference reads outside `09:15-15:30 IST` and wakes at open (startup recovery and cancellation delivery remain active). |
| `TASK-20261221b` (PR #259/#260) | Hardened IV crush and option responsiveness filters: bid-ask midpoint effective option price with wide/crossed/detached-book fallback to LTP, theta capture, elapsed-second normalization of `d1/d3/d5_iv` and `d1_avg_iv`, `ATM_AVG_IV_MAXLEN=1500`, post-`09:30 IST` session high anchor, `ACUTE_IV_CRUSH`, `OPTION_LOW_DELTA_CAPTURE`, `OPTION_EXCESS_BLEED_ON_PULLBACK`, and targeted 0DTE afternoon `OPTION_RESPONSIVE_OVERRIDE`. |
| `TASK-20261221a` (PR #257/#258) | Included Gamma in adverse option stop-loss projections for both calls and puts while preserving existing buffers, expiry caps, spot exits, and lot-sizing rules. |
| `TASK-20261221` / `TASK-20261218` | Fixed Discord multipart payload handling (`--form-string`) in weekly ML CI. Separated candidate vs active calibration evidence, restored pre-reset archive ingestion alongside purged walk-forward post-reset validation, decoupled detector-tier validation from XGBoost promotion, and pinned Jev to `jev-1.16.0` with versioned context/questions. |
| `TASK-20261217a` | Aligned REST polling to wall-clock `:01.5` boundaries (with capped same-minute retries), added thread-safe shared Dhan request pacing (`>= 1.05s` across `PriceFetcher` and `OIFetcher`), clamped pre-market sleeps to `09:15:00 IST`, and rendered `display_status="T2_TOUCHED"` on Discord without mutating `trade["state"]` (`T1_HIT`). |
| `TASK-20261216` / `TASK-20261216b` | Refactored `TrendContinuationDetector` to pure `9/15 EMA` alignment + `EMA15` pullback + 1-bar `EMA9` resumption (dropping VWAP-proximity and 2-bar `resume_pending`), then added a 5-gate trend-quality filter (`< 14:15 IST`, 1 trade per 1m leg with veto rollback, hard VWAP alignment, `day_eff >= 0.35`, `chop_er >= 0.15`, completed `5m EMA9/15` stack). |
| `TASK-20261215b` | Added unified final-stage `iv_option_gate.py` (`ContractHistoryTracker` per `(expiry, strike, CE/PE)`) hard-blocking falling-IV and unresponsive-option setups across all setups before emission (zero survivorship-bias logging in `ml_collection.meta_features`, lock rollback, and OI-watch cancellation via `REJECTED_BY_IV_GATE`). |
| `TASK-20261215a` / `TASK-20261208e` | Switched `_expected_move_diagnostics` to vega-implied time-to-expiry (`_vega_implied_sqrt_t`) to fix Dhan's `+5.65h` IV clock offset. Tightened `EXPIRY_CONFIG` (`risk_per_trade_pct=2.5`, `option_sl_noise_buffer_pts=1.5`, `option_sl_stale_iv_buffer_pts=0.0`, `option_sl_max_loss_pct=0.20`). Added dual-layer SL label (`Floor | Spot: ...`) in Discord. |
| `TASK-20261214b` / `TASK-20261214c` | Added `PositionManager._promote_sl_on_t2` to move Spot SL to `target_1` and Option SL to `T1_FLOOR` (`OPTION_SL_FLOOR_HIT`) on `T2_HIT` unless ATR SL is already at or above T1. Skipped unrecoverable post-expiry/incomplete option pins in `reference_recovery.py` while keeping spot exit recovery active. |
| `TASK-20261214` / `14e` / `16` | Added option Entry/SL/T1/T2 lines to Telegram signal alerts (independent of `lots=0`), omitted estimated option exit/PnL blocks from Telegram closure updates, and dropped redundant message timestamps in Telegram (retaining `T2_TOUCHED` historical touch time). |
| `TASK-20261208` / `08b` / `08c` | Tightened `IV_GATED_BREAKOUT` levels to `18/30/70` with `14:30 IST` cutoff, added pre-T1 half-SL tightening (`0-1 DTE`, `>= 35m`, `0.5x` risk), lowered opening entry filter from `09:45` to `09:30 IST`, and rolled `RETEST_READY` OI walls forward on favorable same-direction trend shifts without firing duplicate watches. |
| `TASK-20261207` / `07b` | Deduplicated Dhan error parsing, Stage-1 ML filters, and numeric coercion; removed unused `tqdm`. Enforced minimum T1-to-T2 structural clearance (`15.0` pts `OI_WALL_REJECTION`, `20.0` pts others). |
| `TASK-20261202` / `02b` / `03` / `03b` / `04` | Eliminated `57014` RPC timeouts with native `uuid` joins and partial indexes; included standing OI walls in `LevelFetcher.build_levels`; moved cooldowns to candle timestamps and explicit IST clocks; re-enabled fixed setups, added `.observe()` continuity, removed `entry_zone` (exact `trigger_price`); eliminated midday tick-replay event-loop stalls (`O(1)` quote append and `O(unread)` tail tick drain). |

<details>
<summary><strong>View November and earlier milestones</strong></summary>

| Update | Current behavior | Reference |
|---|---|---|
| Real-time option WS ticks and stall recovery (`TASK-20261127`) | Streams option WebSocket ticks alongside spot ticks and recovers stalled spot candles / `live_spot`. | `CHANGELOG.md` |
| ATM `[0.45, 0.55]` delta selection (`TASK-20261126b`) | Selects ATM-biased delta strikes with invalid-bracket guardrails. | `CHANGELOG.md` |
| Dual-channel Telegram alerts (`TASK-20261124` / `26`) | Broadcasts compact signal and lifecycle updates to Telegram alongside Discord. | `telegram_alerts.py` |
| Decoupled trade lifecycle (`TASK-20261123`) | Keeps trade lifecycle decoupled from broker execution. | `CHANGELOG.md` |
| Closed-trade exit and spot P&L (`TASK-20261125b`) | Persists exit price and spot P&L immediately on close. | `CHANGELOG.md` |
| Option ATR session reset (`TASK-20261120`) and prior-session seed (`TASK-20261125`) | Isolates rolling ATR windows per session and recovers across illiquid gaps. | `CHANGELOG.md` |
| Dual-domain option target triggers (`TASK-20261118b`) | Supports T1/T2 option premium target monitoring with zero-lag milestone/exit path (`TASK-20261118`). | `CHANGELOG.md` |
| Historical backup and clean-slate reset (`2026-11-12`) | Backed up pre-`2026-11-12 IST` records and reset all 8 ARES event/log tables for clean post-update analysis. | [TASK-20261112 record](docs/TASK-20261112_supabase-backup-and-reset.md) |
| Gated Trend Expansion (PR #157) | Evaluates rolling expansion regime and reclaim/breakout setups on every completed candle during `09:15-15:30 IST`. | [PR #157](https://github.com/Manmade-Anyme/ARES/pull/157), [spec](docs/POC_Trend_Expansion_Strategy_Validation.md) |
| Completed-candle inputs (PR #140) and Dhan WS string ID (PR #144) | Evaluates each completed bar once, rebuilds full-session VWAP, and sends string security IDs for WebSocket ticks. | [input contract](docs/completed-candle-inputs.md) |

</details>

<a name="architecture"></a>

## Architecture

```mermaid
graph TD
    REST["Dhan REST - 1m bars, PDH/PDL, option chain with shared pacing"]
    WS["Dhan WebSocket - spot and option ticks"]
    QUOTE["QuoteService - live spot and OPTION:SELECTED cleanup"]
    ENGINE["AresEngine - priority detectors and observe continuity"]
    GATE["iv_option_gate - real-time IV and option responsiveness"]
    MAIN["main.py - wall-clock 01.5s loop and option references"]
    PM["PositionManager - SL, T1, T2 promotion, pre-T1 tighten, 5m ATR"]
    COLLECT["MLCollector and signal storage"]
    WATCH["OI watch outbox - 09:15 to 15:30 IST"]
    DB["Supabase PostgreSQL"]
    JEV["Independent Jev worker - jev-1.16.0"]
    TRAIN["Offline ML training and calibration"]
    PREDICT["In-process SignalPredictor - XGBoost"]
    DISCORD["Discord alerts and weekly reports"]
    TG["Telegram alerts - optional dual channel"]

    REST --> ENGINE
    WS --> PM
    WS --> QUOTE
    QUOTE --> DB
    ENGINE --> GATE
    GATE --> MAIN
    ENGINE --> WATCH
    MAIN --> PM
    MAIN --> COLLECT
    PM --> DB
    COLLECT --> DB
    WATCH --> DB
    DB --> JEV
    JEV --> DISCORD
    DB --> TRAIN
    TRAIN --> PREDICT
    PREDICT --> MAIN
    MAIN --> DISCORD
    MAIN --> TG
    PM --> DISCORD
    PM --> TG
```

| Layer | Responsibility |
|---|---|
| Ingestion and pacing | `PriceFetcher` retrieves 1m OHLCV and daily PDH/PDL; `OIFetcher` retrieves option chain, OI, IV, and Greeks; shared helpers in `fetchers/__init__.py` pace Dhan REST calls `>= 1.05s` apart; `TickFeed` streams spot and option ticks with `O(unread)` tail draining. |
| Detection and final gate | `AresEngine` runs detectors in short-circuit priority order, keeps multi-candle detectors warm with `.observe()` during cooldowns/preemption, enforces structural T1/T2 clearance and candle-timestamp cooldowns, and runs `iv_option_gate.py` (`ContractHistoryTracker`) as the final pre-emission veto. |
| Trade and ATR tracking | `PositionManager` manages manual `SIGNAL_REFERENCE` trades, pre-T1 half-SL tightening (`0-1 DTE`), `T1_HIT`, `T2_TOUCHED` milestone alerts, `T2_HIT` SL promotion to `T1`/`T1_FLOOR`, and Wilder 5m ATR runners with `O(1)` quote appends. |
| Options and candles | `options_math.py` computes Delta/Gamma projections (including Gamma in adverse stops), vega-implied IV clock diagnostics, and lot sizing. `options_candles.py`, `trade_candles.py`, and `quote_service.py` manage candle history and `OPTION:SELECTED` cleanup. |
| Alerting | `alerts.py` (Discord) and `telegram_alerts.py` (Telegram) deliver dual-channel signal, watch, milestone, and exit notifications; `reports.py` handles weekly/monthly digests. |
| Persistence | `storage.py` persists signals, trades, analytics, and prediction audits; `MLCollector` records full snapshots including `iv_option_gate` vetoes. Canonical UUIDs link records across schema modes. |
| Advisory predictions | XGBoost runs in-process (`ml_signal/`). Independent `system_one.consumer` polls saved signals and SQL-window-gated OI watches for Jev (`jev-1.16.0`) assessments. |

### Completed candles, polling alignment, and tick monitoring

- Pre-market sleeps clamp to **`09:15:00 IST`**; live polling aligns to wall-clock **`:01.5`** boundaries with capped same-minute retries (`5s`, `10s`, `15s`, max `3` before resetting to `:01.5`).
- Detectors receive the **latest newly completed current-session 1m bar**. Forming, duplicate, prior-session, and invalid bars do not advance strategy state; startup rebuilds full-session VWAP from Dhan history without replaying bars into detector buffers.
- No-new-candle polls keep protective monitoring active and request fresh REST LTP when WebSocket ticks are inactive. Terminal (`CLOSED`/`STOPPED_OUT`) trades are skipped during per-tick spot/option ATR replay (`TASK-20261204`).
- An already-running session makes one bounded final-bar attempt during `15:30-15:31 IST` for the completed `15:29` bar (analysis-only, no entry alert, sizing, or trade registration).

See the [completed-candle input contract](docs/completed-candle-inputs.md).

### Spot-based outcomes

> [!NOTE]
> Detection, setup geometry, trade labels, and `pnl_points` use **NIFTY spot points**. Weekly/monthly option-reference P&L uses captured premium marks when available; it does not redefine spot outcomes or establish an option fill or realized account P&L.

<a name="detection-strategies-and-confidence"></a>

## Detection Strategies and Confidence

Six strategies run in short-circuit priority order. All signals pass R:R checks, cooldowns, earliest-entry (`09:30 IST`), and the final real-time **IV and Option Responsiveness Gate (`iv_option_gate.py`)** before emission. Suppressed signals never write trade rows, emit alerts, or consume cooldowns; detector daily/leg locks roll back cleanly and delivered OI-wall watches cancel with `REJECTED_BY_IV_GATE`.

| Priority | Detector | Entry logic and key gates |
|---|---|---|
| 1 | Failed Breakout | Close back inside a crossed structural level; any finite negative ATM IV change on confirmation vetoes. Scores weak breakout volume, active OI growth, and deep close-back (min score `2`). |
| 2 | OI Wall Rejection | Separates wall bias/persistence from entry: interaction, favorable excursion, then secondary defended-side retest on a later candle. Favorable same-direction wall rolls keep `RETEST_READY` alive without duplicate watches (`TASK-20261208c`). |
| 3 | Gated Trend Expansion | Rolling 2-of-4 expansion regime with VWAP-reclaim and breakout setups across `09:15-15:30 IST` (requires verified PDC and valid fresh ATM Call IV when enabled). |
| 4 | Trend Continuation | Pure `9/15 EMA` alignment + `EMA15` pullback + 1-bar `EMA9` resumption, filtered by the 5-gate trend-quality stack (`< 14:15 IST`, 1 trade per 1m leg, hard VWAP alignment, `day_eff >= 0.35`, 30-bar `chop_er >= 0.15`, completed `5m EMA9/15` alignment). |
| 5 | IV-Gated Breakout | Consolidation-base breakout requiring price, volume, VWAP, and valid ATM Call IV confirmation. Late-session cutoff at **`14:30 IST`**. |
| 6 | Exhaustion Reversal | Volume climax + doji-like small body after history minimum; scored on IV expansion, structural proximity, and volume/body strength. |

Lower-priority multi-candle detectors (`TrendContinuationDetector`, `ExhaustionDetector`) stay warm via `.observe()` during cooldowns, pre-`09:30` warmup, and higher-priority preemption (`TASK-20261203b`).

### Setup geometry (`config_profiles.py`)

Both profiles share these spot-point defaults:

| Setup | Initial SL | T1 | T2 fallback | Min T1-to-T2 gap |
|---|---:|---:|---:|---:|
| `EXHAUSTION_REVERSAL` | 18 | 24 | 45 | 20 |
| `TREND_CONTINUATION` | 18 | 22 | 55 | 20 |
| `OI_WALL_REJECTION` | 16 | 25 | 40 | 15 |
| `FAILED_BREAKOUT` | 16 | 22 | 55 | 20 |
| `IV_GATED_BREAKOUT` | 18 | 30 | 70 | 20 |

T2 picks the nearest eligible structural level (including standing OI walls from `LevelFetcher.build_levels`) sitting at least the minimum clearance beyond T1, otherwise uses the fallback. Trend Expansion computes dynamic reclaim/breakout structural SL/T1 bounded by configured stop limits. Signals emit exact `trigger_price` (the former `entry_zone` range was removed in `TASK-20261203b`).

### Non-Expiry vs Expiry Profile Differences

| Parameter | `NON_EXPIRY_CONFIG` | `EXPIRY_CONFIG` |
|---|---:|---:|
| `risk_per_trade_pct` | `4.0%` | **`2.5%`** |
| `option_sl_noise_buffer_pts` | `3.0` | **`1.5`** |
| `option_sl_stale_iv_buffer_pts` | `1.5` | **`0.0`** |
| `option_sl_max_loss_pct` | `None` | **`0.20` (20% cap)** |
| `breakout_confirmation_candles` | `3` | `2` |
| `breakout_writers_active_min_pct` | default | `5.0%` |
| `oi_wall_min_oi` | default | `6,000,000` |
| `oi_wall_approach_distance` / `test` | default | `60.0` / `15.0` |
| `oi_wall_min_excursion_pts` / `retest` | default | `15.0` / `15.0` |
| `exhaustion_body_ratio` / `iv_spike` | default | `0.30` / `3.5` |
| `level_scan_range` | `500.0` | `400.0` |
| `continuation_regime_min` / `pullback_max` | default | `10` / `8` |
| `iv_gate_vega_bleed_15m_pts` | default | **`-2.0`** |
| `iv_gate_flat_spot_bleed_pts` | default | **`-2.5`** |
| `iv_gate_pullback_excess_bleed_pts` | `-2.0` | **`-1.75`** |

### Unified IV and Option Responsiveness Gate (`iv_option_gate.py`)

`ContractHistoryTracker` maintains a per-`(expiry, strike, CE/PE)` rolling ring buffer (`ATM_AVG_IV_MAXLEN = 1500`) to avoid 50-pt ATM strike-switch skew artifacts:
- **Effective option price:** Bid-ask midpoint with wide/crossed/detached-book (`abs(mid - ltp) <= max_spread`) fallback to LTP.
- **Pillar 1 (IV regime):** Elapsed-second-normalized `d1/d3/d5_iv` and same-strike pair `d1_avg_iv`, post-`09:30 IST` session high anchor, `ACUTE_IV_CRUSH`, sustained 15m/vega bleed, and genuine 1m/3m rebound / late-expiry (`>= 13:00 IST`) `OPTION_RESPONSIVE_OVERRIDE`.
- **Pillar 2 (Option responsiveness):** Midpoint delta, calendar theta deduction, `excess_d_ltp`, `capture_ratio` denominator floor (`>= 2.0` expected move with `signed_d_spot >= 6.0`), `OPTION_LOW_DELTA_CAPTURE`, and `OPTION_EXCESS_BLEED_ON_PULLBACK`.

### OI-wall watches and cancellation

Both profiles enable `RETEST_READY` heads-up watches while waiting for a pullback. Favorable same-direction wall rolls preserve the active episode and watch lifecycle (`_episode_wall_keys`). Delivered watches cancel on expiry, replacement, breach, R:R failure, session rollover, or `REJECTED_BY_IV_GATE`. See [watch cancellation](docs/oi-wall-watch-cancellation.md) and [OI-wall Jev assessment](docs/OI%20Wall%20Watch%20Jev.md).

<a name="option-pricing-and-lot-suggestions"></a>

## Option Pricing and Lot Suggestions

`options_math.py` builds an option bracket from the spot signal and full option chain:

1. **Select a current-expiry contract:** Correct CE/PE direction with complete quote/Greek inputs, absolute delta in `[0.45, 0.55]`, closest to **0.50**.
2. **Project premium levels:** Uses signed Delta and **Gamma** from the selected quote's underlying spot (including Gamma in adverse stop projections as of `TASK-20261221a`, falling back to linear loss past the quadratic turning point). Applies spread, profile noise buffer, stale-IV buffer (`0.0` on expiry), optional expiry loss cap (`20%` on 0DTE), and `₹0.05` tick rounding.
3. **Vega-implied IV diagnostics:** Uses `_vega_implied_sqrt_t` (inverse-CDF on ATM `vega`/`delta`) with calendar fallback to `15:40 IST` to eliminate false `IV_FEED_STALE` alerts caused by Dhan's `+5.65h` IV clock offset.
4. **Size independently from pricing:** Fetches Dhan available funds (unavailable/nonpositive clamped to zero), caps by risk (`4.0%` non-expiry / `2.5%` expiry), affordability, and `options_max_lots_cap = 10` (`65` units/lot default). Unavailable funds or `lots=0` do not hide entry/SL/target prices or suppress spot tracking.

See [MANM-176](docs/MANM-176-options-entry-exit-sl-greeks-limit-orders.md) for full pricing and retained paper-order contracts.

<a name="trade-tracking-and-post-t1-atr"></a>

## Trade Tracking and Post-T1 ATR

| Phase | Behavior |
|---|---|
| Registration | Persisted signals register as manual `SIGNAL_REFERENCE` trades independently of capital/lots. Failed registrations retry from frozen payloads. |
| Before T1 | Monitors initial SL and T1 via WebSocket ticks and completed candles. On `0-1 DTE` trades open **`>= 35 minutes`** without T1, one-way tightens Spot SL and `option_trailing` (`index_guard_stop` / `locked_option_sl`) to **`0.5x` initial risk** (`TASK-20261208`). |
| T1 | Marks `T1_HIT` and moves Spot SL to entry (spot analytics model a 50% T1 allocation). |
| T2 touch | Sends `T2_TOUCHED` milestone notification (`display_status="T2_TOUCHED"` in Discord without mutating `trade["state"]` from `T1_HIT`). |
| T2 hit SL promotion | `PositionManager._promote_sl_on_t2` moves Spot SL to `target_1` and Option SL to `T1_FLOOR` (`OPTION_SL_FLOOR_HIT`) unless active ATR SL is already at or above T1 (`TASK-20261214b`). |
| ATR warmup and runner | Uses completed 5m bars, Wilder `ATR(5)`, `HHV/LLV(10)`, multiplier `2.5`. Checks close against previous stop before ratcheting; exits bullish strictly below, bearish strictly above. |
| Recovery and performance | Skips unrecoverable post-expiry/incomplete option pins in `reference_recovery.py` while keeping spot exit recovery active (`TASK-20261214c`). Skips terminal trades in per-tick ATR replay (`TASK-20261204`). |

### Weekly and monthly performance reports

1. **Concurrent in-session scheduler (`_run_in_session_report_scheduler` in `main.py`):** Fires at **`15:28:00 IST`** while the Fly machine is running.
2. **Standalone CLI (`scripts/send_weekly_report.py`):** Run locally or via CI (`--period weekly|monthly|both [--date YYYY-MM-DD] [--dry-run] [--check-day] [--force]`). Escalates failures to `DISCORD_HEALTH_WEBHOOK_URL`.
3. **Graceful shutdown fallback:** `fly.toml` sets `kill_timeout = '30s'`.

Reports keep spot P&L points separate from one-lot option premium reference marks (`OPTION_REFERENCE_ACCOUNTING_ENABLED`, default `true`).

<a name="dual-channel-alerts"></a>

## Dual-Channel Alerts

| Channel | Module | Behavior |
|---|---|---|
| **Discord** | `alerts.py` | Compact option entry/SL/T1/T2/lots (`discord_show_option_details=True` adds diagnostics), dual-layer SL label `₹ <floor> (Floor | Spot: <synthetic_spot_sl>)`, `display_status="T2_TOUCHED"` on T2 milestones, `T1_FLOOR` / `OPTION_SL_FLOOR_HIT` updates, and weekly/monthly digests. |
| **Telegram** | `telegram_alerts.py` | Optional second channel controlled by `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, and `TELEGRAM_ALERTS_ENABLED`. Includes Option Entry/SL/T1/T2 lines (even when `lots=0`), omits estimated option exit/PnL blocks on closures, and omits redundant timestamps (retaining `T2_TOUCHED` historical touch time). |

<a name="machine-learning-and-jev-predictions"></a>

## Machine Learning and Jev Predictions

### In-process XGBoost (`ml_signal/`)

- `MLCollector` persists technical, OI, IV, Greek, structural, detector, and `iv_option_gate` outcomes (including vetoes) with `feature_version` metadata. Unobserved values stay `NULL`/`NaN`.
- `SignalPredictor` loads the highest promoted artifact (`v11` baseline) and applies validated calibration gating (`HIGH` to `MEDIUM` fail-safe).
- `PredictionLogger` writes sanitized rows to service-role-protected `ml_predictions`.
- Weekly offline training (`.github/workflows/ml_training.yml`, Saturday `00:00 UTC / 05:30 IST`) combines archived pre-reset history with live Supabase data, enforces purged walk-forward checks on both full and post-reset windows, isolates candidate vs active calibration reports, decouples rule-based detector validation from model promotion, and uses `--form-string` for Discord payloads (`TASK-20261221`).

See [ml_signal/README.md](ml_signal/README.md), [calibration design](docs/MANM-157-confidence-calibration-design.md), and [data retention/privacy](docs/data_retention_and_privacy.md).

### Independent TypeSafe Jev worker (`system_one/`)

- Polls persisted signal-bound snapshots (`jev-1.16.0` default, overridable via `TYPESAFE_MODEL`) for advisory T1/SL/T2 and market-context assessments with versioned prompts and durable delivery state.
- OI Watch skips inference reads outside `09:15-15:30 IST` and wakes at open (`TASK-20261222-log-usage`), while startup recovery and cancellation delivery stay active.
- `scripts/run_app_with_jev.sh` supervises main and Jev together with shared watch-run metadata.

<a name="backtesting-and-visualization"></a>

## Backtesting and Visualization

`backtest/` provides historical spot-candle simulation, performance reports, and a TradingView PineScript v6 exporter. Simulation results describe the replay model and do not guarantee live fills or profitability.

<a name="project-structure"></a>

## Project Structure

<details>
<summary><strong>Explore the repository</strong></summary>

```text
ARES/
├── main.py                 # Wall-clock :01.5 loop, pacing, persistence, report scheduler
├── engine.py               # Detector priority, .observe() continuity, T1/T2 clearance, IV gate
├── config.py               # Environment credentials and settings facade
├── config_profiles.py      # NON_EXPIRY_CONFIG, EXPIRY_CONFIG, OI_WATCH_JEV_CONFIG
├── models.py               # Candles, signals, quotes, Greeks, and option brackets
├── iv_option_gate.py       # ContractHistoryTracker and unified Pillar 1 + Pillar 2 gate
├── options_math.py         # Delta/Gamma projection (incl. stop Gamma), vega-implied IV, sizing
├── options_candles.py      # Option candle history and aggregation helpers
├── trade_candles.py        # Trade-window candle helpers
├── quote_service.py        # Live spot and OPTION:SELECTED persistence + cleanup
├── atr_trailing.py         # Completed 5m aggregation, Wilder ATR bands, T1_FLOOR guard
├── position_manager.py     # Manual spot lifecycle, pre-T1 tighten, T2->T1 promote, ATR runner
├── alerts.py               # Discord signals, watches, dual-layer SL, lifecycle alerts
├── telegram_alerts.py      # Optional Telegram dual-channel alerts
├── reports.py              # Weekly/monthly performance report generation
├── storage.py              # Signal/trade persistence and prediction audits
├── fetchers/               # PriceFetcher, OIFetcher, LevelFetcher, TickFeed, shared pacing
├── detectors/              # breakout, continuation, exhaustion, expiry, iv_breakout, oi_wall, oi_wall_entry, trend_expansion
├── execution/              # Retained paper APIs, option-reference accounting & recovery
├── ml_signal/              # Collector, inference, calibration, offline training, validation
├── system_one/             # Independent Jev worker (jev-1.16.0), prompts, durable delivery
├── oi_watch_outbox.py      # Durable ready-watch producer and lifecycle writes
├── oi_watch_context.py     # Watch candle provenance and frozen observations
├── backtest/               # Historical simulation and PineScript v6 export
├── schema.sql              # Core tables and bridge trade-entry RPC
├── migrations/             # Reviewed upgrades (incl. 20261202 RPC index optimization)
├── scripts/                # run_app_with_jev.sh, send_weekly_report.py, audit utilities
├── docs/                   # Runtime contracts, audits, implementation guides, research
├── tests/                  # Unit, integration, SQL, and regression suites
└── .github/workflows/      # CI/deploy, weekly ML training, operational workflows
```

</details>

<a name="setup-and-local-execution"></a>

## Setup and Local Execution

### 1. Python environment

Use **Python 3.10** to match Docker and CI (XGBoost `3.0.5`, TypeSafe SDK `>=0.7.5,<0.8.0`).

```bash
git clone https://github.com/Manmade-Anyme/ARES.git
cd ARES
python3.10 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
```

### 2. Environment variables (`.env` — secrets only)

Trading parameters live in `config_profiles.py`; only credentials and toggles live in `.env`:

| Variable | Type / default | Purpose |
|---|---|---|
| `DISCORD_WEBHOOK_URL` | String / empty | Discord signal, lifecycle, and Jev/watch alerts. |
| `DISCORD_HEALTH_WEBHOOK_URL` | Optional string / unset | Heartbeats and operational/error alerts. |
| `TELEGRAM_BOT_TOKEN` | Optional string / empty | Telegram bot token (empty disables Telegram; Discord unaffected). |
| `TELEGRAM_CHAT_ID` | Optional string / empty | Telegram destination chat ID. |
| `TELEGRAM_ALERTS_ENABLED` | Boolean / `true` | Master switch for Telegram broadcasts. |
| `SUPABASE_URL` | String / empty | Supabase API URL (required). |
| `SUPABASE_KEY` | String / empty | Main engine persistence and Dhan credential lookup. |
| `SUPABASE_SERVICE_ROLE_KEY` | String / empty | Backend-only key for Jev lifecycle RPCs and `ml_predictions`. |
| `OPTION_REFERENCE_ACCOUNTING_ENABLED` | Boolean / `true` | Enables one-lot premium-mark capture. |
| `OPTION_ATR_ENABLED` | Boolean / `true` | Enables post-T1 Option ATR trailing. |
| `TYPESAFE_API_KEY` | String / unset | Required for hosted Jev inference. |
| `TYPESAFE_MODEL` | Optional / `jev-1.16.0` | Shared Jev model override for confirmed-signal and ready-watch paths. |
| `JEV_INCLUDE_XGBOOST_COMPARISON` | `"0"` / `"1"` | Includes live `ml_predictions` row as `xgboost_comparison` context. |

Dhan credentials load at startup from Supabase `api_keys` where `provider = 'DHAN'`.

### 3. Database provisioning

| File | Purpose |
|---|---|
| [schema.sql](schema.sql) | Core signals, active trades, analytics, prediction audit, bridge RPC. |
| [ml_signal/schema.sql](ml_signal/schema.sql) | ML collection and prediction tables. |
| [migrations/](migrations/) | Reviewed upgrades (including `20261202_optimize_option_accounting_recovery.sql` native UUID index fix). |
| [TASK-210 migration](migrations/2026-10-01-task210-llm-predictions.sql) | Jev confirmed-signal jobs, predictions, and lifecycle RPCs. |
| [TASK-211 migration](migrations/2026-10-08-task211-oi-watch-jev.sql) | Ready-watch storage, producer fencing, recovery, and delivery RPCs. |

> [!NOTE]
> Live Supabase retains ARES event/log rows from **`2026-11-12 00:00 IST` onward**; pre-reset history is archived per [TASK-20261112_supabase-backup-and-reset.md](docs/TASK-20261112_supabase-backup-and-reset.md).

### 4. Run locally

```bash
set -a
source .env
set +a
export TZ=Asia/Kolkata
sh scripts/run_app_with_jev.sh
```

Signal engine only:

```bash
TZ=Asia/Kolkata python main.py
```

### 5. Tests and checks

```bash
python -m pip install -r requirements-dev.txt
python -m pytest tests/ -q
python -m pytest tests/ --cov=. --cov-branch --cov-report=term-missing
ruff check .
```

CI enforces **100% statement and branch coverage** on `system_one` plus isolated SQL lifecycle and PostgreSQL concurrency checks.

<a name="deployment"></a>

## Deployment

`fly.toml` runs one scheduled **1 GB shared-CPU `app` Machine in Singapore (`sin`)** executing `sh scripts/run_app_with_jev.sh` with `kill_timeout = '30s'`. Main and Jev share that Machine and weekday start/stop schedule.

The [deploy workflow](.github/workflows/deploy.yml) runs tests on PRs, `staging`, and `main`, deploying to Fly.io only from `main` via the two-stage `feature -> staging -> main` flow (see [AGENTS.md](AGENTS.md) and [DEPLOYMENT.md](DEPLOYMENT.md)).

<a name="operational-bounds"></a>

## Operational Bounds

| Setting | Default / behavior |
|---|---|
| Active market session | **`09:15-15:30 IST`** (plus bounded `15:30-15:31 IST` final-bar analysis). |
| Earliest signal entry | **`09:30 IST`** (`signal_earliest_entry_time_ist`). |
| Strategy late cutoffs | `TREND_CONTINUATION`: **`14:15 IST`**; `IV_GATED_BREAKOUT`: **`14:30 IST`**. |
| OI Watch SQL window | **`09:15-15:30 IST`** (wakes at open; recovery/cancellation remain active). |
| REST cadence | Wall-clock **`:01.5`** every `60s`; shared Dhan pacing **`>= 1.05s`**. |
| In-session report | **`15:28:00 IST`** (plus CLI and shutdown fallback). |
| Candle buffer | **30** fresh completed candles (detector-specific readiness). |
| Signal cooldown | **10 minutes** (candle-timestamp based); initial SL exit clears cooldown. |
| Pre-T1 SL tightening | **`0-1 DTE`**, open **`>= 35m`**, one-way **`0.5x`** initial risk. |
| ATR runner | Completed **5m** bars, Wilder **ATR(5)**, **HHV/LLV(10)**, multiplier **2.5**. |
| Session carry | Trades carry across sessions; ATR windows reset per session while locked stop persists. |

<a name="disclaimer"></a>

## Disclaimer

ARES supports quantitative research and manual trading decisions. Option prices, Greeks, and model probabilities are estimates, and manual signal tracking does not record broker execution. Validate behavior and risk before using signals with real capital.

<div align="center">

[Back to top](#top)

</div>
