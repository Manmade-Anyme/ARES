# ADR-20261118b: Dual-Domain Option Premium Target Triggers, Profit-Booking Mechanics, and Alert Transparency

- **Status:** PROPOSED FOR HUMAN REVIEW (Design-First Mode; No functional code changed)
- **Date:** 2026-11-18
- **Task ID:** TASK-20261118b
- **Author:** Software Architect Agent
- **Target Branch:** `feature/TASK-20261118b-dual-domain-option-targets`
- **Modifies:** The milestone oracle statements in `directives/adr/TASK-20261023_option-atr-trailing-lifecycle.md` (§2.1) and `directives/adr/TASK-20261104_option-premium-stop-protection.md` (§2.5), which previously designated option targets as purely non-executable reference labels. All existing stop protection, ATR trailing, and accounting invariants remain 100% intact.

---

## 1. Context and Problem Statement

### 1.1 The Asymmetry Between Stops and Targets
In ARES, risk management operates symmetrically across both Spot Index and Option Premium domains for protective exits:
- **Pre-T1 Initial Stop Loss (SL):** Triggers if Spot breaches `trade["stop_loss"]` OR if live Option Premium drops $\le \text{original\_option\_sl}$.
- **Post-T1 Break-Even (BE):** Triggers if Spot touches entry cost OR if live Option Premium drops $\le \text{original\_option\_entry}$.
- **Trailing Stop Loss (ATR):** Triggers if live Option Premium drops $\le \text{locked\_option\_sl}$ (or completed 5m candle close).

However, **profit-taking targets (T1 and T2) were architected with an asymmetric blind spot**: they were evaluated **exclusively on the Spot Index**. Option targets (`options_sizing.target_1` and `options_sizing.target_2`) were treated solely as non-executable metadata.

### 1.2 The Empirical Failure Mode (Observed in Trade #3642)
During momentum acceleration, option premiums expand non-linearly due to:
1. **Delta Expansion (Gamma):** Deepening in-the-money options increase Delta from $\sim 0.50$ to $>0.70$.
2. **Implied Volatility (IV) Expansion:** Directional buying surges inflate option IV (Vega gain), driving the premium up much faster than the underlying spot index.

In live Trade #3642 (`25250 PE`):
- Pinned Option Premium touched Target 2 (`₹ 216.35`) during a fast momentum burst.
- Spot index was at `25152.00`—stalling just 3.25 points above Spot T2 (`25148.75`).
- ARES ignored the option target hit because Spot had not touched `25148.75`.
- Underlying spot bounced, IV crushed, and the option premium deflated back to cost, stopping out at Break-Even (`STOPPED_OUT_AT_BE`).
- Result: **Total forfeit of peak T2 profit** on a trade that executed perfectly in the traded instrument.

---

## 2. Decision and Architecture Overview

### 2.1 The Dual-Domain Target Engine
Target milestones (T1 and T2) will operate under **Dual-Domain Execution**:
$$\text{Milestone Trigger} = \text{Spot Touch} \lor \text{Option Premium Touch}$$

Whichever domain reaches its target first executes the milestone transition immediately.

```mermaid
flowchart TD
    subgraph Live Option Quote Stream
        Q[Live Option Quote Price] --> InPreT1{Phase == PRE_T1?}
        InPreT1 -- Yes --> CheckOptT1{Price >= options_sizing.target_1?}
        CheckOptT1 -- Yes --> TriggerT1[Execute T1_HIT\nBook 50%\nSL to Cost]
        InPreT1 -- No --> InPostT1{Phase == POST_T1?}
        InPostT1 -- Yes --> CheckOptT2{Price >= options_sizing.target_2?}
        CheckOptT2 -- Yes --> TriggerT2[Execute T2_HIT\nBook 30% / 80% Total\nLeave 20% Runner]
    end

    subgraph Spot Index Live Candles / Ticks
        S[Spot Price / Wick] --> InSpotPreT1{State == OPEN?}
        InSpotPreT1 -- Yes --> CheckSpotT1{Spot touches target_1?}
        CheckSpotT1 -- Yes --> TriggerT1
        InSpotPreT1 -- No --> InSpotPostT1{State == T1_HIT?}
        InSpotPostT1 -- Yes --> CheckSpotT2{Spot touches target_2?}
        CheckSpotT2 -- Yes --> TriggerT2
    end

    TriggerT1 --> DiscordAlertT1[Dispatch T1 Discord Alert\nTag: Trigger Domain]
    TriggerT2 --> DiscordAlertT2[Dispatch T2 Discord Alert\nTag: Trigger Domain]
```

