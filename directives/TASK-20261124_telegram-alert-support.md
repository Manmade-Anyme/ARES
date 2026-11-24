# TASK-20261124: Telegram Alert Support & Multi-Channel Signal Broadcasting

**Date:** 2026-11-24  
**Status:** Ready for Implementation  
**Priority:** High (Client Requirement)  
**Scope:** `alerts.py`, `config.py`, `main.py`, `system_one/`, `ml_signal/`, `scripts/`, `docs/`

---

## 1. Executive Summary & Objective

A new client requirement mandates real-time delivery of all ARES signals, trade management updates, and system notifications to **Telegram** alongside the existing **Discord** webhook integration.

The client requirement states:
1. **Exact 1:1 Content Parity**: The Telegram channel must receive the exact same information, fields, timestamps, levels, sizing, Greeks, and lifecycle updates currently delivered to Discord.
2. **Dual-Channel Broadcasting**: ARES must simultaneously broadcast to Discord and Telegram without either platform interfering with, blocking, or degrading the other.
3. **End-to-End Ready Configuration**: Provide complete configuration, environment secret handling, and operational setup instructions for Telegram bots and channels.
4. **Two-Stage Rollout**:
   - **Stage 1 (Current / Baseline)**: Deliver 1:1 message parity with Discord so the client sees all current data on Telegram immediately.
   - **Stage 2 (Subsequent Customization)**: Adjust message formatting and layout to client-specific preferences once initial delivery is live and reviewed.

> **Instruction Guardrail**: This task delivers the complete Product Management (PM) and Software Architect (ADR) specifications along with the operational setup documentation. No trading engine or alert code changes are committed in this phase.

---

## 2. Problem Statement & Background

Currently, ARES relies exclusively on Discord Incoming Webhooks (`DISCORD_WEBHOOK_URL`, `DISCORD_HEALTH_WEBHOOK_URL`) for real-time outbound communication. While Discord provides rich embeds and reliable desktop/mobile notifications, enterprise clients and retail traders operating primarily on Telegram are unable to receive direct alerts without maintaining fragile third-party relay bots.

### Current Gaps
1. **Single Point of Alert Failure**: If Discord experiences latency, rate limiting, or API downtime, all external subscriber visibility is lost.
2. **Channel Inflexibility**: Subscribers cannot opt for Telegram channels without running an external proxy script.
3. **Transport Coupling**: Alert calls in `alerts.py` (`send_discord`, `send_trade_update`, `send_watchlist_alert`, `send_startup_alert`, `send_error_alert`) are hard-coded to Discord embed JSON schemas.

---

## 3. User Stories

