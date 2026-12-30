# ADR — TASK-20261230: OI Wall Retest Integrity & Adaptive Extended-Entry Gate Fixes

**Date:** 2026-12-30
**Status:** Implemented (Pure Bug Fixes Only — zero new gates, zero new config fields)
**Related Problem Brief:** [`directives/briefs/TASK-20261230_oi-wall-retest-and-adaptive-gate_problem-brief.md`](../briefs/TASK-20261230_oi-wall-retest-and-adaptive-gate_problem-brief.md)
**Supersedes / Amends:**
- `TASK-073` (`59cb218c`, 2026-09-05) excursion anchor calculation in `detectors/oi_wall_entry.py`
- `302e8529` (2026-09-30) retest candle direction-only rejection check in `detectors/oi_wall_entry.py`
- `TASK-20261222` (`9f81c3c`, 2026-12-22) adaptive extended-entry continuation gate in `detectors/oi_wall_entry.py`

---

## 1. Context

On **2026-12-30**, live production telemetry (`ml_collection` `#41447`–`#41454` and `#41505`–`#41518`) revealed two failure modes in `OIWallEntryFilter` and the adaptive extended-entry gate:

1. **False Block (`09:48–09:49 IST`, `CE:25500` Bearish):**
   A strong secondary rejection bar (`O=25492.75, H=25496.30, L=25479.70, C=25480.00`, `body=12.75 pts`, `range=16.60 pts`, `body/range=0.7681`, `dist=20.0 pts`) was deferred into `PENDING_PULLBACK` because:
   - `momentum` (`signed_er = -0.0742`, `move_3m = -5.55`) penalizes the required prior rally into the wall;
   - `premium` skipped both `lookback=3` and `lookback=5` (`signed_d_spot < MIN_SPOT_MOVE_PTS = 6.0`) and emitted the misleading fallback `"missing_or_stale_same_contract_history"`;
   - `room` enforced `target_2_fallback_pts = 40.0`, which cannot be satisfied against an opposing wall `50 pts` away once price closes `>= 16 pts` from the defended strike (`30.0 < 40.0`).
   At `09:49`, spot dumped `-12.40 pts` to `25467.60` with no pullback and the strike shift hard-expired the wait.

2. **False Secondary Retest (`10:53 IST`, `#0595`, `PE:25350` Bullish):**
   - `10:45` (`L=25362.10, C=25368.20`) armed `INTERACTED` at `+18.20 pts` from `25350`.
   - `10:46` (red bar, `H=25371.50`) only ticked `+3.30 pts` above `initial_interaction_price`, but `candle.high - strike = 21.50 >= 20.0` armed `RETEST_READY`.
   - `10:52` (`L=25345.95`) was the first true touch of `25350`, and `10:53` (a `0.35 pt` doji, `25350.60 → 25350.95`) fired `#0595`.

No database schema, broker API, or execution-layer contracts change in this ADR.

---

## 2. Decisions

### Decision 1 — Interaction-Anchored Excursion (`detectors/oi_wall_entry.py`)
**Change:** In `OIWallEntryFilter.update()` (line 954), measure `current_excursion` from `self.initial_interaction_price` instead of `strike`, clamped at `>= 0.0`. Fall back to `strike` only if `self.initial_interaction_price is None`.

```python
anchor_price = (
    self.initial_interaction_price
    if self.initial_interaction_price is not None
    else strike
)
raw_excursion = (anchor_price - candle.low) if is_bearish else (candle.high - anchor_price)
current_excursion = max(0.0, raw_excursion)
if current_excursion > self.favourable_excursion_pts:
    self.favourable_excursion_pts = current_excursion
```

**Why:** A secondary retest requires price to move *away from the interaction point* by `oi_wall_min_excursion_pts` (`20.0` non-expiry / `15.0` expiry) and then return. Measuring from `strike` conflates approach distance (`oi_wall_test_distance`) with post-interaction bounce distance.

**Impact on 2026-12-30 `10:45–10:46`:**
- `anchor_price = 25368.20`
- `10:46` `candle.high = 25371.50` → `current_excursion = 3.30 pts` (`< 20.0`) → remains `INTERACTED` (does **not** arm `RETEST_READY`).

**Impact on existing tests:**
- Audit `tests/unit/test_task073_oi_wall_entry.py` and `tests/unit/test_task188_oi_wall_wick_gate.py` for cases that relied on `strike`-anchored excursion. Update any fixture that expected an outer-edge interaction to arm `RETEST_READY` without actually bouncing `>= oi_wall_min_excursion_pts` from `initial_interaction_price`. (Note: the post-consumption re-arm cooldown check uses distance from `strike` and is intentionally untouched by this change.)

---

### Decision 2 — Minimum Retest Rejection Body (`DROPPED`)
**Status:** **Explicitly dropped / rejected** per human direction (*"Do not add new gates in this now please. Let's just work on bugs now."*).
No new `oi_wall_min_retest_body_pts` config field was added, and `config_profiles.py` was left completely untouched. Fixing Decision 1 (interaction-anchored excursion) already resolves the `2026-12-30 10:45–10:46` false `RETEST_READY` arming behind `#0595`.