### 2.2 Milestone State Transition Specifications

#### A. Target 1 (T1) Dual Trigger:
- **Condition:** In `PRE_T1` (trade state `OPEN`), if:
  $$\text{option\_quote.price} \ge \text{options\_sizing.target\_1}$$
- **Execution Actions:**
  1. `trade["state"] = "T1_HIT"`
  2. `trade["stop_loss"] = trade["entry_price"]` (Spot Break-Even)
  3. `opt["phase"] = "POST_T1"`
  4. `opt["t1_at"] = quote.observed_at`
  5. `opt["booked_fraction"] = 0.5`, `opt["remaining_fraction"] = 0.5`
  6. `opt["locked_option_sl"] = opt["original_option_entry"]` (Premium Break-Even floor)
  7. `opt["target_trigger_domain"] = "OPTION_PREMIUM"`
  8. Capture reference leg `T1` with `option_price = quote.price`
  9. Emit `T1_HIT` event and dispatch immediate Discord notification.

#### B. Target 2 (T2) Dual Trigger:
- **Condition:** In `POST_T1` (trade state `T1_HIT`), if:
  $$\text{option\_quote.price} \ge \text{options\_sizing.target\_2}$$
- **Execution Actions:**
  1. `trade["state"] = "T2_REACHED"`
  2. `opt["phase"] = "POST_T2"`
  3. `opt["highest_milestone"] = 2`
  4. `opt["t2_at"] = quote.observed_at`
  5. `opt["booked_fraction"] = 0.8` (cumulative 80%), `opt["remaining_fraction"] = 0.2`
  6. Disable index SL protection (`opt["index_guard_enabled"] = False`)
  7. Ensure option stop floor: `locked_option_sl = opt["original_option_entry"]` (if not already tighter from ATR)
  8. `opt["target_trigger_domain"] = "OPTION_PREMIUM"`
  9. Capture reference leg `T2` with `option_price = quote.price`
  10. Emit `T2_HIT` event and dispatch immediate Discord notification.

### 2.3 Strict Idempotency & Conflict-Free Invariants
1. **First-Arrival Win:** If Option Premium touches T2 at 10:18 AM, the trade transitions to `POST_T2`. If Spot Index subsequently touches `trade["target_2"]` at 10:24 AM, `position_manager.update_trades` sees `trade["state"] == "T2_REACHED"` and safely ignores the touch.
2. **Reverse Order Win:** If Spot Index touches T2 first, trade transitions to `POST_T2`. Any subsequent Option Quote $\ge \text{target\_2}$ sees `opt["phase"] == "POST_T2"` and does not re-trigger.
3. **No Double-Counting:** The cumulative booked fraction is clamped strictly:
   - `PRE_T1`: 0.0
   - `POST_T1`: 0.5
   - `POST_T2`: 0.8
   - `CLOSED`: 1.0

### 2.4 Quote Defense & Outlier Filtering
To prevent errant bid-ask spread glitches or corrupted Dhan ticks from prematurely executing targets:
1. **Freshness Barrier:** Quote receipt age must satisfy $0 \le (\text{received\_at} - \text{observed\_at}) \le 5\text{ seconds}$.
2. **Contract Match:** Contract attributes (`security_id`, `exchange_segment`, `expiry`, `strike`, `option_type`) must strictly match the pinned trade contract.
3. **Plausibility Gate:** Quote price must be finite, $> 0$, and within sane bound ($< 10 \times \text{entry\_limit}$).

---

## 3. Exact Proposed Code Modifications

### 3.1 Component: `position_manager.py`

#### Modification 1: `_process_option_quotes_at_event` (Lines 4090–4150)
Add target evaluation logic for live quotes in `POST_T1` and `PRE_T1`:

