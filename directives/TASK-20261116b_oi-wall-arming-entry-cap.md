# TASK-20261116b — OI wall arming gate and 20-point entry cap

Date: 2026-11-16. Status: implemented on `feature/TASK-20261116b-oi-wall-arming-entry-cap`; review/merge pending. Base: shipped V1 hysteresis from PR #170 (`51033d9`).

## Goal

Convert OI-wall detections into entries without chasing extended retests. Keep V1 hysteresis, SL 16 / T1 25 / T2 40, the existing profile OI floors, and the Discord/JEV/outbox payload unchanged.

## Evidence

- 2026-11-12..16 funnel: 98 wall contexts -> 66 WAITING -> 18 INTERACTED -> 4 RETEST_READY -> 0 QUALIFIED. 27 walls expired because 1-cycle OI growth cooled; 25 died before `PERSISTENT`.
- TASK-188 live probe: 29 walls passed the OI size floor, 0 passed the 5%/evaluation growth gate.
- V1 replay: entries at 15.8, 31.15, 35.6, 36.8, and 15.8 points from the wall. The two losers closed 31.15 and 36.8 away; the clean winner closed 15.8 away. Stop width was not the discriminator (winner MAE 0-4.35; loser MAE 18-20).
- The two 11-13 replay wins came from stale PE walls held while live telemetry had CE; they are regime luck, not repeatable edge.

## Change

1. `detectors/oi_wall.py`: new walls arm when `OI > floor` and `OI change >= 0` (`_ARM_MIN_OI_CHANGE_PCT = 0.0`). Tracked walls keep the hysteresis rule. `oi_wall_min_oi_change_pct` stays at 5.0 for confidence scoring and the `OI growth cooled` note.
2. `detectors/oi_wall_entry.py`: a retest that is defended and directionally rejected but closes more than `oi_wall_retest_distance_pts` from the wall returns `WAITING` / `RETEST_READY` with reason `Retest close too far from wall`. It does not qualify, cancel, or consume the wall; the next candle can retest closer.

## Acceptance

- Flat or mildly growing OI walls above the floor are detected; unwinding new walls are not.
- Tracked walls still survive growth cooling and mild unwinding while above the floor.
- Retest closes at or within the configured distance qualify; farther closes stay watched with the explicit reason.
- Breach, replacement, session reset, R:R rejection, and delivery failure remain authoritative.
- No SL/T1/T2, OI floor, persistence, excursion, approach, schema, or payload changes.

## Verification

- Targeted: `test_oi_wall.py`, `test_oi_wall_entry_distance_cap.py`, `test_manm158_oi_wall_retest.py`, `test_oi_wall_growth_hysteresis_replay.py`, `test_task073_entry_regressions.py`, `test_task073_oi_wall_entry.py`, `test_task188_oi_wall_wick_gate.py`, `test_task211_watch_app.py`.
- Full suite: `2714 passed`, 48 subtests.
- Replay `scratch/history-replay/replay.py`: V1 = 1 trade, `PE:25250` at 15.8 points, `+32.50 pts`, `+2.031R`, `1W/0L`, `0` drawdown. V3's 14-point cap still rejects that winner, so 20 is retained.
- Not exercised by the replay: the new arming gate, because the replay feeds recorded bias rather than re-running full-chain detection. Live funnel is the acceptance test.

## Out of scope

SL 16 -> 12, T2 minimum-gap repair, excursion 20 -> 15, wall ranking, full-chain snapshot storage, and any new tuning on fewer than 20 clean live entries.
