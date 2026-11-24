# ADR-20261124: Dual-Channel Signal Broadcasting (Discord & Telegram) with Resilient Transport

- **Status**: Proposed (Approved for Implementation)
- **Date**: 2026-11-24
- **Task ID**: TASK-20261124
- **Author**: Software Architect Agent
- **Target Branch**: `feature/TASK-20261124-telegram-alert-support`
- **Supersedes**: None

---

## 1. Context and Problem Statement

ARES currently routes all trade signals, watchlist observations, trade lifecycle updates, and system health alerts exclusively through **Discord Incoming Webhooks** (`alerts.py`).

A key client requirement mandates real-time alert delivery to **Telegram channels and groups**. The client requires:
1. **1:1 Data & Content Parity**: Messages on Telegram must contain the exact same fields, levels, timestamps, option Greeks, and action text as Discord.
2. **Dual-Channel Active Broadcasting**: ARES must dispatch to both Discord and Telegram concurrently when both are configured.
3. **Resilient Failure Isolation**: A failure, timeout, or rate-limit on Telegram must never impede Discord dispatch or block the trading engine.
4. **Subsequent Customization Readiness**: The architecture must separate message formatting from delivery transport so custom message styling requested by the client in Stage 2 can be applied with zero risk to the trading engine.

---

## 2. Decision Drivers

1. **Protocol Differences**: Discord uses incoming webhooks with structured JSON `embeds`. Telegram uses the Bot API (`/sendMessage`) requiring a bot token, a target `chat_id`, and formatted string text (`parse_mode`).
2. **Formatting Dialect Robustness**: Telegram supports `MarkdownV2`, `HTML`, and legacy `Markdown`. In financial feeds with strike prices (`24050.25`), signs (`+1.5%`), parentheses, and math expressions, `MarkdownV2` requires escaping 18 reserved characters (`.`, `-`, `+`, `(`, `)`, `=`, etc.). A single unescaped period crashes the Telegram API with HTTP 400. `HTML` mode requires escaping only `<`, `>`, and `&`, making it dramatically safer and immune to parse failures.
3. **Engine Non-Blocking Guarantee**: The main trading loop processes 1-minute ticks within a strict sub-second SLA. Alert delivery is asynchronous and must be isolated using non-blocking I/O.
4. **Graceful Degradation**: Running without Telegram credentials must be fully supported for headless, backtest, and CI environments.

---

## 3. Considered Options

* **Option 1: Inline Telegram Dispatch in `alerts.py`**
  * *Pros*: Single file modification.
  * *Cons*: Bloats `alerts.py` (which is already ~950 lines), mixes Discord embed logic with Telegram string building, and violates Single Responsibility Principle.
* **Option 2: Dedicated Module `telegram_alerts.py` with Orchestration in `alerts.py` (CHOSEN)**
  * *Pros*: Clean separation of concerns. `telegram_alerts.py` encapsulates pure HTML formatters and HTTP transport; `alerts.py` acts as the multi-channel broadcast facade.
  * *Cons*: Adds one new module (`telegram_alerts.py`), requiring test coverage.
* **Option 3: External Webhook Relay Service (e.g., Zapier, Make, n8n)**
  * *Pros*: Zero ARES code changes.
  * *Cons*: Introduces external subscription costs, added network latency (1–5 seconds delay on time-critical 1-minute options scalps), and security/privacy concerns regarding API keys. Rejected.

---

## 4. Architectural Decision & Design

We adopt **Option 2: Dedicated Module `telegram_alerts.py` with Orchestrated Dual-Dispatch in `alerts.py`**.