- **As an ARES Trader/Client**, I want to receive real-time entry signals, stop loss levels, targets, and option sizing in my private Telegram channel, so that I can execute trades from mobile without opening Discord.
- **As an ARES Trader/Client**, I want trade lifecycle milestones (T1 reached, T2 reached, Trailing SL updates, Breakeven stop moves) posted immediately to Telegram with the same fidelity as Discord.
- **As a System Administrator**, I want Telegram alerts configured via standard environment variables (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`) so that setup is zero-touch on Fly.io and local machines.
- **As a System Administrator**, I want Telegram delivery failures (e.g., Telegram API 429 or 500) isolated from Discord delivery and the trading loop, ensuring market monitoring is never delayed.

---

## 4. Scope & Detailed Functional Requirements

### 4.1. Message Types & Parity Matrix (1:1 Mapping)

Every alert emitted by ARES must have an equivalent Telegram representation:

| Alert Type | Source Function | Discord Format | Telegram Requirement |
|---|---|---|---|
| **Signal Detected** | `alerts.py:send_discord` | Rich Embed (Spot, Strike, Confidence, Entry Zone, SL, T1, T2, Wall Context, Greeks, Risk Budget) | HTML Formatted Message containing 100% of the same fields, emoji accents, and values. |
| **Watchlist Observation** | `alerts.py:send_watchlist_alert` | Amber Embed (Wall Barrier, Current Spot, Persistence, Guidance, JEV Prediction) | HTML Formatted Watchlist Message with full persistence metrics and trader guidance. |
| **Watchlist Cancellation** | `alerts.py:send_watchlist_cancellation` | Red Embed (Wall, Watch Armed time, Cancelled time, Spot, Reason, Guidance) | HTML Formatted Cancellation Notice with exact reason and timing. |
| **Trade Lifecycle Update** | `alerts.py:send_trade_update` / `render_option_lifecycle_event` | Color-coded Embed (`T1_HIT`, `T2_TOUCHED`, `SL_HIT`, `ATR_SL_UPDATED`, `STOPPED_OUT_AT_BE`) | HTML Formatted Trade Action with spot, entry, new SL, trigger source, and estimated P&L. |
| **Startup Banner** | `alerts.py:send_startup_alert` | Markdown Diff Block (Active detectors, session, PDH/PDL, ML status) | Monospace / Preformatted HTML Block mirroring the startup banner. |
| **System Error Alert** | `alerts.py:send_error_alert` | Red Diff Alert (Error message, timestamp IST, action required) | Monospace / Bold Alert dispatched to `TELEGRAM_HEALTH_CHAT_ID` (or default chat). |
| **ML Predictions** | `ml_signal/discord.py` | Diff block (T1 probability, tier, model version) | Formatted prediction alert to configured channel. |
| **JEV Follow-up** | `system_one/discord.py` | Rich embed (T1/T2/SL probabilities, regime, trap risk) | Formatted JEV prediction follow-up message. |
| **Performance Reports** | `scripts/send_weekly_report.py` | Performance embed (Trades, win rate, PnL, Sharpe) | HTML summary of weekly/monthly performance metrics. |

### 4.2. Multi-Channel Dispatch Architecture
- Dual-dispatch must execute concurrently via `asyncio.gather(..., return_exceptions=True)`.
- If both Discord and Telegram are configured, both receive every notification.
- If only one service is configured (e.g., Telegram only or Discord only), ARES operates seamlessly without errors or warnings.
- If neither is configured, alerts degrade silently with a single startup log entry.

### 4.3. Error Isolation & Fault Tolerance
- A network timeout, DNS resolution failure, or HTTP 4xx/5xx from Telegram Bot API **must never** crash `main.py`, interrupt candle ingestion, or prevent Discord alerts from dispatching.
- Telegram rate limits (HTTP 429 Too Many Requests with `retry_after`) must be caught and logged cleanly without blocking asynchronous tasks.

### 4.4. Configuration Schema
Add to `config.py` (`Secrets` and `Settings`):
```python
telegram_bot_token: Optional[str] = ""
telegram_chat_id: Optional[str] = ""
telegram_health_chat_id: Optional[str] = ""
telegram_alerts_enabled: bool = True
```
- Default values must be empty strings (`""`) to maintain headless and offline compatibility.

---

## 5. Non-Functional Requirements & Performance Standards

1. **Dispatch Latency**: Telegram alert dispatch overhead must not exceed **250ms** under normal network conditions.
2. **Formatting Reliability**: Messages must use Telegram **HTML** mode (rather than `MarkdownV2`) to prevent parsing crashes caused by unescaped punctuation (`.`, `-`, `_`, `(`, `)`).
3. **Payload Truncation Protection**: Telegram enforces a strict 4096-character limit per message. The formatter must truncate or segment messages exceeding 4000 characters safely.
4. **Zero State Mutation**: Formatting functions must be pure and operate on immutable copies of signal and trade objects.

---

## 6. Implementation Phasing & Work Breakdown

```mermaid
flowchart TD
    subgraph Phase 1 [Phase 1: Architecture & Specs]
        P1A[PM Directive: TASK-20261124]
        P1B[ADR-20261124: Multi-Channel Alert Architecture]
        P1C[Ops Guide: docs/TELEGRAM_ALERT_SETUP.md]
        P1D[PR Submission & User Review Gate]
    end

    subgraph Phase 2 [Phase 2: Implementation - Handoff Agent]
        P2A[config.py: Secrets & Settings Schema]
        P2B[telegram_alerts.py: HTML Formatters & Dispatcher]
        P2C[alerts.py: Integrated Dual-Channel Broadcast]
        P2D[position_manager.py: Option Outbox Alignment]
        P2E[Unit Test Suite: 100% Coverage Target]
    end

    subgraph Phase 3 [Phase 3: Client Customization]
        P3A[Client Review of Live Telegram Messages]
        P3B[Custom Template Refinements per Client Feedback]
    end

    Phase 1 --> Phase 2 --> Phase 3
```

---

## 7. Acceptance Criteria (For Implementation Handoff)

1. **Configuration**:
   - `Settings()` instantiates without error when Telegram secrets are absent.
   - Setting `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` enables Telegram delivery.
2. **Signal Parity**:
   - Signal #XXXX generates identical content on Discord and Telegram.
   - Greeks, Strike, Option Entry, SL, Targets, and Retest confirmation are visible on Telegram.
3. **Trade Lifecycle Parity**:
   - `T1_HIT`, `T2_TOUCHED`, `SL_HIT`, and `STOPPED_OUT_AT_BE` alerts display on Telegram with matching trigger sources and P&L metrics.
4. **Fault Isolation**:
   - Mocking Telegram to throw `httpx.ConnectTimeout` does not affect Discord delivery or engine cycle time.
   - Mocking Discord to throw `httpx.HTTPStatusError(500)` does not affect Telegram delivery.
5. **Documentation**:
   - `docs/TELEGRAM_ALERT_SETUP.md` contains clear, copy-pasteable instructions for `@BotFather`, channel creation, and ID retrieval.

---

## 8. Handoff Checklist for Next Agent

- [ ] Review `directives/TASK-20261124_telegram-alert-support.md` (this directive).
- [ ] Review `directives/adr/TASK-20261124_telegram-alert-support.md` for architectural patterns.
- [ ] Implement settings in `config.py`.
- [ ] Implement pure HTML formatters in `telegram_alerts.py`.
- [ ] Wire dual-dispatch in `alerts.py` (`send_discord` + `send_telegram`).
- [ ] Create unit tests in `tests/unit/test_telegram_alerts.py`.
- [ ] Verify test suite passes with 100% coverage on new code without regressions.
