# Problem Brief — TASK-20261118-option-t2-target-logic
**Date:** 2026-11-18
**Status:** draft

## Problem Statement (Original)
User reported on trade #3642:
"In the latest open trade for trade number 3642. the options t2 target was hit, Before the spot t2 price. The way we have the SL and T1 logic for options or spot is T2 implementation done or not, like if T2 in premium gets hit before spot then are we logging the profit in or not."
"See again for the last trade we are not getting the alert for T2 getting hit. T2 got hit in premium as well as in spot but then I have not got any message in Discord. There is a last PR which is getting merged to the main. I think that deployment is happening. Will that deployment fix this issue?"

## Problem Statement (Simplified)
1. Verify if Option Premium T2 hit triggers profit booking / milestone advancement before Spot T2.
2. Determine why trade #3642 (Signal 643) did not emit an immediate Discord alert for T2 when both hit.
3. Determine if PR #174 (just deployed) fixes either or both of these issues.

## What We Know (Code Facts)
1. **Option Premium Targets are Inactive**: In `position_manager.py`, `T1` and `T2` are evaluated **strictly against Spot Index levels** (`trade['target_1']` and `trade['target_2']`).
   - Line 1252: `target_2_hit = trade_high >= trade["target_2"] if sign == 1 else trade_low <= trade["target_2"]`.
   - Option targets in `options_sizing.target_1` and `options_sizing.target_2` are non-executable reference labels (governed by ADR-20261023 §2.1 and ADR-20261104 §2.5).
   - If option premium touches or crosses `options_sizing.target_2`, ARES currently **does nothing**: no profit is logged, no partial booking occurs, and state remains unchanged.
2. **Dual-Domain SL/BE vs Spot-Only Targets**:
   - Initial SL and BE (cost stop / ATR trailing) are active in **both** Spot and Option Premium domains.
   - Neither T1 nor T2 has ever had active Option Premium trigger logic in ARES.
3. **PR #174 Deployment Timing vs Trade #3642**:
   - Trade #3642 (`display_id="3642"`, Signal ID 643) reached Spot T1 at `13:07:00 IST` and Spot T2 at `13:09:00 IST`.
   - PR #174 (`c6f1e64`) deployment on Fly completed at `13:20:46 IST`.
   - At 13:09:00 IST, the production container was running the unpatched commit (PR #173), which had `include_option_policy=False` in `main.py` and gated post-T1 touches in `AWAITING_OPTION_BACKFILL`.
   - Consequently, the Discord alert was not dispatched live at 13:09:00 IST. When historical bars completed later, Supabase recorded T2 (`9bc85ee0-d42a-50e4-83d5-806f11486555`), but live delivery was delayed/missed.
4. **Scope of PR #174**:
   - PR #174 fixes **Spot T2 / T1 / BE zero-lag execution**.
   - PR #174 **DOES NOT** implement Option Premium T1 or T2 target triggers.

## What We Don't Know (Assumptions to Validate)
1. Does the user want Option Premium to independently trigger T2 (and/or T1) when the live option quote or candle high crosses `options_sizing.target_2` before spot hits `signal.target_2`?
2. If Option T2 triggers before Spot T2:
   - Should it book the standard 30% (cumulative 80%) reference/model profit?
   - Should it move the state to `T2_REACHED` / `POST_T2` and leave a 20% runner trailing under Option ATR?
   - What source price should be used for execution and accounting (the live quote vs `options_sizing.target_2`)?

## Edge Cases Identified
1. **IV Spike / Spread Anomaly**: A fleeting wide spread or brief Dhan quote artifact could breach `options_sizing.target_2` prematurely while underlying Spot is far from target.
2. **Same-Sample Inversion**: Premium touches T2 while Spot subsequently pulls back to break-even before Spot T2 is ever touched.
3. **Option T1 vs Option T2**: If Option T2 can trigger, what happens if Option T1 is breached before Spot T1? Does Option T1 also need dual-domain triggers?

## Contradictions Found
- User assumed T1 has option target trigger logic. In reality, neither T1 nor T2 has option premium target trigger logic; only Stop Loss and Break-Even have option premium triggers.

## Clarifying Questions
1. Should Option Premium Target 2 (and/or Target 1) be enabled as an executable trigger that books profit (80% cumulative) when option quote $\ge$ `options_sizing.target_2`, or should Spot remain the master milestone oracle?
2. For Option Target 2 triggers, should touch be evaluated on live option quotes (`dhan_last_trade`), completed 1m option candles, or completed 5m option candles?

## Recommended Next Step
Architect & PM to align on Option Target triggers, then generate implementation plan.