```mermaid
flowchart TD
    subgraph Core Trading Engine
        Engine[main.py / PositionManager]
    end

    subgraph alerts.py [Broadcast Facade: alerts.py]
        DispatchSignal[send_signal_alert]
        DispatchTrade[send_trade_update]
        DispatchWatch[send_watchlist_alert]
        DispatchLifecycle[send_option_lifecycle_event]
        DispatchError[send_error_alert]
    end

    subgraph Discord Channel
        D_Format[Discord Embed Formatters]
        D_HTTP[httpx.AsyncClient -> Discord Webhook]
    end

    subgraph Telegram Channel
        T_Format[telegram_alerts.py: HTML Formatters]
        T_HTTP[telegram_alerts.py: Bot API /sendMessage]
    end

    Engine -->|Domain Event / Signal| alerts.py
    
    DispatchSignal -->|asyncio.gather| D_HTTP
    DispatchSignal -->|asyncio.gather| T_HTTP

    DispatchTrade -->|asyncio.gather| D_HTTP
    DispatchTrade -->|asyncio.gather| T_HTTP

    DispatchLifecycle -->|asyncio.gather| D_HTTP
    DispatchLifecycle -->|asyncio.gather| T_HTTP
```

### 4.1. Configuration Schema (`config.py`)

Add the following fields to `Secrets` and `Settings`:

```python
class Secrets(BaseSettings):
    ...
    telegram_bot_token: Optional[str] = ""
    telegram_chat_id: Optional[str] = ""
    telegram_health_chat_id: Optional[str] = ""

class Settings(BaseSettings):
    ...
    telegram_bot_token: Optional[str] = None
    telegram_chat_id: Optional[str] = None
    telegram_health_chat_id: Optional[str] = None
    telegram_alerts_enabled: bool = True
```

* Rules:
  - If `TELEGRAM_BOT_TOKEN` or `TELEGRAM_CHAT_ID` is empty, Telegram dispatch is bypassed cleanly.
  - `TELEGRAM_HEALTH_CHAT_ID` falls back to `TELEGRAM_CHAT_ID` if unset.

### 4.2. Formatting Dialect Specification (HTML)

All Telegram text formatters must output valid **HTML** conforming to the Telegram Bot API:
- Bold: `<b>text</b>`
- Code / Mono: `<code>text</code>`
- Preformatted / Diff: `<pre>text</pre>`
- Newlines: Standard `\n`

All variable inputs must pass through `html.escape()`:
```python
import html

def _esc(val: Any) -> str:
    return html.escape(str(val) if val is not None else "")
```

### 4.3. Message Schema Parity

#### 4.3.1. Signal Detected Alert (`format_telegram_signal`)
Mirrors `alerts.py:send_discord` 1:1:
```html
🚨 🐂 🟢 <b>#1140 SIGNAL DETECTED: FAILED_BREAKOUT (BULLISH)</b>

🕒 <b>Time:</b> 24-Nov-2026 10:15:00 IST
📍 <b>Spot:</b> <b>24150.25</b>
⚡ <b>Trade:</b> <b>24150 CE</b>
⭐ <b>Confidence:</b> <b>HIGH</b>
✅ <b>Entry:</b> <b>24145.00 - 24155.00</b>
🛑 <b>SL:</b> <b>24120.00</b> (Spot Ref, 15.0 pts from wall 24100)
🎯 <b>Target:</b> <b>T1=24185.00 | T2=24220.00</b>

🛡️ <b>Wall Context:</b> <b>24100 PE</b> (14.2L contracts, +12.5%) | 3/3 snapshots persistent
🔁 <b>Retest Confirmation:</b> At <b>10:14 IST</b>, spot closed <b>24150.25</b> near <b>24100 PE</b>.

📄 <b>Contract:</b> NIFTY26NOV24150CE | Expiry 26-Nov-2026
✅ <b>Option Entry:</b> ₹ 112.50 | LTP: ₹ 112.50
📊 <b>Option Greeks:</b> Δ +0.512 | Γ .0024 | Θ -12.4/day | Vega 14.20 | IV 13.8%
🎯 <b>Target 1:</b> ₹ 138.00 (Spot: 24185.00)
🎯 <b>Target 2:</b> ₹ 162.00 (Reference | Spot: 24220.00)
🛑 <b>Stop Loss:</b> ₹ 89.00
📐 <b>Sizing:</b> 4 Lots (300 qty)
💰 <b>Risk Budget:</b> ₹7,050 (1.4% of ₹500,000)
```

