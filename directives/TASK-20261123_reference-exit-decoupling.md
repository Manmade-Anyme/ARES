# TASK-20261123: Decouple Trade Lifecycle Closure from Broker Execution

**Date:** 2026-11-23
**Status:** Implemented & Verified
**Priority:** P0 (Production Fix)
**Scope:** `position_manager.py`, `main.py`, `scripts/heal_reference_exits.py`

## Problem

Signal #1139 (NIFTY 25600 PE, 23 Nov 2026) entered at ₹87.20, reached T1 (₹101.00)
at 10:51, and moved its premium stop to break-even (₹87.20). At 11:08:09 the
premium printed ₹85.80 and the engine wrote both:

- `option_trailing.exit_trigger = {"reason": "STOPPED_OUT_AT_BE", ...}`
- `option_trailing.protective_option_exit = {"reason": "STOPPED_OUT_AT_BE", ...}`

Because the setup had `lots = 0` (`INSUFFICIENT_CAPITAL_OR_RISK_BUDGET`,
`execution_status = REFERENCE_TRIGGERED_NO_BROKER_FILL`), the deferred closure
never ran to completion. The rows stayed frozen:

| Row | Field | Value |
|---|---|---|
| `active_trades` | `state` | `T1_HIT` |
| `active_trades` | `exit_price` / `exit_type` / `exit_timestamp` | `NULL` |
| `trade_analytics` | `result_state` | `OPEN` |
| `option_trailing` | `exit` | `null` |
| `option_trailing` | `alert_events` | no terminal card |

The trade remained `ACTIVE` on the dashboard with frozen LTP and false running
P&L.

## Root Cause

Premium exits are intentionally deferred while index/premium ordering is
ambiguous (same-candle T1/T2/BE, or a spot tick queued behind missing option
history). Finalization depends on certified tick history, which for
reference-only contracts may never arrive, so the deferral had no deadline.
No `execution_status` check was needed to reproduce this: a never-resolving
ambiguity is enough to strand any lifecycle, but zero-lot reference setups are
the common case because their option history is never treated as tradable.

## Solution

1. **Single terminal-evidence reader** — `PositionManager._recorded_terminal_option_exit`
   reads a definitive stop from `exit`, `protective_option_exit`,
   `deferred_option_exit`, an ambiguity's protective leg, or an index guard,
   independent of `execution_status`, `lots`, or broker fills.
2. **Grace-bounded finalization** — `PositionManager.heal_stranded_option_exits`
   closes any active option trade whose recorded stop is older than
   `_STRANDED_EXIT_GRACE_SECONDS` (30s), using the existing
   `_finalize_protective_option_exit` path so accounting legs, weighted
   `option_pnl_points`, revision, and the alert outbox stay canonical.
   In-session ordered-tick resolution still gets the first 30s; after that a
   recorded stop is final.
3. **Half-committed repair** — when `option_trailing.phase` is already `CLOSED`
   but a crash left `active_trades`/`trade_analytics` behind, the revisioned
   RPC rejects new terminal transitions. `_reconcile_closed_option_rows`
   reconciles both rows directly, appends the terminal alert event, and runs
   `sync_option_reference_ml_label`.
4. **Wiring** —
   - startup: `run()` heals before the first market poll;
   - periodic: `_schedule_stranded_exit_heal` runs every 15s from the existing
     reference-recovery scheduler, off the protection hot path;
   - operator: `scripts/heal_reference_exits.py` (dry-run by default,
     `--apply` writes, `--grace-seconds` override).
5. **Quote polling** stops naturally on closure: terminal trades without a
   pending paper execution route are excluded from the pinned-contract quote
   fetch, so no further `MONITORING_UNAVAILABLE` spam is produced.

### Terminal reasons

`_TERMINAL_OPTION_EXITS` covers `SL_HIT`, `STOPPED_OUT`, `STOPPED_OUT_AT_BE`,
`ATR_SL_HIT`, `OPTION_SL_FLOOR_HIT`. `T2_HIT` is deliberately excluded for
option policies: reaching T2 moves the runner to `POST_T2`, it is not an exit.
`TIME_STOP` is legacy and no longer emitted (see `ml_signal/labeling.py`).

## Broker-gate audit

All remaining `REFERENCE_ONLY` / `REFERENCE_TRIGGERED_NO_BROKER_FILL` checks
gate broker side effects only:

- `execution/signal_dispatch.py::on_option_stop` — refuses to place/exit paper
  orders for reference trades.
- `_mark_option_execution_route_pending` / `_retain_index_guard_execution_route`
  — paper execution routing only.
- `_retain_fill_overlapping_quote_ambiguity` — fill-second ordering only for
  `CONFIRMED_PAPER_FILL`.

No reference check bypasses lifecycle state, accounting, analytics, or alerts.

## Verification

New tests in `tests/unit/test_reference_exit_decoupling.py`:

- reference premium BE exit finalizes after grace, records
  `exit_type=STOPPED_OUT_AT_BE`, `option_pnl_points`, and an alert event;
- zero-lot (`lots = 0`) / `REFERENCE_TRIGGERED_NO_BROKER_FILL` is not gated;
- recorded exits inside the grace window are left for ordered evidence;
- index-guard BE exit records the spot exit price;
- half-committed `phase = CLOSED` rows are reconciled directly.

Existing ambiguity, lifecycle, and premium-protection suites remain green.
Operational patch for Signal #1139:

```bash
python scripts/heal_reference_exits.py            # dry run
python scripts/heal_reference_exits.py --apply    # writes CLOSED
```
