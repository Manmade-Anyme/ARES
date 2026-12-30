# Problem Brief — TASK-20261230
**Date:** 2026-12-30
**Status:** draft (awaiting human review in PR)
**Scope:** `OI_WALL_REJECTION` secondary retest state machine & adaptive extended-entry gate (`detectors/oi_wall_entry.py`, `config_profiles.py`, `engine.py`)

## Problem Statement (Original)
> "So I checked the block trade and at around 9:49 a.m. there was a OY wall rejected trade logged in the rejected trade columns. If that trade would have been there, then we could have had a very good momentum by now, probably a T2 and continuing."
> "Also, I don't understand why we got this last trade of OI WALL rejection. If I understand correctly, there was a change in YWALL. We were supposed to have that logic working, right? It should come back, retest the same level, and then take a trade. Why does it feel like it didn't work this time?"

## Problem Statement (Simplified)
Two distinct `OI_WALL_REJECTION` defects surfaced on 2026-12-30:
1. **False Block (09:48–09:49 IST, `CE:25500` Bearish):** A valid secondary retest and strong bearish rejection candle (`12.75 pt` body) was deferred into `PENDING_PULLBACK` by the adaptive extended-entry gate (introduced Dec 22–23, 2026 in `TASK-20261222`) because all three continuation checks are structurally misaligned with OI wall reversals on a 50-pt strike grid, then expired one minute later when price dumped without retracing and shifted the delta-selected option strike.
2. **False Retest (10:53 IST, `#0595`, `PE:25350` Bullish):** A latent bug from Sep 2026 (`TASK-073`) allowed `INTERACTED` to trigger `+18.2 pts` away from the wall, measured excursion from the wall strike instead of `initial_interaction_price` (so a `+3.3 pt` wick on a red candle armed `RETEST_READY`), and accepted a `0.35 pt` doji as a secondary retest entry on the first real touch of `25350`.

## What We Know

### Incident 1 — Missed Bearish `CE:25500` Rejection (09:48–09:49 IST, `ml_collection` `#41447`–`#41454`)
- **Introduced recently:** `9f81c3c` (`feat(TASK-20261222): add adaptive entry optimization for OI wall rejections`, Dec 22, 2026) and follow-up commits `b8c05dd`, `05d9d35`, `62473ba`, `471813a`.
- **Production telemetry (IST, 2026-12-30):**

| Row | Time | OHLC (Vol) | Wall / State | `rejection_reason` / Key Telemetry |
| :--- | :--- | :--- | :--- | :--- |
| `#41447` | `09:43:01` | `O=25469.45 H=25477.80 L=25468.75 C=25477.50` (`427,667`) | `CE:25500` | 5m lookback anchor for `09:48`. |
| `#41448` | `09:44:01` | `O=25476.90 H=25481.20 L=25472.75 C=25474.50` (`558,811`) | `CE:25500` | `Retest close too far from wall` |
| `#41449` | `09:45:01` | `O=25473.95 H=25478.30 L=25471.40 C=25474.45` (`504,702`) | `CE:25500` | 3m lookback anchor for `09:48`. |
| `#41450` | `09:46:01` | `O=25474.35 H=25495.40 L=25472.85 C=25491.50` (`807,137`) | `CE:25500` / `RETEST_READY` | `wall_oi=8,880,495` (`-0.58%`), `pct=98.8`, `pers=11`, `exc=40.5`, `init_px=25465.15`, `dist_support=41.5`. |
| `#41451` | `09:47:01` | `O=25490.65 H=25495.55 L=25488.05 C=25492.55` (`551,220`) | `CE:25500` / `RETEST_READY` | `wall_oi=8,914,750` (`+0.39%`), `pct=98.8`, `pers=12`, `exc=40.5`, `dist_support=42.55`. |
| `#41452` | `09:48:01` | `O=25492.75 H=25496.30 L=25479.70 C=25480.00` (`1,219,689`) | `CE:25500` / `PENDING_PULLBACK` | `wall_oi=8,920,080` (`+0.06%`), `pers=13`, `dist_support=30.0`, `Extended entry awaiting pullback (momentum:weak_directional_momentum, premium:missing_or_stale_same_contract_history, room:insufficient_structural_room)`. |
| `#41453` | `09:49:01` | `O=25479.60 H=25483.35 L=25466.95 C=25467.60` (`468,511`) | `CE:25500` / `EXPIRED` | `wall_oi=8,870,160` (`-0.56%`), `pers=14`, `dist_support=17.60`, `Selected option contract changed during pullback wait`. |
| `#41454` | `09:50:01` | `O=25467.30 H=25475.95 L=25466.40 C=25470.40` (`382,532`) | `PE:25450` / `INTERACTED` | `wall_oi=4,806,620` (`+2.55%`), `pct=91.8`, `pers=1`, `exc=0.0`, `init_px=25470.4`. |