#### 4.3.2. Trade Lifecycle Update (`format_telegram_trade_update`)
Mirrors `alerts.py:format_trade_update_payload`:
```html
🎯 🟢 <b>#1140 TRADE UPDATE: FAILED_BREAKOUT (BULLISH)</b>

🕒 <b>Time:</b> 24-Nov-2026 10:22:15 IST
📍 <b>Spot:</b> <b>24186.10</b>
⚡ <b>Action:</b> <b>🎯 Target 1 reached at 24186.10. Partial 50% booked (+35.85 pts). Stop Loss moved to Break-even (24150.25).</b>
✅ <b>Entry:</b> <b>24150.25</b>
🛑 <b>New SL:</b> <b>24150.25</b>
⭐ <b>Status:</b> <b>T1_HIT</b>
🎯 <b>Trigger Source:</b> Spot Index Touch
📈 <b>Reference Option P&L:</b> +₹25.50/share (+₹7,650 on 300 qty)
```

#### 4.3.3. Watchlist Observation Alert (`format_telegram_watchlist`)
Mirrors `alerts.py:build_watchlist_payload`:
```html
⚠️ <b>WATCHLIST ARMED: 24100 PE WALL</b>

🕒 <b>Time:</b> 24-Nov-2026 10:10:00 IST
📍 <b>Current Spot:</b> <b>24135.50</b>
🛡️ <b>Wall Barrier:</b> <b>24100 PE</b> — Support Wall. BULLISH setup -> trade side <b>CE</b>. OI 14.2L, +12.5%/evaluation.
⏱️ <b>Persistence:</b> 3 evaluations (180s duration)
💡 <b>Trader Guidance:</b> Watch for rejection bounce at 24100. Do not chase. Await confirmed signal.
🧠 <b>JEV Prediction:</b> Chance of closing above 24150.00: <b>78.4%</b>
```

#### 4.3.4. Watchlist Cancellation Alert (`format_telegram_cancellation`)
Mirrors `alerts.py:build_cancellation_payload`:
```html
🛑 <b>WATCH CANCELLED — BULLISH | BUY CE | 24100 PE WALL</b>

<b>Wall:</b> 24100 PE — Support Wall • BULLISH setup -> trade side CE
<b>Watch armed:</b> 24-Nov-2026 10:10:00 IST
<b>Cancelled at:</b> 24-Nov-2026 10:25:00 IST
<b>Spot at cancellation:</b> 24088.40
<b>Reason:</b> Spot breached below wall boundary without reversal confirmation.
<b>Trader Guidance:</b> No entry from this watch. Await a fresh setup watch and confirmed signal.
```

#### 4.3.5. System Initialization Banner (`format_telegram_startup`)
```html
🤖 <b>ARES (Adaptive Reversal & Entry Signal) - Initialization</b>
<pre>
[+] Config       : DEFAULT DAY PROFILE
[+] Target Asset : ^NSEI (1-minute timeframe)
[+] Detectors    : FailedBreakout, OIWallRejection, TrendExpansion
[+] Session      : 09:20 - 15:25 IST
[+] Cooldown     : 5 minutes between signals
[+] PDH / PDL    : 24200.50 / 23980.20
[+] ML Collection: ACTIVE (recording 50+ features per cycle)
[+] ML Predictor : ACTIVE (v1.joblib)
</pre>
```

#### 4.3.6. System Error Alert (`format_telegram_error`)
```html
🚨 <b>SYSTEM ALERT — ACTION REQUIRED</b>
<pre>
❌ Error  : Dhan API Authentication failed: 401 Token Expired
🕒 Time   : 10:35:12 IST
🛠️ Action : Check logs and refresh access token immediately.
</pre>
```

---

### 4.4. Transport Implementation Contract (`telegram_alerts.py`)

The transport layer interacts directly with `https://api.telegram.org/bot<TOKEN>/sendMessage`.

