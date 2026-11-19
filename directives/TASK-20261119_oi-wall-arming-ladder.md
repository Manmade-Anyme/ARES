# TASK-20261119 — OI Wall Arming Gate Ladder & Proximity Window Widening

Date: 2026-11-19. Status: implemented on `feature/TASK-20261119-oi-wall-arming-ladder`. Base: `510cf33`.

## Goal

Reduce noise and false watch churn from passive stale OI walls while retaining active institutional accumulation and preventing premature eviction of valid setups during healthy market swings. Keep Discord observation alerts enabled for trader preparation, while raising the arming gate to 1.0% and widening the active proximity window to 65.0 pts.

## Context & Evidence

- Live observations on 2026-11-19 demonstrated excessive watch emission (5 `SETUP WATCH` alerts in 40 minutes) followed by rapid cancellations (`Wall replaced by another qualifying strike`) on small 20–30 point market swings.
- The 0.0% arming gate (`_ARM_MIN_OI_CHANGE_PCT = 0.0` from TASK-20261116b) allowed every strike with legacy OI > 40L to qualify, regardless of whether fresh writing was occurring.
- Signal 645 (PE 25250 BULLISH) armed on a strike with only +0.32% OI change; without active writer defense, the support failed and was stopped out in 2 minutes.
- When valid walls produced a favorable excursion > 40 points, the hardcoded 40-point proximity window (`2.0 * test_distance`) evicted the tracked wall in favor of opposite strikes before the retest pullback could complete.
- Obsidian Decision Tree (`Reminder - Check OI Wall Performance TASK-20261116b.md`):
  `Too many watches, low quality -> raise arming 0.0 -> 1.0 then 2.0`.

## Changes

1. `config_profiles.py`:
   - Added `oi_wall_arm_min_oi_change_pct: float = 1.0` and `oi_wall_proximity_window_pts: float = 65.0` to `TuningConfig`.
   - Cleaned up profile boilerplate via Ponytail ladder: `NON_EXPIRY_CONFIG` inherits all defaults directly from `TuningConfig` without redundant arguments, and `EXPIRY_CONFIG` only overrides its 13 true expiry-divergent parameters.
2. `detectors/oi_wall.py`:
   - Updated default `_ARM_MIN_OI_CHANGE_PCT = 1.0` and wired arming to `settings.oi_wall_arm_min_oi_change_pct`.
   - Updated `proximity_window` to read `settings.oi_wall_proximity_window_pts` with fallback to `3.25 * interaction_dist`.
3. `tests/unit/test_config_profiles.py`:
   - Added assertions verifying profile values and explicit configuration invariants.
4. `tests/unit/test_oi_wall.py`:
   - Added tests verifying that sub-ladder growth (< 1.0%) does not arm, ladder growth (>= 1.0%) arms, 0.0% explicit fallback functions, and widened 65-point proximity window retains active tracked walls during 50+ point excursions.

## Acceptance & Verification

- `pytest tests/unit/test_oi_wall.py tests/unit/test_config_profiles.py` passes 100% (35 passed).
- All 199 OI wall related tests pass without regression.
- Discord observation watchlist alert remains enabled (`oi_wall_enable_watchlist_alert = True`).
