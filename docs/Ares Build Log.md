# Ares Build Log

A chronological log of session updates, technical decisions, and validation steps for the ARES Nifty 50 options trading system.

## 2027-01-01 · Strict 10m Cooldown & Thin-Liquidity Volume Gate (`TASK-20270101`)

Audited live self-hosted `supabase-db` (`153` closed trades, `35` days, `2026-11-12`–`2027-01-01`) and archive (`reports/backups/2026-11-12/`, `105` days, `552` trades) after New Year's Day dead-liquidity session (`2027-01-01`: `3W / 5L`, `−31.00` spot / `−18.20` opt / `−24.80` opt_ref).
- **Strict 10m Cooldown:** Removed `AresEngine.clear_cooldown()` and all 9 `SL_HIT` call sites in `main.py` (fixing the cross-trade cooldown wipe bug seen on `2026-12-09`: `#9620` `12:05` hit `SL_HIT` at `12:30:51` while `#9111` `12:25` stayed open, unlocking `#4046` at `12:32`). Added `Storage.fetch_latest_signal_timestamp(..., as_of=session_now)` so future-dated rows cannot hide an active cooldown across mid-session restarts.
- **Thin-Liquidity Gate (`thin_liquidity_gate.py`):** Runs right after `iv_option_gate` at `engine.py` step `6a` for every setup type (leaving non-core detector logic untouched). Blocks iff `rv10 < 0.60x` (mean volume per positive 1m bar vs prior 10-day same-minute median of means) AND `rv30m < 0.70x` (last 30 strictly positive 1m candles vs prior 10-day same-minute median of means); allows `RECENT_VOLUME_RECOVERY` when `rv30m >= 0.70x`; fails open on warmup, missing baseline, or DB error. Starts WebSocket exit monitoring before optional startup DB reads, uses single-attempt interruptible cooldown lookup with shared-client `RLock` serialization in `Storage`, loads startup baseline history in the background (draining trades/quotes before awaiting shutdown cancellation and signaling `stop_event`), and preserves live bars observed while seeding (including across rollovers). Persists `candle_features["candle_timestamp"]` and `meta_features["thin_liquidity_gate"]` (including blocked evaluations) in `ml_signal/collector.py`, with documented legacy `poll_minute - 1m` fallback in `extract_volume_observation()`. Reuses `iv_option_gate` helpers (`_safe_pos_float`, `_round_opt`), extracts `AresEngine._suppress_signal()`, adds paginated `Storage.fetch_recent_volume_history()` (with early break on short final page), and adds `"REJECTED_BY_THIN_LIQUIDITY"` in `detectors/oi_wall_entry.py`. Real `2026-12-17`–`2027-01-01 15:09 IST` volume replay fixture committed at `tests/fixtures/task20270101_jan01_volumes.json`.
- Removed the trading loop’s duplicate report call. The dedicated scheduler handles in-session delivery and retries, and the shutdown fallback runs after trade updates drain.
- PR #281 follow-up moved the paginated report read to a worker, checked for shutdown inside the volume query lock, and preserved live and seeded bars when advancing the session date.
- **P&L on historically flagged entries (not counterfactual net P&L):** Dhan 1m replay vs. `153` prod trades flagged `14` entries across `5` sessions (`−82.20` opt / `−85.00` opt_ref). Original `ml_collection` audit flagged `15` live prod entries (`−133.69` spot / `−86.45` opt / `−91.70` opt_ref). Strict 10m cooldown flagged `9` live prod `< 10m` entries (`2W / 7L`, `−79.52` spot / `−39.41` opt / `−102.20` opt_ref).
- **Docs & PR:** `directives/TASK-20270101_clear-cooldown-and-thin-liquidity-gate.md`, `directives/adr/TASK-20270101_thin-liquidity-gate-and-strict-cooldown.md`, and implementation/tests on PR #281 (`feature/TASK-20270101-cooldown-and-thin-liquidity-gate` → `staging`).

## 2026-12-30 · Fix OI Wall Excursion Anchor, Structural Room Floor & Premium Telemetry (`TASK-20261230`)

Investigated two live `2026-12-30` `OI_WALL_REJECTION` defects in self-hosted `supabase-db` (`ml_collection` `#41447`–`#41454` and `#41505`–`#41518`). Implemented the 3 pure bug fixes only in `detectors/oi_wall_entry.py` (no new gates, no new logic, no new config fields; `config_profiles.py` untouched; proposed `oi_wall_min_retest_body_pts` body gate, single-bar reversal impulse fallback, and `1m` option lookback dropped per user direction).
- **Bug fixes applied (`detectors/oi_wall_entry.py`):**
  1. Anchored `current_excursion` to `self.initial_interaction_price` (clamped `>= 0.0`, fallback to `strike` if `None`) instead of `strike` — fixes latent `TASK-073` loophole where `10:45–10:46 PE:25350` armed `RETEST_READY` on a `+3.30 pt` wick after interacting `+18.20 pts` from `25350` (December split: `23` true `>= 20 pt` bounces `+2.27 pts` avg vs `43` shallow `< 20 pt` bounces `-1.10 pts` avg).
  2. Changed `_structural_room_for_continuation()` `min_room` from `target_2_fallback_pts` (`40.0`) to `target_1_pts` (`25.0`) so adjacent `50.0 pt` strike walls do not auto-block extended rejections.
  3. Kept `_option_responsiveness_for_continuation()` lookbacks `(3, 5)` unchanged and distinguished `"spot_move_below_min_threshold"` from `"missing_or_stale_same_contract_history"`.