```python
async def send_telegram_raw(
    bot_token: str,
    chat_id: str,
    html_text: str,
    timeout: float = 5.0,
) -> bool:
    """Dispatches an HTML-formatted message to a Telegram chat.
    
    Guarantees non-blocking execution, exception containment,
    and payload truncation defense.
    """
    if not bot_token or not chat_id or not html_text:
        return False

    # Telegram message limit defense
    if len(html_text) > 4000:
        html_text = html_text[:3990] + "\n...[truncated]"

    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": html_text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(url, json=payload)
            if resp.status_code == 429:
                retry_after = resp.json().get("parameters", {}).get("retry_after", 5)
                logger.warning(f"Telegram rate limited. Retry after {retry_after}s.")
                return False
            resp.raise_for_status()
            return True
    except Exception as exc:
        logger.warning(f"[-] Telegram alert delivery failed: {type(exc).__name__} - {exc}")
        return False
```

---

### 4.5. Broadcast Orchestration in `alerts.py`

In `alerts.py`, all high-level alert functions are upgraded to fan out to both channels concurrently:

```python
async def send_discord(signal: AresSignal, spot: float) -> bool:
    """Broadcasts signal alert to Discord and Telegram concurrently."""
    tasks = []
    
    # Discord Task
    if settings.discord_webhook_url:
        tasks.append(_send_discord_signal_raw(signal, spot))
        
    # Telegram Task
    if settings.telegram_bot_token and settings.telegram_chat_id and settings.telegram_alerts_enabled:
        from telegram_alerts import send_telegram_signal
        tasks.append(send_telegram_signal(signal, spot))
        
    if not tasks:
        return False
        
    results = await asyncio.gather(*tasks, return_exceptions=True)
    # Consider delivered if at least one configured destination succeeded
    return any(r is True for r in results if not isinstance(r, Exception))
```

### 4.6. Durable Outbox Compatibility (`send_option_lifecycle_event`)

For `position_manager.py:_deliver_option_outbox`, the contract requires returning `DELIVERED`, `FAILED`, or `AMBIGUOUS`:
- **Dual-delivery Rule**: Discord is currently the primary audit trail. When Discord is configured, its result dictates the outbox status.
- Telegram delivery runs concurrently in the background and logs transport outcomes independently.
- If only Telegram is configured, Telegram's outcome (`True` -> `DELIVERED`, 4xx/5xx -> `FAILED`, Timeout -> `AMBIGUOUS`) governs the outbox transition.

---

## 5. Consequences

### Positive
- **Client Satisfaction**: Satisfies the primary client requirement for mobile Telegram signal delivery.
- **High Availability**: Dual delivery eliminates Discord as a single point of alert failure.
- **Clean Architecture**: `telegram_alerts.py` encapsulates Telegram-specific formatting without polluting `alerts.py`.
- **Zero Engine Regression**: Concurrent non-blocking dispatch and strict timeout fences preserve sub-second engine loop SLAs.

### Negative / Trade-offs
- **Additional Secrets**: Two new required environment variables (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`) for users enabling Telegram.
- **Telegram Rate Limits**: Telegram allows a maximum of 30 messages/second globally and 1 message/second per chat. Burst protection (such as rapid multi-target hits) must be accommodated by graceful error logging without crashing.

---

## 6. Implementation & Verification Plan (For Code Generator & QA)

1. **Step 1: Configuration**: Add `telegram_*` fields to `config.py` with empty string defaults.
2. **Step 2: Core Formatter & Client**: Create `telegram_alerts.py` with pure HTML formatting functions and async client.
3. **Step 3: Alert Integration**: Update `alerts.py` to dispatch to both channels concurrently.
4. **Step 4: Unit Test Suite**: Create `tests/unit/test_telegram_alerts.py` covering:
   - All formatting functions with bullish, bearish, and missing optional fields.
   - Successful delivery with mock HTTP 200.
   - Rate limit handling (HTTP 429).
   - Network timeout containment (`httpx.TimeoutException`).
   - Dual-dispatch fault isolation (one channel fails while other succeeds).
5. **Step 5: End-to-End Verification**: Validate on synthetic replay and check logs.
