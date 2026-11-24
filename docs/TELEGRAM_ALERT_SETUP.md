# ARES Telegram Alert Integration & Setup Guide

This guide provides end-to-end, step-by-step instructions for creating a Telegram Bot, setting up a dedicated Telegram Channel, extracting the required Channel `chat_id`, and configuring the ARES Trading Platform to broadcast real-time signals, watchlist observations, and trade lifecycle updates to Telegram.

---

## Architecture Overview

ARES broadcasts notifications simultaneously across dual channels:
- **Discord**: Uses Incoming Webhooks (`DISCORD_WEBHOOK_URL`).
- **Telegram**: Uses the Telegram Bot API (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`).

Both channels receive identical data and operate independently. A failure on one platform never blocks or degrades the other.

---

## Step 1: Create a Telegram Bot via @BotFather

Every Telegram integration requires a bot created through Telegram's official bot administrator, `@BotFather`.

1. Open the Telegram app on your mobile device or desktop.
2. In the search bar, search for `@BotFather` (ensure it has the official blue verification badge).
3. Click **Start** or send the command:
   ```text
   /start
   ```
4. Send the command to create a new bot:
   ```text
   /newbot
   ```
5. Follow the prompts:
   - **Bot Display Name**: Choose a friendly display name (e.g., `ARES Signals Bot` or `ARES Trading Desk`).
   - **Bot Username**: Choose a unique username ending in `bot` (e.g., `ares_trading_nifty_bot` or `my_ares_signal_bot`).
6. Upon successful creation, BotFather will display a message with your **HTTP API Token**:
   ```text
   Use this token to access the HTTP API:
   7123456789:AAHk1234567890abcdefghijklmnopqrstuv
   Keep your token secure and store it safely, it can be used by anyone to control your bot.
   ```
7. Copy and securely save this token. This is your `TELEGRAM_BOT_TOKEN`.

---

## Step 2: Create a Telegram Channel or Group

Signals can be delivered to either a **Private Channel** (recommended for proprietary trading signals) or a **Group**.

1. In Telegram, open the menu (or pencil icon on mobile) and select **New Channel**.
2. Enter a **Channel Name** (e.g., `ARES NIFTY Real-time Signals`) and an optional description.
3. Select **Private Channel** so only authorized subscribers with an invite link can view your trades.
4. Click **Create** / **Done**. Skip adding contacts for now.

---

## Step 3: Add Your Bot as a Channel Administrator

By default, bots cannot post messages to channels unless they are explicitly added as an **Administrator** with message posting privileges.

1. Open your newly created Telegram Channel.
2. Click the channel name at the top to open **Channel Info**.
3. Select **Administrators** (or **Manage Channel** > **Administrators** on Desktop).
4. Click **Add Administrator**.
5. In the search bar, type your bot's exact username (e.g., `@ares_trading_nifty_bot`) and select it.
6. Under permissions, ensure the following are enabled:
   - ✅ **Post Messages** (Required)
   - ✅ **Edit Messages of Others** (Optional, helpful for updating trade states)
7. Save / Confirm to grant administrator rights.

---

## Step 4: Retrieve Your Channel `chat_id`

Telegram channel IDs are unique numeric identifiers. For supergroups and private channels, the ID is a **negative number starting with `-100`** (e.g., `-1002345678901`).

Choose **any one** of the following three reliable methods to obtain your Channel `chat_id`:

### Method A: Browser / Telegram Bot API (Recommended & Cleanest)

1. Open your Telegram Channel and send any test message (e.g., `Hello ARES`).
2. Open your web browser and navigate to the following URL (replace `<YOUR_BOT_TOKEN>` with your actual token from Step 1):
   ```text
   https://api.telegram.org/bot<YOUR_BOT_TOKEN>/getUpdates
   ```
3. You will receive a JSON response. Look for the `channel_post` or `message` section:
   ```json
   {
     "ok": true,
     "result": [
       {
         "update_id": 987654321,
         "channel_post": {
           "message_id": 2,
           "chat": {
             "id": -1002145897632,
             "title": "ARES NIFTY Real-time Signals",
             "type": "channel"
           },
           "date": 1732435200,
           "text": "Hello ARES"
         }
       }
     ]
   }
   ```
4. The value inside `"chat": {"id": ...}` is your `chat_id` (e.g., `-1002145897632`).
5. **Note:** Include the minus sign and `-100` prefix!

> **Tip:** If the `result` array is empty (`"result": []`), post another message into your channel or forward a message there, then refresh the browser URL.

---

### Method B: Using Helper Bot (@userinfobot)

1. Search for `@userinfobot` or `@JsonDumpBot` in Telegram.
2. Forward any message from your Private Channel to that bot.
3. The bot will instantly reply with the metadata of the forwarded message, including:
   ```text
   Forwarded from: ARES NIFTY Real-time Signals
   ID: -1002145897632
   ```
4. Copy the full ID including the `-100` prefix.

---

### Method C: Telegram Web URL

1. Open [web.telegram.org](https://web.telegram.org) in your browser.
2. Click on your Channel.
3. Inspect the browser URL in the address bar:
   ```text
   https://web.telegram.org/a/#-2145897632
   ```
4. If the number in the URL is `-2145897632`, insert `100` right after `-` to form the standard Bot API ID:
   ```text
   -1002145897632
   ```

---

## Step 5: Test Connection via CLI (Curl)

Before starting ARES, test your bot credentials directly from your terminal:

```bash
curl -s -X POST "https://api.telegram.org/bot<YOUR_BOT_TOKEN>/sendMessage" \
  -d chat_id="<YOUR_CHAT_ID>" \
  -d parse_mode="HTML" \
  -d text="🤖 <b>ARES Signal Test</b>: Telegram bot connection successfully verified!"
```

**Expected Response:**
```json
{"ok":true,"result":{"message_id":3,"chat":{"id":-1002145897632,"title":"ARES NIFTY Real-time Signals","type":"channel"},"date":1732435300,"text":"🤖 ARES Signal Test: Telegram bot connection successfully verified!"}}
```

Check your Telegram Channel. You should see the test message appear immediately.

---

## Step 6: Configure ARES Environment Variables

### 1. Local Development (`.env`)

Add the following keys to your local `.env` file:

```bash
# =================================================================
# Telegram Alerts Configuration
# =================================================================
TELEGRAM_BOT_TOKEN="7123456789:AAHk1234567890abcdefghijklmnopqrstuv"
TELEGRAM_CHAT_ID="-1002145897632"

# Optional: Separate channel for system health/errors (defaults to TELEGRAM_CHAT_ID if unset)
TELEGRAM_HEALTH_CHAT_ID="-1002145897632"

# Master toggle (defaults to true if credentials are provided)
TELEGRAM_ALERTS_ENABLED=true
```

### 2. Fly.io Production Deployment

Inject the credentials into your Fly.io runtime environment:

```bash
fly secrets set \
  TELEGRAM_BOT_TOKEN="7123456789:AAHk1234567890abcdefghijklmnopqrstuv" \
  TELEGRAM_CHAT_ID="-1002145897632" \
  -a ares-trading-system
```

Verify secrets are loaded:
```bash
fly secrets list -a ares-trading-system
```

### 3. GitHub Actions Secrets (For ML Reports & CI Monitoring)

If you wish to receive weekly ML performance reports or CI failure notifications on Telegram:
1. Navigate to your GitHub repository -> **Settings** -> **Secrets and variables** -> **Actions**.
2. Click **New repository secret**.
3. Add `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`.

---

## Step 7: Verification & Live Startup

When ARES starts with Telegram configured, you will observe the following in your logs:

```text
[+] Telegram alert delivery initialized: Channel -1002145897632
[+] Broadcasting initialization banner to Discord and Telegram...
```

And your Telegram channel will receive the startup banner:
```html
🤖 ARES (Adaptive Reversal & Entry Signal) - Initialization
[+] Config       : DEFAULT DAY PROFILE
[+] Target Asset : ^NSEI (1-minute timeframe)
[+] Detectors    : FailedBreakout, OIWallRejection, TrendExpansion
[+] Session      : 09:20 - 15:25 IST
[+] Cooldown     : 5 minutes between signals
[+] PDH / PDL    : 24200.50 / 23980.20
[+] ML Collection: ACTIVE (recording 50+ features per cycle)
[+] ML Predictor : ACTIVE (v1.joblib)
```

---

## Troubleshooting & Common Error Codes

| Error Code | Error Description | Root Cause & Remediation |
|---|---|---|
| **400 Bad Request** | `chat not found` | The `TELEGRAM_CHAT_ID` is incorrect, or the bot was not added to the channel. Verify the `-100` prefix is included. |
| **400 Bad Request** | `can't parse entities` | Invalid HTML tag formatting. All dynamic strings must pass through `html.escape()`. |
| **401 Unauthorized** | `Unauthorized` | The `TELEGRAM_BOT_TOKEN` is invalid, expired, or has a typo. Recheck `@BotFather`. |
| **403 Forbidden** | `bot is not a member of the channel` | The bot was removed from the channel, or has not been promoted to an Administrator. |
| **403 Forbidden** | `need administrator rights to post` | The bot was added to the channel as a regular user instead of an Administrator, or the "Post Messages" permission was unchecked. |
| **429 Too Many Requests** | `Too Many Requests: retry after X` | Telegram rate limit exceeded (maximum 30 msg/sec globally, ~1 msg/sec per channel). ARES automatically logs the backoff warning and retries safely. |

---

## Security Best Practices

1. **Never commit `.env` or bot tokens to Git**: `TELEGRAM_BOT_TOKEN` grants full control over your bot. Ensure `.env` is listed in `.gitignore`.
2. **Channel Privacy**: Keep signal channels **Private**. Use invite links with administrator approval if managing client subscriptions.
3. **Dedicated Health Channel**: For enterprise operations, route system errors (`TELEGRAM_HEALTH_CHAT_ID`) to an internal admin channel to prevent operational noise in client-facing signal channels.