---

### Decision 3 — Structural Room Floor Uses T1 (`25.0 pts`), Not T2 (`40.0 pts`) (`detectors/oi_wall_entry.py`)
**Change:** In `_structural_room_for_continuation()` (line 179), change:

```python
# Before
min_room = float(getattr(oiw_levels, "target_2_fallback_pts", 40.0))

# After
min_room = float(getattr(oiw_levels, "target_1_pts", 25.0))
```

**Why:** On Nifty's `50.0 pt` strike grid, adjacent strikes commonly carry opposing OI walls (e.g., `CE:25500` and `PE:25450`). An extended rejection closing `16–20 pts` from the wall leaves only `30–34 pts` to the opposing wall, making a `40.0 pt` T2 floor mathematically impossible while `T1` (`25.0 pts`) is still reachable.

**Impact on 2026-12-30 `09:48`:**
- Distance to `25450` support = `30.0 pts >= 25.0` → `room_ok = True` (`"sufficient_structural_room"`).

**Risk / Tradeoff:** Lowering the room floor from `40.0` to `25.0` lets extended entries fire with less cushion before T2. The opposing wall at `T1` distance still allows full T1 profit-taking (`+25 pts`), while keeping fail-closed coverage checks for missing/incomplete forward OI strikes intact.

---

### Decision 4 — Single-Bar Reversal Impulse & `1m` Lookback (`DROPPED`)
**Status:** **Explicitly dropped / reverted** per human direction (*"please dont make changes which will change the dynamics. lets fix the bug only."*).
Both `_directional_efficiency_and_move` and the `(3, 5)` lookback tuple in `_option_responsiveness_for_continuation` remain identical to `origin/staging`. Option B was not selected.

#### **Option A (Recommended) — Single-Bar Reversal Impulse Fallback + `1m` Option Responsiveness**
Keep the existing 3m/5m continuation check intact, and allow a **single-bar reversal impulse** fallback when the multi-bar check fails:
- **Momentum fallback (`_directional_efficiency_and_move`):** If the 3m/5m check fails, check the confirmation bar itself:
  - `candle_range = float(candle.high) - float(candle.low)`
  - `signed_body = (float(candle.close) - float(candle.open)) * sign`
  - `ext_body = float(getattr(cfg, "oi_wall_extended_body_pts", 8.0))`
  - Pass with reason `"strong_reversal_impulse"` when `candle_range > 0.0`, `signed_body >= ext_body`, and `(signed_body / candle_range) >= 0.65`.
  - *(Note: `09:48` had `signed_body = 12.75`, `candle_range = 16.60`, `ratio = 0.7681 >= 0.65` → passes.)*
- **Option responsiveness fallback (`_option_responsiveness_for_continuation`):** Change lookback tuple from `(3, 5)` to `(3, 5, 1)` (preserving 3m/5m priority and trying `1m` only when neither 3m nor 5m has a qualifying `signed_d_spot >= MIN_SPOT_MOVE_PTS`).
  - *(Note: `09:48` had `signed_d_spot_1m = +12.55 pts >= 6.0`.)*
  - Keeps all fail-closed protections: same-contract expiry/strike/type match, `spot_from_chain` check, `delta_sign_mismatch`, `expected_move >= iv_gate_min_expected_d_ltp`, and `capture_ratio >= RESPONSIVE_OVERRIDE_CAPTURE_RATIO (0.75)`.

**Pros:** Preserves `PENDING_PULLBACK` protection against weak/drifting extended bars and unresponsive options while letting genuine high-conviction reversal bars enter without chasing a pullback that never comes.
**Cons:** Adds one branch and relies on `1m` option snapshots being timely and uncorrupted by bid-ask bounce (mitigated by `MIN_SPOT_MOVE_PTS = 6.0` and `iv_gate_min_expected_d_ltp = 2.0`).

#### **Option B (Alternative) — Raise Extended Thresholds**
Raise `oi_wall_extended_distance_pts` (e.g., `16.0 → 20.5`) and/or `oi_wall_extended_body_pts` (e.g., `8.0 → 14.0`) in `config_profiles.py` so normal retests inside `oi_wall_retest_distance_pts` (`20.0`) bypass `PENDING_PULLBACK` altogether.

**Pros:** Zero new code paths; minimal config diff.
**Cons:** Weakens protection against overextended/non-responsive option entries inside `20 pts` and does not address the reversal-vs-momentum paradox for entries with `body >= 14 pts`.

---

