# ARES Market Regime & Performance Audit (2026-11-12 to 2026-12-09)

**Date:** 2026-12-09  
**Audit Scope:** Post-reset Supabase baseline (`2026-11-12` – `2026-12-09`, `19` sessions, `75` live trades) + Last 3 Weeks (`2026-11-18` – `2026-12-09`, `15` sessions, `67` live trades), `3,459` 1-minute `ml_collection` snapshots, `73` Jev (`llm_predictions`) rows, `77` XGBoost (`ml_predictions`) rows, and `1,401` `^NSEI` 5-minute bars.  
**Related Directive & ADR:** [`directives/TASK-20261209_shadow-market-regime-monitor.md`](../directives/TASK-20261209_shadow-market-regime-monitor.md) | [`directives/adr/TASK-20261209_shadow-market-regime-monitor.md`](../directives/adr/TASK-20261209_shadow-market-regime-monitor.md)

---

## 1. Executive Findings

1. **Last 3 Weeks (`2026-11-18` – `2026-12-09`, `N=67` live trades):** `42` `SL_HIT` (`63%`), `21` `STOPPED_OUT_AT_BE`, `3` `ATR_SL_HIT`, `1` `T2_HIT` -> **`-77.10` spot pts**, **`-107.26` executed option pts** (`63` priced), **`-239.75` 1-lot option-reference pts** (`63` priced).
   *(Excludes synthetic test backfill `3fe70022-497f-5c06-8ad5-694d88191987` on `2026-12-08` with `time_metrics_excluded=True`, `option_pnl_points=None`.)*
2. **Full Post-Reset (`2026-11-12` – `2026-12-09`, `N=75` live trades):** `46` `SL_HIT` (`61%`), `23` `STOPPED_OUT_AT_BE`, `5` `ATR_SL_HIT`, `1` `T2_HIT` -> **`-53.39` spot pts**, **`-117.90` executed option pts** (`71` priced), **`-227.70` 1-lot option-reference pts**.
3. **Flat & Slow-Grind Regimes Produce Zero Big Winners:** `FLAT_CHOP` (`3` days) and `MOD_GRIND` (`3` days) totaled `25` trades with **`0` big winners** (`-99.1` spot / `-94.9` executed option / `-156.2` 1-lot ref).
4. **Why "Trending Days" Still Broke Even (`+1.6` opt):** Even on `6` clean macro trend days (`N=29`), `3` big trend winners were cancelled out by early morning chop SLs (`Nov 27` 5 SLs in 18m, `Nov 19` 5 SLs), `engine.clear_cooldown()` revenge re-entries (`80%` SL within `10m` of an SL), secondary setups (`10/10` SL), and counter-trend crash longs (`Nov 23`).

---

## 2. Weekly & Regime-Bucket Performance

### Weekly Breakdown (`excl=False`)

| Week | Trades | Outcomes (`SL / BE / BigW`) | Net Spot PnL | Executed Opt PnL | 1-Lot Ref PnL |
|---|---:|---|---:|---:|---:|
| `W0` (`Nov 12–17`, 4d) | 8 | `4 / 2 / 2` | `+23.71` | `-10.64` (`8`) | `+12.05` (`8`) |
| `W1` (`Nov 18–20`, 3d) | 17 | `11 / 4 / 2` | `+5.87` | `+4.21` (`17`) | `-3.30` (`17`) |
| `W2` (`Nov 23–27`, 4d) | 18 | `12 / 5 / 1` | `+13.25` | `+7.35` (`17`) | `-35.80` (`17`) |
| `W3` (`Nov 30–Dec 04`, 5d) | 11 | `8 / 3 / 0` | `-69.22` | `-44.77` (`9`) | `-85.05` (`9`) |
| `W4` (`Dec 07–09`, 3d) | 21 | `11 / 9 / 1` | `-27.00` | `-74.04` (`20`) | `-115.60` (`20`) |

### Regime Buckets (`2026-11-18` – `2026-12-09`, `N=67`)

| Regime Bucket | Sessions | Trades | SL Rate | Big Wins | Spot PnL | Opt PnL | Ref PnL |
|---|---:|---:|---:|---:|---:|---:|---:|
| **Clean Trend** (`Nov 19,20,23,25,27,30`) | 6 | 29 | `72%` (`21/29`) | 3 | `-0.5` | `+1.6` | `+12.1` |
| **Wide Swing / Reversal** (`Dec 03,04,08`) | 3 | 13 | `46%` (`6/13`) | 1 | `+22.6` | `-13.9` | `-95.7` |
| **Moderate / Slow Grind** (`Dec 01,02,07`) | 3 | 10 | `70%` (`7/10`) | 0 | `-78.7` | `-46.5` | `-42.5` |
| **Flat / Narrow Chop** (`Nov 18,26,Dec 09`) | 3 | 15 | `53%` (`8/15`) | 0 | `-20.4` | `-48.4` | `-113.7` |

---

## 3. Seven Empirical Patterns Identified

