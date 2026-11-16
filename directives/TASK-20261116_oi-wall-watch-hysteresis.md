# TASK-20261116 — OI wall watch clarity and OI-growth hysteresis

Date: 2026-11-16. Status: implemented, reviewed and pushed in PR #170; merge pending. Model: main session `deepseek-v4.1-flash`, independent review `gemini-4-argon`.

## Goal

Remove the ambiguity between the OI wall strike and the trade instrument in watch/cancellation alerts, report honest watch-cancellation reasons, and stop cancelling a delivered watch solely because one evaluation's OI growth cooled.

## Problem evidence

Live 2026-11-16 rows in `oi_watch_predictions`:

| Event | Watch | Cancelled | Cause |
|---|---|---|---|
| `18171c0b…` | `PE:25250` at 09:35:16 IST | 09:36:24 IST (68s) | 1-cycle OI growth fell to +3.43% |
| `0cb3dead…` | `CE:25250` at 10:35:52 IST | 10:36:55 IST (63s) | 1-cycle OI growth fell below +5% |

The alert title `#CE:25250 SETUP WATCH … (BEARISH)` read as if the trade were the 25250 CE. The wall is the observed OI concentration; the trade option is the opposite side. Both walls remained above the 40L profile floor and were valid.

## Acceptance criteria

- Watch title states direction, trade side and wall, for example `BEARISH | BUY PE | CE 25250 WALL`; cancellation title uses the same ordering.
- `Wall` field names the strike as resistance (CE) or support (PE) and repeats the trade side.
- Trader guidance is direction-aware: bearish CE wall waits for an upward retest into resistance; bullish PE wall waits for a downward retest into support.
- Discord embed field names, field order, footer and payload shape are unchanged for the Jev worker and watch outbox.
- Cancellation reason distinguishes: chain unavailable, tracked wall absent from the snapshot, missing OI, OI at/below the active profile floor, and missing OI change. No blanket `Wall disappeared or no longer qualifies`.
- New walls still require OI above the floor and 1-cycle growth above `oi_wall_min_oi_change_pct`.
- A currently tracked wall remains eligible while OI stays above the active profile floor even when growth cools; the detector appends an explicit `OI growth cooled` note.
- Real invalidation still cancels: OI floor, wrong-side close/breach, wall replacement, session change, R:R rejection, delivery failure.
- No new configuration flag; no change to detection thresholds, entry qualification, SL/T1/T2, JEV or outbox schema.

## Out of scope (recorded, not changed)

- CE retest geometry: qualification can occur up to `oi_wall_retest_distance_pts` (20) from the wall while the `OI_WALL_REJECTION` SL is 16 points, so the stop can sit inside the rejection wick.
- Walls far outside interaction distance are still reported in telemetry (`CE:25750`, `PE:24600` on 2026-11-16) because they are the nearest strikes passing the OI gates. Wall relevance ranking remains open.

## Verification inputs

- Stored `ml_collection` rows for 2026-11-16, IST 09:16–12:08.
- Replayed `PE:25250` 09:33–09:36 (OI 79.4L→89.0L→93.5L→96.8L; growth +5.94→+12.04→+5.0957→+3.43%).
- Replayed `CE:25250` 10:33–10:36 (OI 85.7L→92.3L→98.1L→100.5L synthetic; growth +5.99→+7.71→+6.28→+3.99%). The stored 10:36 row is ATM 25200, so the 25250 CE value is synthetic.

## Authorized scope

Copy and diagnostics in `alerts.py`; hysteresis and no-wall reason in `detectors/oi_wall.py`; optional `no_bias_reason` in `detectors/oi_wall_entry.py`; one pass-through line in `engine.py`; tests and docs on the same branch. No tuning, schema or transport change.
