# Dashboard premium forecast v1

For each NIFTY ATM contract freeze strike, expiry and observation price (best bid/ask midpoint, otherwise last trade). Ask whether the first observed upper touch precedes any lower touch in (observation, observation + 10 minutes]. Use symmetric distances of max(2 premium points, 3% of reference), configurable with JEV_PREMIUM_POINTS and JEV_PREMIUM_FRACTION. These are experimental research defaults, without volatility or expiry adjustment. No hit in a complete window is negative. Missing coverage or unordered touches are unresolved. Do not substitute another ATM contract.

Use one typed request per eligible pair. CE and PE each have their own Noul, regime Choice and five readiness Scores. Average the five 0–4 scores and multiply by 25. This descriptive score is separate from the probability. With incomplete OI, omit readiness. Only measured price changes support the displayed observations. Require measured sync and at least two measured captures for expansion continuation.

Keep only the latest dashboard pair. Inference runs off the trading loop and has an eight-second publication budget. On failure publish mathematics with an unavailable forecast. No new database polling, analytics, account data, signal decisions or trade changes.

## Rollout and verification

After the original migration, run [the READY validation migration](../migrations/20261224_option_expansion_ready.sql).
Expect `option_expansion_ready_payload` with `convalidated = true`. The script
rolls back on invalid existing data. Investigate the affected row before
retrying. To undo only this validation, drop the named constraint on
`public.option_expansion_state`. No service restart is needed for this constraint.

The snapshot records midpoint or last trade per strike and passes the
actual elapsed time (150–210 seconds). A source switch or crossed book
removes the affected prior price from model input and suppresses directional
copy for that side. Both sides use the three-minute ATM comparison and
the five-minute three-strike basket. If any quote in either shared
comparison changes source or is crossed, both forecasts carry
`fallback_derived=true`. A neighbouring strike changing source clears
favourable participation but preserves measured ATM movement and its
evidence when the ATM comparison remains valid.
The underlying mathematical calculation stays unchanged.

1. Apply [the migration](../migrations/20261223_option_expansion_jev.sql) after the existing math table. Verify a JSONB column, anonymous read false and service update true. No new table, publication, index or log query is needed.
2. Confirm both migrations before releasing ARES. The Fly deployment sets `JEV_PREMIUM_ENABLED=true` and uses the existing `TYPESAFE_API_KEY` secret. Environments without the flag default to off. The SDK uses `TYPESAFE_MODEL` or the shared pinned Jev model. Restart after adding a previously missing column. Release Relay and SpanQuant to display the forecasts.
3. Verify both sides share the observation, have valid timestamps, and update five minutes later. A single publisher makes at most 73 requests per normal complete session, each with two Nouls, two Choices and ten Scores. Observations after 15:20:00 IST cannot fit the full horizon. The publisher does not retry inference on a write failure. Only the two latest rows are retained. This dashboard change does not implement historical outcome tracking or signal-time forecasts.
4. Verify cold read and cache hit through the authenticated Relay route. No raw answers or prompts are returned. Compare the direct premium change over roughly three minutes with the interpretation. Movement needs 0.1% at ATM and favourable movement also needs two improving strikes. These filters are presentation safeguards, not validated trading thresholds.

Rollback by disabling the premium switch and restarting ARES. Leave the nullable column in place until the previous writer is restored. For schema rollback after restoring it, drop the guard_expansion_observation trigger on public.option_expansion_state, its public.guard_expansion_observation() function, then the forecast column. This removes the last stored forecasts.