```python
# [NEW] Check for Option Premium Target 2 in POST_T1
if phase == "POST_T1" and not opt.get("t2_at"):
    sizing = (trade.get("market_context") or {}).get("options_sizing") or {}
    opt_t2 = float(sizing.get("target_2") or 0)
    cost = float(opt.get("original_option_entry") or 0)
    if opt_t2 > cost and price >= opt_t2:
        trade["state"] = "T2_REACHED"
        opt["phase"] = "POST_T2"
        opt["highest_milestone"] = 2
        opt["t2_at"] = observed_at.isoformat()
        opt["booked_fraction"] = 0.8
        opt["remaining_fraction"] = 0.2
        opt["index_guard_enabled"] = False
        opt["observed_index_guard_exit"] = None
        opt["target_trigger_domain"] = "OPTION_PREMIUM"
        if opt.get("locked_option_sl") is None:
            opt["locked_option_sl"] = opt.get("original_option_sl")
            opt["protection_mode"] = "ORIGINAL_OPTION_SL_FLOOR"
        update_type = "T2_HIT"
        current_spot = (opt.get("last_index_mark") or {}).get("price") or trade.get("entry_price")
        self._capture_reference_leg(trade, "T2", current_spot, observed_at.isoformat(), option_close=price)
        events.append((trade["id"], update_type))
        await self._record_trade_update(trade, current_spot, update_type, observed_at.isoformat())
        continue

# [NEW] Check for Option Premium Target 1 in PRE_T1
if phase == "PRE_T1" and not opt.get("t1_at"):
    sizing = (trade.get("market_context") or {}).get("options_sizing") or {}
    opt_t1 = float(sizing.get("target_1") or 0)
    cost = float(opt.get("original_option_entry") or 0)
    if opt_t1 > cost and price >= opt_t1:
        trade["state"] = "T1_HIT"
        trade["stop_loss"] = trade["entry_price"]
        opt["phase"] = "POST_T1"
        opt["highest_milestone"] = 1
        opt["t1_at"] = observed_at.isoformat()
        opt["booked_fraction"] = 0.5
        opt["remaining_fraction"] = 0.5
        opt["locked_option_sl"] = opt.get("original_option_entry")
        opt["protection_mode"] = "BREAK_EVEN_COST"
        opt["premium_stop_source"] = "BREAK_EVEN_COST"
        opt["target_trigger_domain"] = "OPTION_PREMIUM"
        update_type = "T1_HIT"
        current_spot = (opt.get("last_index_mark") or {}).get("price") or trade.get("entry_price")
        self._capture_reference_leg(trade, "T1", current_spot, observed_at.isoformat(), option_close=price)
        events.append((trade["id"], update_type))
        await self._record_trade_update(trade, current_spot, update_type, observed_at.isoformat())
        continue
```

#### Modification 2: Idempotent Gate in `update_trades` (Line 1135 & 1252)
Ensure that when Spot evaluates T2, if the trade is already in `T2_REACHED` (due to prior option target hit), Spot skips redundant transition:
```python
# Already handled by:
if trade["state"] == "T2_REACHED":
    continue
```
Existing line 1135 already gates `T2_REACHED` trades safely!

---

### 3.2 Component: `alerts.py`

#### Modification: Embed Trigger Domain Indicator
In `format_trade_update_payload`:
```python
opt_trailing = (trade.get("market_context") or {}).get("option_trailing") or {}
trigger_domain = opt_trailing.get("target_trigger_domain")

if update_type in ("T1_HIT", "T2_HIT", "T2_REACHED") and trigger_domain == "OPTION_PREMIUM":
    description += f"\n🎯 **Trigger Source**: Option Premium Quote (₹ {_number(opt_trailing.get('last_option_quote', {}).get('price'))})"
elif update_type in ("T1_HIT", "T2_HIT", "T2_REACHED"):
    description += f"\n🎯 **Trigger Source**: Spot Index Touch"
```

---

## 4. Alternatives Considered & Rejected

| Alternative | Rationale for Rejection |
|---|---|
| **1. Lower Spot Target Thresholds** | Fails to address the core issue: IV expansions occur unpredictably regardless of distance. Lowering spot targets also shrinks reward across all non-spiking trades. |
| **2. Close 100% on Option Target Hit** | Eliminates the 20% ATR runner. Historical trade data proves runners can extend for $+50$ to $+130$ points on major trend days (`f81c18de`). Keeping a 20% runner captures outsized tail gains. |
| **3. Require 5-minute Option Candle Close** | Unacceptably slow for intraday options. Momentum and IV spikes often peak and revert within 60–120 seconds. Waiting for a completed 5-minute bar would cause trades to miss the peak target exit. |

---

## 5. Backward Compatibility & Database Invariants

- **Zero Schema Migrations:** No alterations to table schemas in Supabase (`trade_analytics`, `active_trades`, `ares_signals`).
- **Accounting Fidelity:** Uses existing `accounting.legs.T1` and `accounting.legs.T2` schema.
- **Offline / Backtest Replay:** Timeline replay in `_replay_option_timeline` handles historical quotes chronologically with identical semantics.