- **Why `09:48` entered `PENDING_PULLBACK`:**
  - `is_extended_oi_wall_entry()` (`detectors/oi_wall_entry.py:64-76`) flagged the bar on **both** thresholds: `wall_distance = 25500.0 - 25480.0 = 20.0 pts >= 16.0` and `confirmation_body = 25492.75 - 25480.0 = 12.75 pts >= 8.0` (`body / range = 12.75 / 16.60 = 0.7681`).
  - `evaluate_oi_wall_continuation()` (`detectors/oi_wall_entry.py:233-283`) requires **all 3** checks to pass. All 3 failed:
    1. **`momentum:weak_directional_momentum`** (`detectors/oi_wall_entry.py:79-110`): 5m closes `25477.5 → 25474.5 → 25474.45 → 25491.5 → 25492.55 → 25480.0` (`path=33.70`) yield bearish `signed_er = -0.0742` (`< 0.35`) and `move_3m = -5.55 pts` (`<= 0.0`).
    2. **`premium:missing_or_stale_same_contract_history`** (`detectors/oi_wall_entry.py:113-166`): Misleading fallback label. At 3m (`25474.45`) and 5m (`25477.5`) ago, spot was *below* `25480.0`, so bearish `signed_d_spot` was `-5.55` and `-2.50` (`< MIN_SPOT_MOVE_PTS = 6.0` in `iv_option_gate.py:30`). Both lookbacks hit `continue` and fell through to the generic `"missing_or_stale_same_contract_history"` return.
    3. **`room:insufficient_structural_room`** (`detectors/oi_wall_entry.py:169-230`): Checks `min_room = target_2_fallback_pts = 40.0` (`config_profiles.py:71`). At `09:48`, `dist_to_nearest_support = 30.0 pts` (`< 40.0`), pointing at `25450` (`PE:25450` observed with `48.1L` OI at `09:50` in `#41454`).
- **Why `09:49` expired:** Nifty fell straight down `-12.40 pts` (`25480.0 → 25467.60`) without retracing toward the 50% pullback level (`25486.38`). The delta-selected PE strike shifted, triggering the hard expiry guard `"Selected option contract changed during pullback wait"` (`detectors/oi_wall_entry.py:816-824`).
- **Why not caught earlier:** `tests/unit/test_oi_wall_adaptive_entry.py` used monotonic 5-bar trend candles and wide-open structural levels (`> 40 pts` clear). It did not replay a wall-retest V-reversal (`rally into wall → single sharp rejection bar`) against an adjacent 50-pt opposing strike wall.
- **Aftermath:** Spot subsequently traded down to `~25350` by `10:52` (over `125 pts` below the `09:48` close of `25480.0`).

### Incident 2 — False Bullish `PE:25350` Secondary Retest `#0595` (10:53 IST, `ml_collection` `#41505`–`#41518`)
- **Latent since Sep 2026:**
  - `59cb218c` (`2026-09-05`, `TASK-073`): `current_excursion` measured from `strike` instead of `initial_interaction_price` (`detectors/oi_wall_entry.py:954`).
  - `302e8529` (`2026-09-30`): added `rejected = (candle.close < candle.open) if is_bearish else (candle.close > candle.open)` (`detectors/oi_wall_entry.py:979`) with no minimum body floor.
- **Production telemetry (IST, 2026-12-30):**

| Row | Time | OHLC | State | `pers` | `exc` | Notes |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `#41505`–`#41508` | `10:41–10:44` | `25388.20 → 25365.60` | `TRACKING` / `PERSISTENT` | `1→4` | — | Price drifting down toward `PE:25350`. |
| `#41509` | `10:45:01` | `O=25365.30 H=25371.10 L=25362.10 C=25368.20` | `INTERACTED` | `5` | `0.0` | `init_px=25368.20`. Low was `+12.10 pts` and close was `+18.20 pts` *above* `25350` (`oi_wall_test_distance = 20.0`). |
| `#41510` | `10:46:01` | `O=25368.20 H=25371.50 L=25360.05 C=25362.90` | `RETEST_READY` | `6` | `21.5` | Red candle! High only `+3.30 pts` above `init_px`, yet `25371.50 - 25350.0 = 21.50 >= 20.0` armed `RETEST_READY`. |
| `#41511`–`#41512` | `10:47–10:48` | `C=25371.35`, `C=25373.05` (`H=25376.85`) | `RETEST_READY` | `7→8` | `22.7→26.85` | Blocked by `Retest close too far from wall` (`> 20.0 pts`). |
| `#41513`–`#41516` | `10:49–10:52` | `25362.25 → 25350.75` (`10:52 L=25345.95`) | `RETEST_READY` | `9→12` | `26.85` | 4 consecutive red candles. `10:52` was the **first actual touch** of `25350`. |
| `#41517` | `10:53:01` | `O=25350.60 H=25355.30 L=25348.10 C=25350.95` | `CONSUMED` (`#0595`) | `13` | `26.85` | `0.35 pt` doji (`range=7.20 pts`) fired `25400 CE` buy on the first real touch. |
| `#41518` | `10:54:01` | `O=25350.50 H=25360.15 L=25345.55 C=25353.20` | `CE:25400` / `TRACKING` | `1` | — | Detector rotated to `CE:25400`. |

