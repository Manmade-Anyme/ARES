# Debug report — TASK-20261116

Date: 2026-11-16. Verdict: CLEAN for TASK-20261116 scope. Two out-of-scope findings are recorded below and were not changed.

## Root cause confirmed

Both 2026-11-16 watches were cancelled by the detector's 1-cycle OI growth gate, not by wall disappearance:

- `PE:25250` armed 09:35:16 IST, growth +5.10%; at 09:36 growth cooled to +3.43% and the detector returned no bias. The filter therefore expired the episode and emitted the blanket reason.
- `CE:25250` armed 10:35:52 IST, growth +6.28%; at 10:36 growth cooled below +5% with the same result.
- Both walls stayed far above the 40L non-expiry floor (96.8L and 100.5L). The wall was still present in the chain in both cases.

Direction was never inverted. `CE:25250` means a call-OI resistance wall; the trade side is PE. The old title omitted the trade side, which is what made it read as a direction bug.

## Fix verification

- 09:36 `PE:25250` now qualifies at 25265.80 instead of cancelling. SL 25249.80 was never touched (lowest subsequent low 25261.45); T1 25290.80 hit 09:40; T2 25305.80 hit 09:46 (high 25313.30). Spot-equivalent result +40 points.
- 10:36 `CE:25250` now stays `RETEST_READY` instead of cancelling.
- Replayed sequences for both walls are locked in `tests/unit/test_oi_wall_growth_hysteresis_replay.py`.
- Cancellation reasons are produced by `OIWallDetector._no_wall_reason` and passed through `engine.py` into `OIWallEntryFilter.update(..., no_bias_reason=...)`; the filter no longer invents a reason.

## Out-of-scope findings

1. **CE entry geometry.** With the watch surviving, the 10:36 bullish candle cannot qualify. The next valid rejection is 10:41 at 25213.20, eighteen points below the wall. SL 25229.20 is then inside the 10:41 wick (high 25232.00) and is hit at 10:45 (high 25233.15) for -16 spot points; T1 25188.20 misses the 10:47 low of 25190.25 by two points. Cause: `oi_wall_retest_distance_pts = 20` exceeds the `OI_WALL_REJECTION` SL of 16, so entry may be farther from the wall than the stop is from entry. The PE case avoided this because its rejection candle closed above the wall, placing the stop just below the wall. Not changed in this task.
2. **Wall relevance.** On 2026-11-16, 25190–25208 was defended for nine bars (only 10:47 closed below) and then rallied to 25246 by 11:07. No 25200 strike wall was ever selected; telemetry reported `CE:25750` at 10:48 and `PE:24600` at 10:57, 542 and 604 points away, because they were the nearest strikes passing the OI floor and growth gates. PDL support was 25054.40, about 150 points below. Ranking/relevance remains open.

## Validation notes

- Full suite: 2653 passed, 48 subtests passed.
- Targeted OI-wall/copy suite: 99 passed.
- The full run mutates `reports/ml/v11_offline_metrics.json`; it was reverted and the tree is clean.
- No live Discord message, production Fly worker restart or Dhan order was exercised.
