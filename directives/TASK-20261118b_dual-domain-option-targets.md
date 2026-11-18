# TASK-20261118b: Dual-Domain Option Premium Target Triggers (T1 & T2)

- **Date:** 2026-11-18
- **Status:** Proposed (Design-First Mode; Awaiting Human Approval before Code)
- **Author:** Project Manager (PM) Agent & System Architect
- **Target Branch:** `feature/TASK-20261118b-dual-domain-option-targets`
- **Related Issues/ADRs:**
  - `directives/adr/TASK-20261118b_dual-domain-option-targets.md` (Companion ADR)
  - `directives/adr/TASK-20261118_zero-lag-t1-sl.md`
  - `directives/adr/TASK-20261104_option-premium-stop-protection.md`
  - `directives/adr/TASK-20261023_option-atr-trailing-lifecycle.md`

---

## 1. Context & Business Need

In the current ARES lifecycle architecture:
1. **Stop Loss (SL) & Break-Even (BE)** operate in **dual domains**:
   - Spot Index price breach (`trade["stop_loss"]` / entry) triggers immediate exit.
   - Pinned Option Premium quote breach (`opt["locked_option_sl"]` / initial option SL) triggers immediate exit.
2. In contrast, **Targets (T1 & T2)** operate in a **single domain (Spot Index only)**:
   - Target 1 and Target 2 are evaluated exclusively against Spot Index prices/wicks (`trade["target_1"]` and `trade["target_2"]`).
   - `options_sizing.target_1` and `options_sizing.target_2` exist purely as static Greek-projected reference numbers recorded at entry.
   - When live option premium reaches or exceeds its target, ARES takes no action.

### The Real-Market Problem (Observed in Trade #3642)
During fast momentum bursts, implied volatility (IV) expansion and gamma acceleration cause option premiums to surge non-linearly. In Trade #3642 (`25250 PE`), the option premium crossed Target 2 (`₹ 216.35`) while the underlying NIFTY Spot index was still stalling above its structural Spot T2 level (`25148.75`). 

Because ARES insisted on waiting for Spot T2:
- The system ignored peak target gains in the option contract.
- The spot index bounced before touching Spot T2, IV deflated, and the entire remaining position collapsed back to Break-Even (`STOPPED_OUT_AT_BE`), forfeiting significant accrued profit.

To protect cash returns and eliminate profit give-back caused by IV contraction, ARES requires **Dual-Domain Target Execution**: either the Spot Index reaching its target level OR the Pinned Option Premium reaching its target price must execute the corresponding milestone.

---

## 2. Objective & Scope

### In-Scope
1. **Dual-Domain T2 Trigger (`POST_T1` $\rightarrow$ `POST_T2`)**:
   - When in `POST_T1`, if a validated live option quote satisfies:
     $$\text{quote\_price} \ge \text{options\_sizing.target\_2}$$
     the system must immediately:
     - Transition `trade["state"] = "T2_REACHED"`
     - Advance `opt["phase"] = "POST_T2"` with `booked_fraction = 0.8` (cumulative 80%) and `remaining_fraction = 0.2`
     - Record the reference leg `T2` with `option_price = quote_price`
     - Set the trailing stop floor to `locked_option_sl`
     - Emit an immediate `T2_HIT` Discord alert with `trigger_domain = OPTION_PREMIUM`
2. **Dual-Domain T1 Trigger (`PRE_T1` $\rightarrow$ `POST_T1`)**:
   - When in `PRE_T1`, if a validated live option quote satisfies:
     $$\text{quote\_price} \ge \text{options\_sizing.target\_1}$$
     the system must immediately:
     - Transition `trade["state"] = "T1_HIT"`
     - Move Spot SL to Entry price, and Option SL to Entry Premium cost (`locked_option_sl = original_option_entry`)
     - Advance `opt["phase"] = "POST_T1"` with `booked_fraction = 0.5`
     - Emit an immediate `T1_HIT` Discord alert with `trigger_domain = OPTION_PREMIUM`
3. **Strict Idempotency & First-Touch Resolution**:
   - Whichever domain triggers first (Spot or Option Premium) wins and advances the state machine.
   - A subsequent touch in the alternate domain is a graceful no-op; double-booking or state regression is strictly prevented.
4. **Discord Alert Notification Transparency**:
   - Update Discord trade alert embeds to display whether the milestone was triggered by `Option Premium Target (₹ XX.XX)` or `Spot Index Target (XXXXX.XX)`.

### Out-of-Scope (Non-Goals)
- No changes to underlying spot detector signal logic, confidence scoring, or initial level calculations.
- No changes to database schema: `active_trades`, `trade_analytics`, and `ares_signals` columns remain 100% backward compatible.
- Spot-only trades (trades without pinned option policies) remain completely unaffected.

---

## 3. Objective Acceptance Criteria

1. **Deterministic State Progression**:
   - An option quote $\ge \text{options\_sizing.target\_2}$ in `POST_T1` transitions trade to `T2_REACHED` even when Spot index is between T1 and T2.
   - 30% model-booking is captured at the quote price (cumulative 80%), leaving the 20% runner under ATR trailing.
2. **Quote Quality & Glitch Defense**:
   - Quotes with price $\le 0$, non-finite values, or timestamps $> 5$s stale are rejected.
   - Intrabar wicks must belong to the active pinned contract (`security_id`, `exchange_segment`, `expiry`, `strike`, `option_type`).
3. **No Double-Booking**:
   - If Option T2 hits first, subsequent Spot T2 touch does not book another 30% or trigger duplicate Discord notifications.
   - If Spot T2 hits first, subsequent Option T2 touch does not re-trigger.
4. **Test Coverage**:
   - Unit tests covering:
     - Option T2 hit before Spot T2 (Bullish CE and Bearish PE).
     - Option T1 hit before Spot T1.
     - Spot T2 hit before Option T2 (preservation of existing behavior).
     - Idempotent subsequent touches.
     - Discord alert payload verification.
