# ADR — TASK-20261230: OI Wall Retest Integrity & Adaptive Extended-Entry Gate Fixes

**Date:** 2026-12-30
**Status:** Proposed (awaiting human review in PR)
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

### Decision 2 — Minimum Retest Rejection Body (`config_profiles.py`, `detectors/oi_wall_entry.py`)
**Change:** Add `oi_wall_min_retest_body_pts` to `TuningConfig` (`config_profiles.py`):
- `NON_EXPIRY_CONFIG` default: `oi_wall_min_retest_body_pts: float = 2.0`
- `EXPIRY_CONFIG` override: `oi_wall_min_retest_body_pts = 1.5`

In `OIWallEntryFilter.update()` (around line 979), require directional body confirmation on the secondary retest candle:

```python
min_body = float(getattr(settings, "oi_wall_min_retest_body_pts", 2.0))
body = abs(candle.close - candle.open)
rejected = (
    (candle.close < candle.open if is_bearish else candle.close > candle.open)
    and body >= min_body
)
```

*(Note: verify during review whether pure pin-bars with `body < 2.0` and strong rejection wicks should remain excluded or be allowed later.)*

**Impact on 2026-12-30 `10:53` (`#0595`):**
- `O=25350.60, C=25350.95` → `body = 0.35 pts < 2.0` → rejected (does not fire).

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

### Decision 4 — Reversal Impulse Path vs. Raising Extended Thresholds *(Open for Review)*

Two approaches solve the reversal-vs-momentum paradox in `evaluate_oi_wall_continuation()`. Please confirm the preferred option in PR review:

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

| File | Symbol | Proposed Change |
| :--- | :--- | :--- |
| `config_profiles.py` | `TuningConfig.oi_wall_min_retest_body_pts` | New field, default `2.0`; `EXPIRY_CONFIG` override `1.5`. |
| `detectors/oi_wall_entry.py` | `OIWallEntryFilter.update` | Measure `current_excursion` from `initial_interaction_price` (fallback `strike`); enforce `abs(close - open) >= oi_wall_min_retest_body_pts`. |
| `detectors/oi_wall_entry.py` | `_structural_room_for_continuation` | `min_room` uses `target_1_pts` (`25.0`) instead of `target_2_fallback_pts` (`40.0`). |
| `detectors/oi_wall_entry.py` | `_directional_efficiency_and_move` *(Option A)* | Add single-bar reversal impulse fallback (`signed_body >= ext_body` and `signed_body / range >= 0.65`). |
| `detectors/oi_wall_entry.py` | `_option_responsiveness_for_continuation` | Try lookbacks `(3, 5, 1)` *(Option A)*; return `"spot_move_below_min_threshold"` when history exists but move is below threshold. |
| `detectors/oi_wall_entry.py` | `PENDING_PULLBACK` contract check | Intentionally unchanged (fail-closed). |

---

## 4. Verification Plan (TDD, Post-Approval)

1. **Replay regression — `2026-12-30 09:43–09:48` (`CE:25500` Bearish)** in `tests/unit/test_oi_wall_adaptive_entry.py`:
   - Feed exact OHLC bars `#41447`–`#41452` with opposing `PE:25450` wall (`30.0 pts` below `25480.0`) and responsive `1m` option history (`09:47 → 09:48`, `signed_d_spot_1m = 12.55`).
   - Assert `evaluate_oi_wall_continuation().allowed is True` under Option A (no `PENDING_PULLBACK`).
   - Also test unresponsive `1m` option capture (`ratio < 0.75`) → assert fails closed.
   - Test `signed_d_spot < 6.0` with present snapshots → assert reason is `"spot_move_below_min_threshold"`, not `"missing_or_stale_same_contract_history"`.
   - Test structural room `30.0 pts` passes and `24.0 pts` fails (`< 25.0`).
2. **Replay regression — `2026-12-30 10:45–10:53` (`PE:25350` Bullish)** in `tests/unit/test_task073_oi_wall_entry.py`:
   - `10:45` (`L=25362.10, C=25368.20`) enters `INTERACTED`.
   - `10:46` (`H=25371.50`, red candle) records `favourable_excursion_pts == pytest.approx(3.30)` and stays `INTERACTED` (not `RETEST_READY`).
   - Even if forced into `RETEST_READY` after a genuine `>= 20 pt` bounce, `10:53` doji (`O=25350.60, C=25350.95`, `body=0.35 < 2.0`) stays `WAITING` (does not qualify).
3. **Zero-range / fallback edge cases:**
   - `initial_interaction_price is None` falls back to `strike` cleanly.
   - Zero-range candle (`high == low`) does not divide by zero in reversal impulse check.
   - `PENDING_PULLBACK` still expires on `contract_key` change.
4. **Full suite:** `python -m pytest tests/ -q` green before push.
5. **Repo docs in implementation PR:** Update `CHANGELOG.md` (`## [Unreleased]`) and `docs/Ares Build Log.md` alongside the code changes.

---

## 5. Open Decisions for PR Review
- [ ] Approve **Decision 1** (interaction-anchored excursion)
- [ ] Approve **Decision 2** (`oi_wall_min_retest_body_pts = 2.0` / expiry `1.5`, confirm whether pin-bars need an exception)
- [ ] Approve **Decision 3** (`target_1_pts = 25.0` structural room floor)
- [ ] Select **Decision 4**: **Option A** (recommended) vs. **Option B**
- [ ] Approve **Decision 5** (`"spot_move_below_min_threshold"` telemetry label)
