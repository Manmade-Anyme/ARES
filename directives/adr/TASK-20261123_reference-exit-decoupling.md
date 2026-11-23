# ADR-20261123: Decouple Option Trade Closure from Broker Execution

- **Status**: Implemented; PR #181 under review
- **Date**: 2026-11-23
- **Task ID**: TASK-20261123
- **Author**: Software Architect Agent (backfilled from Code-First delivery)
- **Target Branch**: `feature/TASK-20261123-reference-exit-decoupling`
- **Supersedes**: none

---

## 1. Context and Problem Statement

Signal #1139 (NIFTY 25600 PE, 23 Nov 2026) entered at ₹87.20, reached T1
(₹101.00), and moved its premium stop to break-even (₹87.20). At 11:08:09 the
premium printed ₹85.80 and the engine recorded:

- `option_trailing.exit_trigger = {"reason": "STOPPED_OUT_AT_BE", ...}`
- `option_trailing.protective_option_exit = {"reason": "STOPPED_OUT_AT_BE", ...}`

but never finalized the trade. The rows stayed frozen at `active_trades.state =
T1_HIT` / `trade_analytics.result_state = OPEN` with NULL exit fields, showing a
false ACTIVE position and running P&L on the dashboard.

**Root cause.** Premium exits are intentionally deferred while index/premium
ordering is ambiguous (a same-candle T1/T2/BE tie, or a spot tick queued behind
missing option history). Finalization is gated on `resolve_reference_ambiguity`,
which requires `complete=True` certified tick history. The only production feed
adapter, `fetchers/tick_feed.py::get_complete_minute_observations`, always
returns `([], False)` — no certified-history source exists — so the ambiguity
**never resolves** and every such trade strands permanently. Zero-lot /
reference-only setups (`execution_status = REFERENCE_TRIGGERED_NO_BROKER_FILL`)
are the common case because their option history is never treated as tradable.

The requirement is therefore to decouple lifecycle closure from broker
execution: a recorded stop is a market fact and must finalize `active_trades`
and `trade_analytics` regardless of `execution_status`, `lots == 0`, or broker
fill state.

## 2. Decision

1. **Single terminal-evidence reader.** `PositionManager._recorded_terminal_option_exit`
   reads a definitive stop from `exit`, `protective_option_exit`,
   `deferred_option_exit`, an ambiguity's protective leg, `exit_trigger`, or an
   observed index-guard touch — with no execution-status gating. Precedence is
   by finality (exit > protective > deferred > ambiguity > trigger > guard);
   the first stop is immutable by the existing lifecycle invariant.

2. **Grace-bounded finalization.** `PositionManager.heal_stranded_option_exits`
   closes any active option trade whose recorded stop is older than
   `_STRANDED_EXIT_GRACE_SECONDS` (30s), reusing the canonical
   `_finalize_protective_option_exit` + `_record_trade_update` path so
   accounting legs, weighted `option_pnl_points`, revision, and the alert outbox
   stay canonical. In-session ordered-tick resolution still owns the first 30s;
   after that a recorded stop is final.

3. **Half-committed repair.** When `option_trailing.phase` is already `CLOSED`
   but a crash left `active_trades`/`trade_analytics` behind, the revisioned
   `apply_option_lifecycle_transition` RPC rejects new terminal transitions.
   `_reconcile_closed_option_rows` reconciles both rows directly, appends the
   terminal alert event, and runs `sync_option_reference_ml_label`.

4. **Wiring.** Heal at startup (before the first poll), every 15s off the
   reference-recovery scheduler, and via `scripts/heal_reference_exits.py`
   (dry-run by default, `--apply` writes).

5. **Quote polling** stops naturally on closure: terminal trades are excluded
   from the pinned-contract quote fetch, ending `MONITORING_UNAVAILABLE` noise.

## 3. Trade-off: the grace window vs. a T2-tie outcome

The conservative consequence of this decision is documented explicitly. For a
trade whose ambiguity could have resolved to `T2_HIT` (index touched T2 *before*
the break-even guard in the same candle), the heal closes at the recorded
`STOPPED_OUT_AT_BE` premium mark rather than booking the T2 milestone. This is
accepted because:

- the resolving path (`resolve_reference_ambiguity`) is unreachable in the
  current system (no certified-history adapter), so the alternative is an
  indefinite false-ACTIVE row, not a more accurate outcome;
- the recorded trigger is the only immutable market evidence available.

If a certified tick-history feed is ever implemented, `_STRANDED_EXIT_GRACE_SECONDS`
must be raised to comfortably exceed that feed's latency, so ordered resolution
wins before the heal fires.

## 4. Broker-gate audit

All remaining `execution_status` / `REFERENCE_ONLY` /
`REFERENCE_TRIGGERED_NO_BROKER_FILL` checks gate broker side effects only:

- `execution/signal_dispatch.py::on_option_stop` — refuses paper orders for
  reference trades.
- `_mark_option_execution_route_pending` / `_retain_index_guard_execution_route`
  — paper execution routing only.
- `_retain_fill_overlapping_quote_ambiguity` — fill-second ordering for
  `CONFIRMED_PAPER_FILL`.

No reference check bypasses lifecycle state, accounting, analytics, or alerts.

## 5. Consequences

- **Positive:** stranded reference/0-lot trades reach their terminal state;
  #1139 patches via the CLI; no new polling or broker calls.
- **Negative:** a same-candle T2-vs-BE tie that is genuinely stranded is closed
  at BE (conservative understatement), accepted per §3.
- **Risks:** the heal is the sole production finalizer for these ambiguities
  today; a future certified-history feed must adjust the grace window.
