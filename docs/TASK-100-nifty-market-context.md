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
  and skew, session open/low/`09:30` high anchor, `session_drop_pct`, `1m/3m/5m` deltas,
  smoothed `15m` drift, regime (`RISING`, `STABLE`, `SOFTENING`, `CRUSHING`, `REBOUNDING`,
  `INSUFFICIENT_HISTORY`), and up to 385 1-minute intraday points.
- **Holistic non-cancelling OI walls (`oi_walls`)**: Top 5 CE strikes (`>= spot`) and
  top 5 PE strikes (`<= spot`) by OI plus previously tracked session strikes retained
  with `BUILDING`, `HOLDING`, `COOLING`, `UNWINDING`, or `BREACHED` status alongside
  `ares_floor`, PCR, and p85 totals.
- **Descriptive summary (`summary`)**: Deterministic structure label, directional bias
  (`BULLISH` / `BEARISH` / `NEUTRAL`) with strength, 1-sentence note, and factual
  evidence bullets keeping IV volatility context separate from OI direction.

## Rollout
1. Apply `migrations/20261228_nifty_market_context.sql` in Supabase SQL Editor.
2. Deploy ARES (starts populating `public.nifty_market_context` on the next live tick).
3. Deploy `relay-bff` (`GET /api/ares?scope=market-context`) and `SpanQuant` PR #174.