1. **Inside-PDHL / Inside-OR15 Trap:** In the last 3 weeks, trades inside Yesterday's High–Low (`46/67`) hit `72%` SL (`-220.0` spot / `-137.1` opt), vs. `43%` SL (`+142.9` spot / `+29.8` opt) outside PDHL. On `2026-12-07`, all `6` trades occurred while trapped inside a `107–119 pt` box inside both PDHL and OR15 (`ADX 12.2–24.8`), losing `-86.0` spot / `-50.6` opt.
2. **Session Efficiency (`sER`) Separates Big Winners:** Every single `6/6` big winner (`ATR_SL_HIT` / `T2_HIT`) occurred with `sER = |Spot - DayOpen| / (DayHigh - DayLow) >= 0.72`. Zero big winners (`0/41`) occurred below `sER = 0.50` (`-210.5` spot / `-213.8` opt).
3. **`engine.clear_cooldown()` SL Cascades (`main.py:1070-1071, 1149-1150`):** Re-entries `<= 10m` after an `SL_HIT` in the last 3 weeks (`N=10`) hit `80%` SL (`0` big wins, `-83.0` spot / `-69.9` opt / `-138.7` ref).
4. **Secondary Setups `10/10` Loss Rate (Last 3W):** `FAILED_BREAKOUT` (`4`), `TREND_EXPANSION_RECLAIM` (`2`), `EXHAUSTION_REVERSAL` (`2`), `TREND_EXPANSION_BREAKOUT` (`1`), and `IV_GATED_BREAKOUT` (`1`) hit `100%` SL (`-123.5` spot / `-74.7` opt). All `4` live big winners came from `OI_WALL_REJECTION`.
5. **`STOPPED_OUT_AT_BE` Spot-vs-Option Illusion:** Across `21` `BE` exits in 3W, Spot booked `+291.44 pts` and Executed Option booked `+128.71 pts`, while 1-Lot Hold Option Reference was **`-36.70 pts`** (`9/19` negative — notably `Dec 08` afternoon reversals).
6. **VWAP Counter-Trend Asymmetry:** `BEARISH` OI-wall fades deep above VWAP (`> +20 pts`, `N=8`) returned `+101.2` spot / `+44.4` opt / `+94.7` ref (`Nov 25 12:28`, `Dec 08 10:36`), whereas `BULLISH` knife-catches deep below VWAP (`< -20 pts`, `N=9`) hit `67%` SL (`0` big wins, `-55.6` ref).
7. **IV, Volume, Jev, XGBoost, and Legacy `speed_filter` Do Not Separate Regimes:**
   - `iv_level` (`AUC 0.508`), `gamma_theta` (`AUC 0.510`), and 1m `vol_ratio` (`AUC 0.523`) have near-random separation.
   - `ml_predictions` (`SL` med `0.329` vs. `BigWin` med `0.319`) and Jev `llm_predictions` (`trending` calls `-114.3` opt) fail to isolate flat chop.
   - `speed_filter` (`15m < 15 pts`) flagged only `1/75` trades (`0.1%` of `ml_collection` cycles).
   - Unsmoothed Kairos-style 5m momentum (`7.0` flips/day) and 15m IV (`29.2` flips/day) flicker too aggressively; morning `09:30/09:45` prediction fails when regimes shift mid-session (`Nov 19`, `Nov 26`, `Dec 04`, `Dec 08`, `Dec 09`).

---

## 4. Backtest of Proposed Shadow Regime Monitor (`5m ADX(14) + sER/ER30 + Breakout Hysteresis`)

Simulated across all `75` live trades and `1,401` 5m bars (`adx=20/16`, `sER=0.50/0.35`, `er30=0.40/0.25`, `sER >= 0.60` pause shield, `outside PDHL or OR15`, `DayRng >= 80`, `1`-bar enter, `3`-bar exit confirm):

| Evaluation Window | Baseline (`All Trades`) | `TRENDING` Only (Gate Alone) | `TRENDING` + Primary Setups (`OI_WALL`/`TREND_CONT`) | State Flips / Day |
|---|---:|---:|---:|---:|
| **Last 3 Weeks** (`Nov 18–Dec 09`) | `N=67`, `63%` SL, Spot `-77.1`, Opt `-107.3`, Ref `-239.7` | `N=42`, `57%` SL, Spot `+71.0`, Opt `+23.6` | `N=37`, `51%` SL, Spot `+150.1`, Opt `+73.8`, Ref `+8.9` | `1.67/day` (`max 3`) |
| **Full 4 Weeks** (`Nov 12–Dec 09`) | `N=75`, `61%` SL, Spot `-53.4`, Opt `-117.9`, Ref `-227.7` | `N=46`, `54%` SL, Spot `+129.7`, Opt `+50.5` | `N=41`, `49%` SL, Spot `+208.8`, Opt `+100.7`, Ref `+60.6` | `1.74/day` (`max 4`) |

**Phase 1 Rollout Policy:** Deploy **strictly in shadow/observational mode** as a separate `market_regime/` component displayed as a third alert indicator alongside `ML Prediction` and `Jev`, with **zero trade blocking** until validated on live signals.
