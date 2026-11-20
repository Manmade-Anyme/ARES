# TASK-20261120: Option ATR Trailing Session Reset and Rolling Window Isolation

**Date:** 2026-11-20  
**Status:** Implemented & Verified  
**Priority:** P0 (Production Fix)  
**Assigned:** PM / Code Generator / QA / PR Reviewer  

## Problem Statement

During live trading on 2026-11-20, Trade #1640 (25450 CE, entered at 09:40:31 IST, entry limit 112.00, T1 131.75, T2 154.70) hit T1 on spot index at 09:43:06 IST (`25476.75`).
Upon reaching T1, `PositionManager._seed_option_stop` called `ratchet_option_stop` using the last completed 5-minute option bar (09:35–09:40 IST).
Instead of trailing today's price action or staying at break-even, the trailing stop jumped directly to **153.6834**, while the live option price was **129.70**.
Because `129.70 <= 153.6834`, ARES triggered an instantaneous `ATR_SL_HIT` exit at 09:43:07 IST.

Subsequent price action rallied strongly: Nifty spot reached `25530.15` and the 25450 CE option reached `168.60` (well above T2 of `154.70`). Trade #1640 was prematurely killed. Furthermore, because Trade #1640 was closed, ARES took 3 subsequent whipsaw trades (#8050, #5312, #9963) that repeatedly stopped out and cleared cooldown.

## Root Cause

In `atr_trailing.py`, `calculate_option_atr_bars` computes:
$$\text{raw\_line} = \max(\text{trail\_window}_{10})$$
where $\text{raw\_trail} = \text{High} - 2.5 \times \text{ATR}(5)$ across a rolling 10-bar window (`hhv_period = 10`).
The parameter `reset_on_session` defaulted to `False` and was not passed as `True` by `position_manager.py:3306`.
As a result, during the first 9 five-minute bars of today's session (09:15–10:00 IST), `trail_window` retained bars from yesterday afternoon (2026-11-19 15:05–15:30 IST).
Yesterday at 15:30 IST, 25450 CE closed at `High = 177.45`, `ATR = 10.48`, generating $\text{raw\_trail} = 177.45 - 2.5 \times 10.48 = \mathbf{153.6834}$.
Yesterday's 153.6834 level leaked into today's 09:35–09:40 bar as `raw_line`, immediately ratcheting the stop above the current market price and forcing an immediate stop-out.

## Solution

1. **Enable Session Reset by Default in `calculate_option_atr_bars`** (`atr_trailing.py`):
   - Set `reset_on_session: bool = True` as the function default.
   - When a session boundary is crossed (`curr_date != prev_date`), clear `ranges`, `trail_window`, `high_window`, `prev_close`, and `atr`.
2. **Explicit Enforcement in `position_manager.py`**:
   - Update `calculate_option_atr_bars(contiguous, reset_on_session=True)` in `_prepare_option_history` so that session isolation is guaranteed regardless of defaults.
3. **Multi-Session Carry Invariant**:
   - Trades carried across sessions retain their locked stop (`locked_option_sl`) via `ratchet_option_stop`'s upward-only ratchet rule. During day 2 morning warmup before 10 bars form, `locked_option_sl` holds firm and ratchets upward once day 2's new ATR trail surpasses it.

## Verification

- Added regression test `test_calculate_option_atr_bars_resets_on_session_boundary` in `tests/unit/test_options_atr_trailing.py`.
- Re-ran full unit test suite: all 2,741 tests pass (100% green).