### Decision 5 — Accurate Premium Telemetry Reason (`detectors/oi_wall_entry.py`)
**Change:** In `_option_responsiveness_for_continuation()` (lines 149–166), track whether at least one fresh snapshot was seen with `signed_d_spot < MIN_SPOT_MOVE_PTS` (or `expected_move < min_exp`):
- Return `"spot_move_below_min_threshold"` when valid snapshots exist for the same contract but spot did not move enough in the trade direction.
- Reserve `"missing_or_stale_same_contract_history"` strictly for when no usable same-contract snapshot is found in the tracker.

**Why:** Eliminates false debugging signals in `ml_collection.oi_wall_context.rejection_reason`.

---

### Decision 6 — Keep Contract-Change Expiry Guard in `PENDING_PULLBACK`
**Change:** **No change** to `detectors/oi_wall_entry.py:816-824`.

**Why:** The `PENDING_PULLBACK` acceptance rule compares `curr_prem < pending.original_option_premium` and `curr_limit < pending.original_entry_limit`. Comparing premiums across different strikes or expiries is mathematically invalid, so expiring on `contract_key != pending.contract_key` remains required and fail-closed.

---

## 3. Contract & Config Summary

| File | Symbol | Applied Change |
| :--- | :--- | :--- |
| `detectors/oi_wall_entry.py` | `OIWallEntryFilter.update` | Measure `current_excursion` from `initial_interaction_price` (clamped `>= 0.0`, fallback `strike` if `None`). No body gate added. |
| `detectors/oi_wall_entry.py` | `_structural_room_for_continuation` | `min_room` uses `target_1_pts` (`25.0`) instead of `target_2_fallback_pts` (`40.0`). |
| `detectors/oi_wall_entry.py` | `_directional_efficiency_and_move` | **Unchanged** (reversal impulse fallback dropped). |
| `detectors/oi_wall_entry.py` | `_option_responsiveness_for_continuation` | Keep lookbacks `(3, 5)` **unchanged**; return `"spot_move_below_min_threshold"` when valid snapshots exist but `signed_d_spot < MIN_SPOT_MOVE_PTS`. |
| `detectors/oi_wall_entry.py` | `PENDING_PULLBACK` contract check | Intentionally unchanged (fail-closed). |
| `config_profiles.py` | — | **Untouched** (no new config fields or gates). |

---

## 4. Verification (Implemented)

1. **T1 structural room floor (`tests/unit/test_oi_wall_adaptive_entry.py`):**
   - `test_task20261230_structural_room_uses_t1_floor`: verifies `30.0 pts` (`25480.0` vs `25450.0 PE` wall) passes (`>= 25.0`) and `24.0 pts` fails (`insufficient_structural_room`).
2. **Premium telemetry reason (`tests/unit/test_oi_wall_adaptive_entry.py`):**
   - `test_task20261230_small_spot_move_telemetry_reason`: verifies valid `3m`/`5m` snapshots with `signed_d_spot < MIN_SPOT_MOVE_PTS` return `"spot_move_below_min_threshold"`, while truly missing history still returns `"missing_or_stale_same_contract_history"`.
3. **Replay regression — `2026-12-30 10:45–10:46` (`PE:25350` Bullish, `tests/unit/test_task073_oi_wall_entry.py`):**
   - `test_pe_wall_outer_edge_interaction_does_not_arm_retest_ready_on_small_wick`: `10:45` (`L=25362.10, C=25368.20`) enters `INTERACTED`; `10:46` (`H=25371.50`, red candle) records `favourable_excursion_pts == 3.30` and stays `INTERACTED` (not `RETEST_READY`).
   - `test_excursion_anchor_falls_back_to_strike_when_interaction_price_missing`: verifies `initial_interaction_price is None` falls back to `strike` cleanly.
4. **Updated existing fixtures:** Adjusted OI wall test fixtures that previously relied on strike-anchored excursion or the old `40.0 pt` T2 room window (`test_task073_oi_wall_entry.py`, `test_task073_entry_regressions.py`, `test_oi_wall_adaptive_entry.py`, `test_manm158_oi_wall_retest.py`, `test_oi_wall_entry_distance_cap.py`, `test_oi_wall_growth_hysteresis_replay.py`, `test_task211_watch_app.py`).
5. **Full suite:** `python3 -m pytest tests/ -q` → `3,318 passed, 9 warnings, 50 subtests passed`.
6. **Repo docs synced on same branch:** `CHANGELOG.md` (`## [Unreleased]`) and `docs/Ares Build Log.md` updated alongside the code changes.

---

## 5. Final Scope Checklist
- [x] **Decision 1** implemented (interaction-anchored excursion)
- [x] **Decision 2** dropped per human direction (no new body gate / no `config_profiles.py` changes)
- [x] **Decision 3** implemented (`target_1_pts = 25.0` structural room floor)
- [x] **Decision 4** dropped per human direction (single-bar reversal impulse & `1m` lookback reverted to preserve existing dynamics)
- [x] **Decision 5** implemented (`"spot_move_below_min_threshold"` telemetry label)
- [x] **Decision 6** preserved (`PENDING_PULLBACK` contract-change guard unchanged)