- **Preserved unchanged:** `_directional_efficiency_and_move()`, `lookback=(3, 5)`, `PENDING_PULLBACK` contract-change expiry guard, and all fail-closed option responsiveness / forward OI coverage checks.
- **Docs & PR:** Updated Problem Brief and ADR on branch `feature/TASK-20261230-oi-wall-retest-and-adaptive-gate-fixes` (PR #279 targeting `staging`).

## 2026-12-29 · Fix 5 IV & Option Responsiveness Gate False-Block Blind Spots (`TASK-20261229b`)

Audited all `71` historical IV-gate evaluations (`2026-12-15`–`2026-12-29`, `45 allowed` / `26 blocked`) in self-hosted Supabase against DhanHQ v2 1-minute Spot and Option candles (including `2026-12-29`'s 7 blocked 0DTE trades: 3 morning winners `+103.5` spot / `+60.25` opt vs 4 afternoon losers `-66.0` spot / `-29.04` opt). Implemented 5 targeted refinements in `iv_option_gate.py` and `config_profiles.py` to stop blocking winners while keeping loser protection intact:
- **Changes**:
  - `iv_option_gate.py`: Added `FAKE_FLIP_MAX_1M_IV=0.50`, `PULLBACK_REBOUND_1M_IV=0.20`, `LOW_CAPTURE_RISING_15M_IV_EXEMPT=0.50`, and `DEEP_CRUSH_OVERRIDE_MIN_5M_SPOT_PTS=5.0`.
  - Allowed 0DTE `DEEP_SESSION_IV_CRUSH` to trigger `OPTION_RESPONSIVE_OVERRIDE` at any time of day when `strong_response`, `not fake_single_side_flip`, `d1_price >= 0`, and `resp_5m.signed_d_spot >= 5.0`. Non-0DTE remains non-overridable.
  - Skipped `OPTION_EXCESS_BLEED_ON_PULLBACK` when `d1_iv >= +0.20`; aligned `EXPIRY_CONFIG.iv_gate_pullback_excess_bleed_pts` to `-2.0` in `config_profiles.py`.
  - Exempted mild `ACUTE_IV_CRUSH` (`d3 <= -0.30, d1 <= -0.15`) when `tr15_iv > 0` and `resp_5m.excess_d_ltp >= 0` (hard crash `d1 <= -0.45` unchanged; wired into existing two-pass Pillar 2 re-evaluation).
  - Capped `fake_skew_bar` to `0.0 < d1_iv < 0.50` so strong directional 1m IV surges pass as genuine rebounds.
  - Exempted `OPTION_LOW_DELTA_CAPTURE` when `tr15_iv >= +0.50`.
- **10-Day Audit Impact (`71` signals, `2026-12-15`–`2026-12-29`)**:
  - Rescued: `6W / 0L` (`100.0%` WR, `+161.0` spot pts; `+60.25` opt pts on `2026-12-29`).
  - Still blocked: `3W / 17L` (`15.0%` WR, `-231.5` spot pts — gate saves `+231.5` pts vs `+70.5` previously).
  - Allowed portfolio: `21W / 24L` (`-2.36` spot pts) → `27W / 24L` (`+158.64` spot pts).
- **Tests**: `tests/unit/test_iv_option_gate.py` (`49 passed`, including new `TestTask20261229bFalseBlockFixes` covering all 5 fixes and loser-protection regressions); `ruff check` clean.

## 2026-12-29 · Remove One-Trade-Per-EMA-Leg Restriction from Trend Continuation (`TASK-20261229`)

Removed the directional leg-lock gate (`continuation_one_trade_per_leg`) introduced in `TASK-20261216b` (PR #247/#248) so `TrendContinuationDetector` can take multiple independent pullback-and-resumption entries within sustained EMA9/15 trends on both `EXPIRY_CONFIG` and `NON_EXPIRY_CONFIG`.
- **Changes**:
  - `config_profiles.py`: Removed `continuation_one_trade_per_leg: bool = True` from `TuningConfig`.
  - `detectors/continuation.py`: Removed `_leg_traded_bull`, `_leg_traded_bear`, `release_leg_lock()`, Gate 5a entry blocking, leg-lock assignment/reset logic, and the `"one_trade_per_leg"` telemetry key. Updated docstrings/comments to reflect the 4 remaining trend-quality gates plus the `14:15 IST` cutoff.
  - `engine.py`: Removed the `SetupType.TREND_CONTINUATION` branch from `_release_suppressed_detector_quota()`; preserved quota-release behavior for `IV_GATED_BREAKOUT` (`fired_today`) and `TREND_EXPANSION_*` (`_trades_today`).
- **Post-signal state reset inspection (`self.state = None`)**: Retained unchanged. Resetting state on resolution keeps `continuation_regime_min_candles` (`15` non-expiry / `10` expiry, advancing during the `10m` cooldown via `observe()`) plus mandatory fresh EMA15 pullback + 1-bar EMA9 resumption, preventing consecutive-candle duplicates. Hypothetical `keep_armed` produced `129` vs `64` detector-only signals (`maxDD 162.0` vs `72.0`) over 32 sessions.
- **Historical validation (read-only production `ml_collection` replay, `2026-11-12`–`2026-12-29`, `32` sessions, `SL=18` / `T1=22`, `2.0 pt` friction; detector-level only — IV gate and execution fills excluded)**:
  - **All 32 sessions** (`23` trending, `9` sideways): Baseline `48` (`30 T1 / 18 SL`, `62.5%` WR, `+336.0` gross, `+240.0` net, `72.0` maxDD) → Modified `64` (`+16`, `40 T1 / 24 SL`, `62.5%` WR, `+448.0` gross, `+320.0` net, `72.0` maxDD). Trending: `37 -> 50` (`+294.0 -> +340.0` gross, `+220.0 -> +240.0` net). Sideways: `11 -> 14` (`+42.0 -> +108.0` gross, `+20.0 -> +80.0` net, `50.0 -> 36.0` maxDD).
  - **Last 7 sessions (`2026-12-18`–`2026-12-29`)**: Baseline `14` (`7 T1 / 7 SL`, `50.0%` WR, `+28.0` gross, `+0.0` net, `64.0` maxDD) → Modified `21` (`+7`, `12 T1 / 9 SL`, `57.1%` WR, `+102.0` gross, `+60.0` net, `36.0` maxDD).
  - **`2026-12-29` regression scenario** (trending down, `eff=0.619`, `376` candles): Baseline `2` (`10:42 T1`, `12:39 T1`, `100.0%` WR, `+44.0` gross, `+40.0` net, `0.0` maxDD) → Modified `4` (`+2`: `11:10 BEARISH T1 +22`, `13:18 BEARISH SL -18`, `75.0%` WR, `+48.0` gross, `+40.0` net, `18.0` maxDD).
  - **Recorded live option performance (`trade_analytics`, `n=38`, unmodified prod)**: `spot_pnl_points +112.22`, `option_pnl_points -19.33` (`n=37`), `option_reference_pnl_points -132.10` (`n=37`); `2026-12-29` single live trade (`12:38 IST BEARISH STOPPED_OUT_AT_BE`, spot `+15.4`, opt `+5.8`, opt_ref `-7.5`). Dhan live 1m cross-check skipped because `ares-xzy-gq` was stopped off-hours (`15:45 IST` cron).
- **Verification**: Targeted continuation/config suites `72 passed, 2 subtests passed` (`detectors/continuation.py` `0` missed statements, `98%` branch coverage); `ruff check` clean; full suite `3,309 passed, 9 warnings, 50 subtests passed`; `system_one` `100.00%` branch & statement coverage (`464 passed, 35 subtests passed`).

## NIFTY Jev Market Outlook (TASK-108)

- Added disabled-by-default `market_outlook.py` (`Outlook`, `build_features`, `forecast`, `classify_endpoint`), service-role-only `migrations/20261228_nifty_market_outlook.sql`, and guarded synchronous snapshot handoff in `main.py`.
- Starts in shadow mode (`JEV_MARKET_OUTLOOK_ENABLED=false`, `JEV_MARKET_OUTLOOK_RELEASED=false`). Allocates no history and spawns no thread when disabled. Uses one active worker slot + one replaceable pending slot off the trading loop with zero Dhan calls and zero reads of signals/watches/positions/trades.
- Added `tests/unit/test_market_outlook.py` covering close cutoff (`15:15` valid vs `15:16` skipped), minute gaps, expiry changes, shifted ATM (no fake IV spike), crossed quotes, cumulative probability ordering, late inference (`>= 75s`), shadow leak guard, disabled zero-overhead mode, and non-mutation of input chains.

## NIFTY Home market context (TASK-100)

- Added restart and retry checks for missing IV, Supabase UTC timestamps, stale observations, session changes, alternating publishers and timeouts before or after commit. The SQL guard keeps the first committed snapshot per minute.

- Verified a reversal crossing both tracked wall types with bearish net evidence. The dashboard reports both breaches independently of direction. Verified IV labels before and after the configured anchor and with a malformed setting.

- Added private recovery data for walls outside the dashboard limit. Verified that restarting after a rotation preserves the original peak and first observation when a strike returns at roughly 80% of peak OI. Checked session reset, duplicate records, and a full day of promotions.

- Verified missing CE, PE and both sides at open and during the session. PCR starts with the first valid ratio and retains that baseline across data gaps. Tests distinguish reported zeros from missing observations.

- Added a single-row publisher using the existing option-chain snapshot. Migration and deployment remain pending.
- Verified that missing ATM legs and short observation windows cannot manufacture IV moves, including after a restart. The publisher stores sample seconds and allows 15 seconds of scheduling jitter.
- Current leaders take priority over historical walls. The publisher flags retained walls with missing OI as stale and excludes them and zero-OI walls from directional evidence and the active range.
- All 24 publisher tests passed, including the full-session JSONB size check.

## Hostinger VPS CI/CD Deploy Cutover (TASK-20261226)

- Updated `.github/workflows/deploy.yml` and `.github/workflows/ml_training.yml` to deploy `ares-xzy-gq` to the Hostinger Mumbai KVM 2 VPS via shared `scripts/deploy_hostinger.sh` (`VPS_HOST`, `VPS_USER`, `VPS_SSH_KEY`, pinned `VPS_HOST_KEY` in isolated `mktemp` files under `umask 077`), using a two-step SSH archive upload (avoiding pipe+heredoc stdin collision), atomic `/opt/apps/src/ares` replacement, `ERR`-trap `.prev` rollback (no `&&` chaining; rebuilds/restarts previous release only if restart started), `docker inspect` off-hours guard (preventing Saturday `05:30 IST` ML cron / weekend wakes), and unit coverage in `tests/unit/test_deploy_hostinger.py`.
- Existing `test` and `notify` jobs remain unchanged.

## Five-minute premium expansion updates

An OTM-only source change now preserves valid ATM movement evidence
while still marking the side as fallback-derived.

Both interpretations now check the quote sources used in their shared
three-minute ATM synthetic and five-minute basket. Regression cases cover
both directions, a crossed book and a change confined to the basket.

The ARES Fly configuration enables premium inference on deployment. Set
`JEV_PREMIUM_ENABLED` to `false` and redeploy to disable only this workload.

Jev receives the actual elapsed seconds. Source changes and crossed quotes
invalidate comparison evidence without changing the mathematical score.
The follow-up SQL is exercised on isolated PostgreSQL in CI.

The [Jev dashboard extension](jev-premium.md) shares this publication.
The publisher reuses the frozen pair on a write retry and never sends
the account, order or signal state to the premium model.

The first eligible CE/PE pair is at 09:20 IST after five minutes of valid
chain history. Subsequent publication windows open every five minutes
through 15:25 IST. Each retains the two-minute window, two-attempt cap and
paired upsert. No additional quote requests or signal changes are required.

## 2026-12-23 · Adaptive OI quote source validation (PR #263)

A fallback candle close cannot independently verify chain spot drift. Adaptive momentum and pullback checks now withhold prices for explicitly marked fallback rows. Contract history preserves the source flag so adaptive comparisons skip fallback samples. Normal entries and the global IV policy remain unchanged. Tests cover fallback at qualification, historical lookback and a pullback followed by a fresh quote.

## 2026-12-22 · OI Wall Rejection Adaptive Entry Optimization (`TASK-20261222-oi-wall-adaptive-entry`)

- PR #263 follow-up cancels a pending setup before cooldown suppression can return it to retest-ready state. Momentum history must be consecutive within the same IST session. Shared sizing checks reject stale chain spots before adaptive entry, including the exact halfway-to-SL and halfway-to-T1 boundaries. A fresh quote can still confirm within the original window when a valid original reference exists.
- Both retest paths use one VWAP and stale-OI guard. Removed the unused expiry switch. Regression tests cover gaps, duplicate bars, cooldown, quote drift and the global IV veto after pullback. No IV thresholds or override rules changed.
- PR #263 checks every configured strike strictly between spot and the minimum continuation distance. Bullish and bearish regression tests confirm that an omitted strike blocks immediate entry while explicitly reported zero OI counts as observed.

- Implemented adaptive entry gating immediately after `OI_WALL_REJECTION` qualification and before signal emission (`config_profiles.py`, `detectors/oi_wall_entry.py`, `engine.py`).
- Normal entries (`wall_distance < 16.0` pts and `confirmation_body < 8.0` pts) remain untouched. Extended entries require all three fail-closed continuation checks (5-bar signed directional ER `>= 0.35` with positive 3-bar move, same-contract 3m/5m delta-capture ratio `>= 0.75`, and opposing structural/OI wall room `>= 40.0` pts) to emit immediately; otherwise they wait up to 3 completed 1m candles in `PENDING_PULLBACK` for a `>= 50%` retracement toward the defended wall with improved close, cheaper same-contract premium, fresh rejection candle, and existing guards.
- Independently verified Nov 17–Dec 22, 2026 Supabase + Dhan 1m data (109 total trades, 67 `OI_WALL_REJECTION`, 20 extended: 18 SL hits, `-142.25` opt pts, negative every week W47–W52). `#5825` (`11.85` pt dist, `14.55` pt body, `38.15` pt room) triggers extended evaluation, waits for pullback, and expires on the `09:34` wall breach (`25458.05 > 25450`).
- Verification: `ruff check` clean on all touched files; `detectors/oi_wall_entry.py` at `98%` statement coverage (`114` OI Wall tests passed); `system_one` `100.00%` statement+branch coverage (`464 passed, 35 subtests passed`); full suite `3,195 passed, 9 warnings, 48 subtests passed`. SQL migrations untouched (`pglite` not installed locally; CI runs the 4 SQL checks).
- PR #263 review fixes: extracted `options_math._calculate_entry_limit()` to compare same-contract sizing reference LTP and buy `entry_limit` instead of bid-ask midpoint; required completed candle `close` to retain the 50% retracement; failed closed on missing opposing levels or incomplete forward OI coverage within required room; released non-breach expired pending pullbacks via `_expire_pending_pullback()` with a same-candle guard (no immediate revival, fresh same-wall lifecycle allowed); enforced absolute 3-minute deadline before qualification even with missing candles while keeping duplicate timestamps idempotent. Added bullish/bearish regression tests for all five findings.

## 2026-12-22 · NIFTY option expansion (TASK-20261222-option-expansion)

The worker keeps a bounded in-memory chain history. It observes NIFTY during 09:15–15:30 IST and publishes the first complete pair within two minutes of each ten-minute boundary, starting at 09:25 after warm-up. One retry on a new sample is allowed within that window. Both rows use the chain receipt time as `updated_at`. Missing history, invalid quotes or a failed write leave the prior snapshot unchanged.

Only a valid positive underlying price supplied with the option chain enters expansion history. Other consumers keep the existing candle fallback. Lookbacks use the current three strikes and expiry, with a 30-second tolerance at three and five minutes. Both sides use the supplied synthetic, basket, capture and acceleration rules. Suppression takes precedence, then expansion, then neutral. A flat market with unchanged premiums can score 88 on both sides. This dashboard metric does not trigger trades.

Apply `migrations/20261222_option_expansion_state.sql` before deploying ARES and Relay. Configure server-side service role credentials on both. Verify two matching timestamps for NIFTY:CE and NIFTY:PE after warm-up and a new pair in the next interval. Relay reads the table on demand. To roll back, revert the worker and leave the two rows to age out in the UI.

## 2026-12-22 · Quote cleanup (TASK-20261222-log-usage)

ARES clears OPTION:SELECTED at startup and when the selected quote is removed or replaced. Repeated empty checks no longer issue redundant Supabase deletes. Spot updates and failed-delete retries retain their existing cadence. OI Watch skips inference reads outside the SQL window of 09:15 to 15:30 IST and wakes at open. Startup recovery and cancellation delivery remain active.

## 2026-12-21 · Harden IV Crush & Option Responsiveness Filters (`TASK-20261221b`)

- Upgraded `config_profiles.py`, `iv_option_gate.py`, `options_math.py`, `detectors/iv_breakout.py`, and `detectors/trend_expansion.py` to harden real-time IV velocity and option responsiveness checks based on the 90-day empirical audit (292 trades / 66 sessions + 29 live post-Dec-15 gate events).
- Added bid-ask midpoint effective pricing (`_effective_option_price`), `theta` capture and calendar theta deduction, midpoint delta in `expected_d_ltp`, `excess_d_ltp` telemetry, safe `capture_ratio` denominator floor (`iv_gate_min_expected_d_ltp = 2.0`), exact elapsed-time (`dt`) rate normalization across `iv_option_gate.py` and `options_math.py`, post-`09:30 IST` session high anchoring, `sustained_3m_flip` guard against peaked-and-dumping contracts, `ACUTE_IV_CRUSH`, `OPTION_EXCESS_BLEED_ON_PULLBACK` (`-2.0` default, `-1.75` on `EXPIRY_CONFIG`), and targeted 0DTE afternoon (`>= 13:00 IST`) `OPTION_RESPONSIVE_OVERRIDE` on `deep_session_crush`.
- Verification: `tests/unit/test_config_profiles.py`, `tests/unit/test_iv_option_gate.py`, and `tests/unit/test_options_math.py` (`244 passed`, `95%` statement+branch coverage on `iv_option_gate.py` with two-pass re-eval and malformed-expiry branches covered), `ruff check` clean, `system_one` `100.00%` branch/statement coverage (`457 passed, 35 subtests passed`), and full suite `3,161 passed, 9 warnings, 48 subtests passed`.
- PR #259 review follow-up: added detached orderbook guard (`abs(mid - ltp) <= max_spread`) in `_effective_option_price`, raised `_atm_avg_iv` maxlen to `ATM_AVG_IV_MAXLEN = 1500` with `shortcut:` note, added `atm_avg_iv_sample_ago` for elapsed-time normalization on fallback `d1_avg_iv`, replaced unused `s1` with `d1_price` in `_evaluate_pillar_2_responsiveness` with high-capture/valid-3m-rebound guards in sharp-1m-dump `OPTION_LOW_DELTA_CAPTURE`, and deduplicated `p2_kwargs`.

## 2026-12-21 · Delta and Gamma for initial option stops (`TASK-20261221a`)

- Reused the target pricing helper with a signed adverse spot move. Retained the effective spot distance and linear sizing floor. Beyond the quadratic turning point, fall back to linear loss.
- Reconstructed signal #763 with a 16-point move, 0.25 spread and 3-point buffer. The stop rises from ₹62.35 to ₹62.65 at a ₹73.35 entry. Tests cover both directions, zero Gamma, extreme Gamma and existing expiry protections.

## 2026-12-21 · Fix Weekly ML Discord Webhook Multipart Parsing (`TASK-20261221`)

- Following the Supabase migration to `ixpyfgpufufysojmnadm`, Fly.io (`ares-xzy-gq` `v247`) and GitHub Actions (`SUPABASE_URL`, `SUPABASE_KEY` set to `service_role`) were restored and verified live.
- Dispatched `ml_training.yml` on `staging` (run `50724915760`), which passed in `1m49s` (`v12` unpromoted on Brier `0.2406` / recent `0.2459` vs `<= 0.23` gate). The non-blocking Discord report step failed with HTTP `400` (`curl exit 22`) because `curl -F "payload_json=$PAYLOAD"` treats `;` inside `GATE_REASONS` as a MIME option delimiter.
- Changed `.github/workflows/ml_training.yml` to use `--form-string "payload_json=$PAYLOAD"` and added a regression assertion in `tests/unit/test_task205_ml_workflow.py`.

## 2026-12-19 · PR #251 Review Corrections (`TASK-20261218`)

- Restored the archived pre-reset ML dataset from the private GitHub Release, verified that both downloaded CSVs match the local archive, and made requested backups mandatory. The isolated combined run used 29,760 snapshots and 442 eligible resolved trades (333 archived, 109 post-reset).
- Added a second purged walk-forward evaluation restricted to post-reset trades. Each test fold may learn from resolved archived and earlier post-reset trades, preserving the 30-minute embargo. Promotion requires the existing thresholds on both evaluations. Whole-history AUC was 0.6150 and Brier 0.2403 across five folds; recent AUC was 0.5754 and Brier 0.2479 across five folds covering all 109 recent trades. The candidate was rejected and v11's active ML evidence was preserved.
- Independent detector validation uses 109 post-reset resolved trades with explicit pre-gate tiers. The report recorded 24 HIGH and 85 MEDIUM observations, with 62.5% and 38.8% win rates respectively. HIGH remains suppressed because the existing minimum sample counts and stratified significance checks have not passed. The weekly workflow can publish changed detector evidence separately from XGBoost, and deploys only after a successful runtime-evidence commit. Discord reports candidate validation, actual publication outcome and pending deployment, including failed and skipped publications.
- The job summary refuses to display prior metrics if archive restoration or training fails. Publication verifies the current detector artifact path and report shape before staging. Verified the detector-only publication using the actual rejected v12 report and a simulated Git push. Full suite passed 3,137 tests and 48 subtests; System One passed 457 tests and 35 subtests with 100% statement and branch coverage. No new lint findings or diff whitespace errors.

## 2026-12-18 · Prediction Training and Jev Reliability (`TASK-20261218`)

The December 14 GitHub Actions training run completed but rejected v12 because its Brier score was 0.2402 against the 0.23 gate. The December 18 read-only evaluation retrieved 6,069 snapshots and 109 labeled trades (48 wins, 61 losses). All 109 emitted detector tiers were MEDIUM, including 24 tentative HIGH signals. The existing detector and ML statistical gates require more validated HIGH and MEDIUM outcomes before allowing higher confidence.

On four identical purged walk-forward folds (73 scored trades), the existing Stage 2 configuration achieved AUC 0.6920, Brier 0.2544, raw range 0.096–0.825 and 7 HIGH/10 MEDIUM/56 LOW scores. The proposed shallow configuration achieved AUC 0.5962, Brier 0.2473, raw range 0.321–0.582 and 0 HIGH/5 MEDIUM/68 LOW. Neither passed promotion. The existing model configuration and 0.23 Brier gate were retained; v12 remains unpromoted in the local replay.

- `train_offline.py` now preserves active calibration evidence through unsuccessful/research training attempts and purges unresolved calibration-fit outcomes. Reports include input counts and the raw score distribution. The weekly workflow checks the matching candidate artifact and calibration version before publishing to main under its existing automated promotion policy.
- Jev now uses the explicit `jev-1.16.0` model ID on both signal and watch paths. Confirmed-signal context v1.4 and questions v1.3 clarify the session phase, tentative detector tier and observation-time evidence without prescribing increased stop-loss probabilities. Local SDK and unit tests verify the integration. Statistical Jev accuracy requires a matched labeled replay.
- Verification on the feature branch: 3,111 unit tests and 48 subtests passed. The System One suite passed 457 tests and 35 subtests at 100% statement and branch coverage. The isolated full training entry point reproduced the rejection and preserved the active v11 calibration evidence. Ruff reported the same six baseline findings, and `git diff --check` passed.
- The frozen Jev replay sample contains 10 independently confirmed spot T1 touches and 10 original spot SL touches. Archived `jev-1.13.0` predictions for the exact snapshots achieved 40% first-barrier accuracy and multiclass Brier 0.6131 (sum of squared class errors). Fifteen predictions used context v1.3/questions v1.2 and five used the preceding versions. The local access credential was unavailable, so fresh comparison calls have not been executed.

## 2026-12-17 · Wall-Clock Polling Sync, Shared Dhan Pacing, and `T2_TOUCHED` Status Fix (`TASK-20261217a`)

Investigated why Talos skipped active trade `b39d134b-483a-525f-afa0-117ae1259115` (`signal_id=751`, `10:25:00` bar), why ARES raised mid-session Dhan `"Unknown API error (Empty Remarks)"` health alerts (`09:44:34` and `10:08:44` IST), why `#8862` (`T2_TOUCHED` at `10:48:08 IST`) showed `⭐ Status : T1_HIT`, and verified that `signal_id=752` (`11f7dd5e-4ba9-5ed2-b4e2-6c1c0bc221bc`) executed cleanly on all 3 Talos accounts before hitting spot SL (`25609.15`) at `10:48:32 IST`. Found: (1) unaligned `30s` pre-market and relative post-cycle `sleep(60)` drifted poll wakeups across the morning (`10:26:53.768`, and again `10:28:00.45 -> 10:51:09.73` IST), triggering `INVALID_BRACKET_STALE_SPOT` on `751`; (2) `OIFetcher.fetch_chain()` fired immediately after `PriceFetcher` Dhan requests without cross-fetcher pacing; and (3) `alerts.py` displayed `trade["state"]` (`T1_HIT`) verbatim on non-terminal `T2_TOUCHED` runner alerts.
- **Changes**:
  - `fetchers/__init__.py`: Added thread-safe `note_dhan_request()` and `remaining_dhan_pace()` shared across fetchers.
  - `fetchers/price_fetcher.py`: Reported range/protective Dhan calls into shared pace state.
  - `fetchers/oi_fetcher.py`: Extracted `_call_dhan()` pacing `get_nearest_expiry()` and `fetch_chain()` by `>= 1.05s` behind prior Dhan calls and tuned empty-remarks retry backoff (`1.2s * (attempt + 1)`) within `max_retries = 3`.
  - `main.py`: Added `_pre_market_sleep_seconds()` (`09:15:00` clamp), `_aligned_poll_delay()`, and `_cycle_poll_sleep()` (wall-clock `:01.5` targeting + capped `5s/10s/15s` same-minute retries, max `3` per minute, on `candle is None` or pre-ack failures).
  - `alerts.py`: Rendered `display_status = "T2_TOUCHED"` for `T2_TOUCHED` Discord updates while retaining `trade["state"] == "T1_HIT"` in DB/memory.
- **Verification**: Added `tests/unit/test_task20261217a_clock_sync_and_recovery.py` (targeted regression suites `270 passed in 51.48s`), `ruff check` passed (`All checks passed!`), and full suite `python3 -m pytest tests/ -q` passed (`3,083 passed, 9 warnings, 48 subtests passed in 85.82s`).

## 2026-12-16 · 5-Gate Trend-Quality Filter for `TrendContinuationDetector` (`TASK-20261216b`)

Audited live low-IV/choppy continuation sensitivity across `26` Dhan 1m sessions (`2026-11-09`–`2026-12-16`) and `30` closed Supabase `TREND_CONTINUATION` trades. Reverting to legacy VWAP (`-122.9` to `-171.4` net spot over 25d) and 1m/5m EMA slope angles (`+462 -> +74` due to late entries) degraded edge, whereas layering five hard trend-quality filters on top of the 1m `EMA9/15` core lifted `26d` replay from `168` trades (`6.5/day`, `+126.3` net, `H2 -90.2`) to `45` trades (`1.7/day`, `76%` WR, `+460.0` net, `H1 +280 / H2 +180`) and blocked `21/30` Supabase trades (`-20.1` spot / `-53.2` option) while preserving `9/30` (`+60.2` spot / `+4.2` option).
- **Changes**:
  - `config_profiles.py`: Added `continuation_min_session_efficiency` (`0.35`), `continuation_chop_er_window` (`30`), `continuation_min_chop_er` (`0.15`), `continuation_require_vwap_alignment` (`True`), `continuation_require_5m_ema_alignment` (`True`), `continuation_one_trade_per_leg` (`True`), and `continuation_latest_entry_ist` (`"14:15"`) to `TuningConfig`.
  - `detectors/continuation.py`: Maintained session `O/H/L`, rolling close buffer (`30`-bar window with partial-session warmup `< 30`), IST 5m bar aggregation (`minute // 5`) + `5m EMA9/15`, and per-direction 1m leg locks across both `update()` and `observe()`; enforced all 5 gates before `_build_signal()` (dropping pullback only on block so the same leg can retry once conditions clear), exposed `release_leg_lock()`, and logged all 7 ADR telemetry keys (`entry_time_ist`, `one_trade_per_leg`, `vwap_aligned`, `session_efficiency`, `chop_er`, `ema9_5m`, `ema15_5m`) into `signal.market_context` without duplicating VWAP/IST checks.
  - `engine.py`: Wired `SetupType.TREND_CONTINUATION` into `_release_suppressed_detector_quota` so R:R/IV-gate vetoes release the directional leg lock.
  - `directives/TASK-20261216b_continuation-5-gate-filter.md` & `directives/adr/TASK-20261216b_continuation-5-gate-filter.md`: Recorded finalized Design-First PM Directive decisions & Architect ADR contracts.
- **Verification**: Targeted suites (`test_continuation.py`, `test_task20261203b_enable_setups_and_continuity.py`, `test_task177_trend_continuation.py`, `test_config_profiles.py`: `67 passed`; `98%` branch/stmt coverage on `detectors/continuation.py`, `0` missed statements), `ruff check` clean, `system_one` coverage `100.00%` (`443 passed, 35 subtests passed`), and full suite `python3 -m pytest tests/ -q` (`3,076 passed, 9 warnings, 48 subtests passed`).

## 2026-12-16 · Refactor `TrendContinuationDetector` to Pure `EMA9/15` + 1-Bar Resumption (`TASK-20261216`)

Audited all `25` valid closed `TREND_CONTINUATION` trades in Supabase (`-3.02` spot pts, `-35.32` option accounting pts, `-119.40` option ref) and backtested `9,041` Dhan 1m candles (`25` sessions, `2026-11-11`–`2026-12-16`). Legacy `VWAP + PDH/PDL` gating, the `55 pt` VWAP extension cap, opposing OI-wall `room_to_run` rejections, and 2-bar resumption blocked directional trends and entered late (`-59.0` to `-154.8` backtest spot pts), while pure `EMA9/15` + `EMA15` pullback + 1-bar `EMA9` resumption improved backtest performance to `136` trades, `54.4%` WR, `+615.2` staged pts (`PF 1.55`), positive in both split halves (`H1 +455.7` / `H2 +159.5`) and resilient up to `4 pt` friction.
- **Changes**:
  - `detectors/continuation.py`: Replaced `VWAP + PDH/PDL` regime rules with pure `EMA9/15` alignment (`prev_ema9 is not None`, `ema9 > ema15` & `close > ema15` / symmetric bear), replaced PDH/PDL abort with `EMA9/15` cross abort, removed `near_level` VWAP-band pullback arming (arming strictly on stacked `EMA15` touch), removed `ContinuationState.resume_pending` 2-bar delay in favor of 1-bar close past `EMA9`, and removed the `55 pt` VWAP extension cap and `room_to_run` hard gate (4-factor score now uses `ema_aligned`, `regime_confirmed`, `resume_volume`, `vwap_aligned`).
  - `tests/unit/test_continuation.py` & `tests/unit/test_task20261203b_enable_setups_and_continuity.py`: Updated continuation state-machine and engine cooldown/preemption/warmup continuity tests for 1-bar EMA seeding and 1-bar resumption.
- **Verification**: Targeted suites (`test_continuation.py`, `test_task177_trend_continuation.py`, `test_config_profiles.py`, `test_task20261203b_enable_setups_and_continuity.py`) `57 passed`; full suite `python -m pytest tests/ -q` passed (`3,066 passed, 9 warnings, 48 subtests passed`).

## 2026-12-16 · Remove Redundant Timestamp from Telegram Alerts (`TASK-20261216`)

Telegram already shows the message timestamp on every alert, making the explicit `🕒 Time:` line redundant across signal and trade-update messages.
- **Changes** (`telegram_alerts.py`):
  - Removed `🕒 <b>Time:</b> ...`, unused `now` parameters, and the unused `_lifecycle_event_time` import from `format_telegram_signal` and `format_telegram_trade_update` (`T1_HIT`/`T2_HIT`/`T2_REACHED` and general updates).
  - Kept `T2_TOUCHED` `🕒 Time reference:` (historical milestone touch basis). Discord (`alerts.py`) unchanged.
- **Verification**: Updated `tests/unit/test_telegram_alerts.py` and `tests/unit/test_task20261203b_enable_setups_and_continuity.py`; `ruff check` clean, targeted suites `119 passed` (`telegram_alerts.py` `0` missed statements, `99%` branch coverage), `system_one` coverage `100.00%` (`443 passed, 35 subtests passed`), and `python3 -m pytest tests/ -q` passed (`3,076 passed, 9 warnings, 59 subtests passed`).

## 2026-12-15 · Unified Last-Point Real-Time IV & Option Responsiveness Gate (`TASK-20261215b`)

Live 0DTE trading on `2026-12-15` saw ATM IV fall sharply (`20.95% → 12.86%`) and all `6` generated trades hit `SL_HIT` (`-59.30` realized option pts), including `11:45` (`-12.15` opt at spot `-2.1`) and `11:55` (`-11.60` opt at spot `-8.8`) where spot moved favorably but premiums stalled under IV crush. A 90-day empirical audit (`2026-09-16`–`2026-12-15`, `269` ARES trades across `58` sessions) established:
- **Same-strike tracking required:** Rolling ATM `iv_level` produces false `-1.3` IV drops whenever spot crosses a 50-pt strike boundary (`2026-12-14 11:55` `+22.75` opt win). Tracking `(expiry, strike, CE/PE)` removes strike-switch skew.
- **90-day filter impact (`V2-CLEAN` + 1m flip guard):** In the live option era (`105` trades), blocks `13` losers vs `2` winners (`6.5:1` ratio, `+80.4` opt pts saved, `4/6` blocked on `2026-12-15` saving `+38.55` opt pts) while retaining `31/33` (`93.9%`) big spot winners (`>= +30` pts) over 90 days. Genuine 1m/3m IV flips (`60%` WR) pass via `IV_SUDDEN_REBOUND_OVERRIDE`, while fake single-side skew flips (`0%` opt WR) are vetoed.
- **Changes**:
  - `iv_option_gate.py`: Added `ContractHistoryTracker`, `IVOptionGateResult`, and `evaluate_iv_option_gate()` implementing Pillar 1 (sustained 15m/vega bleed, deep session drop + 1m crush, fake single-side flip via same-strike CE+PE average `d1_avg_iv`, sudden rebound override) and Pillar 2 (real-time option delta capture & flat-spot bleed checks, plus `OPTION_RESPONSIVE_OVERRIDE`).
  - `config_profiles.py`: Added `iv_option_gate_enabled = True` and profile-tuned bleed defaults (`iv_gate_vega_bleed_15m_pts`, `iv_gate_flat_spot_bleed_pts`) to `TuningConfig` with tighter 0DTE overrides (`-2.0`, `-2.5`) on `EXPIRY_CONFIG`.
  - `engine.py` & `detectors/oi_wall_entry.py`: Wired the live hard-blocking barrier right after R:R across all 7 setups; vetoes do not consume cooldown, roll back `IV_GATED_BREAKOUT` / `TREND_EXPANSION_*` daily detector locks, and cancel delivered OI wall watches via `REJECTED_BY_IV_GATE`.
  - `ml_signal/collector.py` & `main.py`: Persisted `iv_option_gate` telemetry into `ml_collection.meta_features` on passes and vetoes.
- **Verification**: `tests/unit/test_iv_option_gate.py` (`27 passed`, `97%` coverage on `iv_option_gate.py`), `tests/unit/test_config_profiles.py` (`48 passed` combined), `ruff check` clean, and `python3 -m pytest tests/ -q` (`3076 passed, 9 warnings, 59 subtests passed`).

## 2026-12-15 · Fix IV Diagnostic Clock & Tighten Expiry Option SL/Risk Controls (`TASK-20261215a`)

Live expiry trading on `2026-12-15` (`#736`, `#737`, `#738`) surfaced recurring `⚠️ IV Diagnostic: IV_FEED_STALE` alerts and early exits before the displayed `option_sl` floor. Supabase forensics across all `99` post-reset trades (`2026-11-12`–`2026-12-15`) established:
- **Dhan IV Clock (`+5.65h` offset)**: Back-solving `sqrt(T)` from Dhan's ATM Black-Scholes `vega` and `delta` revealed Dhan consistently uses `~15:30–15:40 UTC` (`21:00–21:10 IST`) rather than `15:30 IST`, causing `18/99` false `IV_FEED_STALE` flags (`16/18` on 0DTE, including `#736` `27.2%`, `#737` `33.9%`, `#738` `36.7%`). Deriving `sqrt(T)` from ATM `vega`/`delta` drops false flags to `1/99` (`#704` at `15:15`) and brings today's 3 trades to `2.2%`, `5.2%`, and `6.7%`.
- **Dual-Layer SL & 0DTE Option Floor**: On `#736` (`-5.75` vs `-10.40` floor), `#737` (`-8.05` vs `-10.85`), and `#738` (`-6.75` vs `-11.60`), Layer 1 (`SPOT_INDEX`) exited earlier and saved `~₹2,200`, while Discord only displayed the Layer 2 floor price. Spot SL (`16/18 pts`) stays unchanged; tightening the 0DTE option-premium SL floor and risk-per-trade caps option-floor bleed without touching spot stops.
- **Changes**:
  - `options_math.py`: Added `_vega_implied_sqrt_t` (`statistics.NormalDist`) inside `_expected_move_diagnostics` with calendar-time fallback when `vega`/`delta` is missing or outside `(0.01, 0.99)`.
  - `config_profiles.py`: Tightened `EXPIRY_CONFIG` (`risk_per_trade_pct=2.5`, `option_sl_noise_buffer_pts=1.5`, `option_sl_stale_iv_buffer_pts=0.0`, `option_sl_max_loss_pct=0.20`), keeping Spot `per_type_levels` (`16/18 pts`) and `NON_EXPIRY_CONFIG` unchanged.
  - `alerts.py`: Updated Discord `🛑 Stop Loss` embed field to `₹ <floor> (Floor | Spot: <synthetic_spot_sl>)`.
- **Verification**: Updated and expanded unit tests across `tests/unit/test_options_math.py`, `tests/unit/test_config_profiles.py`, `tests/unit/test_task20261201_production_forensics.py`, and `tests/unit/test_options_alert_reporting.py`. `ruff check` clean on changed files; targeted and full suites (`python3 -m pytest tests/ -q`) passed.

## 2026-12-14 · Train Offline ML on Post-Reset Supabase Trades Only (`TASK-20261214f`)

Manual run `49240166595` (`2026-12-14`) merged `23,691` pre-reset archived rows with post-reset Supabase data (`430` trades, `AUC 0.6229`, `Brier 0.2402` → `NOT PROMOTED`). Post-reset Supabase data alone (`97` closed trades from `2026-11-12` to `2026-12-14`) yields stronger signal (`AUC 0.6507`, `95% CI lower 0.5290`) when CV folds are evaluable, whereas `WalkForwardPurgedCV(..., min_train_samples=100)` produced `0` evaluable folds.
- **Changes**:
  - `.github/workflows/ml_training.yml`: Removed `Restore archived pre-reset ML backups` and changed `train_offline` command to `python -m ml_signal.train_offline --promote` (primary post-reset Supabase data only).
  - `ml_signal/validation.py`: Lowered `WalkForwardPurgedCV.__init__` default `min_train_samples` from `100` to `30` while keeping all `promotion_gate.py` thresholds (including `Brier <= 0.23`) unchanged.
  - `tests/unit/test_task205_ml_workflow.py`: Replaced backup-restore check with `test_ml_workflow_uses_primary_supabase_only_and_reports_promotion_status` and added `test_walk_forward_default_min_train_samples_evaluates_post_reset_window`.
- **Verification**: YAML syntax valid; `ruff check ml_signal/validation.py tests/unit/test_task205_ml_workflow.py` clean; targeted ML suites (`test_task205_ml_workflow.py`, `test_task155_ml_training_refactor.py`, `test_ml_prediction_improvements.py`) `67 passed`; full suite `python3 -m pytest tests/ -q` passed (`3,048 passed, 9 warnings, 59 subtests passed`).

## 2026-12-14 · Omit Estimated Option Exit & PnL Block from Telegram Alerts (`TASK-20261214e`)

Telegram exit/closure trade updates (`SL_HIT`, `STOPPED_OUT_AT_BE`, `ATR_SL_HIT`, `OPTION_SL_FLOOR_HIT`) previously appended `_option_lifecycle_estimate` (`Estimated Option Exit`, `Option figures are model estimates, not confirmed fills.`, and `Estimated Trade PnL` with the break-even note).
- **Changes** (`telegram_alerts.py`): Gated `_option_lifecycle_estimate(...)` inside `format_telegram_trade_update` to `{"ATR_ACTIVE", "ATR_SL_UPDATED", "OPTION_SL_RATCHETED"}`, omitting estimated option exit/PnL lines from Telegram exit alerts while keeping `Active Option SL` updates on Telegram and preserving full `_option_lifecycle_estimate` output on Discord (`alerts.py`).
- **Verification**: Replaced `test_format_trade_update_with_option_estimate` with `test_format_trade_update_omits_estimated_option_exit_and_pnl` and added `test_format_trade_update_keeps_active_option_sl_on_ratchet` in `tests/unit/test_telegram_alerts.py` (`64 passed`); `ruff check telegram_alerts.py tests/unit/test_telegram_alerts.py` clean; full suite `python3 -m pytest tests/ -q` passed (`3,047 passed, 9 warnings, 59 subtests passed`).

## 2026-12-14 · Restore Pre-Reset ML Backups in CI & Report Promotion Status in Discord (`TASK-20261214d`)

Offline training run `48983192759` (`2026-12-12`) trained candidate `v12` on only 88 post-reset trades (`2026-11-12..12-11`) because `reports/backups/2026-11-12/` is gitignored and unavailable on GitHub Actions runners. That produced `evaluable_folds = 0` (`AUC: null`), failed all 5 promotion gates, left `v11` active, and posted `ARES weekly ML report — v12` to Discord without showing `promoted: false` or `gate_reasons`.
- **Changes**:
  - Packaged `ml_collection_pre_2026-11-12.csv` and `trade_analytics_pre_2026-11-12_lossless.csv` as `ml-backups-2026-11-12.tar.gz` under private GitHub Release `ml-backups-2026-11-12`.
  - `.github/workflows/ml_training.yml`: Added `Restore archived pre-reset ML backups` (downloads via `GITHUB_TOKEN` and extracts to `reports/backups/2026-11-12` before `train_offline.py`), and updated `Post weekly ML report to Discord` to include `Status: **PROMOTED**` / `**NOT PROMOTED** (active remains: ...)` and `Gate reasons`.
  - `tests/unit/test_task205_ml_workflow.py`: Added `test_ml_workflow_restores_backups_and_reports_promotion_status`.
- **Verification**: YAML syntax valid; `ruff check tests/unit/test_task205_ml_workflow.py` clean; `tests/unit/test_task205_ml_workflow.py` (`4 passed`); full suite `python3 -m pytest tests/ -q` (`3,045 passed, 9 warnings, 59 subtests passed`).

## 2026-12-14 · Skip Post-Expiry & Incomplete Option Pins in Reference Recovery (`TASK-20261214c`)

Fly.io production log inspection (`ares-xzy-gq`) showed `Option reference history unavailable` / `ValueError: Reference price requires a complete option pin` firing every 60 seconds during `run_reference_recovery` for closed trade `4195870d-50b0-5278-96ff-be2c9f8121bf` (`expiry=2026-12-08`, `EXIT=2026-12-09T03:38:00+00:00`, `event.date() > expiry_date`). While caught off the hot path, the recurring traceback flooded Fly's log buffer.
- **Fix** (`execution/reference_recovery.py`): Added `_valid_option_pin(contract, event_at)` reusing `PriceFetcher._reference_contract`, gating `option_requests` (against `event`) and `quote_requests` (against `now`) while keeping `EXIT` `spot_requests` active.
- **Verification**: Added `test_post_expiry_and_incomplete_option_pins_do_not_spam_warnings_or_block_spot_recovery` (verifying same-row `EXIT.spot_price` recovery alongside a post-expiry pin) and `test_quote_requests_skipped_when_now_crosses_expiry_midnight` in `tests/unit/test_reference_recovery.py`; `ruff check` clean; `49 passed` in targeted suites (100% branch+line on new helper/gates) and `3,044 passed, 9 warnings, 59 subtests passed` in `python -m pytest tests/ -q`.

## 2026-12-14 · Promote Stop Loss to T1 on `T2_HIT` with ATR Override (`TASK-20261214b`)

Previously, reaching T1 moved Spot and Option SL to breakeven, and reaching T2 left SL at breakeven until Option ATR trailing activated.
- **Changes**:
  - `atr_trailing.py` (`ratchet_option_stop`): Preserved `"T1_FLOOR"` protection mode until `raw_line` rises strictly above the T1 floor, activating `"ATR"` only above T1.
  - `position_manager.py`: Added `_promote_sl_on_t2(trade, event_ts)` across all 5 `POST_T2` transition sites (`update_trades` spot T2 and same-tick T1+T2, `_resolve_ambiguous_index_touch`, `update_option_quotes` option T2 and same-tick T1+T2). Moves Spot SL to `target_1` and Option SL to `options_sizing.target_1` (`protection_mode="T1_FLOOR"`, `premium_stop_source="T1_FLOOR"`, `atr_eligible=False`) when `t1_opt > locked_option_sl` (including when pre-T2 ATR was active below T1), while retaining active ATR SL if already `>= t1_opt`. Mapped `T1_FLOOR` exits to `OPTION_SL_FLOOR_HIT` in `_close_option_premium_trade` and `_retain_t2_tied_premium_quote_exit`.
  - `alerts.py`, `telegram_alerts.py`: Updated Discord and Telegram `T2_HIT`/`T2_REACHED` and `OPTION_SL_FLOOR_HIT` messages to distinguish `T1_FLOOR` promotion from retained `ATR` trailing SL.
- **Verification**: Added `tests/unit/test_t2_sl_trail_to_t1.py` (`6 passed`); full suite `python -m pytest tests/ -q` passed (`3,042 passed, 9 warnings, 59 subtests passed`).

## 2026-12-14 · Add Option Entry, SL, T1, and T2 to Telegram Signal Alerts (`TASK-20261214`)

Compact `telegram_alerts.format_telegram_signal` (introduced in `TASK-20261126`) previously emitted only Spot Entry, SL, and T1/T2 while omitting option Entry, SL, T1, and T2.
- **Changes** (`telegram_alerts.py`): Added `_rupee` and `_format_telegram_option_lines(signal)` called at the end of `format_telegram_signal`:
  - Renders `Option Entry` (`bracket.entry_limit` + `(LTP: ₹ ...)` from `signal.option_premium` / `bracket.reference_premium`), `Option SL` (`bracket.catastrophic_opt_sl`), and `Option Target` (`T1=₹ ... | T2=₹ ...`) whenever `bracket.greeks` is present (even when `lots == 0` due to capital/risk budget).
  - Supports legacy `signal.option_*` + `options_sizing.target_2` fallback when `bracket is None`, renders `Option prices unavailable (<reason>).` on `INVALID_DATA` / `greeks is None` failures, and keeps `PENDING` Spot-only test signals unchanged.
  - Removed strategy name (`setup_type`) and `(direction)` from the remaining `format_telegram_trade_update` header so all Telegram trade updates consistently render `#<id> TRADE UPDATE:`.
  - Pinned `execution.order_manager._exchange_date` to `entry_dt.date()` in `tests/unit/test_pre_t1_sl_tightening.py::test_signal_dispatcher_syncs_paper_active_spot_sl_on_pre_t1_tightening` to fix the CI failure caused by hardcoded `expiry_date="2026-12-08"` drifting past wall-clock date.
- **Verification**: `ruff check` clean on touched files; `telegram_alerts.py` `100%` branch+line (`203` stmts, `64` branches, `112 passed` across Telegram/option/continuity suites); `system_one` `100.00%` (`443 passed, 35 subtests passed`); `python -m pytest tests/ -q` `3,036 passed, 9 warnings, 59 subtests passed`.

## 2026-12-08 · Reduce Expiry-Day Option SL (`25%` Cap + `2.0 pt` Buffer + No `0DTE` Stale-IV Surcharge) (`TASK-20261208e`)

Audit of `2026-12-08` expiry trades (`trade_analytics` `#697–#703`) showed afternoon 0DTE option premiums decayed from `₹72.50` to `₹41.00` while fixed `EXPIRY_CONFIG.option_sl_noise_buffer_pts` (`4.5`) + `+1.5` `IV_FEED_STALE` surcharge (firing on 13/14 historical 0DTE trades) kept SL drops at `14.3–18.4 pts`, inflating SL risk to `44.9%` on Signal `#702` (`26000 PE` entry `41.00`, SL `22.60`, exit `-18.55 pts`).
- **Changes**:
  - `config_profiles.py`: Added `option_sl_stale_iv_buffer_pts: float = 1.5` and `option_sl_max_loss_pct: float | None = None` on `TuningConfig`; set `EXPIRY_CONFIG` to `option_sl_noise_buffer_pts = 2.0`, `option_sl_stale_iv_buffer_pts = 0.0`, and `option_sl_max_loss_pct = 0.25`.
  - `options_math.py` (`build_option_bracket`): Validated the new bounds, replaced the hardcoded `1.5` surcharge with `config.option_sl_stale_iv_buffer_pts`, and capped `sl` against tick-rounded `entry` floored at `min_sl_drop` on the `0.05` tick grid (preventing `SL_TOO_TIGHT` on `< ₹20` contracts, never widening tighter natural SLs, and preserving `abs(delta) * effective_spot_sl_dist` in `risk_loss_pts`).
- **Verification**: Added 11 unit tests (including `<= ₹4.00` boundary) in `tests/unit/test_options_math.py` and updated `tests/unit/test_config_profiles.py` + `tests/unit/test_task20261201_production_forensics.py`; `ruff check` clean on touched files, `system_one` `100.00%` branch+line (`443 passed, 35 subtests passed`), full suite `python3 -m pytest tests/ -q` passed (`3,034 passed, 9 warnings, 59 subtests passed`).

## 2026-12-08 · Replace `VWAP` Pullback Gate with `9/15 EMA` Stacked `15-EMA` Touch (`TASK-20261208d`)

2-week audit (`Nov 25 – Dec 8`, `1,746` rows) showed `TrendContinuationDetector`'s `VWAP <= 8/10 pts` pullback gate missed trend days (`0` signals on `2026-12-08`) and lost `-61.0` pts (`16.7%` win rate), whereas `9/15 EMA` stacked + `15 EMA` touch produced `63.6%` win rate (`+142.5` pts, capturing today's `10:06` `+38.5` pt `T2_HIT` while skipping the `09:50` shallow `9 EMA` scratch):
- **Changes** (`detectors/continuation.py`): Added session-scoped `_ema9` and `_ema15` tracking (reset on date change) and replaced `near_vwap` pullback arming with `9/15 EMA` stacked (`prev_ema9 > prev_ema15` bullish, `<` bearish) + `15 EMA` touch (`low <= _ema15` / `high >= _ema15`), keeping `near_level`, VWAP trend regime, and 2-candle resumption intact.
- **Verification**: Added 5 unit tests + aligned fixtures in `tests/unit/test_continuation.py` and `tests/unit/test_task20261203b_enable_setups_and_continuity.py` (`46 passed, 11 subtests passed`).

## 2026-12-08 · Roll `RETEST_READY` OI Wall Forward on Same-Direction Shifts (`TASK-20261208c`)

Audit of live `2026-12-08` (no trades despite a +170 pt expiry rally) showed a `132.7L` / `+15%` `PE:25900` wall armed `RETEST_READY` at `09:21`, then cancelled at `09:32` when `PE:25950` became the nearest wall (repeated at `10:16`, `10:18`). Over `2026-11-15..12-08`, `25` of `67` `RETEST_READY` walls died this way; `9/11` same-direction roll-ups ran `+30..+190` pts.
- **Fix** (`detectors/oi_wall_entry.py`): favorable same-direction wall roll while `RETEST_READY` keeps interaction/excursion/watch and moves to the new strike; roll bar cannot qualify, a later pullback is still required (pullback/liquidity-sweep rule preserved). Opposite-direction, adverse, breached or consumed strikes still expire. `_episode_wall_keys` keeps one watch episode across keys (no duplicate heads-up, correct resolve/cancel).
- **Replay** (`2,496` rows): baseline `27` trades `+49.0` pts -> `32` trades `+143.0` pts (next-bar pullback); same-bar entry only `+111.0`.
- **Verification**: 7 new tests; targeted OI-wall/watch suites `164 passed`.
- **Also explained**: `TREND_CONTINUATION` armed (`41` bars) but never fired because spot stayed `+26..+94` pts above VWAP, never within `continuation_pullback_vwap_pts = 8.0` — no code change.

## 2026-12-08 · Lower Opening Entry Filter to `09:30` IST (`TASK-20261208b`)

Audited live production data (`ml_collection`, `trade_analytics`) and Fly.io logs (`ares-xzy-gq`) and lowered the global opening entry gate from `09:45` to `09:30` IST:
- **Audit Findings**: `09:30–09:44 IST` was net `+10.4` pts (`OI_WALL_REJECTION` `+13.0` pts), while all 15-minute warmup windows (`opening_range_15m`, `speed_filter_window_candles`, `continuation_regime_min_candles = 15` / `10` expiry) complete by `09:30 IST`. `candle_buffer_size = 30` only smooths `avg_volume` and does not block detectors.
- **Changes**: Updated `signal_earliest_entry_time_ist` in `config_profiles.py` and fallback in `engine.py` from `"09:45"` to `"09:30"`, and aligned `tests/unit/test_task20261201_production_forensics.py` and `tests/unit/test_task20261203b_enable_setups_and_continuity.py`.
- **Verification**: Full pytest suite + targeted watch-startup/opening-filter re-run green.

## 2026-12-08 · Tighten `IV_GATED_BREAKOUT` Levels, Late-Session Cutoff & Pre-T1 Half-SL Tightening (TASK-20261208)

Implemented tighter risk/reward parameters and late-session protection for `IV_GATED_BREAKOUT` along with a 0–1 DTE pre-T1 time-stop SL tightening mechanism in `PositionManager`:
- **`IV_GATED_BREAKOUT` Tuning & Cutoff**:
  - `config_profiles.py` & `README.md`: Tightened `_PER_TYPE_LEVELS_DEFAULT["IV_GATED_BREAKOUT"]` from `SetupLevels(30.0, 35.0, 70.0)` to `SetupLevels(18.0, 30.0, 70.0)` while keeping `iv_breakout_min_overhead_room_pts = 35.0`, and synced `README.md` setup geometry table.
  - `config_profiles.py` & `detectors/iv_breakout.py`: Added `iv_breakout_latest_entry_ist: str = "14:30"` and blocked new entries at/after `14:30` IST via `parse_ist_time` (`latest_rejection_reason = "LATE_SESSION_CUTOFF"`) before `fired_today = True`.
- **Pre-T1 Half-SL Tightening (0–1 DTE)**:
  - `config_profiles.py`: Added `pre_t1_sl_tighten_enabled: bool = True`, `pre_t1_sl_tighten_minutes: int = 35`, `pre_t1_sl_tighten_max_dte: int = 1`, and `pre_t1_sl_tighten_risk_fraction: float = 0.5`.
  - `position_manager.py`, `execution/order_manager.py`, `execution/signal_dispatch.py`: Added `_resolve_trade_expiry_date`, `_pre_t1_option_stop`, and `_maybe_tighten_pre_t1_sl`, invoked in `update_trades` before pre-T1 touch checks. For `OPEN` 0–1 DTE trades at `>= 35m` without T1, performs one-way tightening (never loosens) of Spot SL and `option_trailing` (`index_guard_stop` and `locked_option_sl`, keeping `original_option_sl` immutable for PostgreSQL `apply_option_lifecycle_transition` compatibility) to `0.5x` initial risk, evaluates `PRE_T1` option stops/ambiguities against `max(original_option_sl, locked_option_sl)`, persists `pre_t1_sl_tightened` state across restarts in both `option_trailing` and `market_context`, and ratchets paper `OrderRecord.active_spot_sl` one-way via `OrderManager.ratchet_spot_sl` / `SignalDispatcher._sync_active_spot_sl`.
- **Verification**: Updated `tests/unit/test_iv_breakout_detector.py` and `tests/unit/test_per_type_levels.py`, added 12 unit tests (`ImmutableBracketLedger`, quote breach, restart idempotency, paper `active_spot_sl` sync) in `tests/unit/test_pre_t1_sl_tightening.py`; full unit suite `python -m pytest tests/ -q` passed (`3,008 passed, 9 warnings, 59 subtests passed`) and `system_one` coverage gate held `100.00%` branch + line (`920` stmts, `282` branches, `0` missed).

## 2026-12-07 · Ponytail Zero-Logic-Change Code Deduplication & Hygiene Cleanup (TASK-20261207)

Executed a verified Ponytail audit & zero-logic-change deduplication pass across fetchers, ML feature pipelines, option candle helpers, `PositionManager`, test layout, and Docker hygiene while preserving every runtime, mock, and security contract:
- **Helper Deduplication**:
  - Extracted 3 DhanHQ REST error parsers (`fetchers/oi_fetcher.py` x2, `fetchers/price_fetcher.py`) into `fetchers.format_dhan_api_error` (`fetchers/__init__.py`) with exact `remarks -> data -> empty_fallback_prefix` precedence (`"Unknown API error (Empty Remarks)"` preserved).
  - Extracted 5 Stage-1 ML feature exclusion filters (`ml_signal/pipeline_market_movement.py` x2, `ml_signal/pipeline_trade_outcomes.py`, `ml_signal/train_offline.py` x2) into `ml_signal.dataset.stage1_feature_columns`.
  - Consolidated `trade_candles._number` into `oi_watch_context._number` (catching `(ValueError, TypeError, OverflowError)` and re-importing `_number` in `trade_candles.py`).
  - Replaced 11 dynamic `__import__("storage").to_utc_iso` calls in `position_manager.py` with `_storage.to_utc_iso`.
- **Dead-Import, Test & Container Hygiene**:
  - Removed 18 verified `ruff` `F401`/`F841` unused imports and dead locals across `atr_trailing.py`, `detectors/{iv_breakout,oi_wall_entry}.py`, `fetchers/price_fetcher.py`, `ml_signal/{calibrator,live,pipeline_market_movement,pipeline_trade_outcomes,train_offline}.py`, `poc/iv_breakout_expansion_poc.py`, `position_manager.py`, and `scripts/audit_ml_missingness.py` (retaining `MarketMovementPipeline  # noqa: F401` in `ml_signal/pipeline_trade_outcomes.py` for `@patch` compatibility and leaving `quote_service.py` fallback semantics untouched).
  - Merged the 3 unique report tests (`_legacy_report_trade`) from misplaced root `test_reports.py` into `tests/unit/test_reports.py` and deleted root `test_reports.py`.
  - Removed unused `tqdm` from `requirements.txt` and added `.git` + `**/.claude` to `.dockerignore`.
- **Verification**: `ruff check --select F401,F841,F811 --exclude '.claude,tests' .` passed (`0` errors), full unit suite `python -m pytest tests/ -q` passed (`2,989 passed, 9 warnings, 59 subtests passed`), and `system_one` coverage gate held `100.00%` branch + line (`920` stmts, `282` branches, `0` missed).

## 2026-12-07 · Enforce Minimum T1-to-T2 Structural Clearance (TASK-20261207b)

Investigated live trade `#0248` (`signal_id=693`, `IV_GATED_BREAKOUT BULLISH`, `25800 CE`, `11:02 IST`) where Spot T1=`25798.7` and Spot T2=`25800.0` sat only `1.3` pts apart (`₹113.25` vs `₹113.90` on option):
- **Root Cause**: `TASK-20261202b` (`c7ec91e`) fixed `LevelFetcher.build_levels` to include standing OI walls (`> 40L` OI) without requiring a `+5%` 1-minute spike. That exposed a pre-existing missing clearance guard in `engine._resolve_target_2` and `detectors/trend_expansion.py` (`_build_signal`), which accepted any structural level strictly beyond `target_1` (`> 0` pts) — collapsing T2 onto cramped 50-pt OI walls on signals `691` (`7.55` pts), `692` (`11.3` pts), and `693` (`1.3` pts).
- **Decisions & Changes**:
  - `engine.py` (`apply_per_type_levels`, `_resolve_target_2`): Reused `settings.structural_target_min_distance_pts` (`20.0` pts), capped by `max(1.0, lv.target_2_fallback_pts - lv.target_1_pts)` (`15.0` pts for `OI_WALL_REJECTION`, `20.0` pts for other setups), so cramped OI walls are skipped in favor of the next valid structural level or per-type `target_2_fallback_pts`.
  - `detectors/trend_expansion.py` (`_build_signal`): Required structural T2 levels to sit at least `settings.structural_target_min_distance_pts` (`20.0` pts) beyond `target_1`.
  - Preserved `TASK-20261202c` (`62f6ce2`) option bracket contract (sub-`0.5x` favorable drift does not reject static option R:R per `MANM-176`).
- **Verification**: Added `#0248`/`#0453` replay + boundary tests in `tests/unit/test_per_type_levels.py` and `tests/unit/test_trend_expansion_detector.py`; full suite passed (`2,991 passed, 9 warnings, 59 subtests passed`).

## 2026-12-04 · Eliminate Midday Tick-Replay Event-Loop Stall (TASK-20261204)

Investigated live Trade `#4969` (`signal_id=690`, `TREND_CONTINUATION BULLISH`, `2026-12-04 13:49 IST`) and Fly.io (`ares-xzy-gq`, `v229`) + `ml_collection` telemetry across `2026-12-01`–`2026-12-04`:
- **27-Minute Stall & Late SL Exit**: Despite `TASK-20261201` timeouts (`15s`/`20s`/`10s`) and `monotonic()` deadlines, `ml_collection` and `_sleep_with_tick_exits` stretched synchronously from `<1s` to `27.4m` (`08:20:17 -> 08:47:43 UTC`) while `system_one.consumer` in the same container ran in `488ms` — proving the `asyncio` event loop in `main.py` was blocked by synchronous CPU loops with zero `await` yields.
- **Root Causes**:
  1. `PositionManager` retains `CLOSED`/`STOPPED_OUT` trades in `self.active_trades`, so `bool(position_manager.active_trades)` in `_sleep_with_tick_exits` and `_fetch_candle_with_protection` stayed `True` all session after the first closed trade.
  2. `_replay_spot_atr_with_ticks` and `update_atr_trailing` recomputed `completed_spot_minutes`/`completed_atr_bars` over all session candles on every buffered tick even with zero `T1_HIT` spot-ATR trades.
  3. `_replay_option_timeline` re-called `_prepare_option_history` (re-parsing and recomputing multi-day 5m Wilder ATR bars) on every tick in `timeline` instead of reusing prepared bars (`17.6m` delay on `#4969` between `08:55:58` quote fetch and `09:13:34` SL commit).
  4. `_append_reference_spot_quote` / `record_reference_option_quote` sorted `1,000`/`200` dicts via regex timestamp parsing on every tick, and `TickFeed.get_observations_since` scanned the full 50,000-item `deque`.

**Decisions & Changes**
- `main.py`: Added `_has_open_trades` and `_has_open_spot_atr_trades`; excluded terminal trades in `_has_option_policy_trades`, `_sleep_with_tick_exits`, `_fetch_candle_with_protection`, and `_replay_spot_atr_with_ticks`.
- `position_manager.py`: Added `_is_terminal_trade` guards in `update_atr_trailing`, `_prepare_option_history`, and `_mark_same_close_option_spot_ambiguities`; passed pre-computed `_prepared_histories` through `_replay_option_timeline` -> `update_option_atr_trailing` (skipping ticks with no newly completed `POST_T1`/`POST_T2` bar); added `O(1)` monotonic fast path to `_append_reference_spot_quote` and `record_reference_option_quote`.
- `fetchers/tick_feed.py`: Drained `get_observations_since` in reverse from the tail (`O(unread)`).
- **Verification**: Added regressions in `tests/unit/test_task20261201_production_forensics.py` and `tests/unit/test_tick_feed.py`.

## 2026-12-03 · Re-Enable Fixed Setups, Unblock Detector Continuity & Remove `entry_zone` (TASK-20261203b)

Re-enabled setup types whose strategy bugs were previously fixed in `TASK-211`–`TASK-217`, eliminated multi-candle detector starvation in `AresEngine.tick`, and removed the 10-point `entry_zone` range in favor of exact `trigger_price` entries:
- **Disabled Live Gates**: `config_profiles.py` still defaulted `failed_breakout_execution_eligible`, `exhaustion_execution_eligible`, `iv_breakout_enabled`, `iv_breakout_execution_eligible`, and `trend_expansion_execution_eligible` to `False`, while `detectors/trend_expansion.py` unconditionally set `"signal_mode": "MANUAL_SIGNAL_REFERENCE"` (blocked by both `engine.py` and `execution/signal_dispatch.py`).
- **Detector Starvation Across Cooldown & Preemption**: `AresEngine.tick` skipped `breakout_detector`, `continuation_detector`, and `exhaustion_detector` during `in_cooldown` and skipped `continuation_detector` / `exhaustion_detector` whenever higher-priority detectors (`OI_WALL_REJECTION`, `FAILED_BREAKOUT`, `TREND_EXPANSION_*`) fired.
- **Artificial 10-pt `entry_zone` Range**: `AresSignal.entry_zone` (`trigger_price ± 5.0` pts) displayed wide entry bands instead of the exact trigger Spot price.

**Decisions & Changes**
- `config_profiles.py`: Turned `failed_breakout_execution_eligible`, `exhaustion_execution_eligible`, `iv_breakout_enabled`, `iv_breakout_execution_eligible`, and `trend_expansion_execution_eligible` to `True` on `TuningConfig` (inherited by both profiles), and removed `entry_zone_offset_pts`.
- `models.py`, `detectors/{oi_wall,continuation,breakout,exhaustion,iv_breakout,trend_expansion}.py`, `alerts.py`, `telegram_alerts.py`, `main.py`: Deleted `AresSignal.entry_zone` and rendered exact `signal.trigger_price` (with `_number()` fallback safety) in Discord, Telegram, and console signal output.
- `detectors/trend_expansion.py` & `engine.py`: Omitted `"MANUAL_SIGNAL_REFERENCE"` when `trend_expansion_execution_eligible` is `True` and handled per-setup eligibility flags via a shared mapping in `AresEngine.tick` (while keeping explicit `MANUAL_SIGNAL_REFERENCE` overrides non-executable).
- `detectors/continuation.py`, `detectors/exhaustion.py` & `engine.py`: Added `.observe()` paths so `TrendContinuationDetector` regime/pullback state (preserving `armed` regime on suppressed 2-bar resumes) and `ExhaustionDetector` volume/close baselines advance continuously during cooldown, pre-`09:45` warmup (via shared `_warm_detectors_without_signal`), and higher-priority preemption without calling `.update()` or leaking signals.
- **Verification**: Updated legacy default-`False` assertions and `AresSignal` constructors across unit test suites (keeping toggle-off coverage) and added `tests/unit/test_task20261203b_enable_setups_and_continuity.py`; full `tests/` suite passed (`2,982 passed, 9 warnings, 59 subtests passed`).

## 2026-12-03 · Candle-Timestamp Signal Cooldown & Explicit IST Clocks (TASK-20261203)

Resolved two time-handling audit items (`#5` and `#6` from the 2026-12-02 E2E audit):
- **Wall-Clock Signal Cooldown in `engine.py`**: `AresEngine.tick` compared and stored `datetime.now()`, making cooldown depend on process speed during historical replay and poll latency live.
- **Host-Timezone Assumptions Across Runtime Clocks**: `main._session_now`, `main.run`, `OIFetcher.get_nearest_expiry`, `PriceFetcher.fetch_previous_day_context` (including `fromtimestamp(last_ts)`), `ml_signal` runners, and `Dockerfile` omitted explicit `IST` (`Asia/Kolkata`).

**Decisions & Changes**
- `oi_watch_context.py` / `detectors/oi_wall_entry.py`: Added shared `normalize_ist_timestamp(ts)` helper and reused it across `OIWallEntryFilter` and `AresEngine`.
- `engine.py`: Normalized `candle.timestamp` into IST for both cooldown gating and `last_signal_time` storage (falling back to `datetime.now(IST)` only when mock candles lack a `datetime` timestamp).
- `main.py`, `fetchers/oi_fetcher.py`, `fetchers/price_fetcher.py`, `ml_signal/{collector,live,signal_consumer}.py`, `Dockerfile`: Switched remaining non-UTC `datetime.now()` / `fromtimestamp()` calls to `IST` and added `ENV TZ=Asia/Kolkata` in `Dockerfile`.
- **Verification**: Updated legacy synthetic-vs-wall-clock mocks in `tests/unit/{test_iv_breakout_detector,test_engine_oi_wall_entry,test_session_close_drain,test_task211_ml_coverage}.py`, added `tests/unit/test_task20261203_ist_cooldown.py`, verified `147 passed` under `TZ=UTC` and `2,965 passed, 9 warnings, 59 subtests passed` across `tests/unit`.

## 2026-12-02 · Cap `SL_TOO_TIGHT` Cushion Floor & Show Bracket Strike in Alerts (TASK-20261202d)

Diagnosed `#4163` (`13:55:06 IST`) Discord alert showing `25600 CE` with `₹198.85` (`25650 CE` prices) and `option_trailing = null` (same root cause as `#8069` at `10:10 IST`):
- **Unbounded `0.08 * entry` `SL_TOO_TIGHT` Floor**: On 6-DTE options (`~₹198.85`), `8% = ₹15.91` exceeded a valid `16pt` spot SL's option drop (`₹11.55`), false-rejecting as `SL_TOO_TIGHT` (`INVALID_DATA`).
- **Strike-vs-Price Split & Dropped Protection**: `INVALID_DATA` caused `attach_options_sizing` to leave `signal.strike_to_trade = 25600` and caused `PositionManager` to skip `option_trailing` / `option_reference`, while `alerts._option_bracket_fields` printed `security_id` without `bracket.strike`.

**Decisions & Changes**
- `options_math.py` (`build_option_bracket`): Capped the `SL_TOO_TIGHT` floor at `8.0 pts` using `Decimal` (`max(Decimal('4.0'), min(Decimal('8.0'), Decimal('0.08') * d_entry))`) so 5–7 DTE options with valid `16pt+` spot SLs pass and activate `option_premium_protection_v2` + strike sync.
- `alerts.py` (`_option_bracket_fields`): Prefixed `📄 Contract` with `{bracket.strike} {bracket.option_type} | ` when present.
- **Verification**: Added `#4163`/`#8069` 6-DTE `BULLISH`/`BEARISH` + `8.00`/`7.90` boundary tests in `tests/unit/test_options_math.py` and alert contract-strike tests in `tests/unit/test_options_alert_reporting.py` (`231 passed` targeted, `2,964 passed, 59 subtests passed` full suite).

## 2026-12-02 · Reject Favorable Stale-Spot Drift in `options_math` (TASK-20261202c)

Fixed late favorable-drift quote staleness observed in live trade `#4353` (`2026-12-02 12:50 IST`, BULLISH `trigger=25614.50`, `SL=25598.50`, `T1=25639.50`):
- **Missed Favorable Stale-Spot Drift (`#4353`)**: While `fetch_chain` returned at `12:51:41`, chain `underlying_spot` jumped `+17.25 pts` to `25631.75` (`+69%` of the `+25 pt` T1 distance). Because `options_math.build_option_bracket` only checked `adverse_move >= 0.5 * spot_sl_dist`, it anchored option SL to `25598.50` (`193.60 -> 173.75`, `-19.85 pts`) and shrank option T1 (`193.60 -> 197.20`, `+3.60 pts`).

**Decisions & Changes**
- `options_math.py` (`build_option_bracket`): Extended `INVALID_BRACKET_STALE_SPOT` using exact `Decimal` differences (`d_spot`, `d_trig`, `d_sl_dist`, `d_t1_dist`) to reject favorable spot drift `>= 0.5 * abs(target_1 - trigger_price)` alongside adverse drift `>= 0.5 * abs(trigger_price - stop_loss)`; `attach_options_sizing` maps this rejection to `options_sizing_status = 'INVALID_DATA'`. Per `MANM-176` ADR, static option T1 R:R is never rejected so gamma-blast / sub-`0.5x`-drift setups remain tradable.
- **Verification**: Added `#4353` regression, symmetric `BULLISH`/`BEARISH` favorable stale-spot (`0.50` reject / `0.49` valid bracket pass), and low static option T1 R:R pass tests (`0.45x` drift and zero-drift `IV_GATED_BREAKOUT` setup) in `tests/unit/test_options_math.py` (`184 passed` targeted with `92%` branch coverage on `options_math.py` and `0` missing lines/branches in the stale-spot guard; full suite `python3 -m pytest tests/ -q` passed `2,954 passed, 9 warnings, 48 subtests passed`).

## 2026-12-02 · Fix `LevelFetcher.build_levels` Dropping Standing OI Walls (TASK-20261202b)

Diagnosed live `2026-12-02` Dhan option chain + `ml_collection` (`167` snapshots): `LevelFetcher.build_levels` returned only `PDH/PDL` (`support_present = 3/167 = 1.8%`) despite `70L–133L` OI walls at `25500–26000`.
- **Root Cause**: `fetchers/level_fetcher.py` was never updated when `OIWallDetector` moved to `oi_wall_arm_min_oi_change_pct = 1.0%` + sticky tracking; it still required 1-minute snapshot-to-snapshot `oi_change_pct > 5.0%`, dropping ~98% of standing OI walls (masked on prior days when Spot traded above `PDL`, exposed on today's gap-down below `PDL`).

**Decisions & Changes**
- `fetchers/level_fetcher.py` (`build_levels`): Removed the 1-minute `oi_change_pct > settings.oi_wall_min_oi_change_pct` filter so standing OI walls (`oi > oi_wall_threshold` within `level_scan_range`) are always included in `levels` for opposing-level/overhead gates (`TASK-214/215/217`), `T2` resolution, and ML `structure_features`.
- `detectors/continuation.py` (`update`): Excluded OI wall sources (`not str(lvl.source).lower().startswith("oi_wall")`) from `near_level` pullback arming so dense 50-pt standing OI walls do not arm `state.in_pullback` far from VWAP or preempt valid VWAP regimes, while keeping static structural level (`prev_day_high`, `prev_day_low`, `SUPPORT`, `RESISTANCE`) pullback arming and opposing OI wall `room_to_run` (`< structural_target_min_distance_pts`) hard gating in `_build_signal` intact.
- **Verification**: Added `tests/unit/test_level_fetcher.py` (`100%` statement/branch coverage on `fetchers/level_fetcher.py`, 38/38 stmts, 20/20 branches) and added OI-wall pullback exclusion, static-level arming, and opposing-wall `room_to_run` tests in `tests/unit/test_continuation.py` (`57 passed, 11 subtests passed` on targeted continuation/level suites; `detectors/continuation.py` `96%` total branch coverage, `100%` on `near_level`); full suite passed (`2,955 passed, 59 subtests passed`).

## 2026-12-02 · Fix Option Accounting Recovery Statement Timeout (`57014`) (TASK-20261202)

Resolved live Fly.io `postgrest.exceptions.APIError` `57014` (`canceling statement due to statement timeout`) observed at `10:10:21 IST` during `execution/reference_recovery.py::run_reference_recovery` → `storage.py::list_incomplete_option_accounting`:
- **Index-Defeating Cast**: Both `list_incomplete_option_accounting` and `sync_option_reference_ml_label` filtered `public.ml_collection` with `m.trade_id::text = t.id::text` (and `m.trade_id::text = p_trade_id::text`), preventing PostgreSQL from using a btree index on `ml_collection(trade_id)` and triggering full sequential scans with `to_jsonb(m)` across growing 1-minute snapshots.

**Decisions & Changes**
- `migrations/20261202_optimize_option_accounting_recovery.sql`: Created narrow partial indexes `idx_ml_collection_trade_id_not_null` (`public.ml_collection (trade_id) WHERE trade_id IS NOT NULL`) and `idx_trade_analytics_closed_option_trailing` (`public.trade_analytics (exit_timestamp, id)` for closed `one_lot_reference_v1` rows); updated `list_incomplete_option_accounting` and `sync_option_reference_ml_label` to use native `uuid` equality (`m.trade_id = t.id` / `m.trade_id = p_trade_id`).
- **Verification**: Updated `tests/integration/option_accounting_sql.mjs` to apply the migration twice (idempotency), assert partial index presence, reject `trade_id::text` casts in `pg_proc.prosrc`, and verify via `EXPLAIN (FORMAT JSON)` that the planner selects `idx_ml_collection_trade_id_not_null`. All isolated PostgreSQL integration suites (`option_accounting_sql.mjs`, `option_lifecycle_sql.mjs`, `option_reference_capture_sql.mjs`) and unit tests (`test_reference_recovery.py`, `test_option_accounting_storage.py`, 31 passed) passed. Note: migration must be applied to Supabase SQL Editor after merge.

## 2026-12-01 · Harden `TREND_CONTINUATION` Opposing-Level Clearance, VWAP Extension & T1 Geometry (TASK-217)

Fixed late-extension pullback chasing, unblocked opposing-wall entries, and `87.5%` T1-to-BE round-trips in `TREND_CONTINUATION` observed in live Supabase data (`n=14`, `57.1%` T1 touch rate yet `-85.15` 1-lot option pts / `-₹5,535` because `7/8` T1 hits reversed to `STOPPED_OUT_AT_BE` and `6/14` hit `25.0 pt` Spot `SL_HIT`):
- **Optional `room_to_run` Score**: `detectors/continuation.py` treated `room_to_run` as 1 of 4 scored conditions with `continuation_min_score = 2`, allowing `strong_regime + resume_volume` to fire directly into an opposing OI wall `< 20 pts` ahead.
- **Unbounded `near_level` VWAP Extension**: `in_pullback = True` armed near any `ResistanceLevel` (`near_level`) even `80+ pts` away from VWAP, chasing late 2-bar pauses.
- **Wide SL & Runner Round-Trips**: `SetupLevels(25.0, 25.0, 80.0)` suffered `25.0 pt` full-SL hits and `7/8` T1 hits reversed to BE on 1-lot runner tracking.

**Decisions & Changes**
- `config_profiles.py`: Updated `_PER_TYPE_LEVELS_DEFAULT["TREND_CONTINUATION"]` to `SetupLevels(18.0, 22.0, 55.0)` (`1:1.22` R:R) and added `continuation_max_vwap_extension_pts: float = 55.0` on `TuningConfig` (inherited by both `NON_EXPIRY_CONFIG` and `EXPIRY_CONFIG`).
- `detectors/continuation.py` (`_build_signal`): Promoted `room_to_run` to a mandatory hard gate when `levels` has an opposing level within `< settings.structural_target_min_distance_pts` (while retaining `room_to_run` in the 4-point score), added `candle.vwap > 0 and abs(candle.close - candle.vwap) > settings.continuation_max_vwap_extension_pts` rejection, and set `signal.market_context["recommended_exit_policy"] = "BOOK_FULL_AT_T1_SINGLE_LOT"`.
- **Verification**: Updated `tests/unit/test_per_type_levels.py`, `tests/unit/test_continuation.py`, and `tests/unit/test_task177_trend_continuation.py` with opposing-level clearance, VWAP extension boundary, and `recommended_exit_policy` engine wiring tests; full suite `python -m pytest tests/ -q` passed (`2,949 passed, 9 warnings, 48 subtests passed`).

## 2026-12-01 · Harden `OI_WALL_REJECTION` with Cooldown Re-Arming & Stale Counter-VWAP Guard (TASK-216)

Hardened `OI_WALL_REJECTION` against exhausted counter-VWAP shorts (`#6363`, `-₹747.50` SL) and afternoon wall starvation:
- **Stale Counter-VWAP Extension (`#6363`)**: Trade `#6363` (`2026-12-01 10:34 IST` BEARISH `25950 PE`) shorted at `25936.9` (`49.5 pts` below VWAP `25986.4`) into a stagnant `26000 CE` wall (`+0.08%` OI change); prior code hardcoded the `1.0%` OI floor and used `oi_wall_max_vwap_overextension_pts`.
- **Consumed Wall Re-Arming**: Replaced `oi_wall_consumed_cooldown_minutes` with `oi_wall_rearm_cooldown_minutes = 60` (`0` permanently locks for the session), enforced `abs(candle.close - bias.wall_strike) >= settings.oi_wall_min_excursion_pts` alongside `timedelta(minutes=cooldown_minutes)`, and preserved `.consumed_wall_keys` as a backwards-compatible property.

**Decisions & Changes**
- `config_profiles.py`: Added `oi_wall_rearm_cooldown_minutes: int = 60`, `oi_wall_max_favorable_vwap_extension_pts: float = 45.0`, and `oi_wall_stale_oi_change_floor_pct: float = 1.0` on `TuningConfig` (replacing `oi_wall_consumed_cooldown_minutes` and `oi_wall_max_vwap_overextension_pts`).
- `detectors/oi_wall_entry.py`: Updated consumed-wall re-arming (`cooldown_minutes > 0`, `timedelta(minutes=cooldown_minutes)`, `>= oi_wall_min_excursion_pts`) and `QUALIFIED` VWAP overextension check (`oi_wall_max_favorable_vwap_extension_pts` + `oi_wall_stale_oi_change_floor_pct` for both `BEARISH` and `BULLISH`).
- **Verification**: Added `#6363`, symmetric `BULLISH`, `61m` + `oi_wall_min_excursion_pts` re-arming, and `0`-minute permanent lock regressions in `tests/unit/test_task073_oi_wall_entry.py` and `tests/unit/test_config_profiles.py`; full suite `python -m pytest tests/ -q` passed (`2,940 passed, 48 subtests passed`).

## 2026-12-01 · Add Overhead Resistance, Midday Lull, Peak-IV Guards & True EMA20 to `IV_GATED_BREAKOUT` (TASK-215)

Fixed four root causes behind the live `IV_GATED_BREAKOUT` failure on Trade `#5602` (`2026-11-16 12:08 IST` BULLISH `25300 CE`, 1 DTE, `0/1`, `100% SL_HIT`, `-20.05` Spot pts, `-11.95` 1-lot option pts):
- **Ignored `levels` Parameter**: `detectors/iv_breakout.py` accepted `levels` in `update()` and never checked overhead clearance, entering at `25269.05` toward a `+35.0 pt` T1 (`25304.05`) while `PDH` sat `22.7 pts` overhead (`25291.75`).
- **Midday Lunch Lull & Peak-IV Climax**: Fired at `12:08 IST` at `100th` percentile session IV (`15.26%`) with weak momentum (`vwap_zscore = 0.82`), bleeding across `81.8m` into Option SL (`69.00` at `13:29:51`).
- **Fake EMA20 & Unchecked Candle Color**: `ema20 = sum(closes) / len(closes)` computed an unweighted SMA, `candle.close > candle.open` was not checked, and `_parse_time` did not convert tz-aware timestamps to `Asia/Kolkata`.
- **Premature `fired_today` Risk**: `self.fired_today = True` must only lock after all structural, time, and IV gates pass.

**Decisions & Changes**
- `config_profiles.py`: Preserved `_PER_TYPE_LEVELS_DEFAULT["IV_GATED_BREAKOUT"] = SetupLevels(30.0, 35.0, 70.0)`; added `iv_breakout_min_overhead_room_pts = 35.0`, `iv_breakout_block_midday_lull = True`, `iv_breakout_max_iv_percentile = 92.0`, and `iv_breakout_execution_eligible = False` to `TuningConfig`.
- `detectors/iv_breakout.py`: Converted tz-aware timestamps to `Asia/Kolkata` in `_parse_time`; replaced SMA with true 20-span EMA (`alpha = 2.0 / 21.0`) and required `candle.close > candle.open`; added `"MIDDAY_THETA_LULL"` (`12:00 <= IST HH:MM < 13:30`), `"OVERHEAD_RESISTANCE_TOO_CLOSE"`, and `"IV_PEAK_CRUSH_RISK"` (`len(iv_history) >= 20`, `iv_pct >= 92.0`, `vwap_zscore < 1.5`) gates before setting `self.fired_today = True`; stamped `signal.market_context["execution_eligible"]`.
- `engine.py`: Added `SetupType.IV_GATED_BREAKOUT` eligibility check honoring `settings.iv_breakout_execution_eligible`.
- **Verification**: Added Trade `#5602` replay regressions, bullish-candle + true EMA20 vs SMA divergence check, and `AresEngine` `iv_breakout_execution_eligible` check in `tests/unit/test_iv_breakout_detector.py`; full suite `python -m pytest tests/ -q` passed (`2,936 passed, 48 subtests passed`).

## 2026-12-01 · Cap `TREND_EXPANSION_BREAKOUT` Extension & Require Directional Regime (TASK-214)

Fixed top-tick exhaustion chasing and missing directional/structural gates in `TREND_EXPANSION_BREAKOUT` observed in live Trade `#2177` (`2026-11-19 10:53 IST` BULLISH `25350 CE`, `0/1`, `100% SL_HIT`, `-28.70` Spot pts, `-17.75` 1-lot option pts):
- **Late Climax Chasing (`#2177`)**: Fired at `99.8%` of day high (`25321.05` after `+216.25` rally), `+91.9 pts` above VWAP (`vwap_zscore = 1.65`) because `_check_breakout` had only a lower `vwap_zscore >= 0.8` bound and no VWAP-distance cap.
- **Missing Directional Regime & Candle Gate**: `regime_factors` had `range_expansion = False` and `directional_displacement = False`, passing `2/4` via `prior_close_extension` + `vwap_dispersion`, and `_check_breakout` did not verify `candle.close > candle.open` or upward base progression.
- **Unchecked Overhead Resistance**: `_check_breakout` did not verify clearance below overhead `levels` (`PDH` / `CE` OI wall) blocking T1.

**Decisions & Changes**
- `config_profiles.py`: Added `trend_expansion_max_breakout_vwap_zscore = 1.45`, `trend_expansion_max_vwap_extension_pts = 65.0`, and `trend_expansion_min_overhead_room_pts = 25.0` to `TuningConfig`.
- `detectors/trend_expansion.py`: Updated `_check_breakout` to require `directional_displacement is True` and `base_candles[-1].close >= base_candles[0].open`, bullish breakout candle (`candle.close > candle.open`), `vwap_zscore <= 1.45`, `(candle.close - vwap) <= 65.0`, and no `levels` entry with `0 < (level.price - candle.close) < 25.0`.
- **Verification**: Added `#2177` climax replay, isolated gate checks, and overhead `PDH`/`OI_WALL` clearance regressions in `tests/unit/test_trend_expansion_detector.py` plus profile assertions in `tests/unit/test_config_profiles.py`; updated synthetic breakout fixtures in `tests/unit/test_trend_expansion_detector.py` (`2,931 passed, 48 subtests passed`).

## 2026-12-01 · Harden `TREND_EXPANSION_RECLAIM` Impulse, Candle Confirmation & Reference Gate (TASK-213)

Fixed 4 production defects in `TREND_EXPANSION_RECLAIM` observed in live Supabase `active_trades` / `trade_analytics` (`0/3`, `100% SL_HIT`, `-51.95` Spot pts, `-34.40` 1-lot option pts across `#0966`, `#6030`, `#1360`):
- **Missing Directional Displacement Gate**: Morning gap + opening range satisfied `regime_score >= 2` with `directional_displacement = False` on all 3 trades (`09:45–09:48 IST`).
- **Non-Chronological Impulse (`#6030`)**: `_check_reclaim` only checked `impulse_high > impulse_open` without confirming `low_idx < high_idx`, mistaking an opening spike followed by a `-105 pt` selloff for a bullish impulse.
- **Red Breakdown Reclaim (`#1360`)**: `_check_reclaim` checked `candle.close > vwap` without candle body/close-position confirmation, firing `BULLISH` on a `-11.7 pt` red candle (`open=26021.1 -> close=26009.4`, low `25997.15`).
- **Reference Leak**: `_build_signal` did not set `execution_eligible` on `MANUAL_SIGNAL_REFERENCE`, and `SignalDispatcher.dispatch` did not block `signal_mode == "MANUAL_SIGNAL_REFERENCE"` explicitly.

**Decisions & Changes**
- `config_profiles.py`: Added `trend_expansion_reclaim_max_pullback_bars = 8`, `trend_expansion_reclaim_max_t1_pts = 35.0`, and `trend_expansion_execution_eligible = False` to `TuningConfig`.
- `detectors/trend_expansion.py`: Added `_sweep_bars` state and `_reset_sweep()`; updated `_check_reclaim` to require `directional_displacement is True` + net positive window close, enforce chronological `low_idx < high_idx`, expire sweeps after `trend_expansion_reclaim_max_pullback_bars`, enforce green upper-half reclaim close, and cap `target_1` at `min(impulse_high, candle.close + 35.0)`; stamped `execution_eligible` in `_build_signal`.
- `execution/signal_dispatch.py`: Blocked `signal_mode == "MANUAL_SIGNAL_REFERENCE"` alongside `execution_eligible is False` with `NON_EXECUTABLE_SETUP`.
- **Verification**: Added `#6030`, `#1360`, `directional_displacement == False`, sweep expiry, and `SignalDispatcher` `MANUAL_SIGNAL_REFERENCE` regression tests in `tests/unit/test_trend_expansion_detector.py`; full suite `python -m pytest tests/ -q` passed (`2,928 passed, 48 subtests passed`).

## 2026-12-01 · Exhaustion Reversal Polarity, Min Score Gate & Climax SL Fix (TASK-211)

Fixed 3 production defects in `EXHAUSTION_REVERSAL` observed in live Supabase `active_trades` / `trade_analytics` (`0/2`, `100% SL_HIT`, `-14.00` Spot pts):
- **Inverted Direction Logic**: `detectors/exhaustion.py` used `candle.close > candle.open` instead of price extension + rejection wick polarity, emitting `BULLISH` at the day high on Trade `#5645` (`2026-11-25 11:18 IST`, red doji `+148.5` pts above VWAP) and `BEARISH` at the day low on Trade `#9340` (`2026-11-27 09:28 IST`, green doji `-38.1` pts below VWAP).
- **Zero-Score Noise**: `_build_signal` allowed `score = 0/4` and `1/4` emissions without a minimum score gate or shadow `execution_eligible = False` stamp.
- **Tight Climax SL**: `SetupLevels(10.0, 18.0, 40.0)` got wicked out inside `>= 2.5x` volume volatility climaxes.

**Decisions & Changes**
- Widened `_PER_TYPE_LEVELS_DEFAULT["EXHAUSTION_REVERSAL"]` to `SetupLevels(18.0, 24.0, 45.0)` and added `exhaustion_min_extension_pts = 30.0`, `exhaustion_min_wick_ratio = 0.30`, `exhaustion_min_score = 2`, and `exhaustion_execution_eligible = False` to `TuningConfig` in `config_profiles.py` (inherited by `NON_EXPIRY_CONFIG` and `EXPIRY_CONFIG`).
- Updated `ExhaustionDetector` (`detectors/exhaustion.py`) to maintain `close_history` alongside `volume_history` with session-date reset, qualify `BEARISH` only when `(candle.high - anchor) >= 30.0` and `upper_wick / range >= 0.30`, qualify `BULLISH` only when `(anchor - candle.low) >= 30.0` and `lower_wick / range >= 0.30` (using session VWAP or rolling mean close fallback), reject `score < 2`, and stamp `market_context["execution_eligible"]`; updated `AresEngine.tick` (`engine.py`) to honor `exhaustion_execution_eligible`.
- Added `#5645` / `#9340` replay regressions, `SignalDispatcher` skip check, and `AresEngine` eligibility test in `tests/unit/test_exhaustion.py`; updated `tests/unit/test_per_type_levels.py`, `tests/unit/test_config_profiles.py`, and `tests/unit/test_task175_sl_config_obs.py`.

## 2026-12-01 · Tighten `FAILED_BREAKOUT` Gates & Prioritize `OI_WALL_REJECTION` (TASK-212)

Addressed `FAILED_BREAKOUT` live production losses (`0/3`, `100% SL_HIT`, `-20.90` Spot pts) across `#4504`, `#7673`, and `#9516`, plus Priority #1 cannibalization of `OI_WALL_REJECTION`:
- **Config (`config_profiles.py`)**: Updated `_PER_TYPE_LEVELS_DEFAULT["FAILED_BREAKOUT"]` to `SetupLevels(16.0, 22.0, 55.0)`; added `breakout_min_excursion_pts = 3.0`, `breakout_max_counter_vwap_pts = 25.0`, `breakout_earliest_signal_ist = "09:45"`, and `failed_breakout_execution_eligible = False` while keeping `breakout_failure_min_score = 2` (`TASK-184`).
- **Detector (`detectors/breakout.py`)**: Enforced `>= breakout_min_excursion_pts` arming excursion, directional reversal candle body alignment, VWAP counter-trend veto (`<= breakout_max_counter_vwap_pts` when `vwap > 0`), timezone-aware `09:15–09:44 IST` opening chop suppression, and `market_context["execution_eligible"]` stamping.
- **Engine (`engine.py`)**: Promoted `OI_WALL_REJECTION` to Priority #1 ahead of `FAILED_BREAKOUT` (`Priority #2`, evaluated only when `oi_wall_candidate is None`, removing `SUPPRESSED_BY_PRIORITY` starvation).
- **Verification**: `tests/unit/test_task184_medium_breakout.py` passed unchanged; added `#4504`/`#7673`/`#9516` regressions in `tests/unit/test_breakout.py` and updated `tests/unit/test_per_type_levels.py` & `tests/unit/test_engine_oi_wall_entry.py` (`2,915 passed, 48 subtests passed`).

## 2026-12-01 · Production Forensics Fixes: Midday Freeze, Option SL, Opening Chop & Spot `exit_price` (TASK-20261201)

Investigated live production failures across 48 Supabase trades (`ml_collection`, `ares_signals`, `trade_analytics`) and Fly.io (`ares-xzy-gq`) logs on `2026-12-01`:
- **P0 Midday Freeze (`0/48` trades after `13:00 IST`)**: `_sleep_with_tick_exits` tracked `elapsed += step` ignoring callback latency (30x stall amplification) and called `_monitor_completed_atr` even with 0 active/pending trades; `oi_fetcher.get_nearest_expiry()` and `fetch_chain()` lacked `asyncio.wait_for` timeouts; Dhan fetchers shared the default 5-thread executor (`None`) with Supabase writers lacking a 10s PostgREST timeout.
- **P0 Premature `OPTION_PREMIUM` Stop-Outs (`22/31` `SL_HIT` before Spot SL)**: `build_option_bracket` used `+0.5*gamma*dS^2` (tightening SL) without spread/noise/stale-IV allowances and did not reject stale/crossed chain `spot`.
- **P1 Opening Chop, Non-Executable Setups & Strike Lockout**: `09:15–09:44 IST` had `85.7%` `SL_HIT`, `0%`-win setups (`TREND_EXPANSION_*`, `FAILED_BREAKOUT`, `EXHAUSTION_REVERSAL`, `IV_GATED_BREAKOUT`) lacked an explicit `execution_eligible` contract, `consumed_wall_keys` locked strikes all day, and stale walls (`<1.0%` OI change) triggered >45 pts past VWAP.
- **P2 Spot `exit_price` & Deep-ITM Strike**: Stranded/reconciled `OPTION_PREMIUM` `STOPPED_OUT_AT_BE` exits wrote option premium (`85.8`) into Spot `exit_price`; deep-ITM strikes needed strict `signal.trigger_price` distance enforcement.

**Decisions & Changes**
- Isolated Dhan calls (`OIFetcher`, `PriceFetcher`, `options_math.fetch_dhan_capital`) onto `get_dhan_executor()` (`max_workers=4`, `ares-dhan`) in `fetchers/__init__.py`, enforced `ClientOptions(postgrest_client_timeout=10)` and 10s HTTP/1.1 `httpx.Timeout` across `storage.py`, `ml_signal/collector.py`, `quote_service.py` (including fallback client), and `position_manager.py`, bounded `_sleep_with_tick_exits` by `monotonic()` wall-clock elapsed time and guarded `_monitor_completed_atr` on `has_active_or_pending`, wrapped live `oi_fetcher` calls in `asyncio.wait_for(..., timeout=15.0)`, and preserved `type(e).__name__` on empty exception strings (`TimeoutError`).
- Hardened `options_math.py` (`build_option_bracket`, `_select_contract`, `attach_options_sizing`) with `INVALID_BRACKET_STALE_SPOT`, non-gamma-tightened linear-delta + spread + `option_sl_noise_buffer_pts` (`3.0`/`4.5` expiry) + `1.5` stale-IV buffer, `SL_TOO_TIGHT`, and strict ATM distance checks against `signal.trigger_price`.
- Added `09:45 IST` opening warmup gating (`SUPPRESSED_BY_OPENING_FILTER` without consuming OI walls), `execution_eligible` stamping (`OI_WALL_REJECTION`, `TREND_CONTINUATION`), `iv_breakout_enabled = False`, 60-minute `consumed_wall_timestamps` re-arming, and VWAP >45 pt stale-wall rejection across `config_profiles.py`, `engine.py`, `execution/signal_dispatch.py`, and `detectors/oi_wall_entry.py`.
- Fixed `PositionManager._finalize_stranded_option_exit` and `_reconcile_closed_option_rows` to never write option premium into Spot `exit_price`.
- Verified with 15 new regression tests in `tests/unit/test_task20261201_production_forensics.py` and full `pytest tests/ -q` suite.

## 2026-11-27 · Real-Time Option WebSocket Tick Feed (TASK-20261127)

Audited live Trade `#2034` (`signal_id=675`, `NIFTY 25750 PE`, `security_id=47838`, `2026-11-27`):
- ARES's `TickFeed` subscribed only to NIFTY Spot (`IDX_I`, `13`), leaving `option_premium_protection_v2` polling 2s REST `dhan.quote_data()` snapshots that missed sub-2s intrabar wicks (`11:38 IST` `L=₹182.85`, `11:39 IST` `L=₹183.45` below Break-Even `₹183.80`) and stalled when REST quotes froze (`11:52:58 IST`).
- Supabase audit of all 13 `option_premium_protection_v2` post-T1 trades confirmed exact Break-Even (`₹0.00` buffer) yielded highest cumulative P&L (`+211.39 pts`, 5/5 T2 winners kept, 0 killed), so BE stop geometry stayed untouched while real-time WebSocket option streaming closed the 2s blind spot.

**Decisions & Changes**
- Added strict `(exchange_segment, security_id)` demultiplexing (`NSE_FNO`/`2` vs `IDX_I`/`0`), dynamic `sync_option_subscriptions(contracts)` (`subscribe_symbols` / `unsubscribe_symbols`, rollback-on-error retry, and `start()` re-seeding), `O(unread)` reversed drain `get_option_observations_since(..., as_of=...)` with clock-race protection and 5s source-lag parity (`_normalize_option_observed_at`), and `has_fresh_option_ticks(..., as_of=...)` in `fetchers/tick_feed.py`.
- Wired `tick_feed` into `main._monitor_completed_atr` (from `_sleep_with_tick_exits`, `_fetch_candle_with_protection`, and `_monitor_rest_without_candle`) to capture `observed_at` after draining WS ticks, skip redundant REST snapshots when WS is fresh (`3.0s` backup REST threshold on multi-contract / `pending_execution` cycles, `5.0s` validity window for `mark_option_quote_unavailable`), anchor mixed-cycle WS ticks with optional per-quote `freshness_at` in `position_manager.update_option_market_events`, and unsubscribe contracts on closure.
- Synced `directives/TASK-20261127_option-ws-tick-feed.md`, `directives/adr/TASK-20261127_option-ws-tick-feed.md`, `directives/adr/INDEX.md`, and `CHANGELOG.md`; added regressions in `tests/unit/test_tick_feed.py` and `tests/unit/test_option_ws_runtime.py`.

## 2026-11-27 · Spot Candles & live_spot Stall Recovery (TASK-20261127)

Investigated open Trade `#2034` (`signal_id=675`, `NIFTY 25750 PE`, triggered `2026-11-27 11:17 IST`, plus earlier `signal_id=657`):
- `trade_analytics.market_context.candles` froze after 2 bars (`11:17`, `11:18 IST`) and `market_context.live_spot` stayed pinned at `25716.95` while `market_context.option_candles` kept updating through `11:47 IST` (`31` bars) and `T1` hit via `OPTION_PREMIUM` (`dhan_last_trade`) at `11:20:40 IST`.
- Root causes:
  1. `PositionManager._candle_payload` only queried `fetch_spot_range()` for terminal or prior-day trades, reading only in-memory `price_fetcher.watch_candles` for active same-day trades even when `watch_candles` stalled behind `option_candles` or the session clock.
  2. `PositionManager.update_trades` unconditionally overwrote `self._last_spot` even on stale WebSocket fallback checks (`allow_t2_milestone=False` with no timestamps), and `_candle_payload` did not advance `live_spot` from recovered spot bars when `_last_spot_at` was stale.
  3. `TickFeed.is_active` only checked `self._feed is not None`, suppressing `_monitor_rest_without_candle` when the WebSocket stalled; `main.run()` also bypassed `_monitor_rest_without_candle` when `fetch_latest_candle()` raised a non-auth exception.
  4. `PriceFetcher.fetch_spot_range()` performed a single attempt with silent `[]` return on transient failures/429s.

**Decisions & Changes**
- Updated `PositionManager._candle_payload`, `add_trade`, and `update_trades` in `position_manager.py` to detect stale/lagging `watch_candles`, recover via `fetch_spot_range()` (letting API rows overwrite stale/partial cached minutes), compute fresh `live_spot` locally without worker-thread state mutation or future forming-bar timestamps, seed `_last_spot_at` at entry and initial stale ticks, and validate `market_event_time` before updating `_last_spot_at`.
- Added `TickFeed.has_fresh_ticks()` in `fetchers/tick_feed.py` and `main._tick_feed_is_live()` in `main.py`, wiring REST spot fallback (`run_atr_monitor=False` on fetch errors, covering pending orders) on both `candle is None` and `_fetch_candle_with_protection` exceptions when the feed is not live.
- Added a retry and warning log to `PriceFetcher.fetch_spot_range()` in `fetchers/price_fetcher.py`.
- Synced `docs/completed-candle-inputs.md` and added unit regressions in `tests/unit/test_trade_candles.py`, `tests/unit/test_tick_feed.py`, `tests/unit/test_main.py`, and `tests/unit/test_price_fetcher.py`.

## 2026-11-26 · ATM Delta Strike Selection & Invalid Bracket Guardrails (TASK-20261126b)

Investigated Signal `#669` (`display_id=4326`, `OI_WALL_REJECTION BEARISH`, `2026-11-26 12:53 IST`, spot `25890.45`):
- ARES selected deep-ITM `27950 PE` (`2059.55` pts from spot) with stale `pe_ltp = 4864.70`, `pe_ask = 2097.35`, `iv = 291.91%`, and `delta = -0.51458`, resulting in an inverted bracket (`entry_limit = 2097.35`, `option_sl = 4854.95`, `target_1 = 4876.05`) flagged `INVALID_BRACKET_ORDERING`.
- Even after bracket rejection, `attach_options_sizing` overwrote `signal.strike_to_trade = 27950`, and `PositionManager._validated_option_contract` initialized `option_trailing` with `original_option_sl > original_option_entry`.

**Decisions & Changes**
- Added `options_delta_min = 0.45`, `options_delta_max = 0.55`, and `options_max_atm_strikes = 3` (scaled by `strike_interval`) to `TuningConfig` in `config_profiles.py`.
- Updated `options_math._select_contract` (plus `find_optimal_strike` and `build_option_bracket`) to enforce non-crossed bid/ask sanity, limit strike-to-spot distance to `options_max_atm_strikes * strike_interval`, and prioritize `[options_delta_min, options_delta_max]` absolute delta strikes closest to `0.50` (with higher-delta ATM fallback inside the same window).
- Updated `options_math.attach_options_sizing` to avoid overwriting `signal.strike_to_trade` / `signal.option_type` when `options_sizing_status == 'INVALID_DATA'`.
- Hardened `PositionManager._validated_option_contract` to reject `status == 'INVALID_DATA'`, non-capital `rejection_reason`, and inverted `option_sl >= entry_limit`.
- Added regressions in `tests/unit/test_options_math.py` and `tests/unit/test_option_lifecycle_commit_boundary.py`.

## 2026-11-25 · Immediate Closed-Trade Exit Price & Spot P&L Persistence (TASK-20261125b)

Investigated Trade `#9433` (`signal_id=667`, `BEARISH`, `2026-11-25`):
- Exited via `OPTION_PREMIUM` trigger (`dhan_last_trade`, `ATR_SL_HIT`) at `13:30:57 IST` (`detected_at = 13:31:24 IST`). For ~7 minutes after closure (`13:31:24`–`13:37:31 IST`), `active_trades.exit_price`, `active_trades.pnl_points_override`, `trade_analytics.exit_price`, `trade_analytics.pnl_points`, `opt.exit.index_price`, and `ml_collection.trade_pnl` remained `None` until `run_reference_recovery` applied `25727.4` / `+93.325`.
- Root cause: `PositionManager._reference_price_evidence["spot_minutes"]` was never populated from `price_fetcher.watch_candles` during live runs (despite the `13:30:00` candle already being completed at `13:31:24 IST`), non-batch WS observations / REST LTP / chain spots were not forwarded to `record_reference_spot_quote` before option stop evaluation, and `run_reference_recovery` was throttled for 60s when `("EXIT", "T1")` leg keys did not change while competing with `run_option_reference_capture` on `PriceFetcher._reference_request_lock`.

**Decisions & Changes**
- Added `PositionManager.record_reference_spot_candles` and `_append_reference_spot_quote` in `position_manager.py`, wired into `update_option_market_events`, `update_atr_trailing`, and `main._monitor_completed_atr` so completed provenance-bearing 1m spot bars are immediately available for exit settlement.
- Added `main._latest_feed_observation` and `main._record_reference_spot_quote` so non-batch WS observations (`_sleep_with_tick_exits`), REST LTP (`_monitor_rest_without_candle`), and chain fallback spots reach `PositionManager`'s quote evidence before exit checks run.
- Updated `execution/reference_recovery.py::run_reference_recovery` to fulfill spot minutes from local `fetcher.watch_candles` without unnecessary Dhan API calls and sync committed corrections back into `manager.active_trades`.
- Updated `main._schedule_reference_recovery` (reusing `missing_reference_legs`) to wake immediately on newly completed `watch_candles` bars and retry incomplete closed trades inside a bounded 65s fast-retry window (5s cooldown, then 60s) ahead of `run_option_reference_capture`.
- Verified: 6 new regressions in `tests/unit/test_immediate_closed_trade_exit_pnl.py`, full suite `2,786 passed` (48 subtests), `system_one` 100.00% coverage (`442 passed`), `ruff`/`mypy` clean.

## 2026-11-25 · Option ATR Seed & Contiguity Recovery Across Prior-Session Illiquid Gaps (TASK-20261125)

Investigated live Trade `#667` (`#9433`, `25950 PE`, `security_id=47894`, `expiry=2026-12-01`, entered `12:28 IST` at `237.30`, T1 `250.55` hit `12:30:15 IST`):
- Despite the `12:30–12:35` completed 5m candle producing Formula 1 `raw_line = 242.61` (`> 237.30` break-even), ARES kept `locked_option_sl = 237.30` (`BREAK_EVEN_COST`), `atr_eligible = False`, `raw_line = None`, and `monitoring_status = "UNAVAILABLE"` (`OPTION_HISTORY`).
- Root cause: `register_trade` requests 10 days of candles (`2026-11-15..2026-11-25`). Dhan returned 439 bars starting `2026-11-16 12:10` with 4 illiquid session-open gaps between `2026-11-16` and `2026-11-20 09:20` (and 193+ fully contiguous bars from `2026-11-20 09:20` through `2026-11-25`). `contiguous_option_candles` broke at the oldest gap (`2026-11-16 15:40`), and `_prepare_option_history` pinned `indicator_seed_start = "2026-11-16T12:10:00+05:30"`, discarding all `2026-11-25` bars on every poll.
- Secondary effect: `PriceFetcher.fetch_option_candles` skipped caching whenever `len(contiguous_option_candles(bars)) != len(bars)`, causing uncached Dhan refetches every 2-second tick cycle.

**Decisions & Changes**
- Extracted `contiguous_option_segments` in `options_candles.py` (reused by `contiguous_option_candles`) to partition sorted option candles in one pass without duplicating session-boundary checks.
- Added `_select_option_seed_segment` in `position_manager.py` and updated `_prepare_option_history` so initial seeding and stale pre-trade seed recovery select the contiguous segment covering the trade's timeline (`last_processed_option_bar_end` / `last_valid_option_bar_end` or `entry_timestamp` / `activated_at` / `t1_at`), while preserving strict blocking for post-entry, pre-`09:20` opening, post-watermark, and truncated-prefix gaps.
- Updated `PriceFetcher.fetch_option_candles` in `fetchers/price_fetcher.py` to cache once the active session (`expected_end.date()`) opens at `09:15` and is contiguous with the immediately preceding session (when present) through `expected_end`, while keeping opening/prior-close/intraday gaps uncached.
- Verified with unit tests in `tests/unit/test_option_indicator_seed.py` and `tests/unit/test_option_runtime_ingestion.py`, plus read-only simulation against Trade `#667`'s live snapshot and Dhan feed.

## 2026-11-20 · Option ATR Trailing Session Reset & Rolling Window Isolation (TASK-20261120)

Investigated live Trade #1640 (2026-11-20 09:40:31 IST, 25450 CE):
- When spot index reached T1 (`25476.75`) at 09:43:06 IST, `PositionManager._seed_option_stop` locked the option trailing stop to **153.6834** based on the 09:35–09:40 completed option bar.
- At 09:43:07 IST, live option price was 129.70, triggering an immediate false `ATR_SL_HIT` exit at 129.70.
- Spot subsequently rallied to 25530.15 and 25450 CE rallied to **168.60** (past T2 of 154.70). Trade #1640 was prematurely stopped out.
- With the engine empty, subsequent setups fired (#8050 at 10:04, #5312 at 10:06, #9963 at 10:11) and repeatedly stopped out.

**Decisions & Changes**
- Identified that `calculate_option_atr_bars` in `atr_trailing.py` computes `raw_line = max(trail_window)` where `trail_window` had `maxlen=10` (50 minutes) and `reset_on_session=False`.
- The first 9 bars of today's session (09:15–10:00 IST) retained yesterday afternoon's (Nov 19 15:30 IST) 153.68 peak trailing line, contaminating today's intraday stop loss.
- Changed default `reset_on_session: bool = True` in `calculate_option_atr_bars` and explicitly passed `reset_on_session=True` from `position_manager.py::_prepare_option_history`.
- When crossing session boundaries (`curr_date != prev_date`), `ranges`, `trail_window`, `high_window`, `prev_close`, and `atr` reset so prior-day pricing never leaks into today's intraday stops.
- Carried trades maintain their locked stop via `ratchet_option_stop` upward-only ratchet rule.
- Added regression test `test_calculate_option_atr_bars_resets_on_session_boundary` in `tests/unit/test_options_atr_trailing.py`. All 2,741 unit tests pass.

## 2026-11-12 11:52 · Supabase Pre-Today Backup & Clean-Slate Purge (TASK-20261112)

Exported all historical ARES Supabase records (`< 2026-11-12 00:00 IST`) and today's (`2026-11-12 IST`) snapshot locally, verified 100% row-count parity, and purged pre-today (`< 2026-11-12T00:00:00+05:30`) rows across all 8 ARES event/log tables so only today's post-update data remains in Supabase for clean analysis without mixed legacy values.

**Decisions**
- Backed up both pre-today (`<= 2026-11-11 IST`) and today's (`2026-11-12 IST`) datasets to `reports/backups/2026-11-12/` (`ares_backup_pre_2026-11-12.xlsx`, `ares_backup_today_2026-11-12.xlsx`, plus lossless CSVs for `ml_collection` and `trade_analytics.market_context` exceeding Excel's 32,767-char cell limit), and archived/indexed the lossless CSVs in Obsidian (`Projects/Ares/Backups/Supabase Backups Index.md`).
- Deleted pre-today rows strictly by primary-key batch in FK-safe order (`llm_prediction_jobs` -> `llm_predictions` -> `oi_watch_predictions` -> `ml_predictions` -> `active_trades` -> `trade_analytics` -> `ml_collection` -> `ares_signals`, respecting `fk_ml_collection_signal_uuid`).
- Left operational state/keys (`llm_consumer_state`, `oi_watch_producer_state`, `latest_quotes`, `api_keys`), shared apps (`gb_*`, Kronos, Phantom, Sniper, Order Flow), and all `2026-11-12` records (`#1627` + live `ml_collection`) untouched.
- Added `reports/backups/` to `.gitignore` and documented full rationale, counts, and locations in `docs/TASK-20261112_supabase-backup-and-reset.md`, `README.md`, and `CHANGELOG.md`.

## 2026-11-11 · Live Option Price Capture on T1/T2, 1-Lot Zero-Budget PnL & Persistence Hardening (TASK-20261111)

Investigated live trade `#3574` (`25400 CE`, `security_id=45406`) and trade `#7258` (`25450 CE`, `security_id=45408`):
- For `#3574`, when spot hit `T1` (`25390.15`) at `11:16:29.311 IST`, `last_option_quote` held `237.50` (`dhan_last_trade`, `11:16:29+05:30`), yet `accounting.legs.T1.option_price` stayed `None`, `alerts.py` fell back to synthetic `options_sizing.target_1` (`243.10`), background recovery later froze `completed_1m_close` (`239.00`), and `Estimated Trade PnL` was omitted for `lots=0`.
- For `#7258`, an unretried Supabase/HTTP/2 transport error triggered `Database persistence failure. Memory state active; unconfirmed in database.` while `_flush_option_trade` swallowed exception details (`position_manager.py` also lacked a module `logger`), and `[httpx]` `INFO` logs flooded `system_one.consumer`.

**Decisions & Changes**
- Added `PositionManager.record_reference_option_quote` (`[-200:]` per `security_id`) fed by validated post-entry quotes in `update_option_market_events` before timeline replay.
- Widened live option quote capture matching to `±10s` in `_enrich_reference_trade` (`option_target_evidence(..., max_delta_seconds=10)` plus `last_option_quote`) and `execution/reference_recovery.py` (`<= 10s`), while preserving `max_delta_seconds=5` default on `option_target_evidence`.
- Stopped versioned `T1_HIT` / `T2_HIT` / `T2_REACHED` alerts from falling back to projected `options_sizing.target_1` / `target_2`; added 30s `last_option_quote` `(stale quote)` fallback (`_stale_quote_option_price`), else `unavailable`.
- Computed `Estimated Trade PnL` on `1 lot` when suggested/final `lots == 0` (`(1-lot reference accounting; 0 lots suggested)`) and scaled by `lots` when `> 0`.
- Corrected closed `#3574` (`4fd271bf-ce10-5fa3-84d1-d116edefcbc4`) in Supabase `trade_analytics` (`legs.T1`: `237.5` `dhan_last_trade`, `option_booked_points=2.675`, `option_total_points=2.225`, `option_pnl_points=2.225`).
- Hardened Supabase PostgREST persistence across `storage.py`, `position_manager.py`, and `system_one/consumer.py`: disabled HTTP/2 (`http2=False`, `httpx.Timeout(30.0, connect=10.0)`) on all live `SyncSupabaseClient` instances (including `PositionManager.supabase`, `load_dhan_credentials_from_supabase`, and `system_one/consumer.py::_create_supabase_client` without cross-importing `storage.py`), extracted shared `execute_with_retry` with `threading.RLock` serialization (released during `0.15s * (attempt + 1)` backoff) covering option lifecycle/reference RPCs, `apply_option_reference_weekly_backfill`, `AnalyticsLogger.log_exit`, `PositionManager._persist_trade_context`, `PositionManager.sync_execution`, and `PositionManager._record_trade_update` (while keeping concurrent `create_trade_entry_*` RPCs unlocked over HTTP/1.1 under `_persist_trade_entry`'s outer 3-attempt loop), and failing non-transient errors immediately.
- Added missing `logger` in `position_manager.py`, logged `_flush_option_trade` persistence/conflict-reload warnings, and raised `httpx`/`httpcore` loggers to `WARNING` in `system_one/consumer.py`.
- Normalized `alerts.py::_parse_alert_timestamp` (shared with `_format_wall_event_time`) for Python 3.10 variable fractional digits / `+00` offsets, added `None`-safe `legs` lookups, and disclosed `1-lot reference accounting; 0 lots suggested` in the legacy `STOPPED_OUT_AT_BE` branch.

## 2026-11-03 · Tuesday Expiry Profile Sensitivity Tuning (TASK-20261103)

Applied the approved 16-value expiry-only configuration bundle in `config_profiles.py`. The non-expiry profile, expiry candle-body ratio, persistence count, and per-setup SL/T1/T2 remain unchanged. Existing detector and level-fetcher code consumes these settings; no detector logic changed.

**Configuration**
- OI wall: minimum OI 10,000,000 → 6,000,000; minimum cycle growth 15% → 5.0% (calibrated from 2.5% to filter out fragile borderline watch alerts observed at 14:21 IST); approach/test/excursion/retest distances 50/10/10/10 → 60/15/15/15 points.
- Failed breakout: writer-growth 15% → 5%; IV-fall threshold −5.0 → −3.0; weak-volume ratio 0.70 → 0.75.
- Exhaustion: volume multiplier 3.5 → 2.5; IV score threshold 6.0 → 3.5; body ratio stays 0.30.
- Trend continuation: minimum score 3 → 2; resumption-volume ratio 1.3 → 1.2; max pullback 6 → 8 candles. The expiry profile already runs continuation live after TASK-180; this change does not flip its enable switch.
- Level scan 300 → 400 points; signal cooldown 20 → 15 minutes.

**Dhan/Supabase evidence available before this change**
- Dhan's 2026-11-03 minute replay covered approximately 09:16–12:05 IST: 168 index minutes, 167 option-chain minutes, ATM−2 through ATM+2, 10/10 option-history requests successful, no duplicate OI conflicts. The replay ran `OIWallDetector` and `OIWallEntryFilter`; it did not run the complete ARES engine, other detectors, risk/reward/priority/cooldown gates, or trade P&L.
- Current expiry OI settings (10M, 15%, original distances): 3 wall-active minutes, 2 candidate episodes, 0 qualified entries. 5% alone (10M floor, original distances): 18 minutes, 7 episodes, 0 qualified entries.
- Proposed OI settings with the 10M floor and 2.5% growth: 48 wall-active minutes, 26 episodes, 1 qualified entry at 09:23 (CE 23600; OI 19,144,320; 3.164% growth). Adding the proposed distances produced 2 qualified entries: CE 23600 at 09:23 and PE 23600 at 09:31 (OI 20,851,675; 5.020% growth).
- The full OI subset with the 6M floor produced the same two qualified entries as retaining 10M. Thus, lowering the OI floor added candidate episodes in this sample but no additional qualified entry. Today's stored p85 OI was about 3.88M CE and 9.93M PE; 6M is not p85 for both sides.
- Dhan candle replay found 0 raw exhaustion candidates under both 3.5× and 2.5× volume with the unchanged 0.30 body ratio through the same partial session. Supabase held 156 snapshots through 12:04:49 IST with no generated signal under the then-active configuration.
- Recorded Tuesday analytics contained 32 rows totaling −49 spot points (Exhaustion −68, Failed Breakout −16, Trend Continuation +35). Continuation's +35 came from 11 rows, only 2 positive. These descriptive stored outcomes are not a counterfactual replay of this 16-setting bundle or broker-fill P&L.

**Limits**
- This is a configuration sensitivity trial, not evidence of improved net P&L or win rate. Only the OI-wall subset and exhaustion volume/body gate were replayed on one partial Tuesday.
- The OI-wall replay sampled ATM±2. It does not validate the 400-point outer level scan or the breakout/continuation effects of additional levels.
- Qualified OI-wall states are not guaranteed emitted signals: ARES still applies breakout priority, cooldown, and the R:R gate.
- TASK-177 originally proposed expiry continuation disabled; TASK-180 later explicitly enabled it. Current `EXPIRY_CONFIG` inherits `continuation_enabled=True`; this tuning changes continuation score inputs only.

**Validation**: Focused profile tests: 18 passed. Full repository test suite: 2122 passed (fixed legacy assertion in `test_task174_oi_scoring.py` expecting pre-tuned 15.0% writer growth). System One 100% coverage suite: 398 passed. `git diff --check` — clean.

**CI follow-up (2026-11-03)**: PR CI exposed one obsolete TASK-174 test expectation (`breakout_writers_active_min_pct` expiry value 15.0); updated it to 5.0 and added detector-path tests for 4% and 5% expiry OI growth. Local full suite: **2,124 passed, 45 subtests passed** (Python 3.14.6). `config_profiles.py`: **100% line and branch coverage** (79 statements, 0 missed; 8 branches, 0 partial). GitHub Actions run **#550 passed** on `2cbe809` (Python 3.10): **2,124 passed, 45 subtests passed**; System One coverage **100%** (888 statements, 266 branches); PostgreSQL lifecycle integration checks passed.

## 2026-10-17 00:50 · CI Deploy Pipeline Transient Gateway Failure Fix (TASK-63030447fb93)

Fixed GitHub Actions deploy workflow failure triggered after merging PR #136 (`428a9d5f074515b760757295880a73880c451a1d`).
Fly.io deployment failed with `Error: failed to create release (status 502): Bad gateway for registry: registry.fly.io`.

**Decisions**
- Expanded the transient retry filter in `.github/workflows/deploy.yml` from matching only `error rendering push status stream` to a regex matching transient HTTP 5xx responses, Fly registry timeouts, release creation gateway errors, stream drops, and connection resets (`error rendering push status stream|bad gateway|failed to create release|registry\.fly\.io|status 50[0-9]|connection reset|deadline exceeded|timed? ?out|broken pipe|EOF`).
- Non-transient deployment and image build failures continue to fail immediately without redundant retries.
- Re-ran the failed deployment job (`117148457067` / run `38952574786`) on `main`, verifying that Fly service recovered and the production deployment completed successfully.

---

## 2026-10-16 23:45 · PR #136 Greeks-Based Option Brackets & Paper Execution (MANM-176)

PR [#136](https://github.com/Manmade-Anyme/ARES/pull/136) merged into `main` as `428a9d5f074515b760757295880a73880c451a1d` by Shantanu Dubey.
Upgraded the options calculation engine, contract selection, execution bracket model, and position recovery layer to eliminate linear delta distortion, OTM strike bias, negative account lot inversion, and false stop-outs from option wicks. Established the formal [[Trading Methodology/ARES Options & Greeks Methodology/ARES Options Methodology Index|ARES Options & Greeks Methodology]] suite in the Obsidian vault.

**Decisions (ADR-176)**
- **Expiry Selection**: Retained Current Week Expiry based on live Dhan API liquidity audit (21.2M vs 5.1M open interest, tight 0.05 bid-ask spread, +66.7% higher Gamma). Neutralized theta decay structurally via underlying synthetic stops.
- **ATM Strike Selection**: Replaced ascending delta sort (OTM 0.45 trap) with ATM bias selection: $|\Delta| \ge 0.45$, minimizing $||\Delta| - 0.50|$. Guarantees maximum liquidity and intrinsic stability.
- **2nd-Order Taylor Expansion**: Replaced linear delta projection with non-linear derivative pricing: $\Delta P = \Delta \cdot \Delta S + \frac{1}{2}\Gamma(\Delta S)^2$, capturing +9.4% to +15% gamma acceleration on winning trades.
- **Conservative Risk Loss Floor**: Enforced $\text{RiskLossPts} = \max(P_0 - P(S_{SL}),\ |\Delta| \cdot |S_0 - S_{SL}|)$ to prevent over-sizing based on theoretical curvature.
- **Dual-Layer Stop-Loss Architecture**:
  - *Layer 1 (Synthetic Spot Stop)*: Engine monitors NIFTY Spot ticks in real time and exits strictly when spot touches `signal.stop_loss`. Zero false shakeouts from intraday theta decay or IV compression.
  - *Layer 2 (Catastrophic Broker Hard Stop)*: Emergency exchange OCO stop placed upfront at wide buffer ($1.5\times - 2.0\times$).
- **No Time Stops**: Preserved [[Projects/Ares/TASK-108 Remove Automatic Time-Stop|TASK-108]] invariant.
- **Capital & Sizing Invariants**: Enforced non-negative capital verification ($C > 0$) and clamped lot allocations, eliminating historical negative lot allocation (`-1 lot`) on debit balances.
- **Exchange Tick Rounding & Monotonic Ordering**: Snapped all levels to ₹0.05 NSE option ticks with guaranteed ordering $0.05 \le \text{SL} < \text{Entry} < T1 < T2$.
- **Carried Trade Context**: Restored persisted option sizing and execution context from `trade_analytics` when loading active trades on restart.
- **Dynamic Trailing Roadmap**: Documented the 5-minute Dynamic ATR Trailing Stop with High-Water Mark (HWM) Ratchet Invariant in `TODO.md` and [[Trading Methodology/ARES Options & Greeks Methodology/Dynamic ATR Trailing Stop & High-Water Mark Invariant|Dynamic ATR Trailing Stop Methodology]] as non-normative roadmap for subsequent implementation.

**Verification**
- Full test suite: 1,465 passed + 45 subtests (`python -m pytest tests/ -q --import-mode=importlib`).
- Focused execution modules: 218 passed, **100% strict statement and branch coverage** across `options_math.py`, `execution/order_manager.py`, and `execution/signal_dispatch.py`.
- System One coverage gate: 398 passed + 35 subtests, 100% statement and branch coverage.
- Python compilation, ADR/docs mirror verification, and Dhan SDK signature checks passed cleanly.

[[ADR-176_options-entry-exit-sl-greeks-limit-orders]] [[Trading Methodology/ARES Options & Greeks Methodology/ARES Options Methodology Index|ARES Options Methodology Index]] [[Trading Methodology/ARES Options & Greeks Methodology/Options Greeks Calculation & Bracket Execution|Options Greeks Calculation & Bracket Execution]] [[Trading Methodology/ARES Options & Greeks Methodology/Dynamic ATR Trailing Stop & High-Water Mark Invariant|Dynamic ATR Trailing Stop]] [[MANM-176-log]]

---

## 2026-10-15 11:52 · TASK-258 TypeSafe SDK 0.7.5 Upgrade & Jev Model Compatibility Assessment

PR [#137](https://github.com/Manmade-Anyme/ARES/pull/137) merged into `main` as `57292778b6fd24076116932384c228c1fc2fc0ad` by Shantanu Dubey.
Upgraded the `typesafe-sdk` client dependency to `>=0.7.5,<0.8.0` and performed runtime and architectural compatibility evaluation for Jev models.

**Decisions (ADR-258)**
- Constrained `typesafe-sdk>=0.7.5,<0.8.0` in `requirements.txt` to capture connection pooling optimizations (v0.7.3), non-finite numeric serialization fixes (v0.7.4), and `zstd` payload compression (v0.7.5).
- Retained `DEFAULT_MODEL = os.environ.get("TYPESAFE_MODEL", "jev-1.13.0")` in `system_one/jev.py` to prevent calibration drift across production probability thresholds (`t1_hit_prob`, `t2_hit_prob`, `sl_hit_prob`) while allowing dynamic runtime model evaluation via environment variable.

**Verification**
- 404 tests passed cleanly with 100% statement and branch coverage on `system_one`.
- All TypeSafe client primitive types (`Choice`, `Score`, `Noul`, `RetryPolicy`, `TypeSafeClient`) verified backward compatible.
- Mainline test suite completed in 2m26s and production deployment succeeded in 2m58s in GitHub Actions deploy workflow (run `38691980732`).

[[ADR-258_update-jev-to-latest-version]] [[Jev Forward Predictions]] [[Configuration]]

---

## 2026-10-09 · Jev in the first OI-wall retest-ready observation (TASK-211)

Implemented the requested one-field assessment in the existing watch message:
probability of finishing beyond a configurable directional closing threshold,
current trend outlook, grounded supporting facts and a frozen assessment time.
Confirmed-trade T1/SL/T2 Jev inference remains unchanged. Watch forecasts use
separate typed questions and service-role-only persistence, with no synthetic
trade records or changes to entry, stops, targets or sizing.

Pulled current main into an isolated feature worktree before continuing,
including the existing timestamp compatibility and scheduled single-Machine
Jev launcher. Original workspace changes remain untouched. Four new settings
live in `OI_WATCH_JEV_CONFIG` in `config_profiles.py`, shared by app and worker;
environment variables contain credentials only, per the user's correction.

Review corrected snapshot-error fallback, stale completed-history handling,
actual filter interaction/excursion capture, availability timestamps, and
in-flight supersession. Refreshed historical OHLC uses the same Dhan response
already fetched; previously partial sampled bars never become finalized solely
through elapsed time. The notification path uses bounded persistence/transport
fences before confirmed signals and closes any subsequently accepted late watch.

PR review identified a startup race: watch workers could poll prior-run watches
before application recovery. The launcher supplies one runtime producer UUID
to both processes, and each watch loop completes recovery before polling.
Consumer-only restart preserves current watches. Missing metadata or recovery
failure leaves confirmed-trade Jev running; the application retains direct watch
alerts with an unavailable assessment when shared metadata is invalid.

A second review found that late writes from an old run could arrive after cleanup.
The launcher now also freezes a UTC start time. The pending migration adds locked
active-producer state: recovery advances only for a newer run, while enqueue,
inference and base-delivery claims require current ownership. Prior-run cancellation
and archival remain available. No new `.env` tuning or production database writes
were introduced; these corrections update the same pending feature migration.

Database fencing passed [CI run 37914870172](https://github.com/Manmade-Anyme/ARES/actions/runs/37914870172),
including 11 native PostgreSQL concurrency checks. A further review identified
that consumer exit could leave the running application's durable watches without
a delivery worker. The existing launcher monitor now replaces an exited consumer
using unchanged run metadata; application shutdown cleans up the replacement.

Another review found that final RESOLVE/CANCEL could remain queued after the signal
delivery helper returned. That helper now fences the existing watch's final write
for up to five seconds after acknowledging delivery. Failure logs degraded
lifecycle persistence while preserving the signal outcome; no watch adds no wait.
This narrows the restart window but cannot make Discord acceptance and database
persistence atomic against hard crashes or database failure.

Validation and rollout status are recorded in the TASK-211 debug/QA reports.
Production activation requires the reviewed migration and deployment after PR
review; no test messages or migration were sent to the live services.

## 2026-10-05 · Jev timestamp compatibility (TASK-210)

Signals #6123 (Trend Continuation, 14:08:50 IST) and #0264 (Exhaustion,
13:57:44 IST) had no Jev prediction or follow-up. Both jobs recorded UNKNOWN,
alert NONE, and an invalid ISO timestamp error before inference. PostgreSQL
returned four- and five-digit fractional seconds that Python 3.10.22's
`datetime.fromisoformat` rejected.

Use the already installed `dateutil.parser.isoparse` for both invocation
window timestamps. Database ownership, freshness and conservative monotonic
budget checks remain unchanged; no dependency or retry was added.

The public-path regression was executed in a separate Python 3.10.22 process
with mocked database and SDK transports: baseline 19 failing subcases, fixed
zero failures/errors across three methods and 35 subcases. Local Jev validation:
232 tests plus 35 subcases passed; 100% statement and branch coverage. Full-suite
validation is recorded in the accompanying QA report.

Status: prepared on `feature/TASK-210-jev-timestamp-compat`; production awaits
human merge and CI deployment. No running-worker code changes, restarts, database
mutations or Discord posts occurred during diagnosis. Expired UNKNOWN jobs
remain unreplayed; the deployed fix applies to fresh eligible signals.

## 2026-10-04 · Single Fly Machine lifecycle for Jev (TASK-210)

Changed the Fly runtime shape from two process groups (`app` plus always-on
`jev`) to one scheduled 1 GB `app` Machine. The app process now runs
`scripts/run_app_with_jev.sh`, which starts `python main.py` and
`python -m system_one.consumer` together, then stops Jev when `main.py` exits at
market close or when Fly stops the Machine.

This keeps Jev on the same weekday cron lifecycle as ARES. No separate Jev cron
is required, and the old stopped Jev Machines are no longer part of the desired
deployment contract.

## 2026-10-03 · Fly Singapore rollout succeeded; Jev startup prerequisite missing (MANM-219)

Migrated the deployment configuration by updating the primary region in `fly.toml` from Mumbai (`bom`) to Singapore (`sin`). The Mumbai region has been deprecated by Fly.io and no longer accepts new resources, which caused the CI deployment job to fail. Updated references in `DEPLOYMENT.md` and added a changelog entry in `CHANGELOG.md`.

PR #124 merged the region configuration change, but this does not establish a
successful rollout. Main workflow [37121217919](https://github.com/Manmade-Anyme/ARES/actions/runs/37121217919)
cancelled its Test step after 14m51s and skipped Fly deployment.

The follow-up diagnosis reproduced an after-hours hang in
`test_run_catches_general_exception`: mocking sleep while retaining the real
market-session clock kept the worker in its waiting loop. Pinning the session
predicate let the existing polling-error path complete. The repair isolates
the delivery thread and uses a bounded sleep sequence, asserting two polling
attempts and one sleep after a general exception. Production worker behavior
and Fly configuration are unchanged by this test repair.

Evidence: the cancelled job's annotations establish that tests blocked the
deployment; raw test logs were unavailable during this diagnosis. Local
reproduction established the clock-dependent test hang. A separate run on the
existing non-main region-fix branch, `37121740658`, passed its checks but skipped
deployment because the deployment workflow requires `main`.

Validation: the full Python 3.10 suite passed 1,082 tests and 10 subtests in
62.87s (five warnings). The separate Jev coverage gate passed 226 tests with
100% line and branch coverage. Independent clock checks passed before opening,
during trading, and after closing on a weekend; forcing a closed session into
the test failed promptly instead of hanging. A Python 3.10-slim image built
using locally downloaded wheels, and worker/trading imports and model loading
passed with network access disabled and dummy credentials.

After merging the test repair, main run `37131943959` passed 1,082 tests and 10
subtests plus the 226-test Jev coverage gate at 100%, then deployed image
`deployment-01M414TPJSP5MXXFT5VW7YTVKH`. Region-check run `37132294024` confirmed
all three Machines in Singapore.

The follow-up read-only startup diagnostic workflow passed QA/review and its
collection run `37132792338` succeeded. Primary Jev Machine `84e4d2b2253108`
repeatedly exited with code 1, without OOM or a requested stop; standby
`28636e2f431238` was stopped as expected. Safe log classification identified
`SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY must be set`. Fly secret metadata
showed `SUPABASE_URL`, `SUPABASE_KEY`, Discord and TypeSafe names present, but no
`SUPABASE_SERVICE_ROLE_KEY`.

Runtime remediation awaits the backend service-role key in Fly's secure secret
settings; an anon key cannot substitute for it. No secret values were printed
or added to documentation. Worker health and database migration readiness
remain unverified because startup failed before database initialization. Repeat
the read-only workflow after configuring the key; start the intended Jev Machine
once if it remains stopped, preserving the trading Machine's existing schedule.

## 2026-09-29 · MANM-156 Final Refit and Report Failure Regression Coverage

Validated the exact Stage 1 subset bounded by the trade holdout before fitting,
and refreshed the reserved Stage 2 frame after cross-fitted probabilities are
assigned. Shared the resolution purge and embargo filter across final and
cross-fitting boundaries. Versioned SHAP outputs are invalidated before each
training attempt and cleared on report exceptions, including partial writes.
CLI regression tests cover real XGBoost fitting, bundle persistence, holdout
explanations, missing/stale transfer inputs, degenerate bounded subsets, and
both plots' import/render/save failure paths.

Validation: `PYTHONPATH=. pytest -q --import-mode=importlib` passed 779 tests
and 10 subtests. Importlib mode avoids the local `tests.unit` collection conflict.

Follow-up: CLI stability audits now include both the retained training rows and
the current holdout. Real-XGBoost regression cases verify that a holdout-only
shift is detected, stationary data stays stable, and split metadata is preserved.

## 2026-09-12 · Enable SHAP Package Support, Native TreeSHAP Fallback, and Drift Stability Auditing (MANM-156)

Architected resilient multi-tier SHAP explainability, raw-margin additivity validation, and rolling-window feature drift stability auditing.

**Problem**
- In audit/evaluation environments lacking the Python `shap` package, `train_offline.py` caught `ModuleNotFoundError` (`if exc.name == "shap": return`) and returned early, failing to invoke the native XGBoost TreeSHAP fallback.
- Training degraded to global split gain, losing sample-level local attribution, directional sign (positive vs. negative contribution), and raw-margin additivity.
- No beeswarm distribution plots, rolling-window drift detection, or comprehensive metadata capture were present.

**Architecture & Decisions (ADR-156)**
- Dependency isolation: added `shap>=0.47.0,<0.50.0` and `matplotlib>=3.7.0,<4.0.0` to root `requirements.txt` and `ml_signal/requirements.txt`. Live serving path remains strictly decoupled from `shap`.
- Multi-tier resilient explanation: Tier 1 (`shap_tree_explainer`) normalizes diverse output shapes to `(N, M)`; Tier 2 (`xgboost_pred_contribs`) automatically handles `ModuleNotFoundError` or explainer failures via native XGBoost `pred_contribs=True`; Tier 3 non-fatal failure guard.
- Raw-margin log-odds additivity: validated via `np.allclose(contributions[:, :-1].sum(axis=1) + contributions[:, -1], raw_margin)`.
- Multi-plot suite: summary bar chart (`{version}_shap_summary.png`) and directional beeswarm plot (`{version}_shap_beeswarm.png`) with pure Matplotlib scatter/jitter fallback for environments without `shap`.
- Feature drift audit: `audit_shap_stability(...)` computes rank correlation ($\rho_s$), top-5 turnover, and attribution drift across rolling windows with graceful sparse data handling.
- Pipeline CLI integration: the active market-only or trade-outcome training path reserves a purged chronological evaluation tail before fitting the persisted model, then publishes a SHAP report for that exact model/tail pair and merges SHAP metadata into the canonical `task183_offline_metrics.json` output. Final refits apply the existing resolution-time purge and the configured pre-test embargo (15 minutes for Stage 1, 30 minutes for Stage 2). Rejected or skipped SHAP generation removes the versioned report and both plots so stale explanations are never published.
- Implementation tasks assigned to Code Generator Agent via ADR-156.
## 2026-09-28 · MANM-155 Trade Identity Preservation

Preserved trade and snapshot identifiers as non-feature metadata through flattening. Trade-outcome deduplication now chooses `trade_id` with a per-row `snapshot_uuid` fallback, so mixed historical frames retain distinct executions instead of grouping missing trade identifiers together.

---

## 2026-09-28 · MANM-155 Trade-Outcome Exit Metadata Application

Updated `TradeOutcomePipeline.prepare_dataset()` to merge trade metadata supplied by canonical `trade_id` before flattening. Entry timestamps, exit timestamps, and anomaly-exclusion flags now reach outcome-frame construction, preventing valid raw `ml_collection` rows from being dropped solely because their timing fields are provided separately, while preserving the caller-owned rows unchanged.

---

## 2026-09-28 · MANM-155 Fold-Count CLI Guard

Added argument-level validation that requires at least four walk-forward folds, matching the production promotion gate. Invalid zero, negative, and sub-minimum values now fail before database access or model training.

---

## 2026-09-28 · MANM-155 Empty Stage 1 Refit Guard

Added a final-refit preflight check for hybrid candidates with no resolved market-movement labels. Validation may continue with its neutral transfer fallback, but promotion now fails closed with an actionable reason and skips final hybrid fitting so the metrics summary and rejection audit are still produced.

---

## 2026-09-28 · MANM-155 Auditable Fold Metrics

Preserved the complete chronological fold breakdown in walk-forward validation reports. Each market-movement and trade-outcome fold now records its train/test time bounds, post-purge sample counts, binary class counts and positive rates, degeneracy reason, AUC, and Brier score in a JSON-safe schema. Aggregate evaluation uses the same finite-metric predicate for AUC and weighted Brier calculations, and the promotion gate explicitly rejects missing or non-finite metrics.

---

## 2026-09-25 · MANM-155 PR Review Architectural Reconciliations

Addressed automated and peer code review feedback on [ADR-155](directives/adr/TASK-155_ml-training-refactor.md) for decoupled ML pipelines, purged walk-forward cross-validation, and promotion gating.

**Reconciliations & Decisions**
- **Nonzero Enforced Pre-Test Embargo Intervals**: Configured `WalkForwardPurgedCV` with a nonzero default `embargo_window = pd.Timedelta(minutes=15)` and explicit pipeline overrides (`config.market_movement_embargo_minutes = 15`, `config.trade_outcome_embargo_minutes = 30`). In expanding walk-forward folds, the embargo buffer is applied directly at the test boundary to exclude candidate training rows in `[test_start - embargo_window, test_start)` (as well as post-test rows in rolling slices), ensuring training features do not leak autoregressive serial correlation into evaluated test metrics used for model promotion.
- **Market-Only Scope for Stage 1 (Zero Inference Mismatch)**: Excluded `detector_scores` from `MarketMovementPipeline` input columns. Stage 1 is trained strictly on continuous market dynamics (`candle_features`, `volume_features`, `iv_features`, `oi_features`, `greek_features`, `structure_features`, `meta_features`), ensuring `stage1_feature_names` is 100% covered by `build_feature_vector()` at live serving time with zero missing or NaN detector columns.
- **Fold-Local Structural Feature Selection**: Strictly prohibited selecting Stage 2 structural features using full-dataset SHAP importance across walk-forward folds. Inside each fold $k$, features are selected from fold $k$'s pre-test Stage 1 model SHAP gain (or fixed *a priori* to canonical structural metrics), eliminating cross-boundary feature selection leakage.
- **Early Stopping Prohibition on Outer Test Partitions**: Strictly prohibited passing outer test sets to `model.fit()` as `eval_set` during walk-forward cross-validation. Outer folds must either disable early stopping (`early_stopping_rounds = None`) with fixed regularized shallow trees (`max_depth = 2`, `n_estimators = 50`), or carve an inner chronological validation split from `train_df`, ensuring outer test evaluation remains 100% out-of-sample.
- **Feature-Equality Snapshot Deduplication & Canonical Trade Identity**: Refined snapshot deduplication to verify feature equality across numeric feature vectors before dropping same-minute rows. Signaled rows (`TradeOutcomePipeline`) deduplicate strictly on canonical trade identity (`["trade_id", "feature_hash"]` / `["snapshot_uuid", "feature_hash"]`), ensuring distinct closed trades sharing a `signal_id` or with identical entry features are never collapsed. For continuous background snapshots (`MarketMovementPipeline`), true identical-feature duplicates are dropped, and intra-candle updates retain the canonical terminal snapshot (`keep="last"`) sorted chronologically by capture timestamp, preserving the finalized candle-close market state.
- **Workflow Primary Metrics Schema Preservation**: Guaranteed that `reports/ml/task183_offline_metrics.json` preserves all top-level keys expected by `.github/workflows/ml_training.yml:73-82` (`model_version`, `auc_roc` aliasing `mean_auc`, `sharpe_status`, `sharpe_annualized`, `sharpe_daily`, `sharpe_days`, `sharpe_trades`, `sharpe_window_start`, `sharpe_window_end`, `sharpe_total_pnl_points`, `shap_status`, `shap_computed`, `promoted`, `leakage_guard_passed`), eliminating `n/a` values in weekly Discord reports and job summaries.
- **Decisive Bidirectional Resolution Timestamp**: Refined resolution timestamping in `label_forward_points()` to prevent premature un-purging across split boundaries. Intermediate single-direction stops do not resolve bidirectional labels because the opposing direction can still reach its winning target. `resolution_timestamp` strictly records the decisive candle: the target hit candle for either direction, the second stop candle when both directions are irreversibly stopped, or the horizon candle on chop/timeout.
- **Deduplication Identifier Exclusion & Feature Hygiene**: Registered `trade_id`, `snapshot_uuid`, `signal_id`, `signal_setup_type`, and `resolution_timestamp` into `_META_COLS` in `ml_signal/dataset.py` and `FORBIDDEN_OUTCOME_FIELDS` in `ml_signal/leakage_guards.py`, guaranteeing that tracking identifiers and partition timestamps are dropped or excluded before constructing feature matrix $X$ and never enter XGBoost/LightGBM.
- **Positive Student's $t$ Critical Value for CI Lower Bound**: Formalized confidence interval calculation using positive critical value $t_{\text{crit}} = t_{0.975, K-1} > 0$ (`scipy.stats.t.ppf(0.975, df=evaluable_folds - 1)`), guaranteeing `ci_95_lower = mean - t_crit * se` is strictly below the mean and eliminating reversed endpoints.
- **Workflow CI Containment & Gate Enforcement**: Integrated `--enforce-gate` flag in `train_offline.py` and `.github/workflows/ml_training.yml`. Gate failures exit with code 1, immediately halting scheduled CI jobs. Git staging excludes `*_unpromoted.joblib` and rejection audits, and Fly.io deployment is gated on verified promotion (`needs.train.outputs.promoted == 'true'`).
- **Rolling / Inner-OOF Stage 1 Transfer Scoring**: Eliminated in-sample stacking lookahead leakage in hybrid walk-forward cross-validation. Outer test rows are scored using a Stage 1 market model trained strictly on historical snapshots prior to the fold's test start timestamp (`resolution_timestamp < T_k^{test_start}`). Outer training rows are scored via rolling / inner-OOF cross-fitting where each trade entry only sees Stage 1 snapshots resolved prior to that entry (`resolution_timestamp < t_entry`), preventing Stage 2 from training on future-informed Stage 1 probabilities. Only upon passing the promotion gate are final Stage 1 and Stage 2 models fitted on the full dataset to construct `HybridPredictorBundle`.
- **Unified Leakage-Gate Metric Name**: Standardized the data leakage verification metric key strictly on `leakage_guard_passed: bool` across validation output (`compute_cv_metrics()`), gate evaluation (`evaluate_promotion_gate()`), and metrics serialization, eliminating dynamic key mismatch.
- **Gated Promotion by Default & Scheduled Workflow Alignment**: Configured `train_offline.py` to default to gated promotion (`--promote`), strictly evaluated by `promotion_gate.py`. Passing candidates promote to canonical `v{N}.joblib` while failing candidates safely reject without touching production pointers (`_unpromoted.joblib`). Documented workflow migration for `.github/workflows/ml_training.yml` to explicitly invoke `python -m ml_signal.train_offline --promote`.
- **Single Production Target & Artifact Disambiguation**: Resolved promotion ambiguity under `--pipeline all --promote`. The Trade Outcome pipeline is designated the sole target eligible to promote to the canonical production slot `ml_signal/models/v{N}.joblib`, while the Market Movement model outputs auxiliary research artifacts (`models/market_movement_v{N}.joblib`), preventing trade-outcome reliability scoring from being overwritten by raw directional move models.
- **Timestamp-Anomaly Trade Exclusion**: Preserved MANM-152 integrity by explicitly rejecting/excluding trades where `time_metrics_excluded is True`, `exit_timestamp is None/NaT`, or `exit_timestamp <= entry_timestamp/timestamp` prior to purged walk-forward cross-validation.
- **Evaluable Fold Gating Invariant**: Replaced raw requested split checks (`n_splits >= 4`) with `evaluable_folds >= 4` and `degenerate_folds == 0`, ensuring folds with single-class test slices or undefined/NaN metrics cause rejection.
- **Post-Flattening Deduplication & Query Columns**: Added `signal_id` and `signal_setup_type` to `_fetch_ml_collection()` query, and specified deduplication on composite keys `["timestamp", "signal_id", "signal_setup_type"]` and fallback `["timestamp", "close"]` post-flattening.
- **Actual Label Resolution Timestamp Purging**: Replaced fixed timedelta purge window with exact observation resolution timestamps (`resolution_timestamp` in `MarketMovementPipeline`, `exit_timestamp` in `TradeOutcomePipeline`). Purging strictly enforces `assert train_df["resolution_timestamp"].max() < test_df["timestamp"].min()`, preventing leakage across irregular candle intervals or market collection gaps.
- **Inference Transfer Feature Serving**: Solved live serving omission of `meta_features__market_movement_prob`. Promoted hybrid models serialize as `HybridPredictorBundle` bundling Stage 1 market model and Stage 2 trade outcome model. `SignalPredictor.predict_from_raw()` transparently computes Stage 1 probability at runtime, populating the transfer prior before evaluating Stage 2 while retaining 100% backward compatibility for single-estimator models.
- **Production Artifact Contract**: Required promoted production models to be published as canonical `ml_signal/models/v{N}.joblib` artifacts discoverable by `discover_latest_model()`, while maintaining pipeline-prefixed filenames as auxiliary diagnostic artifacts.
- **Workflow Canonical Metrics Compatibility**: Updated CLI contract so `python -m ml_signal.train_offline` defaults to writing the primary metrics JSON to `reports/ml/task183_offline_metrics.json` (or `METRICS_PATH`), ensuring `.github/workflows/ml_training.yml` passes without workflow modification.
- **Microstructure Label Threshold Reconciliation**: Explicitly separated `market_movement_tp_points = 15.0` / `market_movement_sl_points = 10.0` for microstructure momentum modeling from the 35/25 trade execution targets in `MLConfig`.

---

## 2026-09-24 · Feature Versioning, Missing Data Remediation, and Storage Contracts (MANM-154)

Audited historical missing data across 17,551 `ml_collection` records, authored [ADR MANM-154](directives/adr/MANM-154_feature-versioning-missing-data.md), implemented database schema migration and collector versioning, eliminated MANM-49 synthetic zero injection, added structural presence indicators, and published missingness audit report.

**Problem & Historical Findings**
- `net_delta` missing in 8,996 rows (51.3%): Traced to schema evolution; introduced in TASK-4c / PR #98 (`a1b67ce` on 2026-08-21). 100% present in v4.
- OI shape fields missing in 3,729 rows (21.3%): Introduced in TASK-194 (`ec2a84f` on 2026-07-31). 100% present in v3 and v4.
- Nearest support/resistance distances missing (support in 6,447 rows, resistance in 2,865 rows): TASK-195 (`08c36e3`) nulled 5,226 rows carrying `100.0` literal sentinels. Remaining missingness reflects NIFTY all-time high breakouts (no resistance above spot) or pre-open CPR hydration boundaries.
- `trend_continuation` detector score missing in 2,606 rows (14.9%): Introduced in commit `782a240` (2026-07-28) when setup one-hot dynamically iterated `SetupType`. 100% present in v2, v3, and v4.
- Zero-injection defect (MANM-49): `signal_consumer.py` defaulted missing options context to zeros (`{"iv": 0, "oi": 0, ...}`).

**Implementation & Architectural Decisions**
- Added `feature_version` integer column (`DEFAULT 4`) and index `idx_ml_collection_feature_version` in `ml_signal/schema.sql` and `migrations/2026-09-24-manm154-feature-versioning.sql` with 4 historical epochs: v1 (Legacy, <2026-07-28), v2 (Setup Enums, 2026-07-28 to 2026-07-31), v3 (OI Shape & Joins, 2026-07-31 to 2026-08-21), and v4 (Full Modern Suite, 2026-08-21+).
- Updated `MLCollector.snapshot` to stamp `feature_version = 4` on all new rows.
- Eliminated synthetic zero injection (MANM-49) in `signal_consumer.py`, `features.py`, and `predictor.py`. Missing options now evaluate to `None`/`np.nan`.
- Preserved missing OI in chain aggregates: an omitted CE or PE value invalidates only that side's total and distribution, and cross-side PCR/concentration remain missing until both sides are complete. Genuine observed zero OI remains valid.
- Updated `ml_signal/dataset.py` to extract `feature_version` as metadata, exclude it from tree model features (in `_META_COLS`), and generate 3 boolean structural presence indicators (`structure__has_nearest_support`, `structure__has_nearest_resistance`, `greek__has_net_delta`).
- Added standalone audit script `scripts/audit_ml_missingness.py` and published `reports/ml/manm154_missingness_audit_report.md`.
- Updated `ml_signal/train_offline.py` to report `missingness_by_feature_version`.

**Validation & Verification**
- 22/22 component unit tests passing in `tests/unit/test_manm154_feature_versioning.py`.
- 100% diff line and branch coverage verified across all modified and newly created modules.
- Full test suite passing with 648 passed, 0 failed, 100% green.


---

## 2026-09-11 · Preserve Tracked OI Wall Against Opposite-Side Displacement Mid-Retest (MANM-110)


Fixed silent suppression of `OI_WALL_REJECTION` signals caused by premature wall displacement during retest approach.

**Problem**
- Since commit `f410bdd` (TASK-073 fix), `OIWallDetector.update()` relied on pure distance-based selection when both CE and PE walls qualified.
- In live markets, as spot rallies toward a tracked CE wall (or drops toward a PE wall) for a retest, the opposite-side wall often becomes marginally closer to spot.
- The detector emitted the opposite wall key, causing `OIWallEntryFilter` to mark the tracked wall `EXPIRED` and reset to `TRACKING` every candle. Consequently, `QUALIFIED` state never fired and Discord alerts were silenced.

**Implementation Details**
- `detectors/oi_wall.py`: Added proximity-gated tracked-wall priority in `update()`. When both CE and PE walls qualify, the currently tracked wall is preserved if spot remains within $2 \times \text{oi\_wall\_initial\_interaction\_distance\_pts}$ (default 40 pts) for active interaction/retest lifecycles.
- Resolved P1 defect: Pre-interaction candidate walls in `TRACKING` state that have not yet touched the interaction band are restricted to $1 \times \text{oi\_wall\_initial\_interaction\_distance\_pts}$ (20 pts non-expiry, 10 pts expiry), ensuring an immediately actionable opposite-side wall (e.g. 1 pt away) is never starved by an un-interacted distant candidate.
- Added interaction tracking (`self.has_interacted`, `_check_candle_interaction`, and `register_interaction`) in `OIWallDetector` and wired `_sync_oi_wall_interaction` in `engine.py`.
- The tracked wall correctly yields when spot moves beyond $2 \times$ the interaction distance, preserving legitimate cross-side switches (e.g. sharp rallies or selloffs). Same-side wall selection remains pure distance to retain order-independence.
- Simplified boolean identity checks for `tracked_ce` and `tracked_pe`.

**Verification**
- Added parametrized unit regression tests in `tests/unit/test_task073_entry_regressions.py` covering both CE and PE directions for displacement protection during retest, yielding on large moves, and pre-interaction candidate non-starvation across non-expiry and expiry profiles (88 passing tests).
- Added engine interaction synchronization unit test in `tests/unit/test_engine_oi_wall_entry.py`.
- Full suite of 515 unit tests passing.

---

## 2026-09-01 · BE-after-T1 PnL Accounting Repair (MANM-66)

Documented the trade-accounting repair for `STOPPED_OUT_AT_BE` exits. The live
path now keeps the trailed-stop exit fill at entry while recording the locked
entry-to-T1 move as realized P&L for `trade_analytics`, `ml_collection`, and
reports.

**Implementation Details**
- `PositionManager` sends a P&L override to `AnalyticsLogger.log_exit` only for
  BE-after-T1 exits; `TIME_STOP` remains excluded because it reaches entry
  without touching T1.
- Historical repair runs through `python -m ml_signal.backfill_labels`, which is
  dry-run by default and only recalculates BE P&L from exact `active_trades` UUID
  or `ares_signals.signal_id` target sources.
- `STOPPED_OUT_AT_BE` remains score `1` and ML label `1`, matching the fact that
  T1 was touched before the runner stopped at entry.

**Verification**
- PR #101 reports 381 passing tests, 8 passing subtests, `compileall` on changed
  runtime modules, and `git diff --check`.
- Production backfill report/apply was not run in this checkout because Supabase
  credentials were unavailable.

---

## 2026-08-05 · ML Signal Architecture & Configuration Profile Documentation Updates (TASK-207)

Clarified operating modes, dynamic configuration profiles, and system architecture across root `README.md`, `ml_signal/README.md`, and `ml_signal/schema.sql`.

**Implementation Details**
- **Problem**: Root `README.md` previously showed a static monolithic `.env` file instead of documenting the dynamic dual-profile configuration system (`config_profiles.py` -> `EXPIRY_CONFIG` vs `NON_EXPIRY_CONFIG`) and per-setup geometry (`SetupLevels`), and had a LaTeX math rendering glitch on `_` characters in option lot sizing math.
- **Fix**: Updated root `README.md` to document the automated dual-profile configuration system (`config_profiles.py`), added per-setup geometry table (`SetupLevels`), fixed LaTeX math rendering glitches in option lot sizing formulas, added Machine Learning Layer (Layer 7), added `TrendContinuation` (TASK-177), updated FailedBreakout score thresholds (TASK-184), added `ml_signal/` tree, updated `trade_analytics` schema (`score` integer column, TASK-198). Updated `ml_signal/README.md` architecture diagram and module descriptions to reflect production's in-process `SignalPredictor` and `MLCollector` architecture. Updated `ml_signal/schema.sql` header comment above `ml_predictions` to document `live.py`/`signal_consumer.py` as optional standalone processes.
- **Verification**: 359 unit tests green.

---

## 2026-08-05 · ML Collector Timestamp Naive IST to UTC Normalization (TASK-206)

Fixed a 5.5-hour timestamp timezone mismatch in `ml_collection`.

**Implementation Details**
- **Problem**: `MLCollector.snapshot` recorded `ts.isoformat()` directly from naive IST wall-clock datetimes without timezone labeling (`ml_signal/collector.py`). Postgres `timestamptz` columns interpreted naive strings as UTC, shifting `ml_collection` timestamp values +5h30m into the future relative to true UTC tables (`ares_signals` and `trade_analytics`).
- **Fix**: Updated `storage.to_utc_iso` to parse string ISO timestamps and label naive datetimes as IST (`+05:30`) before converting to UTC ISO format (`+00:00`). Updated `MLCollector.snapshot` to call `to_utc_iso(ts)`.
- **Verification**: 357 unit tests green (15 in `test_ml_collector.py` including 2 new timezone conversion unit tests).

---

## 2026-08-03 · Automated GitHub Actions ML Model Training Workflow (TASK-205)

Created `.github/workflows/ml_training.yml` to automate offline XGBoost model training (`ml_signal/train_offline`) via GitHub Actions.

**Implementation Details**
- **Triggers**: Weekly Saturday schedule at 00:00 UTC / 05:30 IST (`cron: "0 0 * * 6"`) + manual trigger (`workflow_dispatch`).
- **Environment**: Runs on `ubuntu-latest` (Python 3.10) with secrets `SUPABASE_URL` and `SUPABASE_KEY` scoped to the training step.
- **Reporting & Artifacts**: Writes JSON training metrics directly to `$GITHUB_STEP_SUMMARY` and uploads model binaries (`ml_signal/models/`) and metrics reports (`reports/ml/`) via `actions/upload-artifact@v4` (30-day retention).
- **Auto-Commit**: Automatically commits and pushes updated versioned model artifacts (`v{n}.joblib`) and metrics JSON to `main` (`[skip ci]`).
- **Verification**: 355 unit tests green including `tests/unit/test_task205_ml_workflow.py`; CI run passed.

---

## 2026-08-03 · Strategy A Detector Geometry Optimization (TASK-204)

Applied **Strategy A** geometry optimization across all four detector setups in `_PER_TYPE_LEVELS_DEFAULT` (`config_profiles.py`).

**Empirical Evidence & Optimization Audit**
- 1-minute OHLC candle grid-search audit across all 129 recorded past trades (in-sample historical candle replay from 2026-06-24 to 2026-08-03) using Supabase `ml_collection` and `yfinance` Nifty index data, cross-validated against the recent July 20 – August 3 window.
- **System Gains**:
  - Total Net Spot PnL increased from **+638.45 pts -> +907.55 pts (+42.1% boost / +269.10 pts net gain)**.
  - Estimated Options P&L increased from **+₹7,920.73 -> +₹29,017.96 (+266% boost / +₹21,097.23 net gain)**.
  - Overall Win Rate increased from **15.5% -> 27.9%** (+16 winning trades).
  - Target 1 Touch Rate increased from **27.9% -> 37.2%** (+12 additional trades protected at Break-Even).
  - Target 2 Wins increased from **20 -> 30 trades (+50% increase in T2 wins)**.
  - Gross Spot Losses reduced by **+176.80 pts SAVED (+14.3% loss reduction)**.
  - Recent Choppy Period PnL (July 20 – August 3) transformed from **+40.55 pts -> +333.55 pts (+293.00 pts gain)**.

**Config Geometry Applied (Strategy A)**
- `EXHAUSTION_REVERSAL`: `SetupLevels(10.0, 18.0, 40.0)` *(SL tightened 12.0 -> 10.0, T1 lowered 24.0 -> 18.0)*
- `TREND_CONTINUATION`: `SetupLevels(25.0, 25.0, 80.0)` *(SL 25.0, T1 lowered 40.0 -> 25.0)*
- `FAILED_BREAKOUT`: `SetupLevels(12.0, 20.0, 55.0)` *(SL tightened 15.0 -> 12.0, T1 lowered 30.0 -> 20.0)*
- `OI_WALL_REJECTION`: `SetupLevels(16.0, 25.0, 40.0)` *(SL widened 12.0 -> 16.0, merged TASK-203)*

**ORIGINAL BASELINE REVERT REFERENCE**
To revert to the original baseline levels if requested:
- `EXHAUSTION_REVERSAL`: `SetupLevels(12.0, 24.0, 40.0)`
- `TREND_CONTINUATION`: `SetupLevels(25.0, 40.0, 80.0)`
- `OI_WALL_REJECTION`: `SetupLevels(12.0, 25.0, 40.0)`
- `FAILED_BREAKOUT`: `SetupLevels(15.0, 30.0, 55.0)`

**Validation & PR**
- Unit tests updated in `tests/unit/test_per_type_levels.py` and `tests/unit/test_config_profiles.py`.
- 351 unit tests passed 100% green.
- PR raised for merge into `main`.

---

## 2026-08-03 · OI Wall Rejection Stop Loss Tuning (TASK-203)

Tuned `OI_WALL_REJECTION` Stop Loss from 12.0 to 16.0 pts in `_PER_TYPE_LEVELS_DEFAULT` (`config_profiles.py`).

**Empirical Evidence & Analysis**
- 1-minute OHLC candle replay simulation across 120 past trades (2026-06-24 to 2026-08-03) showed that 12.0 pt SL for OI_WALL_REJECTION suffered from premature fake stop-outs due to intraday wick sweeps past open interest wall distance buffers.
- Widening SL to 16.0 pts for `OI_WALL_REJECTION` absorbed wick noise, converting fake stop-outs into full Target 2 wins (+40 pts) and boosting `OI_WALL_REJECTION` net spot profit by **+43.3%** (+34.15 pts net gain, win rate 38.5% -> 46.2%).
- All other setup types (`EXHAUSTION_REVERSAL`, `TREND_CONTINUATION`, `FAILED_BREAKOUT`) retain their validated baseline stop-loss settings.

**Validation & PR**
- Unit tests updated in `tests/unit/test_per_type_levels.py`.
- 351 unit tests passed 100% green.
- Merged via PR #66.

---

## 2026-08-01 · Post-Merge Audit of PRs #57–#61 (TASK-199)

Audited everything merged after 20:00 on 2026-07-31 (TASK-194→198) ahead of Monday's session. The suite was green at 330 tests and stayed green; all four defects below were found by checking the merged code against production data and the container's real dependency set instead.

**The one that mattered: ARES would not have started**

`main.py:17` imports `ml_signal.predictor` at module scope → `import joblib` → unpickles an `XGBClassifier`. Neither `joblib` nor `xgboost` was in `requirements.txt`, whose full 43-package dependency closure contained neither, and the Dockerfile installs only that file.

| | |
|---|---|
| failure | `ModuleNotFoundError: No module named 'joblib'` at import time |
| caught by the `try/except`? | **No** — it wraps `load_model`, not the import |
| deployed as | v94, `2026-07-31T19:21:52Z` |
| why nobody saw it | machine stopped at 10:00Z for the weekend; the eight deploys from 16:00Z only *staged* the image |
| first real execution | Monday 09:15 → crash loop, no signals all session |

**Decisions**

- **Pin `xgboost==3.0.5`.** `python:3.10-slim` publishes no newer wheel while this Mac resolves to 3.3.0, so unpinned, dev and prod load the same `v1.joblib` under different versions and XGBoost warns that cross-version unpickling is unsupported. `v1.joblib` re-serialised by 3.0.5 — predictions verified bit-identical (max abs delta 0.0 over 500 rows).
- **Keep plain `xgboost`, not `xgboost-cpu`.** The CPU build is 4.9MB against ~250MB (plain pulls `nvidia-nccl-cu12` on Linux), but publishes no macOS wheel and so cannot be verified here. Noted as the upgrade path rather than shipping an unverifiable optimisation.
- **Unknown ≠ zero.** `predict_proba` now coerces to `float64` and `flatten_features` fills `np.nan`. TASK-194/195 removed the `100.0` sentinel but `flatten_features` filled absent keys with `0.0`, so every unknown distance re-entered training as *"spot is exactly at support/resistance"* — a stronger claim than the value removed. 28.2% of rows claimed zero distance to resistance, 20.0% to support, with zero NaN anywhere. A genuine `0.0` distance is preserved and pinned by a test.
- **Exhaustive alert mapping.** `STOPPED_OUT_AT_BE` (TASK-198) had no branch in `alerts.send_trade_update`, rendering `⚡ Action : ****`. Extracted to the pure `trade_update_action_text` with a fallback; a test reads the `update_type` literals out of `position_manager.py` so the two cannot drift.
- **Scoring deviation is correct, the directive was stale.** Implemented `STOPPED_OUT_AT_BE=1` / `SL_HIT=0` against a spec saying `0` / `-1`. `STOPPED_OUT_AT_BE` can only follow T1 being touched, so 40% is already booked — it is a win. Documented rather than "fixed".

**Numbers worth keeping**

| | |
|---|---|
| live snapshots carrying an unknown structure value | **668 / 1000** (667 = no level above spot) |
| prediction on the previously-working path | **0.394 → 0.394**, unchanged |
| `ml_collection` rows labeled by the TASK-195 back-fill | **0 → 110** of 117 closed trades |
| fixture trades still linked to a signal | **0** |
| `v1.joblib` proxy model | **AUC 0.514**, shown on every alert, gates nothing |
| real-outcome retrain | not viable — 110 rows / 29 positives, auto-flagged PROVISIONAL (AUC 0.381) |

**TODOs**
- [ ] Merge PR #63, then verify the Fly image actually boots before Monday 09:15.
- [ ] Decide whether a 0.514-AUC probability should keep appearing on Discord alerts.
- [ ] TASK-198 step 3 (multi-class / regression training) — blocked on data, not code.

---

## 2026-07-31 · Orphans and Sentinel Repaired Rather Than Deleted (TASK-195)

User asked to remove the 36 orphaned trades and the 5,226 sentinel rows from Supabase. Measured both before touching anything; both are recoverable, and deletion would have destroyed materially more than it removed.

**The 36 orphan trades**

| | |
|---|---|
| net P&L they carry | **+728.2 pts** |
| still `OPEN` | **8** — deletion would have removed live positions |
| `OI_WALL_REJECTION` | **17** — the detector with only n=5 joinable data |
| recoverable by (`entry_timestamp`, `setup_type`) | **29 of 36**, deltas 0–64s, median 0 |

They were never junk — only unlinkable. Deleting them would have shrunk exactly the dataset the SL/target recalibration needs.

**The 5,226 sentinel rows**

| field | rows at exactly 100.0 |
|---|---|
| `dist_to_nearest_resistance` | 3,353 |
| `dist_to_nearest_support` | 1,873 |
| `dist_to_pdl` | 1 |
| `dist_to_pdh` | **0** |
| **all four poisoned** | **0** |

Every affected row holds 1–3 bad fields and 29–32 good ones. Deleting rows to remove at most two fields would have cut the table 9,102 → 3,876 and taken the whole OI-clean and IV-clean windows with it. The fields are nulled **in place** instead. Exact float equality only, so a near-100 value stays a genuine reading.

That `dist_to_pdh` never fired and `dist_to_pdl` fired once means the sentinel is almost entirely *levels not found* — consistent with TASK-184's finding that the OI gate blinds `level_fetcher`. Worth revisiting as its own question.

**Ordering**: orphan recovery runs before the label back-fill, so a recovered trade gets labelled in the same pass. Dry run flags that phase 2's recoveries aren't reflected in phase 3's counts, so the figures can't be misread as final.

**Applied 2026-07-31.** Verified end state: `ml_collection` 9,102 rows and `trade_analytics` 127 rows **both unchanged** (nothing deleted), **0** sentinels remaining, 5,226 rows nulled in place with candle+OI features intact on **9,102/9,102**, labels **90 -> 110**, orphans **36 -> 7**.

**Defect found in the first apply**: two of TASK-188's nine fixtures were linked to fixture signals 169/170. No `ml_collection` row was labelled from them, so the data is clean — but the migration selects fixture trades on `AND signal_id IS NULL`, so those two stopped matching. Running it in that state would have deleted 7 of 9 fixture trades and all 4 fixture signals, leaving two fixtures pointing at deleted rows. Fixed: `repair_orphan_trades` skips known fixtures, and phase 0 `unlink_fixture_trades` clears the two already written. Guarded **by id, never by price**, with a test pinning the list against the migration SQL.

All 7 remaining orphans are fixtures (`entry_price` 24001.0, `reasons[0]` "Reason 1", `OPEN`, no exit) — not trades. 325 tests green (16 new).

- [x] Run `python -m ml_signal.backfill_labels --apply` — done 2026-07-31.
- [x] The 7 still-unattributable trades were the TASK-188 test fixtures, not trades. Purged by the migration; orphan count is now **0**.

---

## 2026-07-31 · ml_collection Had No Join Key, So It Had No Labels (TASK-194)

User asked what `ml_collection` had actually collected and whether it was doing a useful job. Audit of all 9,102 rows (2026-06-29 → 07-31, 25 trading days, median 374 rows/day — a complete per-minute tape) found the collector mechanically healthy and the table untrainable.

**What the audit found**

| Finding | Measured |
|---|---|
| `trade_outcome` / `trade_pnl` / `trade_id` populated | **0 of 9,102** |
| `ml_collection.signal_id` ∩ `ares_signals.id` | **0 of 119** |
| `detector_scores` carrying info beyond `signal_setup_type` | **none** — hot key matched in 100% of rows, 0 mismatches |
| `structure_features` at the `100.0` sentinel | **57%** of rows |
| `dte` correct | 12% (stuck at 7.0 until the 07-28 fix) |
| `pcr_oi` / `oi_concentration` usable | 35% (pinned to the 1.0 divide-guard until PR #46 on 07-21) |

**Root cause — a key, not a missing write.** `MLCollector.snapshot` stored `signal.signal_id`; `models.AresSignal` defines that as `f"{random.randint(0, 9999):04d}"`, a Discord display code. `AnalyticsLogger.add_trade` stores `signal.db_id`, the real `ares_signals.id`. The two tables have never been joinable, so there was no row to attribute an outcome to. `main.py` also ran the snapshot **before** `storage.log_signal`, the call that assigns `db_id` — so even the correct field would have read `None` every time.

**Fixed**: collector writes `db_id` (NULL when unset, never a fabricated key); snapshot moved after the signal block; `storage.log_exit` writes the three label columns on close and skips cleanly on a NULL `signal_id`. `log_exit` also gained the `except RuntimeError` fallback `MLCollector._insert` already had — without a running loop it previously printed an error and performed **no update at all**.

**Also fixed, same pass**: `compute_oi_features` was handed the full per-strike OI distribution and used it only to compute a sum, discarding the shape — which is precisely why the p85 wall-threshold proposal was untestable against history. Now stores `max_*_oi`, `p85_*_oi`, `strikes_with_*_oi` (nearest-rank, non-interpolated, zero-OI strikes excluded). And `compute_structure_features` no longer returns `100.0` for "unknown" — a sentinel that 57% of rows carried and that no amount of further recording would have healed.

**History repair**: `ml_signal/backfill_labels.py`, dry-run by default. Production dry run: **120/120 join keys repairable** (matched on `created_at` within 120s + normalised `setup_type`; observed clock deltas sub-second, median 0.1s), **90 labels writable**, 0 unmatchable. 36 trades cannot be labelled — their own `signal_id` is NULL. Legacy rows storing `str(SetupType.X)` are normalised during the match.

**Applied** by the user during review. Verified after the fact: all 120 signal-bearing rows now carry a real `ares_signals.id`, and 90 rows carry `trade_outcome` with real `trade_pnl`. First labels the table has ever held.

**Review findings addressed (CodeRabbit, PR #57)** — three latent data-integrity bugs in the repair script, all measured at **0 occurrences in current production data** and all genuinely reachable:

1. An existing `signal_id` was trusted on numeric membership alone. Legacy codes are 4-digit zero-padded, so once `ares_signals.id` passes 999 a stale `"1234"` string-matches a real id, and the row would be skipped as already-valid while pointing at an unrelated signal — which phase 2 would then label with another trade's outcome. Now corroborated by the same (time, setup) evidence used to repair.
2. Matching was not one-to-one. Two rows inside the tolerance window of one signal both took its id, and phase 2 updates by `signal_id`, so both received the same trade's label. Signals are now claimed once, with contention reported. Reachable: TASK-185 recorded three exhaustion entries in three consecutive minutes.
3. Two closed trades sharing a `signal_id` meant the last write silently won, with the winner decided by pagination order. Now detected, reported and skipped.

Also: the phase-2 counter reported trades iterated rather than rows touched, and `log_exit`'s new sync fallback called `_update()` uncaught — the async path swallows its failures, so the same function failed differently depending on caller context.

309 tests green (16 new).

**Status**: Merged to `main` via [PR #57](https://github.com/Manmade-Anyme/ARES/pull/57) (merge commit `80ccc8f`, 2026-07-31). Local branch `feature/TASK-194-ml-labels-and-oi-distribution` deleted after merge. Deployed as **Fly v87** at 21:29 IST, verified against `fly releases` per the TASK-186 deploy-gap lesson — machine is `stopped` (post-close), so the image comes up at Monday's start rather than restarting a live session.

- [x] Run `python -m ml_signal.backfill_labels --apply` against production.
- [ ] **Monday 2026-08-03 — verification only, no work pending.** Confirm new `ml_collection` rows carry a real `ares_signals.id`, and that a closed trade writes `trade_outcome`/`trade_pnl`/`trade_id`. Tested and deployed (v89); unproven in production only because no trade has closed since.
- [ ] **Monday 2026-08-03 — verification only.** Confirm `oi_features` carries `max_*_oi` / `p85_*_oi` / `strikes_with_*_oi` on live rows. Makes the p85 wall-threshold rule testable.
- [x] The 28% orphan rate is **not an ongoing defect**. TASK-172 fixed the source on 2026-07-03; every orphan predates it or was a fixture. Verified 2026-07-31: 57 signals / 57 trades / 57 collected rows over the last 10 trading days, zero orphans, zero dangling links. Table-wide orphans now 0.
- [x] `structure_features` emits `None` going forward, and the 5,226 historical rows **were** repaired in place by TASK-195 — 0 sentinels remain, with all other features intact on 9,102/9,102 rows.

---

## 2026-07-20 · Kronos Inference Needs 3.6GB on a 768mb VM — Removed Entirely (TASK-190)

User reported the ARES startup alert arriving in Discord repeatedly. The alert code was not at fault: the Fly machine was OOM-killed and restarted six times in three minutes, and `send_startup_alert()` fires once per boot.

**Timeline, 2026-07-20 (UTC)**

| Time | Event |
|---|---|
| 06:10:54 | Signal **#231** (TREND_CONTINUATION) written to `ares_signals` |
| 06:11:28 | Kronos consumer starts, sees #231 aged 34s (< 180s) → runs inference |
| 06:11:34 | `Out of memory: Killed process ... anon-rss:627072kB` |
| 06:11:44 | Machine reboots → Discord startup alert #1 |
| … | Cycle repeats at 06:12:38, 06:13:10, 06:13:46 |
| 06:14:15 | #231 aged past 180s → marked processed, no inference → loop ends |

The loop is **self-limiting but recurring**: it ends when the signal ages out of the 180-second recency window in `KronosConsumer.run`, and starts again on the next signal.

**Root cause.** `_autoregressive_paths` (`ml_signal/kronos_vendor/paths.py`) expands the context to `batch = sample_count` via `x.unsqueeze(1).repeat(...)`, then decodes autoregressively **without a KV cache** — re-running `model.decode_s1` over the whole window for each of the 45 prediction steps. Measured peak RSS (`ru_maxrss`, horizon 45, synthetic OHLC — memory depends on tensor shape, not price values):

```
context 1000 x 20 paths -> 3613 MB      <- shipped configuration
context  500 x 20 paths -> 2126 MB
context 1000 x  5 paths -> 1314 MB
context 1000 x  2 paths ->  820 MB
```

Inference costs **~160 MB per sampled path plus ~175 MB fixed**. Usable memory on the 768mb VM is ~710 MB and the live trading baseline is 340 MB (measured on the running machine via `/proc/<pid>/status`), leaving ~370 MB — which buys **exactly one path**, a probability that can only read 0% or 100%.

**The `anon-rss:627072kB` in the OOM log is misleading** and cost time during diagnosis: it is the RSS the kernel sampled at kill time, not the demand. It reads like a marginal 627-vs-768 overshoot; the process was climbing toward 3.6 GB.

**Superseded guesses.** The `ponytail:` comment at `kronos_consumer.py:68` prescribed dropping `KRONOS_CONTEXT_CANDLES` to 500 for exactly this signature. That was an unmeasured guess and is wrong by ~3× — 500 still peaks at 2.1 GB. The comment now carries the measured figures.

**Real cost of the loop.** The Discord spam is cosmetic; each restart zeroes VWAP and the candle buffers (`Buffers=1/30`), so ARES cannot score any setup for the following 30 minutes. Every signal cost ~33 minutes of blind time.

**Resolution: removed, not resized.** Kronos never posted a single probability in production across four tasks (TASK-184 built it, 186 inlined it, 187 fixed its context, 190 measured it). Rather than pay for a bigger machine to keep an unproven informational number alive, the whole subsystem is deleted.

**Deleted**
- `ml_signal/kronos_consumer.py`
- `ml_signal/kronos_vendor/` — the vendored transformer package and `paths.py`
- `ml_signal/data.py::load_intraday_candles_from_dhan` — Kronos was its only caller
- `tests/unit/`: `test_kronos_consumer.py`, `test_task186_in_process_kronos.py`, `test_task187_kronos_context_horizon.py`, `test_task190_kronos_not_in_process.py`, `test_ml_signal_data.py`

**Changed**
- `main.py`: `_start_in_process_kronos_consumer` and its `create_task` removed; banner line gone.
- `alerts.py`: the Discord **startup alert** hardcoded `[+] Kronos ML Engine : ACTIVE (NeoQuasar/Kronos-mini decoupled)` — this was in the very message that was spamming the channel, and it was unconditional, so it would have kept asserting ACTIVE. Removed.
- `ml_signal/config.py`: `kronos_horizon_candles` removed.
- **`torch`, `einops`, `huggingface_hub`, `safetensors` dropped** from both `requirements.txt` files, and the CPU-torch wheel install dropped from the `Dockerfile`. Nothing outside `kronos_vendor/` imported any of them — verified by grep before deleting. This is the bulk of the container image.

**Decisions**
- Kronos was informational only — it never touched signal generation, entries, or SL/T1/T2 — so the trading loop is unaffected by its removal.
- Rejected scaling the VM to 4 GB. It works and needs no code change, but pays continuously for a feature with no production track record.
- `load_intraday_candles_from_dhan` went with it as zero-caller code. Note the other four functions in `ml_signal/data.py` (`get_supabase_client`, `load_ares_trade_analytics`, `load_historical_candles_from_dhan`, `build_training_dataset`) **also have zero callers** — that file is now almost entirely dead and is a candidate for a follow-up prune, deferred here to keep this change scoped to Kronos.
- The offline XGBoost pipeline (`dataset.py`, `train_offline.py`, `trainer.py`, `predictor.py`, `models/v1.joblib`) is untouched — it never depended on Kronos.
- Three `Kronos` mentions remain in `schema.sql` and the TASK-188 migration. Those refer to a **different app** sharing the Supabase project (alongside Gamma Blaster, Phantom, Sniper, Order Flow) and must not be touched.

**Verification**
- 273 tests green (was 298; 25 removed with the deleted modules — no failures).
- `import main` succeeds with `torch` absent from `sys.modules`.

**TODOs**
- [x] Merged via [PR #42](https://github.com/dubeyshantanu2/ARES/pull/42) (`27ce5c3`, 2026-07-20). 273 tests green on `main`.
- [ ] **Deploy — not yet done.** Merge ≠ deploy; Fly still runs the pre-removal image. Deploy **after 15:30 IST** (a restart zeroes VWAP + buffers mid-session).
- [ ] Fix the Discord startup alert's `Session : 09:15 to 23:30 IST` line — `alerts.py` hardcodes 23:30 while `main.py` gates on `time(15, 30)`. Cosmetic, long-standing, unrelated to Kronos.
- [ ] Consider pruning the remaining zero-caller functions in `ml_signal/data.py` (`get_supabase_client`, `load_ares_trade_analytics`, `load_historical_candles_from_dhan`, `build_training_dataset`).

**Follow-up sweep** (`15820a2`). The first pass grepped only `*.py`/`*.txt`/`*.toml`/`Dockerfile`/`*.sql` and missed the markdown. Also removed: `directives/ADR-184_kronos-forward-forecasting-evaluation.md` and `directives/TASK-186_in-process-kronos-ml-bugfix.md` (both orphans — nothing in `directives/adr/INDEX.md` or any other doc referenced them), the `DEPLOYMENT.md` Dockerfile paragraph still describing the in-process consumer, and 10 stale Kronos permission entries in `.claude/settings.local.json`.

**Kronos history is deliberately retained** in this log and `CHANGELOG.md`. The code is gone; the record of the 3.6GB measurement and why it was removed is what prevents a future forecasting model rediscovering the same ceiling. The TASK-184/186 entries stay as history of a feature that existed and was withdrawn.

**Codex review note.** The bot flagged `alerts.py`'s hardcoded `Kronos ML Engine : ACTIVE` line — a correct catch against commit `92359ca`, which it reviewed. It never saw `12a2f48`, where the removal fixed the same line independently. Codex reviews only the commit that triggered it, so on multi-commit PRs expect findings already resolved by later commits.

---

## 2026-07-17 · OI Wall Never Fired — The Wick Gate Blocked Every Winner (TASK-188)

User reported OI wall rejection signals had stopped for days. Audit of the live system found **zero `OI_WALL_REJECTION` signals from 2026-07-02 through 07-17** — 11 trading days — while the other detectors fired 60× over the same span. Merged via [PR #41](https://github.com/dubeyshantanu2/ARES/pull/41).

**Root cause: TASK-169's wick gate, shipped 2026-07-02 — the exact date of the last signal.**

TASK-169 added two conjunctive gates to the candidate rule: a `>=40%` wick rejection and a next-candle confirmation. Replaying the closed OI-wall book against real Dhan 1-min candles showed they pull in opposite directions:

```
no gates                  : 8 trades, +30.05 pts, avg  +3.76
wick gate only            : 2 trades, -57.35 pts, avg -28.68   <- both losers
wick + confirm (prod)     : 1 trade,   -9.60 pts
confirmation only         : 4 trades, +79.35 pts, avg +19.84
```

All three real T2 winners had wicks of **19.0%, 24.4%, 21.6%** — every one under the 0.4 threshold. The gate blocks **3 of 3 winners** and admits only losers; the biggest loser (−47.75) had the *deepest* wick in the book at 57.9%. The audit that motivated TASK-169 (`scratch/oi_wall_audit_20260702.md`) states it could not fetch live data, and generalised "the trade likely failed" from the two losers that happened that same afternoon. On the real book, the shallow touches it wanted to filter out **were** the winners.

**Supersedes TASK-184's conclusion.** TASK-184 attributed OI-wall silence to the `oi_wall_min_oi_change_pct=5.0` per-60s gate. That gate is real (live probe 07-17: 29 walls passed the size gate, **0** passed the 5% gate) but its delta distribution is **unchanged since June** (median 0.63%/min, p99 ~10%, across 5,172 `ml_collection` rows). It makes signals *rare* (~2.4/day) — it is not why they stopped. The OI baseline was deliberately left untouched.

**Changes**
- **Dropped the wick gate** from `_find_candidate`. Wick depth still feeds the confidence score; it can no longer veto a setup.
- **Kept the next-candle confirmation** unchanged — the replay supports it.
- **Removed `writers_holding`** (dead code): wall selection already requires `oi_wall_min_oi_change_pct > 5%`, which implies `ce_oi > ce_oi_prev`; a zero `ce_oi_prev` forces `change_pct = 0.0` in `OIFetcher` so the wall fails selection anyway. It could never evaluate `False`. Its unchecked *"Option writers defended the level (OI did not drop)"* alert line was replaced with one the code verifies.
- **Fixed detector starvation** in `engine.tick()`: the cooldown `return`ed before any detector ran, and the `or` short-circuit skipped OI wall when breakout fired. Since TASK-169 made the detector **stateful**, a pending candidate could survive a 15-min cooldown and be confirmed against a much later candle — a missed signal *and* a wrong signal. It now advances every candle; only *emission* is gated.

**Test fixtures were leaking into production** — this corrupted the measurement itself. `tests/conftest.py` fetched live Dhan credentials at session start, importing `storage` unmocked before `test_storage.py` could patch `supabase.create_client`. When that import-order-dependent patch lost the race, `Storage()` bound a **real** client and `test_storage.py`'s `log_signal()` fixtures were written to production: `ares_signals` ids **167–170** (`spot=24001.0`, reason literally `"Reason 1"`, `Capital: ₹10,000.00`) plus **9** `trade_analytics` rows — including a fabricated **+99.0 T2_HIT** that inflated the OI-wall average from **+3.76 → +14.34**. All contaminated rows were `OI_WALL_REJECTION`, so only that setup's numbers were wrong. `conftest.py` now points Supabase and Dhan at unroutable dummies; no unit test needed live credentials.

**Validation**: TDD — `test_task188_oi_wall_wick_gate.py`, `test_task188_oi_wall_starvation.py`, `test_task188_test_db_isolation.py`. **297 tests green** (283 → 297).

**Honest caveats**
- **n=8.** The per-gate P&L splits are directional, not proven. The load-bearing fact is deterministic geometry: the wick gate blocks 3/3 winners.
- **OI wall is a marginal setup** at +3.76 avg — below `EXHAUSTION_REVERSAL` (+10.08) and `FAILED_BREAKOUT` (+28.15). This restores a modest edge, not a star.
- The replay **cannot perfectly reproduce** historical fires: historical option-chain OI isn't stored anywhere (only ATM reaches `ml_collection`), so the wall is synthesised and candle alignment is ambiguous. Patched fired 3/8 in replay vs 1/8 for prod — indicative, not measured.

**Open / follow-ups**
- `migrations/2026-07-17-task188-fixture-cleanup-and-ist.sql` — fixture purge + IST render setting. **User-run, still pending.** Deletes are constrained to the confirmed ids AND the full fixture signature (`reasons[0] = 'Reason 1'`, which production code cannot emit) after a Codex P1 flagged that a price-only match would destroy a real signal sitting at 24001.0.
- `breakout_detector` and `continuation_detector` are **also stateful and also starved** by the same cooldown/short-circuit. Left alone deliberately — FAILED_BREAKOUT is the best performer and there's no evidence its current rate is wrong.
- **Deploy pending.**

**Lesson**: never accept a detector-tuning audit that didn't measure outcomes. TASK-169's audit reasoned from plausibility ("a real rejection should have a deep wick") on a day it couldn't fetch data, and silently zeroed a working detector for 11 trading days while the test suite stayed green — because the fixtures hand-feed `ce_oi_change_pct: 11.1`, a value the live 60s window basically never produces.

---

## 2026-07-09 · Per-Setup-Type SL/T1/T2 Config — Single Source of Truth (TASK-185)

Turned the TASK-185 SL/target study into a shipped feature: each detector setup now carries its own **SL / T1 / T2**, editable from config, applied centrally by the engine. Replaces the old flat, purely-structural stops that had *opposite* problems per setup (exhaustion too tight ~0.6–4pt; oi_wall/breakout too wide ~30–48pt) — no single global knob could fix both.

**Design (decided via /grill-me before coding)**
- **Semantics**: SL and T1 are fixed absolute per-type distances from entry (replace structural). T2 = nearest structural level from `levels` beyond T1, else a per-type fallback distance.
- **Placement**: one engine step, `apply_per_type_levels(signal, settings, levels)`, runs in `tick()` right after the detector returns and **before the R:R gate** (so the gate sees final levels). Config-driven, keyed by `SetupType.value`.
- **Config shape**: `SetupLevels` dataclass + `per_type_levels` on `TuningConfig`, set in both profiles (identical for now; expiry may diverge after a month of live re-tuning).

**Shipped values** (validated, replace-semantics): EXHAUSTION 12/24/40 · CONTINUATION 25/40/80 · OI_WALL 12/25/40 · FAILED_BREAKOUT 15/30/55. R:R for all four ≥ 1.0 → nothing suppressed. Only EXHAUSTION (n=13) is well-supported; the other three (n=5/4/2) are indicative → **user re-tunes the 12 numbers after ~1 month**.

**Full cleanup (single source of truth)** — user asked to remove the old implementation:
- Detectors (all 4) no longer compute SL/T1/T2: removed the structural stop, structural/fixed target selection, T1/T2 ordering-swap and "Target set at structural…" reasons. They emit `0.0` placeholders; the engine fills them. Detection, direction, `option_type`, `entry_zone`, `strike` unchanged.
- Removed now-dead config knobs: `target_1_pts`, `target_2_pts`, `target_1_fallback_min_pts`, `target_2_fallback_min_pts` (kept `structural_target_min_distance_pts` — continuation scoring still uses it).
- Removed dead imports (breakout `Tuple`, options_math `Dict`, alerts `SetupType`) + 32 dead `mock_settings.target_*` fixture lines.

**Interaction surfaced honestly**: for the 4 configured types the R:R gate is now largely inert (per-type R:R ≥ 1 by construction) but still guards unconfigured/misconfigured entries — added a test proving it catches a misconfigured per-type entry (reward < risk).

**Validation**: TDD — new `tests/unit/test_per_type_levels.py` (20 tests: SL/T1 replace both directions, T2 nearest-level vs fallback, R:R passes, unknown-type safety, config pinned). Updated the detector / task175 / config tests to the new reality. **263 tests green**; 7 pre-existing failures unchanged (scratch async infra, test_analytics_qa, test_alerts). Net **+554 / −697** lines.

**Decisions**
- `per_type_levels` is the ONLY knob for trade levels; no structural fallback path remains.
- T2 stays structural-first (nearest level beyond T1); fixed per-type T2 applies only when no such level exists.
- Detectors detect; the engine owns trade levels — clean separation.

**Status**: **Merged (PR #32)**. POC/design record: [directives/TASK-185_pertype-config-POC.md](../directives/TASK-185_pertype-config-POC.md).

**TODOs**
- [ ] After ~1 month (≈2026-08) re-analyse live trades and adjust the per-type numbers.
- [ ] (Optional) sweep pre-existing unused imports in unrelated test files.

---

## 2026-07-09 · Silent-Detector Audit + Restore MEDIUM Breakouts (TASK-184)

Started from a live QA: "FailedBreakout / OIWall / Exhaustion feel silent — only TrendContinuation fires. By how much config margin did we miss?" Audited `ml_collection` (3,134 cycles, 06-29→07-09) plus a live Dhan chain pull.

**Findings**
- **Temporal flip on 07-07**: 06-29→07-06 the three faders fired 32× and continuation 0×; 07-07→07-09 the faders went to **0** and only continuation fired (matches the user's lived experience). Market data healthy both windows.
- **Breakout — config too tight (the fix target).** On 07-07 there were **10 genuine closed-back failed breakouts; 3 hit exactly score 2** and were all filtered by `breakout_failure_min_score = 3`. The missing 3rd point is usually `weak_volume`, which is anti-correlated with a real breakout. The `9ddb0cf` "working" baseline used `min_score = 2`.
- **OI-Wall — pre-existing design limit (not changed here).** `oi_wall_min_oi_change_pct = 5.0` is *per 60s cycle* and unchanged since the baseline; standing walls (live: 102-lakh PE @24000, 64-lakh CE @24100, both <80pt from spot) build only 0.3-1%/cycle → never re-qualify. Tracked for a future task.
- **Exhaustion — genuine regime.** Firing logic byte-for-byte unchanged since baseline; needs vol-climax ∧ doji simultaneously (anti-correlated), so trend days legitimately yield ~none (07-07→09 had 1 raw setup).

**Decision (TASK-184)** — full rationale in [directives/TASK-184](../directives/TASK-184_restore-medium-breakout.md). Lower `breakout_failure_min_score` **3→2** (both profiles) to restore the **MEDIUM-confidence** breakout tier. ARES is a **manual-trading confirmation aid**, not only an autotrader: a MEDIUM signal in the trader's direction is confidence, against it is a prompt to reconsider, and a silent detector gives neither. The `confidence` field already labels MEDIUM/HIGH. `closed_back` stays a hard gate; score 0-1 still never fires; R:R gate unchanged. **Intentional — not a bug; do not re-raise to 3.**

**Validation**: TDD — added `tests/unit/test_task184_medium_breakout.py` (4 tests, red→green). Rewrote the score-mechanic assertions in `test_task174_oi_scoring.py` / `test_task175_sl_config_obs.py` / `test_audit_p1_tuning.py` to check confidence + reason strings instead of fire-vs-None (they had encoded min_score=3). **250 tests green.** End-to-end replay: the real `FailedBreakoutDetector` with the new config fires **4 MEDIUM breakouts on 07-07** (min_score=3 baseline: 0).

**Honest caveat**: a forward P&L sim of the recovered 07-07 signals was net negative (~-47 pts, counter-trend fades in a down-drift); the live continuation trades that window also lost. Restoring MEDIUM raises signal *count*, not guaranteed profit — accepted by design (value = manual-management confirmation). Future task: trend-alignment guard so faders fire only into levels that hold.

**Status**: Implemented on `feature/TASK-184-restore-medium-breakout`. PR pending user review — **not merged** (user merges).

**TODOs**
- [ ] Open PR, user review, merge.
- [ ] Future task: fix OI-wall standing-wall blindness (absolute-magnitude or day-open baseline instead of per-cycle 5% build); it also revives the structural-level system feeding all detectors.
- [ ] Future task: trend-alignment guard for the faders (fade only into a level that holds) to lift fader P&L.

---

## 2026-07-08 11:30 · ML Offline Labeling & XGBoost Training Pipeline (TASK-183)

Started from a live QA of the ML side: "is `ml_collection` recording as expected, and does the collected data add value?" Audit findings (all verified against Supabase): collection itself is **healthy** — 2,669 rows, ~350/trading day, all 7 feature groups + `raw_candle` + `raw_atm_oi` fully populated. **But the data was inert**: (1) `ml_collection.trade_outcome`/`trade_pnl`/`trade_id` are **0/2669 non-null** — nothing ever back-fills them despite the schema comment; (2) the trainer (`data.py`, `source="ares"`) reads a *different* table, `trade_analytics` (38 rows, sparse features), and **never `ml_collection`**; (3) XGBoost was **dormant** — empty `models/`, `ml_predictions=0`. Net: rich features collected every minute, but unlabeled, unread, untrained. User directive: fix it so the data adds value, create ADR + task, and **leave the live implementation untouched**.

**Decisions** (full rationale in [ADR-183](../directives/ADR-183_ml-offline-labeling-training.md))
- **Label strategy = self-labeled forward-return, not trade outcomes.** Waiting for realized trades is hopeless (~1 trade/day now → months). Instead label **every** `ml_collection` row from its own forward price path: a **bidirectional forward-points triple-barrier** — from each candle, a clean ±`tp_points` (35) move before the opposing `sl_points` (25) stop within `lookforward` (5) candles → `1` ("tradeable move imminent", either direction), opposing stop first → `0`, neither (chop) → `-1` dropped. **Day-bounded** so a window never spans the 15:30→09:15 overnight gap (the existing `label_candle_forward` ignored this). Turns all 2,688 rows (+350/day) into training data *today*.
- **`ml_signal/dataset.py` (new)**: read-only `ml_collection` loader helpers — `flatten_features` (7 JSON groups → `group__key` numeric matrix, stable columns, missing→0.0, close from `raw_candle`), `label_forward_points`, `build_labeled_frame` (per-day labeling), `feature_columns`.
- **`ml_signal/train_offline.py` (new)**: `chronological_split` (leak-free, small-data-safe — the existing `trainer.train_pipeline` walk-forward needs 6mo+1mo = 7+ months → 0 folds on 2 weeks), `run_training` (XGBoost fit/eval/importance **inlined** with the same `MLConfig` params — `trainer.py` hard-imports `optuna`, an unneeded heavy dep, so it was left untouched rather than imported), and a `main()` CLI (`python -m ml_signal.train_offline`) that pulls `ml_collection`, labels, trains, and writes a model + JSON metrics report. Small-data guard: warns + marks metrics provisional, never crashes.
- **No DB writes, no schema changes, no new tables.** Pipeline reads `ml_collection` and writes only a model artifact (`ml_signal/models/`, gitignored) + `reports/ml/task183_offline_metrics.json`. Blast radius = disk only → zero risk to the live fly.io system.
- **Live inference deliberately deferred** to a future task, gated on a model that clears an AUC bar. Trade-outcome label fusion is future work too, once `trade_analytics` is large.

**Validation**: 13 new contract-level tests (`tests/unit/test_task183_ml_offline.py`) covering flatten, the forward-points labeler (win/loss/inconclusive/tail), day-boundary isolation, chronological split, and the small-data guard — fully synthetic, no live DB. **246 tests green** (233 existing untouched + 13 new). First live run on `ml_collection`: 2,688 rows → **168 labeled samples, pos-rate 0.393, AUC-ROC 0.547 (provisional)** — i.e. right at the 0.5 noise floor on ~2 weeks of mostly-flat data. Honest read: the machinery now works and XGBoost runs, but predictive value is **not proven yet**; rerun as trending/volatile days accumulate (a flat tape yields few conclusive labels — 2,520 of 2,688 rows were inconclusive chop). Top features by gain: volume-above-avg, dist-to-support, ATM total OI, OI bias, total vega.

**Status**: Implemented on `feature/TASK-183-ml-offline-labeling-training`. PR pending user review — **not merged** (user merges).

**TODOs**
- [ ] Open PR, user review, merge.
- [ ] Rerun `python -m ml_signal.train_offline` weekly; track whether AUC climbs above ~0.55 as data grows / trending days land.
- [ ] Future task: if a model clears the bar, wire live inference (`ml_predictions` / a pre-filter score) — separate PR, since that *does* touch the live path.
- [ ] Future: fuse realized trade outcomes (`trade_analytics`) as a second label signal once that table is large.
- [ ] Consider (not done): the `tp=35/sl=25/lookforward=5` label bar is strict on flat days; a looser bar would yield more labels but noisier ones — a knob to revisit with more data.

---

## 2026-07-07 16:00 · Remove the Observation Gate + Speed/IV-Crush Filters — Every Signal Trades (TASK-182)

The deferred follow-up flagged in TASK-180/181. Started from a live debug of "why only 1 trade today": pulled `ares_signals`/`trade_analytics`/`ml_collection` from Supabase and found the system had gone quiet not because detectors stopped firing but because the audit-era gates neutered them. Ground truth: 07-06 fired 8 signals, **all 8 forced observation-only** (1 breakout via Filter E's `trend_filter_enabled` counter-trend downgrade, 7 exhaustions via `exhaustion_alert_only`) — the runtime `reasons` strings named the exact gate on each. 07-07 was a clean trending session (regime held 43 candles) so only the trend-aligned continuation detector qualified, and it stopped out (−19 pts). The three fade detectors correctly found almost nothing to fade on a trending day. User's call: the paper P&L looked bad but they were profitable managing the trades by hand — the gates that "protect" by withholding trades were the regression. Remove the whole observation mechanism, and (scoping question answered explicitly: **Option 2**) the two other MEDIUM-suppressing filters too, keeping only the R:R sanity gate.

**Decisions**
- **`engine.py`**: deleted Filter A (flat-market speed filter), Filter B (anti-IV-crush), Filter D (`exhaustion_alert_only`), Filter D2 (`continuation_alert_only`) and Filter E (`trend_filter_enabled` counter-trend downgrade/suppression). The **R:R gate is the only remaining protective filter** — every fired setup is a live trade unless its risk:reward is degenerate. Dropped the `iv_lookback`/`pe_iv_lookback` buffers (existed only for Filter B) and the now-unused `Direction`/`SetupType` imports. Cooldown no longer has an `alert_only` carve-out.
- **`models.py`**: removed the `AresSignal.alert_only` field entirely — the observation concept no longer exists in the model.
- **`main.py`**: every fired signal now calls `position_manager.add_trade` unconditionally (dropped the `if signal.alert_only:` skip branch).
- **`alerts.py`**: removed the OBSERVATION-ONLY message formatting and the separate-channel routing (TASK-178) — one tradeable alert path.
- **`config_profiles.py` / `config.py` / `.env.example`**: deleted `exhaustion_alert_only`, `continuation_alert_only`, `trend_filter_enabled`, `speed_filter_window_candles`, `speed_filter_min_range_pts`, `iv_crush_lookback_size`, `iv_crush_percentile`, `iv_crush_min_samples`, and the `discord_observation_webhook_url` secret. **Kept** `continuation_enabled` (a real off-switch, unrelated to observation), the R:R gate, `time_stop_minutes`, cooldown and `tick_exit_check_interval_seconds`.
- **Detector logic verified unchanged vs the pre-observation baseline** (parent of TASK-171, 2026-07-02): breakout = cross+close-back, exhaustion = volume-climax+doji, OI-wall = approach+test+reject are all the same shape. What the audit changed *besides* the gates — stricter scoring (breakout min-score 2→3, writers 3%→10%) and SL sitting exactly at the structural level with no buffer (TASK-175, the reason the 07-07 continuation stopped at −19) — was left in place; not part of this ask.
- **Deploy note**: fly.io already runs latest `main`, so the flags were `False` in production before this; removing the machinery makes "trades always come through" structural rather than flag-dependent, so it can't silently regress again.

**Tests**: deleted `test_trend_regime_filter.py`, `test_task178_observation_discord_channel.py`, `test_engine_remediation.py` (all covered removed machinery). Reworked `test_audit_p1_tuning.py` (speed/IV-crush suppression → now-trades assertions), `test_engine_efficiency_gates.py` (exhaustion is tradeable, no `alert_only` attr), `test_task175_sl_config_obs.py` (observation-alert restyle → tradeable-alert), `test_task177_trend_continuation.py` and `test_continuation.py` (dropped `continuation_alert_only`/Filter-E cases, kept `continuation_enabled` off-switch coverage). **232 tests green.** End-to-end smoke: a MEDIUM exhaustion in a dead-flat, high-IV market now returns a live signal, sets the cooldown, and renders a normal "SIGNAL DETECTED" Discord card (no OBSERVATION).

**Follow-up (same branch/PR, user request):** re-added the speed filter's *condition* as a non-gating annotation. `speed_filter_window_candles`/`speed_filter_min_range_pts` are back in config, but the engine now only appends a `Price is FLAT — market moving under 15 points (last 15-candle range: X.X pts)` reason when the rolling range is sub-threshold — the signal still trades, it is just flagged in the Discord Reasons section. 233 tests green (+1: flat-note carried, trending-market no-note).

**Status**: Merged to `main` via [PR #28](https://github.com/dubeyshantanu2/ARES/pull/28). Local branch `feature/TASK-182-remove-observation-and-suppression-gates` deleted after merge.

**TODOs**
- [x] Open PR, user review, merge.
- [ ] Deploy is the user's own action (fly.io redeploy of `main` after merge).
- [ ] Watch live Discord: every detector's signals go straight to live trades now; the only thing that can withhold one is a degenerate R:R.
- [ ] Separate/unrelated: the 6 duplicate orphan OI_WALL `OPEN` rows at 10:10 on 07-06 (`signal_id=None`, never closed) point at a dedupe/logging defect in the position/analytics path — worth its own ticket.

---

## 2026-07-06 18:05 · Trend-Regime Filter Off by Default — All Signals Live (TASK-181)

Direct follow-up to TASK-180: once the exhaustion/continuation `alert_only` gates were live, the user saw Filter E (TASK-173's counter-trend downgrade/suppression) was still producing "OBSERVATION ONLY — NOT A TRADE" Discord cards for counter-trend HIGH-confidence signals from *any* detector (not just exhaustion), and suppressing counter-trend MEDIUM signals outright. User was unambiguous once this was explained: "we added a logic for observation trade logic which was coming in discord for last 2 days, i dont want that feature" — the whole observation-only mechanism, global scope, no per-detector carve-out. (Initially asked to confirm scope — global vs. exhaustion-only — since this removes the counter-trend protection for breakout/OI-wall too, not just exhaustion; user's clarification resolved that ambiguity in favor of the global option.)

**Decisions**
- **`config_profiles.py`**: `trend_filter_enabled` dataclass default flipped `True` → `False`. Single source of truth (same pattern as TASK-180's exhaustion/continuation consolidation, prompted by the earlier PR review comment) — no per-profile override needed since both profiles want the same value.
- **Filter E mechanism itself is untouched** in `engine.py` — same counter-trend downgrade/suppression code, just off by default. Fully testable by explicitly setting `trend_filter_enabled=True` via `dataclasses.replace()`, which is exactly what the existing mechanism tests now do.
- **Net effect**: with `exhaustion_alert_only=False`, `continuation_alert_only=False` (TASK-180) and now `trend_filter_enabled=False`, no signal from any of the 4 detectors can be tagged `alert_only` by any current mechanism — the observation-only Discord card (TASK-175/176/178) stops appearing entirely. The TASK-178 observation webhook routing code stays in place (harmless, unused unless something sets `alert_only` explicitly, e.g. future tests or a manually-triggered gate) — not removed, since the underlying capability may be wanted again later even if the auto-trigger is off.
- **Real risk accepted, explicitly**: breakout and OI-wall signals can now also fire live while counter-trend (fighting the current VWAP/PDH-PDL regime), not just exhaustion — this reintroduces exactly the risk class TASK-173 was built to gate. User's call, made with the tradeoff stated plainly beforehand.
- Tests updated: `test_trend_filter_enabled_defaults_false` (was `_true`), four counter-trend mechanism tests (`test_high_confidence_bullish_downgraded_in_downtrend`, `test_medium_confidence_bullish_suppressed_in_downtrend`, `test_high_confidence_bearish_downgraded_in_uptrend`, `test_medium_confidence_bearish_suppressed_in_uptrend`) now explicitly force `trend_filter_enabled=True` to keep exercising the mechanism; two new tests added for the live-by-default behavior (`test_counter_trend_high_passes_live_by_default`, `test_counter_trend_medium_passes_live_by_default`); `test_trend_filter_never_downgrades_aligned_continuation_signal` also forces the flag on so it still meaningfully proves continuation is exempt even when Filter E is active. 262 tests green (260 → 262).

**Status**: Merged to `main` via [PR #27](https://github.com/dubeyshantanu2/ARES/pull/27). Local branch `feature/TASK-181-disable-trend-filter-by-default` deleted after merge.

**TODOs**
- [x] Open PR, user review, merge.
- [ ] Deploy is the user's own action, as with prior tasks.
- [ ] Watch live Discord output post-deploy: every detector's signals should now go live regardless of trend alignment — no more observation-only cards from any of the 4 detectors under any current gate.

---

## 2026-07-06 17:15 · Exhaustion + Continuation Go Live (TASK-180)

User explicit call: no more time for observation-only signals — with the observation Discord channel already separated out (TASK-178), the `alert_only` safety gates on exhaustion and continuation no longer earn their keep as a "prove it before it trades" step. Flipped both to live, on both profiles, including expiry continuation (accepting that its pullback/resumption logic has zero expiry-day validation history — explicit user choice after being asked directly).

**Decisions**
- **`config_profiles.py`**: `exhaustion_alert_only=False` on both `NON_EXPIRY_CONFIG` and `EXPIRY_CONFIG`; `continuation_alert_only=False` on both; `continuation_enabled=True` on `EXPIRY_CONFIG` (previously `False` — TASK-177's expiry knobs, shorter regime/pullback windows and a higher score bar, were tuned in reserve and are now actually in effect). Dataclass field defaults on `TuningConfig` itself stay `True` — only the two profile instances changed — so any code path that constructs a bare `TuningConfig()` (existing tests, ad-hoc scripts) keeps the conservative default.
- **Important interaction, not a bug**: exhaustion is a reversal/fade detector — its signals are almost always counter-trend by construction. With `exhaustion_alert_only` no longer forcing `alert_only=True` upstream, Filter E (the trend-regime filter, TASK-173) now actually evaluates exhaustion signals for the first time: counter-trend HIGH confidence gets downgraded to observation-only, counter-trend MEDIUM gets suppressed outright. This is the exact same mechanism that motivated TASK-177 in the first place (a persistent trend blocks every counter-trend fade). Net effect: exhaustion signals are only live when they happen to align with the current VWAP/PDH-PDL regime — most won't, especially in a strong trend. Continuation signals are unaffected by this (trend-aligned by construction, Filter E never touches them per `test_trend_filter_never_downgrades_aligned_continuation_signal`).
- **Tests updated to stop depending on the flipped defaults for coverage of the underlying gate mechanisms** (which are unchanged) — `test_exhaustion_signal_is_tagged_alert_only_when_configured`, `test_continuation_alert_only_when_configured`, `test_already_alert_only_signal_skips_trend_check`, `test_observation_only_exhaustion_survives_iv_crush_filter` now explicitly force the relevant `_alert_only=True` override via `dataclasses.replace()` rather than relying on the profile default. New tests added for the now-default live behavior: `test_exhaustion_signal_is_live_by_default`, `test_continuation_consumes_cooldown_when_live_by_default`, `test_expiry_profile_runs_continuation_live`, `test_expiry_enables_live_continuation` (config test), plus `test_expiry_profile_disables_continuation_when_explicitly_off` to keep `continuation_enabled` covered as a real off-switch. 258 tests green (257 → 258, some renamed).

**Status**: Merged to `main` via [PR #26](https://github.com/dubeyshantanu2/ARES/pull/26). Local branch `feature/TASK-180-continuation-exhaustion-go-live` deleted after merge. 260 tests green (post-merge with TASK-179).

**Follow-up from PR review**: user asked why `exhaustion_alert_only`/`continuation_alert_only` were being set per-profile instead of once — consolidated to a single `TuningConfig` dataclass default (both profiles now inherit it, no duplication). User also confirmed intent directly on the PR ("from tomorrow I want the trade to come normally, not under observation") and separately clarified after seeing the Filter E caveat: **they don't want the Filter E counter-trend downgrade either** — "I want all the signals to come, like before" — this is a distinct, larger follow-up task (removing/loosening Filter E), explicitly deferred: "we will talk about it" after this PR merged.

**TODOs**
- [x] Open PR, user review, merge.
- [ ] Watch live Discord output for a few sessions: expect exhaustion signals to still mostly land in the observation channel during trending days (Filter E), and only fire live when aligned with the regime.
- [ ] Expiry continuation now live with zero real validation history — worth an early check on the first live expiry session.
- [ ] **Open follow-up**: user wants Filter E's counter-trend downgrade/suppression removed too, for "all signals like before" — scope not yet agreed (global `trend_filter_enabled=False` vs an exhaustion-only carve-out vs something else). Not started; needs a scoping conversation first given it reintroduces the exact counter-trend risk TASK-173 was built to gate.

---

## 2026-07-06 16:30 · Trend Continuation 2-Candle Resumption Confirmation (TASK-179)

Follow-up to the post-merge Dhan P&L exploration of TASK-177: user manually traced a real false signal — 2026-07-06 13:57, a BULL continuation entry that got stopped out 2 candles later — and found the cause: price had been declining for ~19 minutes straight (24458.65 high at 13:38 down to 24412.55 by 13:56), but a single 3-point up-close candle at 13:57 was enough to satisfy the resumption trigger (`close > open and close > vwap`) and fire the entry, even though the "trend" was really an unfinished slide, not a resumed rally. Explored two alternative fixes in scratchpad first — a dual-EMA(9/15) trend gate, both with and without a slope-angle filter — both back-tested substantially worse (net P&L went negative) because they lag too far behind price and cut good trades along with bad ones. The 2-candle confirmation (require the very next candle to also close in the trend direction) was the one that worked: same false trade removed, signal count 62→41, net P&L 108.0→123.7 pts, win rate 42%→63%, in an unscored scratch replay of the 23-session Dhan backtest window. TDD: `tests/unit/test_continuation.py` — updated 5 existing tests to feed the confirmation candle, added 2 new regression tests (`test_single_resumption_candle_does_not_fire`, `test_failed_second_candle_resets_pending_not_state`) — written before the implementation change. 257 tests green (255 → 257).

**Decisions**
- **New `ContinuationState.resume_pending` flag** (`detectors/continuation.py`): the first trend-aligned candle inside a pullback only arms the gate (`resume_pending = True`, no signal); the *next* candle must also close in the trend direction to fire — entry moves to that 2nd confirming candle's close/timestamp.
- **A failed confirmation doesn't reset the whole candidate** — only `resume_pending` clears; the pullback keeps tracking (extreme, candle count, timeout) so a later genuine 2-candle confirm inside the same pullback can still fire. Locked in by `test_failed_second_candle_resets_pending_not_state`.
- **Cost accepted**: entry is one candle later than before, so fill price is typically a few points worse on every trade that still fires — outweighed by the loser-count drop seen in the scratch replay (36→15 losers, same 26 winners retained).
- **Rejected alternatives** (scratchpad only, not implemented): dual-EMA(9/15) crossover as the resumption gate, with and without a slope>30°/-30° filter on both EMAs — both back-tested to a net loss (-60 to -66 pts vs the 1-candle baseline's +108) because the EMA relationship confirms too late, well after a lot of the real move has already happened.

**Status**: Merged to `main` via [PR #25](https://github.com/dubeyshantanu2/ARES/pull/25). Local branch `feature/TASK-179-two-candle-resumption-confirmation` deleted after merge.

**TODOs**
- [x] Open PR, user review, merge.
- [ ] The earlier arm-then-EMA(22)-trail exit exploration (still unimplemented, user said "I'll test it for some days") should be re-validated against this updated resumption logic before being considered for its own task.

---

## 2026-07-06 15:45 · Separate Discord Channel for Observation-Only Alerts (TASK-178)

User's main channel is getting spammed by observation-only alerts (exhaustion MEDIUM signals, the trend-filter-downgraded HIGH signals) — several of these can fire in a single session while tradeable signals are rare by design. Small, contained fix: route `alert_only` signals to a second, optional Discord webhook instead of the main one. TDD: `tests/unit/test_task178_observation_discord_channel.py` (5 tests) written before the implementation. 255 tests green (250 → 255).

**Decisions**
- **New optional secret** `discord_observation_webhook_url` (`config.py`), same convention as the existing `discord_health_webhook_url` — `None` default, `.env.example` documents it.
- **Routing in `send_discord`** (`alerts.py`): if the signal is `alert_only` *and* the observation webhook is configured, post there; otherwise fall back to the main webhook. Tradeable signals always use the main webhook, unconditionally.
- **Fallback is the safety net**: nothing changes for the current deployment until the user creates the Discord channel + webhook and sets the secret — no risk of silently dropping alerts if the new webhook is ever misconfigured or unreachable (same try/except-log pattern as the other alert senders).
- `send_trade_update` untouched — it only ever fires for tracked (tradeable) trades, since `alert_only` signals are never picked up by `PositionManager`.

**User action**: user created the Discord channel + webhook and added `DISCORD_OBSERVATION_WEBHOOK_URL` to the local `.env` (real webhook confirmed loading via `settings.discord_observation_webhook_url`). Fly secret + deploy (bundled with the still-pending TASK-177 deploy) is the user's own action, not run by the agent — Fly's depot builder was stalling on two prior attempts.

**Status**: Merged to `main` via [PR #24](https://github.com/dubeyshantanu2/ARES/pull/24). Local branch `feature/TASK-178-observation-discord-channel` deleted after merge. 255 tests green.

**TODOs**
- [x] Open PR, user review, merge.
- [x] User creates the Discord channel + webhook and sets the local `.env` secret.
- [ ] User sets the Fly secret and deploys (bundled with TASK-177) — user-owned, not run by the agent.

---

## 2026-07-06 15:10 · Trend Continuation Detector — 4th Setup, Observation-Only (TASK-177)

Follow-up to the Dhan-verified obs-signal analysis: 03→06-Jul was a 3-session grind-up with zero tradeable output, because all three existing detectors (Failed Breakout, OI Wall, Exhaustion) fade the move and the trend filter correctly blocks the counter-trend candidates they produce in a trending market. Root cause is a missing capability, not mis-tuned gates (every gate-loosening candidate was checked against Dhan data and only re-admits historically losing flow). ADR + directive written first (`directives/adr/TASK-177_trend-continuation-detector.md`, `directives/TASK-177_trend-continuation-detector.md`), then TDD: `tests/unit/test_continuation.py` (12 tests, pure state-machine unit tests) and `tests/unit/test_task177_trend_continuation.py` (7 tests, engine wiring) written before `detectors/continuation.py`. 250 tests green (231 → 250).

**Decisions**
- **New detector** `detectors/continuation.py` (`TrendContinuationDetector`, `SetupType.TREND_CONTINUATION`): state machine regime-persistence → armed → pullback → resumption. Regime uses the exact VWAP+PDH/PDL rule as engine Filter E, so signals are trend-aligned by construction and pass Filter E untouched — proven in `test_trend_filter_never_downgrades_aligned_continuation_signal`.
- **Design bug caught by TDD, fixed before merge**: the first draft used the strict Filter E formula to decide when a pullback "broke the regime." Since PDH/PDL normally bracket VWAP, that formula reduces to "any dip below VWAP is a regime break" — it would have aborted almost every real pullback immediately. Fixed by splitting the break condition: pre-arming uses the strict rule (an unproven candidate that flips isn't a real regime), but once armed, only a genuine PDL/PDH breach (a structural failure) aborts — a VWAP-side dip is the pullback itself. `test_hard_break_during_pullback_aborts` / `test_vwap_dip_during_pullback_does_not_abort` lock in the distinction.
- **Scoring**: 4-condition matrix (shallow pullback held the trend side of VWAP, resumption volume ≥1.2x/1.3x average, regime persisted ≥2x the arming minimum, room to the next opposing structural level), shared `confidence_from_score` 60% HIGH bar, `continuation_min_score` gate (2 non-expiry / 3 expiry) — below it, no signal at all.
- **SL/targets**: SL exactly at the pullback extreme, no buffer (TASK-175 convention); targets via the same shared structural target selection as breakout/exhaustion, with the standard T1-closer-than-T2 ordering fix.
- **Engine wiring**: priority slot 3 of 4 (breakout → OI wall → continuation → exhaustion), gated by `continuation_enabled` (master switch) and a Filter D2 `continuation_alert_only` observation gate mirroring exhaustion's Filter D — phase 1 ships alert-only, same "prove it before it trades" path exhaustion is still on.
- **Expiry disabled outright** (`continuation_enabled=False` on `EXPIRY_CONFIG`) until proven on non-expiry data — expiry moves die too fast for untested pullback logic.
- **Pre-merge Dhan replay** (`scratchpad/continuation_replay.py`, not committed): ran the real detector module against the 6 cached Dhan sessions (29-Jun→06-Jul) from the earlier obs-signal analysis — the only history available; a true 10-session replay would need more Dhan history than was fetched. Result: **15 signals, all bullish (matching the grind-up), all clearing the R:R gate (2.0–11.3), net +154.6 pts** under the user's trading model (40% at T1, SL→cost, runner to T2) — including one signal each on 03-Jul and 06-Jul, the exact two days that produced zero tradeable output live. This is a raw-detector number (bypasses the engine's speed/IV-crush filters, which would only remove weaker candidates), so treat it as an upper bound, but it's a strong signal the gap is real and fillable.

**Status**: Merged to `main` via [PR #23](https://github.com/dubeyshantanu2/ARES/pull/23). Local branch `feature/TASK-177-trend-continuation` deleted after merge. 250 tests green.

**TODOs**
- [x] Open PR, user review, merge.
- [ ] Run detector_scores collector fix (separate open task) before relying on live near-miss data for tuning `continuation_*` defaults.
- [ ] Accumulate ≥10 live/replayed observation signals, then a separate config-flip PR to set `continuation_alert_only=False` (phase 2).
- [ ] Tune and enable expiry-day continuation (`continuation_enabled=True` on `EXPIRY_CONFIG` with expiry-appropriate `continuation_*` values) — deferred until the non-expiry observation phase produces enough data to derive faster-candle-appropriate settings; expiry stays off blind until then.
- [ ] HIGH-exhaustion re-enable question (carried from the 2026-07-06 obs-signal analysis) remains open and separate from this task.

---

## 2026-07-06 10:41 · Observation Alert SL/Targets Restored (TASK-176)

Immediate user follow-up to the TASK-175 observation-alert restyle: the fully stripped card went too far — user wants the spot-level SL and targets back for evaluating observations against structure, while keeping the loud header and still omitting anything option-tradeable. TDD flow: updated the TASK-175 observation test to the new spec first (failing), then implementation. 231 tests green (count unchanged — one test rewritten).

**Decisions**
- **SL + T1/T2 restored** to `alert_only` alerts in both `send_discord` (embed fields) and `format_signal` (text fallback), same "(Spot Ref)" / "T1=… | T2=…" formatting as tradeable alerts.
- **Entry zone stays out** (user asked only for SL/targets; an entry range on a "NOT A TRADE" card invites exactly the #2056 mistake), and the **option sizing card stays out** (lots, option entry/SL/target) per explicit user direction.
- Header, gray color, and PositionManager non-tracking behavior unchanged from TASK-175.

**Status**: Merged to `main` via [PR #22](https://github.com/dubeyshantanu2/ARES/pull/22). Local branch `feature/TASK-176-obs-alert-sl-targets` deleted after merge. 231 tests green.

**TODOs**
- [x] Merge PR #22 and perform cleanup.

---

## 2026-07-06 10:20 · SL Buffer Removal, Observation Alert Restyle, Config Audit (TASK-175)

Follow-up to signal #2056: the user asked why the SL "hit" produced no Discord close — answer: the trend filter had made #2056 observation-only (`alert_only`), and such signals are never tracked by the PositionManager, but the alert still showed a full trade card, so it was traded manually. TDD flow: 10 failing tests first (`tests/unit/test_task175_sl_config_obs.py`), then implementation. 231 tests green (221 → 231).

**Decisions**
- **SL buffers removed (user direction, all 3 detectors)**: stop sits exactly at the structural reference — breakout level (was level ± 25/15), OI wall strike (was ± 25/15), exhaustion candle extreme (was ± 20). Config fields deleted rather than zeroed. Consequence: #2056-style trades stop 25 pts sooner; tighter risk also lets more setups pass the `min_rr_ratio` gate.
- **Observation-only alert restyle**: `alert_only` signals render with a gray "👁️ OBSERVATION ONLY — NOT A TRADE" title and no entry/SL/target/sizing fields (both the embed and the text formatter). Tradeable alerts unchanged.
- **Hardcoded → config sweep**: `breakout_deep_close_pts` (5.0), shared target-selection distances (`structural_target_min_distance_pts` 20 / `target_1_fallback_min_pts` 15 / `target_2_fallback_min_pts` 30 — the same literals were duplicated in all 3 detectors), `oi_wall_conviction_multiplier` (1.5), `oi_wall_wick_min_range_pts` (2.0), `exhaustion_extreme_volume_factor` (1.5), `exhaustion_extreme_doji_factor` (0.5), `exhaustion_level_proximity_pts` (10.0), `exhaustion_volume_history_size` (20), `trade_dedupe_tolerance_pts` (1.0), `iv_crush_min_samples` (10). All same-value in both profiles — pure refactor, zero behavior change.
- **Two latent bugs found by the sweep**: `breakout_resistance_proximity` was defined in config but never read (deleted); the OI wall wick-scoring block hardcoded 0.4 instead of using the existing `oi_wall_wick_rejection_ratio` setting (now honored — same default, so no behavior change until tuned).
- Exhaustion's volume-history size is read at construction; `main.py` applies the profile before building the engine, so this is safe (documented in the detector docstring).

**Status**: Merged to `main` via [PR #21](https://github.com/dubeyshantanu2/ARES/pull/21). Local branch `feature/TASK-175-sl-buffer-obs-alerts-config` deleted after merge. 231 tests green.

**TODOs**
- [x] Merge PR #21 and perform cleanup.
- [ ] Watch stop-out rate with buffer-less SLs — wick-outs at the exact level may argue for a small buffer via config re-introduction.
- [ ] Decide on trend-filter escalation for counter-trend HIGH signals (carried from TASK-174).

---

## 2026-07-06 09:53 · Breakout OI Scoring Fix (TASK-174)

Triggered by live signal #2056 (06-Jul 09:23, FAILED_BREAKOUT BEARISH at 24350, HIGH confidence, stopped out at 24375): 2 of its 4 confidence points came from a single OI reading (`writers_holding` at zero-change tolerance + `writers_active` at the hardcoded 3% bar), and the trend-regime filter had flagged it counter-trend (observation note only for HIGH). TDD flow: 8 failing tests first (`tests/unit/test_task174_oi_scoring.py`), then implementation. 221 tests green (213 → 221, one stale TASK-172 test updated to the new matrix).

**Decisions**
- **`writers_holding` unscored**: `atm_oi >= atm_oi_prev` is satisfied by zero change (noise), and any growth past the active threshold implies holding — scoring both double-counted one OI reading. It stays as a Discord reason string ("did not cover") for context. Deliberately *not* OR-merged with `writers_active`: since active ⊂ holding, an OR-merge would have made the growth threshold dead code.
- **`writers_active` threshold → config**: hardcoded 3.0% becomes `breakout_writers_active_min_pct` = 10.0 non-expiry / 15.0 expiry (expiry matches the stricter `oi_wall_min_oi_change_pct` stance). History: the original system used 20% for OI-wall growth; 3% was introduced with TASK-013's 6-point matrix and never tuned. Intraminute ATM OI drift of 3-5% is common noise per user's live observation. Boundary is inclusive (`>=`). Discord reason string now renders the configured value instead of a stale "3%".
- **Matrix 5 → 4 conditions** (weak volume, IV falling, writers active, deep close); `breakout_failure_min_score` stays 3, so a signal needs 3 of 4 genuine confirmations (was 3 of 5 where 2 could come from one OI reading). `confidence_from_score(max_score=4)` — every emitted breakout remains HIGH by construction (3/4 = 75% ≥ 60% band), same as post-TASK-172.
- **Replay of signal #2056 under new rules**: weak volume (1) + deep close (1) + writers active only if OI growth ≥ 10% → likely score 2 → no signal at all.
- Trend-filter escalation (blocking counter-trend HIGH instead of observation-only) explicitly deferred — separate task, needs more live data.

**Status**: Merged to `main` via [PR #20](https://github.com/dubeyshantanu2/ARES/pull/20). Local branch `feature/TASK-174-breakout-oi-scoring` deleted after merge. 221 tests green.

**TODOs**
- [x] Merge PR #20 and perform cleanup.
- [ ] Watch live breakout signal frequency — 10% may need loosening if signals dry up entirely.
- [ ] Decide on trend-filter escalation for counter-trend HIGH signals (deferred from this task).

---

## 2026-07-03 02:11 · Audit P2 Structural: Trend-Regime Filter & WS Tick Exits (TASK-173)

Implemented 2 of the 5 P2 "structural" items from the 2026-07-02 trade-efficiency audit (items 16 and 18; 14–15 stay `[SKIP]`, 17's full threshold sweep remains separate open scope). TDD flow: failing tests first (TypeError on the new `tick()` params, ModuleNotFoundError on the new `fetchers/tick_feed.py`, AttributeError on the new main.py helper), then implementation. 213 tests green (32 new since TASK-172's 181).

**Decisions**
- **Trend-regime filter (item 16)**: new engine Filter E derives regime from VWAP + PDH/PDL position — uptrend when close is above both VWAP and PDL, downtrend when close is below both VWAP and PDH, otherwise ambiguous (no action). Counter-trend HIGH confidence signals are downgraded to observation-only (`alert_only=True`, reusing the exact convention exhaustion's Filter D already established) rather than discarded; counter-trend MEDIUM signals are suppressed outright, matching the speed/IV-crush filters' existing MEDIUM-suppression convention. New `trend_filter_enabled` config flag (default `True`, both profiles). `AresEngine.tick()` gained optional `pdh`/`pdl` params (default `None`) so the filter no-ops — rather than raising — for any call site that omits them; all 3 pre-existing test files calling `tick()` with the old 5-arg signature needed no changes.
- **WebSocket tick feed (item 18)**: new `fetchers/tick_feed.py` wraps dhanhq's bundled `MarketFeed` WS client (confirmed present in the installed SDK — no new dependency) in Ticker mode (lowest bandwidth, LTP only) subscribed to the existing `settings.security_id`/`IDX` instrument. Runs on dhanhq's own background thread; latest LTP cached behind a lock. Purely additive: `main.py`'s new `_sleep_with_tick_exits` helper replaces the flat 60s `asyncio.sleep` — when the feed is active it wakes every `tick_exit_check_interval_seconds` (default 2.0s) and calls the *existing* `PositionManager.update_trades(price)` (a tick is just a degenerate single-price candle, so no new exit-check method was needed — pure reuse of the TASK-172 intrabar logic). SL_HIT still clears the engine cooldown, same as the 60s path. If the feed fails to start or errors out, `main.py` logs a warning and the loop behaves exactly as it did pre-TASK-173 (REST-only). The feed is stopped at session end and restarted alongside the REST clients on the existing 401/auth credential-reload path, since it authenticates with the same token.
- Deliberately did not touch `[SKIP]` items 14 (premium tracking) and 15 (per-detector cooldowns), and left item 17 (full ml_collection threshold sweep) as separate open scope per user direction this session.

**Status**: Merged to `main` via [PR #19](https://github.com/dubeyshantanu2/ARES/pull/19). Local branch `feature/TASK-173-p2-trend-regime-ws-exits` deleted after merge. 213 tests green (32 new). Coverage on touched modules: config_profiles 100%, `fetchers/tick_feed.py` 100%, engine 99% (one pre-existing unreachable branch, unrelated to this change). `main.py`'s new `_sleep_with_tick_exits` helper is fully unit-tested; the rest of `main.py`'s orchestrator loop remains integration-only, as it was before this task.

**TODOs**
- [x] Merge PR #19 and perform cleanup.
- [ ] Validate trend-regime filter and WS tick exits against live Discord output over the next sessions.
- [ ] Full threshold sweep against ml_collection dataset (audit item 17, remaining scope).

---

## 2026-07-03 01:25 · Audit P1 Tuning & Data-Quality Fixes (TASK-172)

Implemented the P1 block from the 2026-07-02 trade-efficiency audit (items 8, 10–13; item 9 time-of-day gates remains `[SKIP]`). TDD flow: failing tests first (import error + assertion failures confirmed), then implementation. 181 tests green (40 new/updated since TASK-171's 151).

**Decisions**
- **Breakout gate (item 8)**: `closed_back` removed from the failure score — it is the mandatory trigger and counting it gave every failure a free point. `breakout_failure_min_score` default 2→3 on the new 5-condition matrix. Consequence: every emitted breakout is now HIGH by construction (3/5 = 60% bar); the old "MEDIUM" breakouts are rejected outright rather than merely suppressed in flat markets, which is stricter.
- **Anti-IV-crush v2 (item 10)**: HIGH confidence exempt; symmetric via a new `pe_iv_lookback` (bullish→CE IV, bearish→PE IV); lookback 20→60 samples (~1 hour of polls), percentile + size configurable (`iv_crush_percentile`, `iv_crush_lookback_size`). Observation-only (alert_only) signals bypass the filter — they're never traded and suppressing them would lose exhaustion observation data.
- **Intrabar exits (item 11)**: `update_trades(spot, candle_high, candle_low)` — SL/T1/T2 touch checks use candle extremes (falls back to spot when omitted). Two accounting rules: *fill-at-level* (exits logged and alerted at the touched stop/target price, not the detecting close — symmetric honesty: stops no longer bleed detection slippage, T2 exits no longer overstate profit) and *optimistic same-candle resolution* (candle spanning both stop and target = target hit). Targets are checked first; with close-only fallback the checks are mutually exclusive, so legacy behavior is preserved.
- **Confidence standardization (item 12/19)**: shared `models.confidence_from_score(score, max_score)` — HIGH at ≥60% of matrix. OI wall & exhaustion HIGH bar moves 2/4→3/4. Speed filter window/threshold now `speed_filter_window_candles`/`speed_filter_min_range_pts` in config profiles.
- **signal_id join fix (item 13/17)**: `log_signal` captures the inserted `ares_signals.id` into `signal.db_id` (new `AresSignal` field); `log_entry` writes it to `trade_analytics.signal_id` (bigint FK-style column already in schema — no migration). NULL only if the signal insert itself failed.
- **Timestamp tz fix (item 13/18)**: new `storage.to_utc_iso()` — naive timestamps are labeled IST (+05:30) then converted to UTC before write; aware timestamps convert without re-labeling. Applied to `ares_signals.timestamp` and `trade_analytics.entry_timestamp`; exits were already real UTC.
- **add_trade dedupe (item 13 / finding 4)**: skip a new trade if a non-closed active trade has the same setup_type + direction and entry within 1.0 pt (covers both double-call and restart-retrigger scenarios; re-entry after a close is unaffected).

**Status**: Merged to `main` via [PR #18](https://github.com/dubeyshantanu2/ARES/pull/18). Local branch `feature/TASK-172-audit-p1-tuning` deleted after merge. 181 tests green; coverage on touched modules: engine 99%, position_manager 99%, storage/models/config_profiles/breakout/exhaustion 100%, oi_wall 97% (pre-existing gaps).

**TODOs**
- [x] Merge PR #18 and perform cleanup.
- [ ] Validate new gates against live Discord output over the next sessions (P1 header's original caveat).
- [ ] Full threshold sweep against ml_collection dataset (audit item 17, remaining scope).
- [ ] Untagged P0 items pending decision: distinct BREAKEVEN exit type, candle timestamp dedup.

---

## 2026-07-02 19:40 · Audit P0 Efficiency Gates (TASK-171)

Implemented the four `[TODO]`-tagged P0 items from the 2026-07-02 trade-efficiency audit. TDD flow: 10 failing tests written first, then minimal implementation.

**Decisions**
- **R:R gate** (engine Filter C): reject signal when `reward/risk < min_rr_ratio` (new config, 1.0 both profiles). Risk = |trigger−SL|, reward = |trigger−T1|. Degenerate SL placement (risk ≤ 0) always rejected.
- **Exhaustion observation mode** (engine Filter D): `exhaustion_alert_only=True` tags exhaustion signals `alert_only` (new `AresSignal` field). `main.py` alerts + logs them but skips `add_trade`; alert-only signals do NOT consume the engine cooldown so they can never block a tradeable setup.
- **Time-stop** (`PositionManager._apply_time_stop`): OPEN trade older than `time_stop_minutes` (45 non-expiry / 30 expiry) without T1 → SL tightened to entry. Trade stays alive (multi-day carry intact); exits caused by the tightened stop are labeled `TIME_STOP`, never `T1_HIT`. In-memory `_time_stopped` flag only — no schema change; flag cleared if T1 is genuinely hit.
- **Cooldown reset after stop-out**: `update_trades` now returns `(trade_id, update_type)` events; `main.py` calls `engine.clear_cooldown()` on any `SL_HIT` so re-entry is unlocked immediately.
- **Backtest validation** (audit item 17, first pass): replayed last 10 days of trades against ml_collection minute data under the trader's 40/60 execution model — net -162.8pts → -36.7pts with gates active (10 exhaustion gated, 3 R:R-gated, time-stop zeroes drift losses). Full parameter sweep vs ml_collection remains open.
- `[SKIP]`-tagged audit items (time-of-day gates, option premium tracking, per-detector cooldowns) intentionally not implemented.

**Status**: Merged to `main` via [PR #17](https://github.com/dubeyshantanu2/ARES/pull/17). Local branch `feature/TASK-171-audit-p0-efficiency-fixes` deleted after merge. 151 tests green (10 new). Coverage on touched modules: engine 99%, position_manager 98%, config_profiles/models 100%.

**TODOs**
- [x] Merge PR #17 and perform cleanup.
- [ ] Full threshold sweep against ml_collection dataset (audit item 17, remaining scope).
- [ ] Monitor TIME_STOP/observation-only behavior in the next live sessions; tune `time_stop_minutes` with fresh data.

---

## 2026-07-02 18:30 · Multi-Day Trade Carry Fix + Trade Efficiency Audit (TASK-170)

Ran a full trade-efficiency audit (repo + Supabase live data, Jun 24 – Jul 2). Discovered `PositionManager._initialize_db` wiped all previous-date `active_trades` rows at startup, contradicting the intended multi-day tracking (ride trades until T1/T2/SL for later analysis). Live impact: 12 of 29 `trade_analytics` rows permanently stuck in `OPEN` with no exit logged.

**Decisions**
- Removed the previous-date deletion block from `_initialize_db`; all rows with state not in (`CLOSED`, `STOPPED_OUT`) now load into memory regardless of date. Closed rows remain in the table (`trade_analytics` stays the permanent record).
- Overnight gaps are handled implicitly: the first poll next session closes gapped trades at the first tick.
- EOD force-close (an earlier audit recommendation) explicitly withdrawn — multi-day carry is intended behavior.
- Added `scratch/restore_orphan_trades.py` (local-only, dry-run default, `--apply` to write): rebuilds the 12 orphaned trades into `active_trades` by recovering T1/T2/SL from `ares_signals` via setup+direction+spot(±0.6)+timestamp(±10min) matching (29/29 match rate validated).
- Replaced the old-date-wipe unit test with multi-day carry tests: cross-date loading, T1_HIT resume with trailed SL, closed-row exclusion, and a carryover trade gapping past T2 → CLOSED.
- Full audit findings published to `docs/ARES Trade Efficiency Audit 2026-07-02.md` and mirrored to the Obsidian vault (`Projects/Ares/`). Headline: T1 reached in only 14% of trades; exhaustion detector is the main bleeder; no R:R gate; avg +6.8pts stop slippage from close-only 60s exit checks.

**Status**: Merged to `main` via [PR #16](https://github.com/dubeyshantanu2/ARES/pull/16). Local branch `feature/TASK-170-multi-day-trade-carry` deleted after merge. 141 tests green on `main`.

**TODOs**
- [x] Merge PR #16 and perform cleanup.
- [ ] Run `scratch/restore_orphan_trades.py --apply` after human confirmation to resurrect the 12 orphaned trades.
- [ ] Work the audit P0 backlog: R:R gate, time-stop/momentum target, exhaustion gating, BREAKEVEN exit type, candle dedup, cooldown reset after SL.

---

## 2026-07-02 14:10 · OI Wall Detector Confirmation-Candle Requirement (TASK-169)

Audited two weak/false OI Wall Rejection alerts (#2599, #0308) and found the detector's core flaw: it fired on a single candle's shallow touch of the wall, with no follow-through requirement. Rewrote `OIWallDetector` to require a confirming second candle before emitting a signal, mirroring the stateful pattern already used in `ExhaustionDetector`.

**Decisions**
- Converted `OIWallDetector.detect()` (stateless) to `OIWallDetector.update()` (stateful), tracked via `self.pending_setup`.
- A wall touch only becomes a candidate if it shows a genuine wick rejection ($\ge 40\%$ of candle range) — closes red/green alone no longer qualifies.
- The signal only fires if the *next* candle confirms by closing beyond the candidate candle's high/low; unconfirmed candidates expire after exactly one follow-up candle (no indefinite pending state).
- Updated `engine.py` call site from `.detect(...)` to `.update(...)`.
- Rewrote `tests/unit/test_oi_wall.py` detect-flow tests into two-call confirmation flows; added coverage for confirmed/unconfirmed bearish and bullish setups, candidate expiry, and rejection of candles lacking a genuine wick.
- Stop-buffer and confidence-bar tuning (also flagged in the audit) explicitly deferred to a future session.
- **Review follow-up**: moved the wick rejection ratio out of a hardcoded constant into `config_profiles.py` as `oi_wall_wick_rejection_ratio` (0.4 in both profiles), per reviewer request to keep it tunable. Also removed the committed `scratch/oi_wall_audit_20260702.md` audit file from the PR (scratch/ is local-only), added `scratch/` to `.gitignore`, and logged a `TODO.md` item to clean up any pre-existing tracked scratch files.

**Status**: Merged to `main` via [PR #15](https://github.com/dubeyshantanu2/ARES/pull/15). Local branch `feature/TASK-169-oi-wall-confirmation-candle` deleted after merge.

**TODOs**
- [x] Merge PR for `feature/TASK-169-oi-wall-confirmation-candle` and perform cleanup.
- [ ] Revisit `oi_wall_stop_buffer` (currently 25pts NON_EXPIRY) and the confidence HIGH threshold (currently score >= 2) per the audit's remaining findings.
- [x] Audit `scratch/` for files still tracked in git from before the `.gitignore` change and remove them. Done 2026-07-20 — surfaced while wiring up CI, since a bare `pytest` collected them and failed 8 tests.

---

## 2026-07-02 00:35 · Option IV Ingestion Bug and Sluggish Market Filters

Fixed a silent IV and Greek parsing bug in the option chain fetcher and ML live predictor. Integrated a 15-minute rolling range speed filter and an Anti-IV Crush filter in the core execution engine to prevent entries in sluggish market conditions where theta decay dominates.

**Decisions**
- Corrected option chain parsing in `OIFetcher` and `LiveRunner` to use Dhan API's native `"implied_volatility"` key.
- Nested Greek metrics extraction inside the `"greeks"` sub-dictionary for the live XGBoost prediction runner.
- Added a 15-minute Nifty Spot rolling range filter in `AresEngine` to suppress `MEDIUM` confidence setups when range is $< 15.0$ points.
- Added an IV percentile lookback filter in `AresEngine` to suppress Call entries when current IV falls in the top 90% of its 20-candle lookback.
- Added new unit test files `test_oi_fetcher.py`, `test_ml_live.py`, and `test_engine_remediation.py` to maintain 100% test coverage.

**TODOs**
- [x] Merge PR #14 and verify.
- [ ] Implement the styling enhancement to visually flag "Paper Sizing Only" signals on Discord when suggested lots is 0.

---

## 2026-07-02 00:33 · Workspace Rules Git and PR Flow Consolidation

Merged the separate **Commit & Push** and **Raise PR** steps in `.agents/AGENTS.md` into a single, unified step 3 to streamline the pipeline workflow for future agent sessions.

**Decisions**
- Combined the branch pushing and PR creation instructions into a single cohesive Step 3 under Section 2 of `AGENTS.md`.
- Renumbered the **Merge Cleanup** step to Step 4.
- Updated `CHANGELOG.md` to reflect this change.

**TODOs**
- [ ] Raise PR and verify.

---

## 2026-07-01 00:02 · Discord Alert Bold Markdown Formatting Fix

Fixed a bug in `alerts.py` where bold (`**`) styling inside Discord alerts was displayed literally or incorrectly because the entire alert details were wrapped inside a ````diff` code block. Closed the code block after the header line to allow Discord to correctly parse and render bold markdown.

**Decisions**
- Closed ````diff` blocks immediately after the color-coded header line in `format_signal` and `send_trade_update`.
- Kept raw unicode emojis for consistency and layout structure.
- Re-run and verified the test suite.

**TODOs**
- [x] Merge PR #13 and verify.

---

## 2026-06-30 23:45 · Updated README with Option Sizing, Confidence Scoring, and Testing details

Updated the main `README.md` documentation to reflect recent changes to ARES, including option sizing & delta-based strike selection, upgraded 6-point/4-point dynamic confidence scoring matrices for detectors, dynamic targets for the OI Wall Rejection detector, and instructions for running the newly achieved 100% test coverage unit test suite.

**Decisions**
- Documented `options_math.py` integration, explaining delta strike selection (target 0.45, range 0.45-0.55), capital-aware ingress, and risk-managed lot sizing formulas.
- Updated the "Detection Strategies" section in `README.md` to detail the upgraded 6-point scoring for Failed Breakout and the 4-point dynamic scoring for OI Wall Rejection and Exhaustion Reversal.
- Added pytest execution guidelines under a new "Running Unit Tests" subsection in the Setup and Deployment section.
- Added `options_math.py` to the tree under the "Project Structure" directory layout.

**TODOs**
- [x] Merge PR #12 and verify.

---

## 2026-06-30 19:55 · Redeployed ARES to Mumbai (bom) & Updated PR Workflow Rules

Redeployed the ARES application (`ares-xzy-gq`) back to the Fly.io Mumbai (`bom`) region from Singapore (`sin`) to resolve Discord signal/response latency issues. In addition, updated the repository's `.agents/AGENTS.md` guidelines to require detailed PR descriptions outlining the Problem, Solution, and Testing/Verification performed.

**Decisions**
- Redeployed ARES to the `bom` region via `fly deploy` using the existing `fly.toml` configuration.
- Verified the machine version `61` in the `bom` region.
- Appended the PR description workflow requirements under step 4 of Section 2 in `.agents/AGENTS.md`.
- Merged the rule change to `main` and cleaned up the local feature branch `feature/TASK-165-redeploy-bom`.

**TODOs**
- [x] Merge PR #11 and verify deployment.
- [x] Merge the rules updates to `main` and perform local branch cleanup.

---

## 2026-06-29 21:40 · Discord Alert Formatting Upgrades

Refactored the Discord signal alert and trade update alert formatting in `alerts.py` to use textual emoji shortcodes (e.g. `:clock3:`, `:round_pushpin:`, `:white_check_mark:`, `:octagonal_sign:`, `:dart:`, `:zap:`, `:star:`, `:triangular_ruler:`, `:1234:`, and `:pencil:`) and bold tags around values for high visual contrast and modern appearance. Removed the horizontal divider trailing lines and indented Option Sizing Calculator fields.

**Decisions**
- Relayout signal template formatting with custom emoji shortcodes.
- Apply bold tags to all entry, stop-loss, target, and status values.
- Keep the ````diff```` wrapper to enable syntax coloring where needed, but align emojis and bolds to render gracefully.
- Remove horizontal divider lines `━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━` at the end of alerts to reduce alert vertical size.

**TODOs**
- [ ] Merge PR for feature branch `feature/TASK-164-discord-alert-formatting` and perform cleanup.

---

## 2026-06-29 18:02 · Dynamic Structural Targets for OI Wall Rejection

Implemented dynamic structural target selection for the `OI_WALL_REJECTION` setup in `OIWallDetector` (aligning it with breakout and exhaustion detectors). The system now identifies the next significant support/resistance levels from the option chain and structural data to set realistic exit points instead of fixed offsets.

**Decisions**
- Upgraded the `OIWallDetector.detect` and `_build_signal` methods to accept the structural `levels` list.
- Configured dynamic target selection with a minimum 20-point target proximity filter and proximity-based sorting.
- Maintained a fallback to configured fixed target offsets (`settings.target_1_pts` / `settings.target_2_pts`) if structural levels are unavailable or too tight.
- Updated `engine.py` to correctly forward the `levels` list during the engine tick evaluation.

**TODOs**
- [ ] Merge PR for feature branch `feature/TASK-163-oi-wall-dynamic-targets` and perform cleanup.

---

## 2026-06-29 14:25 · 100% Test Coverage & Workspace Rules

Upgraded the project unit test suite to achieve 100% line coverage on all target logic and adapter files. Designed a pre-import reloading patch for the Supabase create_client connection to isolate DB persistence. Added project-scoped rules for automatically executing the Global Development Pipeline in the ARES workspace.

**Decisions**
- Isolate external integrations (Dhan API and Supabase) by reloading imports within mock decorators.
- Enforce the Global Development Pipeline rules by creating a project-scoped AGENTS.md file in the workspace root.
- Validate all retry patterns and exception paths (such as event loop runtime failures) within the testing suite.

**TODOs**
- [x] Merge PR #8 and perform local branch merge verification and cleanup.

---

## 2026-08-10 13:30 · Secrets Schema Default Values & Dynamic Model Auto-Versioning (TASK-208)

Fixed a fatal pydantic `ValidationError: discord_webhook_url: Field required` when running headless offline ML model training (`python -m ml_signal.train_offline`) in GitHub Actions, and implemented dynamic model auto-versioning (e.g. `v1.joblib` -> `v2.joblib` on retrain).

**Decisions**
- Added empty string defaults (`""`) to `discord_webhook_url`, `supabase_url`, and `supabase_key` in `config.Secrets`.
- Implemented `discover_latest_model` and `get_next_model_version_and_path` in `ml_signal.predictor` to auto-increment newly trained artifacts to `v{N+1}.joblib` on retrain.
- Updated `SignalPredictor` to dynamically discover and load the highest versioned model, tagging predictions with the active version string.
- Wired `main.py` and `alerts.py` to display the active model filename in initialization banners and Discord alerts.
- Removed `ml_signal/models/*.joblib` from `.gitignore` so newly trained versioned model artifacts are committed and tracked properly.
- Added unit test suites `tests/unit/test_task208_secrets_defaults.py` and `tests/unit/test_task208_model_autoversion.py`.
- **Live Verification**: Dispatched GitHub Actions training workflow `ml_training.yml` (run `31370677830`). The job completed successfully in 1m33s, generated and pushed `ml_signal/models/v2.joblib` and `reports/ml/v2_offline_metrics.json` to `main`. `SignalPredictor` dynamically verified loading `v2.joblib`.

**TODOs**
- [x] Merge PR #71 and perform local branch merge verification and cleanup.

---

## 2026-09-05 13:40 · TASK-073 OI Wall Entry Decoupling Directives

Merged documentation directives for MANM-73/TASK-073 define a proposed two-phase OI-wall flow: directional wall bias first, delayed entry qualification second, and unchanged central risk construction after qualification. The vault note [[TASK-073 OI Wall Entry Decoupling Design]] now mirrors the ADR and implementation spec from PR #102.

**Decisions**
- Keep the initial OI-wall rejection as tracking-only `OIWallBias`; it must not create an order, start cooldown, or apply SL/T1/T2.
- Require three same-wall qualifying snapshots, favourable excursion, and a secondary defended-side re-test before building an `AresSignal`.
- Persist bounded `oi_wall_context` telemetry for signal, trade analytics, and ML collection paths, including non-entry states.
- Treat replay of the 18 reviewed trades as a release gate before live enablement.

**TODOs**
- [x] Human-review and approve the proposed ADR before routing implementation.
- [x] Merge PR #102.

---

## 2026-09-05 16:50 · TASK-073 Decoupled OI Wall Entry Filter Implementation

Implemented the decoupled stateful entry filter architecture defined in ADR-073 (PR #102) to eliminate premature 2nd-candle whipsaws while strictly preserving the existing central stop-loss and risk framework.

**Decisions**
- Implemented `OIWallEntryFilter` state machine (`TRACKING` -> `PERSISTENT` -> `INTERACTED` -> `RETEST_READY` -> `QUALIFIED` -> `CONSUMED`/`EXPIRED`) in `detectors/oi_wall_entry.py`.
- Refactored `OIWallDetector.update()` to return `Optional[OIWallBias]`, keeping detector state lightweight and isolated.
- Wired `engine.py` to route `OIWallBias` through `OIWallEntryFilter.process()` to emit `AresSignal` only upon full confirmation. Handled deterministic acknowledgement order and cooldown resets.
- Added opt-in `send_watchlist_alert` Discord alerts on initial persistence/interaction to give pre-trade situational awareness.
- Formatted `send_discord()` alerts with comprehensive wall telemetry (wall price, excursion, distance to wall, dynamic stop relation).
- Added `oi_wall_context` telemetry propagation across `AresSignal`, `Storage.log_signal`, `AnalyticsLogger.log_entry`, and `ml_signal.collector.snapshot()`.
- Added migration `migrations/2026-09-05-task073-oi-wall-entry-telemetry.sql` and updated `schema.sql` / `ml_signal/schema.sql`.
- Added new test suites `test_task073_oi_wall_entry.py` and `test_engine_oi_wall_entry.py`. Full unit test suite passes (414 passed).

**TODOs**
- [x] Pass all unit tests (414/414 passed).
- [ ] Open implementation PR and request user merge.

---

## 2026-09-06 00:08 · TASK-073 Historical Replay Gate Retired

Human direction retired the TASK-073 historical replay gate after repository review found no equivalent historical replay runners or fixtures for breakout, continuation, exhaustion, or expiry-detector trade paths. The invalid 18-trade replay remains documented only as an audit finding, not acceptance evidence.

**Decisions**
- Skip the 18-trade historical replay requirement for MANM-73.
- Validate the entry-filter repair through the same standard used elsewhere in ARES: focused unit tests and engine integration tests against existing detector, risk, cooldown, priority, acknowledgement, and telemetry behavior.
- Remove the obsolete replay success report rather than regenerating another report from incomplete inputs.
- Final entry-filter behavior now requires a defended re-test to arm a candidate, then a later directional confirmation candle: bearish CE confirmation must close below its own open and below the candidate low; bullish PE confirmation must close above its own open and above the candidate high. Flat candles and equality with the candidate extreme do not confirm.
- Wall identity changes clear interaction/re-test geometry before consumed-wall checks, so alternating CE/PE walls do not share terminal state. Same-wall `EXPIRED` decisions preserve their status and rejection reason across later evaluations.

**TODOs**
- [x] Code Generator removed replay runner/fixture from release-gate scope.
- [x] Documentation records the final entry-filter behavior after implementation lands.

---

## 2026-09-12 22:40 · TASK-155 ML Training Architecture Refactor & Walk-Forward Validation

Drafted ADR-155 detailing the complete architectural decoupling of self-labeled market-movement vs realized-trade outcome training pipelines, purged and embargoed walk-forward cross-validation engine, 4 data leakage invariant guards, small-sample ($N=232$) starvation analysis with a two-stage hybrid transfer strategy, and a hard production promotion gate.

**Decisions**
- Decouple training into two distinct pipelines: `MarketMovementPipeline` (continuous triple-barrier forward labeling across 14,823 snapshots) and `TradeOutcomePipeline` (realized trade execution outcomes).
- Replace fragile single chronological holdout split (which showed test AUC of 0.418 on 47 samples) with expanding/rolling $K$-fold walk-forward cross-validation ($K \ge 4$) with purging and embargo buffers.
- Enforce four hard data leakage invariant guards (`assert_no_outcome_leakage`, `assert_chronological_integrity`, `assert_train_test_purged`, and duplicate snapshot deduplication).
- Formalize that $N=232$ trades is mathematically insufficient for standalone high-capacity XGBoost; architect a two-stage hybrid transfer model where Stage 1 representation model informs Stage 2 regularized shallow trees (`max_depth=2`, L1/L2 shrinkage).
- Implement a hard production promotion gate in `ml_signal/promotion_gate.py` blocking model promotion based on single splits or sub-threshold out-of-fold metrics ($\text{AUC} < 0.55$, $\text{Brier} > 0.23$).

**TODOs**
- [ ] Human review and approval of ADR-155.
- [ ] Code Generator Agent implementation of `ml_signal/validation.py`, `ml_signal/leakage_guards.py`, `ml_signal/promotion_gate.py`, decoupled pipelines, and test suites.