- **Why not caught earlier:** When `INTERACTED` triggers within `2–8 pts` of the strike, `high - strike` approximates `high - initial_interaction_price`. The defect activates when `INTERACTED` fires near the outer edge of `oi_wall_test_distance = 20.0` (which equals `oi_wall_min_excursion_pts = 20.0`), allowing a trivial bounce to satisfy the full excursion requirement.

## What We Don't Know (Assumptions to Validate)
- **Assumption 1 (Option responsiveness at `09:48`):** We know `signed_d_spot` at 3m/5m was negative, so `lookback in (3, 5)` never reached `actual_move / expected_move`. We have **not** yet verified what the 1m (`09:47 → 09:48`, `signed_d_spot_1m = +12.55 pts`) `25500 PE` option capture ratio actually was in `options_snapshots`.
- **Assumption 2 (`09:48` downstream gates):** Even if `09:48` had qualified immediately in `OIWallEntryFilter`, we have not yet confirmed whether the downstream R:R gate or `iv_option_gate` would have passed `25500 PE` at `09:48`.
- **Assumption 3 (Historical impact of `min_retest_body_pts = 2.0`):** We need to confirm via replay/unit tests that requiring a `2.0 pt` minimum body on the retest candle (and `1.5 pt` on expiry profile) does not suppress legitimate small-body pin-bar rejections off OI walls.

## Edge Cases Identified
- **Adjacent 50-pt strike opposing wall:** Whenever a CE wall at `X` faces a PE wall at `X - 50` (common on Nifty), any entry `>= 16 pts` below `X` leaves `<= 34 pts` of room — structurally impossible under a `40.0 pt` room floor.
- **Outer-edge `INTERACTED` bar:** When `oi_wall_test_distance == oi_wall_min_excursion_pts` (`20.0` non-expiry, `15.0` expiry), anchoring excursion to `strike` causes a `0–3 pt` wick to arm `RETEST_READY` immediately.
- **First-bar strong rejection after rally into wall:** `3m` and `5m` ER/spot delta stay negative on the exact bar where a reversal begins.
- **Contract-key shift during `PENDING_PULLBACK`:** Comparing option premiums across two different strikes is invalid; contract-change expiry must stay fail-closed.
- **`initial_interaction_price is None`:** Defensive fallback to `strike` if any caller/test hydrates state without an interaction price.
- **Zero-range or doji retest candles:** A candle with `range == 0` or `abs(close - open) < 2.0` must not fail with division-by-zero (`body / range`) or emit a low-conviction retest entry.

## Contradictions Found
1. **Reversal Detector vs. Continuation Gate (`LOGIC`):** `OI_WALL_REJECTION` is a mean-reversion/rejection setup that *requires* price to approach/rally into a wall prior to reversing. Yet `evaluate_oi_wall_continuation()` demands positive 3m/5m directional momentum and positive 3m/5m spot delta *in the post-rejection direction* on the very first rejection candle.
2. **T2 Room Gate vs. Nifty Strike Grid (`CONFIG`):** `_structural_room_for_continuation()` gates extended entries on `target_2_fallback_pts` (`40.0 pts`), contradicting Nifty's `50.0 pt` strike grid when adjacent strikes carry OI walls and `oi_wall_extended_distance_pts` is `16.0 pts` (`50 - 16 = 34 < 40`).
3. **Misleading Telemetry String (`OBSERVABILITY`):** `_option_responsiveness_for_continuation()` returns `"missing_or_stale_same_contract_history"` even when valid history exists and was skipped solely because `signed_d_spot < MIN_SPOT_MOVE_PTS`.
4. **Equal Test Distance and Excursion Distance (`LOGIC`):** With `oi_wall_test_distance = 20.0` and `oi_wall_min_excursion_pts = 20.0` (both `15.0` on expiry) and strike-anchored excursion, a candle can satisfy both "tested the wall" and "excursed away from the wall" simultaneously without moving away from the interaction point.

## Clarifying Questions (max 3)
1. For **Incident 1 (adaptive extended-entry gate)**, do you prefer **Option A** (add a single-bar reversal impulse path `body / range >= 0.65` + `1m` option responsiveness lookback + `25 pt` T1 room gate) or **Option B** (raise `oi_wall_extended_distance_pts` / `oi_wall_extended_body_pts` so normal `<= 20 pt` retests skip `PENDING_PULLBACK`)?
2. For **Incident 2 (retest body floor)**, is `oi_wall_min_retest_body_pts = 2.0` (`1.5` on expiry) acceptable, or would you prefer to also allow strong pin-bar wicks (small body + long rejection wick) off the wall?
3. Should we check historical `options_snapshots` for `2026-12-30 09:47–09:48` and verify `1m` option capture ratio before locking the Option A `lookback=1` threshold?

## Recommended Next Step
Review and approve the companion ADR ([`directives/adr/TASK-20261230_oi-wall-retest-and-adaptive-gate.md`](../adr/TASK-20261230_oi-wall-retest-and-adaptive-gate.md)) in this PR, confirm Decision 4 (**Option A** vs **Option B**) and Decision 2 (`oi_wall_min_retest_body_pts`), then proceed to TDD implementation on a follow-up code commit on this branch (or a fresh implementation PR targeting `staging`).
