# TASK-100: NIFTY Market Context Publisher

Adds a read-only, single-row `NIFTY` market-context observer (`market_context.py`)
backed by `public.nifty_market_context` (`migrations/20261228_nifty_market_context.sql`).

## Guarantees
- **Zero extra Dhan API calls**: consumes the already-fetched `spot`, `expiry_date`,
  `full_chain`, and `atm` in `main.py` inside an isolated `try/except` block.
- **Zero changes to ARES trading logic**: `iv_option_gate.py`, `detectors/oi_wall.py`,
  `detectors/oi_wall_entry.py`, `engine.py`, `alerts.py`, and `oi_watch_outbox.py`
  are untouched.
- **No database clutter**: single primary-key row `id = 'NIFTY'` updated in place
  once per 1-minute bucket during `09:15–15:30 IST`. RLS enabled, `service_role`-only,
  monotonic `updated_at` trigger, no Realtime publication.

## What is captured
- **IV behavior (`iv_state`, `iv_series`)**: ATM average IV `(CE + PE) / 2`, CE/PE IV
  and skew, session open/low/configured IST high anchor, `session_drop_pct`, `1m/3m/5m` deltas,
  smoothed `15m` drift, regime (`RISING`, `STABLE`, `SOFTENING`, `CRUSHING`, `REBOUNDING`,
  `INSUFFICIENT_HISTORY`), and up to 385 1-minute intraday points.
- **Holistic non-cancelling OI walls (`oi_walls`)**: Top 5 CE strikes (`>= spot`) and
  top 5 PE strikes (`<= spot`) by OI plus previously tracked session strikes retained
  with `BUILDING`, `HOLDING`, `COOLING`, `UNWINDING`, or `BREACHED` status alongside
  `ares_floor`, PCR, and p85 totals.
- **Descriptive summary (`summary`)**: Deterministic structure label, directional bias
  (`BULLISH` / `BEARISH` / `NEUTRAL`) with strength, 1-sentence note, and factual
  evidence bullets keeping IV volatility context separate from OI direction.

## Missing samples and retained walls
- The ATM strike uses the same rounding and strike interval as the option-chain
  fetcher. Only a valid CE and PE pair at that strike enters the curve. A missing
  leg leaves the average, deltas and drift unavailable for that observation.
- Each minute keeps one observation with second precision. A 1, 3, 5 or 15 minute
  measurement requires a prior observation within 15 seconds of its target age.
  Drift also needs at least four samples in the window. Missing horizons stay null.
- Five current leaders per side take priority. Remaining slots (eight walls total
  per side) retain earlier leaders by peak OI, including holding and building walls.
  When OI goes missing, the wall retains its previous OI and `last_seen` with
  `stale: true`. Stale and zero-OI walls contribute neither to the range nor to bias evidence.

## Missing OI and PCR
A side with no valid nonnegative OI reports a null total. If either side is
missing, PCR and its delta are null, and the first valid PCR remains the session
baseline. The dashboard hides the compatibility values `NEUTRAL` and `LOW` for
`INSUFFICIENT_OI` and identifies the missing side. A reported PE total of zero
gives PCR zero when CE is positive. A zero CE denominator has no defined ratio.

## Recovering omitted walls
The publisher stores omitted strikes in the same row's private `wall_history`
JSONB array. Relay continues to select only dashboard fields. Each compact entry
stores side, strike, peak OI, last OI, percentage change, first seen and last
seen in that order. The timestamps preserve subsecond precision. A restart
loads visible walls first and restores omitted strikes only for the current
session. The next chain refresh recomputes status and marks missing quotes stale.

The migration permits up to 3,750 entries (375 minutes × 10 new leaders) and
640 KiB of JSONB text. Existing rows default to an empty array. Reapply the
migration before deploying the publisher if the table already exists. Strikes
omitted before this update cannot be reconstructed from legacy rows.

## Interpreting the dashboard
When spot exceeds a tracked call strike and also falls below a tracked put
strike, `TWO_SIDED_BREACH` describes both crossings. Directional bias and
strength still come from the independent net evidence score.

`iv_state.session_high_anchor_ist` publishes the configured time in `HH:MM`
IST. An invalid setting falls back to `09:30`. Evidence uses “session high”
until the first valid sample at or after the anchor.

## Restart and retry behavior
On restart ARES converts the persisted `updated_at` to IST and skips that minute
and older observations before calculating any changes, even if IV was missing.
If a publisher skips a minute, it reloads the row to recover observations
written by another publisher. After an uncertain write ARES discards speculative changes and reloads the
committed row before retrying. If the read fails, publishing waits for a
successful read. The database keeps the first committed snapshot per minute
even when writers race. Rerun the migration to install this guard on existing
tables. The isolated SQL check is `tests/integration/nifty_market_context_sql.mjs`.

## Rollout
1. Apply `migrations/20261228_nifty_market_context.sql` in Supabase SQL Editor.
2. Deploy ARES (starts populating `public.nifty_market_context` on the next live tick).
3. Deploy `relay-bff` (`GET /api/ares?scope=market-context`) and `SpanQuant` PR #174.
