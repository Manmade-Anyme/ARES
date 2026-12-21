import asyncio
from contextvars import ContextVar
import httpx
import math
import re
from copy import deepcopy
from datetime import datetime, timezone, timedelta
from typing import Any
from models import AresSignal, OIWallBias, OIWallWatchCancellation
from config import settings, detector_names, SESSION_DISPLAY

_OUTBOX_CHANNEL_CONTEXT: ContextVar[dict | None] = ContextVar("outbox_channels", default=None)


def _number(value, precision=".2f"):
    """Render unavailable quote/sizing data without inventing a numeric value."""
    if isinstance(value, bool):
        return "unavailable"
    try:
        number = float(value)
        return format(number, precision) if math.isfinite(number) else "unavailable"
    except (TypeError, ValueError, OverflowError):
        return "unavailable"


async def _fan_out(*tasks) -> bool:
    """Run transport tasks concurrently and report if any destination succeeded.

    Each ``task`` is an awaitable or ``None`` (skipped). Telegram and Discord
    are dispatched together so neither blocks the other, and exceptions are
    contained so one channel's failure never surfaces to the caller.
    """
    pending = [t for t in tasks if t is not None]
    if not pending:
        return False
    results = await asyncio.gather(*pending, return_exceptions=True)
    return any(r is True for r in results if not isinstance(r, BaseException))


def is_telegram_configured(cfg) -> bool:
    """True when Telegram delivery is enabled and configured with string credentials."""
    enabled = getattr(cfg, "telegram_alerts_enabled", True)
    token = getattr(cfg, "telegram_bot_token", "")
    chat_id = getattr(cfg, "telegram_chat_id", "")
    return (
        isinstance(enabled, bool)
        and enabled
        and isinstance(token, str)
        and bool(token)
        and isinstance(chat_id, str)
        and bool(chat_id)
    )


def _telegram_configured() -> bool:
    """True when Telegram delivery is enabled and minimally configured."""
    return is_telegram_configured(settings)


def _option_bracket_fields(signal, *, for_discord=False):
    """Show calculated option values independently of order execution eligibility."""
    bracket = getattr(signal, "bracket", None)
    status = getattr(signal, "options_sizing_status", "PENDING")
    if bracket is None and status == "PENDING":
        return []
    if bracket is None or bracket.greeks is None:
        reason = getattr(bracket, "rejection_reason", None) or status
        return [{"name": "📐 Option Sizing", "value": f"Option prices unavailable ({reason}).", "inline": False}]
    greeks = bracket.greeks
    lot_size = getattr(bracket, "lot_size", settings.nifty_lot_size)
    context = (getattr(signal, "market_context", None) or {}).get("options_sizing", {})
    uncapped = context.get("uncapped_suggested_lots", getattr(bracket, "uncapped_suggested_lots", None))
    capital, risk_pct = signal.capital, signal.risk_pct
    risk = None
    if _number(capital) != "unavailable" and _number(risk_pct) != "unavailable":
        risk = max(0, float(capital)) * max(0, float(risk_pct)) / 100
    contract_strike = getattr(bracket, "strike", None)
    contract_opt_type = getattr(bracket, "option_type", None)
    contract_prefix = (
        f"{contract_strike} {contract_opt_type} | "
        if contract_strike and contract_opt_type else ""
    )
    fields = [
        {"name": "📄 Contract", "value": f"{contract_prefix}{bracket.security_id} | Expiry {bracket.expiry_date}", "inline": True},
        {"name": "✅ Option Entry", "value": f"₹ {_number(bracket.entry_limit)} | LTP: ₹ {_number(signal.option_premium)}", "inline": True},
        {"name": "📊 Option Greeks", "value": f"Δ {_number(greeks.delta, '+.3f')} | Γ {_number(greeks.gamma, '.4f')} | Θ {_number(greeks.theta, '.1f')}/day | Vega {_number(greeks.vega)} | IV {_number(greeks.iv, '.1f')}%", "inline": False},
        {"name": "🎯 Target 1", "value": f"₹ {_number(bracket.target_1)} (Spot: {_number(signal.target_1)})", "inline": True},
        {"name": "🎯 Target 2", "value": f"₹ {_number(bracket.target_2)} (Reference | Spot: {_number(signal.target_2)})", "inline": True},
        {"name": "🛑 Stop Loss", "value": f"₹ {_number(bracket.catastrophic_opt_sl)} (Floor | Spot: {_number(bracket.synthetic_spot_sl)})" if for_discord else f"Layer 1 (Synthetic Invalidation): Spot {_number(bracket.synthetic_spot_sl)}\nLayer 2 (Broker Emergency Floor): ₹ {_number(bracket.catastrophic_opt_sl)}", "inline": False},
        {"name": "📐 Sizing", "value": f"{bracket.lots} Lots ({bracket.lots * lot_size} qty)", "inline": True},
        {"name": "💰 Risk Budget", "value": f"₹{_number(risk, '.0f')} ({_number(risk_pct, '.1f')}% of ₹{_number(capital, '.0f')} | Uncapped Suggestion: {_number(uncapped, '.0f')} lots)", "inline": False},
    ]
    if for_discord and not settings.discord_show_option_details:
        fields = [field for field in fields if field["name"] not in {
            "📊 Option Greeks", "💰 Risk Budget",
        }]
    if getattr(bracket, "iv_feed_warning", None):
        fields.append({"name": "⚠️ IV Diagnostic", "value": f"{bracket.iv_feed_warning} (diagnostic only)", "inline": False})
    return fields



def _parse_alert_timestamp(value):
    """Parse a datetime or ISO timestamp only if timezone-aware (Python 3.10 safe)."""
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else None
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    # PostgreSQL emits 1-5 fractional digits or +00 offsets; Python 3.10 requires 3/6 digits and ±HH:MM.
    text = re.sub(r"\.(\d+)(?=[+-]|$)", lambda match: "." + match.group(1)[:6].ljust(6, "0"), text)
    text = re.sub(r"([+-]\d{2})$", r"\1:00", text)
    text = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", text)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _format_wall_event_time(raw_timestamp):
    if not isinstance(raw_timestamp, str):
        return None
    event_time = _parse_alert_timestamp(raw_timestamp)
    if event_time is None:
        return None
    return event_time.astimezone(timezone(timedelta(hours=5, minutes=30))).strftime("%d-%b-%Y %H:%M IST")


def format_signal(signal: AresSignal, spot: float) -> str:
    """
    Formats the AresSignal into a premium, color-coded Discord message using diff blocks.
    """
    reasons_str = "\n".join([f"     • {r}" for r in signal.reasons])
    
    # Use diff block markers for color coding (+ for green/bullish, - for red/bearish)
    marker = "+" if signal.direction.value == "BULLISH" else "-"
    emoji = "🚨 🐂 🟢" if signal.direction.value == "BULLISH" else "🚨 🐻 🔴"
    
    # Get current IST time
    ist = timezone(timedelta(hours=5, minutes=30))
    now_ist = datetime.now(ist).strftime("%d-%b-%Y %H:%M:%S")

    sizing_str = ""
    bracket_fields = _option_bracket_fields(signal)
    if bracket_fields:
        sizing_str = "\n\n" + "\n".join(f"   {field['name']}: {field['value']}" for field in bracket_fields)
    elif getattr(signal, "suggested_lots", None) is not None:
        sizing_str = f"""

   📐 Option Sizing Calculator (Risk: {_number(signal.risk_pct, '.1f')}%) -
   🔢 Lots   : **{signal.suggested_lots}** (Nifty Lot Size: {settings.nifty_lot_size})
   ✅ Entry : **₹ {_number(signal.option_premium)}** (Delta: {_number(signal.option_delta, '+.4f')})
   🛑 SL  : **₹ {_number(signal.option_sl)}**
   🎯 Target : **₹ {_number(signal.option_target)}**"""

    ml_pred_str = ""
    if hasattr(signal, "ml_prediction") and signal.ml_prediction:
        prob = int(signal.ml_prediction.get("probability", 0) * 100)
        version = signal.ml_prediction.get("model_version", "v1")
        ml_pred_str = f"\n\n   🤖 ML Prediction: {prob}% (proxy model, {version})"

    msg = f"""```diff
{marker} {emoji} #{getattr(signal, 'signal_id', '0000')} SIGNAL DETECTED: {signal.setup_type.value} ({signal.direction.value})
```
   🕒 Time  : {now_ist} IST
   📍 Spot  : {spot:.2f}
   ✅ Entry : **{_number(signal.trigger_price)}** (Spot Ref)
   🛑 SL    : **{signal.stop_loss:.2f} **(Spot Ref)
   🎯 Target: **T1={signal.target_1:.2f} | T2={signal.target_2:.2f}**
   ⚡ Trade : **{signal.strike_to_trade} {signal.option_type}**
   ⭐ Confidence : {signal.confidence}{sizing_str}{ml_pred_str}

   📝 Reasons:
{reasons_str}"""
    return msg

async def _send_discord_signal_raw(signal: AresSignal, spot: float) -> bool:
    """Discord-only transport for a signal alert (no Telegram fan-out)."""
    if not settings.discord_webhook_url:
        return False

    is_bullish = signal.direction.value == "BULLISH"
    webhook_url = settings.discord_webhook_url

    # Get current IST time
    ist = timezone(timedelta(hours=5, minutes=30))
    now_ist = datetime.now(ist).strftime("%d-%b-%Y %H:%M:%S")

    color = 3066993 if is_bullish else 15158332  # Green or Red
    emoji = "🚨 🐂 🟢" if is_bullish else "🚨 🐻 🔴"
    title = f"{emoji} #{getattr(signal, 'signal_id', '0000')} SIGNAL DETECTED: {signal.setup_type.value} ({signal.direction.value})"

    sl_val = getattr(signal, "stop_loss", 0.0)
    sl_value = f"**{sl_val:.2f}** (Spot Ref)" if isinstance(sl_val, (int, float)) else f"**{sl_val}** (Spot Ref)"
    oi_ctx = getattr(signal, "oi_wall_context", None)
    if (
        isinstance(oi_ctx, dict)
        and isinstance(oi_ctx.get("wall_strike"), (int, float))
        and isinstance(sl_val, (int, float))
    ):
        w_strike = float(oi_ctx["wall_strike"])
        sl_diff = abs(sl_val - w_strike)
        sl_value = f"**{sl_val:.2f}** (Spot Ref, {sl_diff:.1f} pts from wall {w_strike:.0f})"

    # Base fields
    fields = [
        {"name": "🕒 Time", "value": f"{now_ist} IST", "inline": False},
        {"name": "📍 Spot", "value": f"**{spot:.2f}**", "inline": True},
        {"name": "⚡ Trade", "value": f"**{signal.strike_to_trade} {signal.option_type}**", "inline": True},
        {"name": "⭐ Confidence", "value": f"**{signal.confidence}**", "inline": True},
        {"name": "✅ Entry", "value": f"**{_number(signal.trigger_price)}**", "inline": True},
        {"name": "🛑 SL", "value": sl_value, "inline": True},
        {"name": "🎯 Target", "value": f"**T1={signal.target_1:.2f} | T2={signal.target_2:.2f}**", "inline": True}
    ]

    # OI Wall Context
    if (
        isinstance(oi_ctx, dict)
        and isinstance(oi_ctx.get("wall_strike"), (int, float))
    ):
        w_strike = float(oi_ctx["wall_strike"])
        w_opt = str(oi_ctx.get("wall_option_type", ""))
        raw_oi = oi_ctx.get("wall_oi")
        w_oi = (float(raw_oi) if isinstance(raw_oi, (int, float)) else 0.0) / 100000.0
        raw_change = oi_ctx.get("wall_oi_change_pct")
        w_change = float(raw_change) if isinstance(raw_change, (int, float)) else 0.0
        raw_snaps = oi_ctx.get("persistence_snapshots")
        snaps = int(raw_snaps) if isinstance(raw_snaps, (int, float)) else 0
        wall_text = f"**{w_strike:.0f} {w_opt}** ({w_oi:.1f}L contracts, +{w_change:.1f}%) | {snaps}/3 snapshots persistent"
        fields.append({"name": "🛡️ Wall Context", "value": wall_text, "inline": False})

        retest_time = _format_wall_event_time(oi_ctx.get("retest_timestamp"))
        if retest_time:
            retest_text = (
                f"At **{retest_time}**, spot closed **{signal.trigger_price:.2f}** "
                f"near **{w_strike:.0f} {w_opt}**."
            )
            interaction_time = _format_wall_event_time(oi_ctx.get("initial_interaction_timestamp"))
            if interaction_time:
                retest_text += f"\nInitial wall interaction: **{interaction_time}**"
            excursion = oi_ctx.get("favourable_excursion_pts")
            if isinstance(excursion, (int, float)):
                retest_text += f" | Favourable excursion: **{excursion:.2f} pts**"
            fields.append({"name": "🔁 Retest Confirmation", "value": retest_text, "inline": False})

    # Sizing fields
    bracket_fields = _option_bracket_fields(signal, for_discord=True)
    if bracket_fields:
        fields.extend(bracket_fields)
    elif getattr(signal, "suggested_lots", None) is not None:
        fields.append({"name": f"📐 Option Sizing Calculator (Risk: {_number(signal.risk_pct, '.1f')}%)", "value": "Calculations based on current capital", "inline": False})
        fields.append({"name": "🔢 Lots", "value": f"**{signal.suggested_lots}** (Nifty Lot Size: {settings.nifty_lot_size})", "inline": True})
        fields.append({"name": "✅ Option Entry", "value": f"**₹ {_number(signal.option_premium)}** (Delta: {_number(signal.option_delta, '+.4f')})", "inline": True})
        fields.append({"name": "🛑 Option SL", "value": f"**₹ {_number(signal.option_sl)}**", "inline": True})
        fields.append({"name": "🎯 Option Target", "value": f"**₹ {_number(signal.option_target)}**", "inline": True})

    option_context = (getattr(signal, "market_context", None) or {}).get("option_trailing") or {}
    if option_context.get("policy_version") in {"option_atr_v1", "option_premium_protection_v2"}:
        signal_time = signal.timestamp
        if isinstance(signal_time, datetime) and signal_time.tzinfo is None:
            signal_time = signal_time.replace(tzinfo=ist)
        fields[0]["value"] = _lifecycle_event_time(signal_time)

    # ML Prediction
    if hasattr(signal, "ml_prediction") and signal.ml_prediction:
        prob = int(signal.ml_prediction.get("probability", 0) * 100)
        version = signal.ml_prediction.get("model_version", "v1")
        fields.append({"name": "🤖 ML Prediction", "value": f"**{prob}%** (proxy model, {version})", "inline": False})

    # Reasons
    reasons_str = "\n".join([f"• {r}" for r in signal.reasons])
    fields.append({"name": "📝 Reasons", "value": reasons_str, "inline": False})

    payload = {
        "embeds": [
            {
                "title": title,
                "color": color,
                "fields": fields
            }
        ]
    }

    try:
        async with httpx.AsyncClient() as client:
            response = await client.post(webhook_url, json=payload)
            response.raise_for_status()
        return True
    except Exception as e:
        print(f"[-] Discord signal alert failed: {type(e).__name__} - {e}")
        return False


async def send_discord(signal: AresSignal, spot: float) -> bool:
    """Broadcast a signal alert to Discord and Telegram concurrently."""
    from telegram_alerts import send_telegram_signal

    discord_task = _send_discord_signal_raw(signal, spot) if settings.discord_webhook_url else None
    telegram_task = send_telegram_signal(signal, spot) if _telegram_configured() else None
    return await _fan_out(discord_task, telegram_task)


def _wall_role(bias: OIWallBias) -> str:
    return "resistance" if bias.wall_option_type == "CE" else "support"


def _watch_title(bias: OIWallBias) -> str:
    return (
        f"🛡️ 🟡 SETUP WATCH: OI_WALL_RETEST_READY — "
        f"{bias.direction.value} | BUY {bias.trade_option_type} | "
        f"{bias.wall_option_type} {bias.wall_strike:.0f} WALL"
    )


def _watch_guidance(bias: OIWallBias) -> str:
    wall = f"{bias.wall_option_type} {bias.wall_strike:.0f}"
    if bias.direction.value == "BEARISH":
        return (
            f"Wait for upward bounce/retest into {wall} resistance, then bearish rejection. "
            "No entry until confirmed signal. Do not chase breakdown."
        )
    return (
        f"Wait for downward dip/retest into {wall} support, then bullish hold. "
        "No entry until confirmed signal. Do not chase bounce."
    )


def format_watchlist_alert(bias: OIWallBias, spot: float) -> str:
    """
    Formats the watchlist alert text for console or dry-run testing.
    """
    wall_oi_lakhs = bias.wall_oi / 100000.0
    wall = f"{bias.wall_option_type} {bias.wall_strike:.0f}"
    return (
        f"{_watch_title(bias)}\n"
        f"Spot: {spot:.2f} | OI wall: {wall} {_wall_role(bias)} "
        f"({wall_oi_lakhs:.1f}L, {bias.wall_oi_change_pct:+.1f}%) | "
        f"Trade side: BUY {bias.trade_option_type}\n"
        f"Persistence: {bias.persistence_snapshots} snapshots\n"
        f"Guidance: {_watch_guidance(bias)}"
    )


def build_watchlist_payload(bias: OIWallBias, spot: float, observed_at=None) -> dict:
    """Freeze the original ready-watch embed without changing its fields."""
    ist = timezone(timedelta(hours=5, minutes=30))
    timestamp = observed_at or datetime.now(ist)
    timestamp = timestamp.replace(tzinfo=ist) if timestamp.tzinfo is None else timestamp.astimezone(ist)
    now_ist = timestamp.strftime("%d-%b-%Y %H:%M:%S")

    wall_oi_lakhs = bias.wall_oi / 100000.0
    header = _watch_title(bias)
    wall = f"{bias.wall_option_type} {bias.wall_strike:.0f}"

    fields = [
        {"name": "🕒 Time", "value": f"{now_ist} IST", "inline": True},
        {"name": "📍 Current Spot", "value": f"**{spot:.2f}**", "inline": True},
        {"name": "🛡️ Wall Barrier", "value": (
            f"**{wall}** — {_wall_role(bias)}. "
            f"{bias.direction.value} setup -> trade side **{bias.trade_option_type}**. "
            f"OI {wall_oi_lakhs:.1f}L, {bias.wall_oi_change_pct:+.1f}%/evaluation. "
            "Strike chosen on confirmed signal."
        ), "inline": False},
        {"name": "⏱️ Persistence", "value": f"{bias.persistence_snapshots} evaluations ({bias.persistence_duration_seconds:.0f}s duration)", "inline": True},
        {"name": "💡 Trader Guidance", "value": _watch_guidance(bias), "inline": False},
    ]

    payload = {
        "embeds": [
            {
                "title": header,
                "color": 16776960,  # Yellow / Amber
                "fields": fields,
                "footer": {"text": "ARES Trading System • Watchlist Observation"}
            }
        ]
    }

    return payload


async def _send_watchlist_discord_raw(bias: OIWallBias, spot: float) -> bool:
    """Discord-only transport for a watchlist observation."""
    if not settings.discord_webhook_url:
        return False
    payload = build_watchlist_payload(bias, spot)
    if settings.oi_watch_jev_enabled:
        minimum = settings.oi_watch_jev_minimum_move_points
        threshold = spot - minimum if bias.direction.value == "BEARISH" else spot + minimum
        comparison = "below" if bias.direction.value == "BEARISH" else "above"
        payload["embeds"][0]["fields"].append({
            "name": "🧠 JEV Prediction",
            "value": f"Chance of closing {comparison} {threshold:.2f}: unavailable\n"
                     f"{minimum:g}+ points beyond watch price.\n"
                     "Outlook: Unavailable\nSupporting evidence: Assessment unavailable\n"
                     f"Assessment time: {payload['embeds'][0]['fields'][0]['value']}\n"
                     "Experimental model estimate.",
            "inline": False,
        })
    async with httpx.AsyncClient(timeout=5.0) as client:
        try:
            response = await client.post(settings.discord_webhook_url, json=payload)
            response.raise_for_status()
            return True
        except Exception as e:
            print(f"[-] Alerts: Failed to send watchlist alert: {e}")
            return False


async def send_watchlist_alert(bias: OIWallBias, spot: float) -> bool:
    """Direct fallback: deliver the watch observation to Discord."""
    if not settings.oi_wall_enable_watchlist_alert or not settings.discord_webhook_url:
        return False
    return await _send_watchlist_discord_raw(bias, spot)

def build_cancellation_payload(event: OIWallWatchCancellation) -> dict:
    """Freeze the existing watch cancellation format for either delivery path."""
    ist = timezone(timedelta(hours=5, minutes=30))

    def event_time(value):
        # Naive candle times follow the project's local-market-time convention.
        value = value.replace(tzinfo=ist) if value.tzinfo is None else value.astimezone(ist)
        return value.strftime("%d-%b-%Y %H:%M:%S IST")

    guidance = "No entry from this watch. Await a fresh setup watch and confirmed signal. This cancels the watch, not an existing trade."
    if event.reason.startswith("Final signal"):
        guidance = "Final signal alert was not delivered. Check recorded signals and any existing trade. This cancels the watch and does not close a trade."

    bias = event.bias
    wall = f"{bias.wall_option_type} {bias.wall_strike:.0f}"
    payload = {"embeds": [{
        "title": (
            f"🛑 WATCH CANCELLED — {bias.direction.value} | "
            f"BUY {bias.trade_option_type} | {wall} WALL"
        ),
        "color": 15158332,
        "fields": [
            {"name": "Wall", "value": f"{wall} — {_wall_role(bias)} • {bias.direction.value} setup -> trade side {bias.trade_option_type}", "inline": True},
            {"name": "Watch armed", "value": event_time(event.watch_timestamp), "inline": True},
            {"name": "Cancelled at", "value": event_time(event.timestamp), "inline": True},
            {"name": "Spot at cancellation", "value": f"{event.spot:.2f}", "inline": True},
            {"name": "Reason", "value": event.reason, "inline": False},
            {"name": "Trader Guidance", "value": guidance, "inline": False},
        ],
        "footer": {"text": f"ARES • Watch cancellation • {event.event_id}"},
    }]}
    return payload


async def _send_watchlist_cancellation_discord_raw(event: OIWallWatchCancellation) -> bool:
    """Discord-only transport for a watch cancellation."""
    if not settings.discord_webhook_url:
        return False
    payload = build_cancellation_payload(event)
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.post(settings.discord_webhook_url, json=payload)
            response.raise_for_status()
        return True
    except Exception as exc:
        print(f"[-] Alerts: Failed to send watch cancellation: {exc}")
        return False


async def send_watchlist_cancellation(event: OIWallWatchCancellation) -> bool:
    """Close a delivered watch on Discord even if new watch alerts have since been disabled."""
    if not settings.discord_webhook_url:
        return False
    return await _send_watchlist_cancellation_discord_raw(event)


async def dispatch_oi_wall_watch_alerts(entry_filter, spot: float, *, outbox=None, **market) -> None:
    """Deliver cancellations before fresh watches; acknowledge only accepted posts."""
    try:
        if outbox is not None:
            for event in entry_filter.pending_watch_lifecycle:
                payload = build_cancellation_payload(event.cancellation) if event.cancellation else None
                outbox.submit_transition(event.event_id, event.action, payload)
                entry_filter.acknowledge_watch_lifecycle(event)
            observation = entry_filter.latest_watch_observation
            if (observation is not None and settings.oi_wall_enable_watchlist_alert
                    and settings.discord_webhook_url):
                payload = build_watchlist_payload(observation.bias, observation.spot, observation.timestamp)
                restart = OIWallWatchCancellation(
                    bias=observation.bias, watch_timestamp=observation.timestamp,
                    timestamp=observation.timestamp, spot=observation.spot,
                    reason="Trading process restarted", event_id=observation.event_id,
                )
                restart_payload = build_cancellation_payload(restart)
                for field in restart_payload["embeds"][0]["fields"]:
                    if field["name"] == "Cancelled at":
                        field["value"] = "__WORKER_TIME__"
                outbox.submit_watch(observation, payload, restart_payload, **market)
                entry_filter.acknowledge_watch_outbox(observation.event_id)
            return
        # No durable owner: retain the legacy retry/cancellation behavior.
        for event in entry_filter.pending_watch_lifecycle:
            entry_filter.acknowledge_watch_lifecycle(event)
        for event in entry_filter.pending_watchlist_cancellations:
            if not await send_watchlist_cancellation(event):
                return
            entry_filter.acknowledge_watchlist_cancellation(event.event_id)
        watch = entry_filter.latest_watchlist_event
        if watch is not None and await send_watchlist_alert(watch, spot):
            entry_filter.acknowledge_watchlist(watch.wall_key)
    except Exception as exc:
        # Notification failures must not interrupt signal persistence or trading.
        print(f"[-] Alerts: OI watch delivery failed: {exc}")


async def _send_startup_discord_raw(
    pdh: float,
    pdl: float,
    profile_name: str = "DEFAULT",
    ml_active: bool = False,
    predictor_active: bool = False,
    predictor_model_name: str = "v1.joblib",
) -> None:
    """Discord-only transport for the startup banner."""
    webhook_url = settings.discord_webhook_url
    if not webhook_url:
        return

    # No leading "+ " on these values — the template already prefixes every line
    # with it. Carrying it here too rendered "+ + [+] ML Data Collection ...".
    ml_line = "ACTIVE (recording 50+ features per cycle)" if ml_active else "inactive (table not found)"
    predictor_line = f"ACTIVE ({predictor_model_name})" if predictor_active else "inactive (model not loaded)"

    msg = f"""```diff
+ =================================================================
+ 🤖 ARES (Adaptive Reversal & Entry Signal) - Initialization
+ =================================================================
+ [+] Config       : {profile_name} DAY PROFILE
+ [+] Target Asset : {settings.yahoo_symbol} (1-minute timeframe)
+ [+] Detectors    : {', '.join(detector_names())}
+ [+] Session      : {SESSION_DISPLAY}
+ [+] Cooldown     : {settings.signal_cooldown_minutes} minutes between signals
+ [+] PDH / PDL    : {pdh:.2f} / {pdl:.2f}
+ [+] ML Collection: {ml_line}
+ [+] ML Predictor : {predictor_line}
+ =================================================================
```"""

    payload = {"content": msg}
    
    async with httpx.AsyncClient() as client:
        try:
            response = await client.post(webhook_url, json=payload)
            response.raise_for_status()
        except Exception as e:
            print(f"[-] Discord startup alert failed: {type(e).__name__} - {e}")


async def send_startup_alert(
    pdh: float,
    pdl: float,
    profile_name: str = "DEFAULT",
    ml_active: bool = False,
    predictor_active: bool = False,
    predictor_model_name: str = "v1.joblib",
) -> None:
    """Send the startup banner to Discord (Telegram startup banner disabled)."""
    if not settings.discord_webhook_url:
        print("[*] Alerts: Discord unconfigured; skipping startup banner.")
        return
    await _send_startup_discord_raw(
        pdh, pdl, profile_name, ml_active, predictor_active, predictor_model_name
    )


async def _send_error_discord_raw(error_msg: str) -> None:
    """Discord-only transport for a system error alert."""
    webhook_url = settings.discord_health_webhook_url or settings.discord_webhook_url
    if not webhook_url:
        return
        
    ist = timezone(timedelta(hours=5, minutes=30))
    now_ist = datetime.now(ist).strftime("%H:%M:%S")
    
    msg = f"""```diff
- 🚨 SYSTEM ALERT — ACTION REQUIRED
- ──────────────────────────────────
- ❌ Error  : {error_msg}
- 🕒 Time   : {now_ist} IST
-
- 🛠️ Action : Check logs and restart system.
- ──────────────────────────────────
```"""

    payload = {"content": msg}
    
    async with httpx.AsyncClient() as client:
        try:
            response = await client.post(webhook_url, json=payload)
            response.raise_for_status()
        except Exception as exc:
            print(f"[-] Discord error alert failed: {type(exc).__name__}")


async def send_error_alert(error_msg: str) -> None:
    """Send a system error alert to Discord (Telegram error alerts disabled)."""
    if not (settings.discord_health_webhook_url or settings.discord_webhook_url):
        return
    await _send_error_discord_raw(error_msg)

def trade_update_action_text(update_type: str, trade: dict) -> str:
    """The human sentence describing one trade state change.

    Pure and exhaustive on purpose. TASK-198 added STOPPED_OUT_AT_BE to
    position_manager but not here, so the if/elif chain this replaces fell
    through and rendered "⚡ Action : ****" in the live Discord embed for every
    break-even exit. The final fallback means a state added to position_manager
    in future degrades to a readable line instead of a blank one.
    """
    opt_ctx = (trade.get("market_context") or {}).get("option_trailing")
    is_option_atr = opt_ctx is not None and opt_ctx.get("policy_version") in {"option_atr_v1", "option_premium_protection_v2"}

    if update_type == "T1_HIT":
        if is_option_atr:
            return "Target 1 Reached! 50% model-booked (Score: 1). Stop Loss moved to Entry."
        return "Target 1 Reached! Stop Loss trailed to Entry."
    if update_type in ("T2_HIT", "T2_REACHED"):
        if is_option_atr:
            if opt_ctx.get("protection_mode") == "ATR":
                return "Target 2 Reached! Cumulative 80% model-booked (Score: 2). 20% Runner active; ATR Trailing SL retained."
            if opt_ctx.get("protection_mode") == "T1_FLOOR":
                return "Target 2 Reached! Cumulative 80% model-booked (Score: 2). Stop Loss moved to T1; 20% Runner active."
            return "Target 2 Reached! Cumulative 80% model-booked (Score: 2). 20% Runner active."
        return "Target 2 Reached! Trade Closed with Full Profit."
    if update_type == "ATR_ACTIVE":
        return "Option ATR Protection Activated."
    if update_type in ("OPTION_SL_RATCHETED", "ATR_SL_UPDATED"):
        if is_option_atr:
            return "Option ATR Stop Loss Tightened."
        return "ATR trailing stop tightened."
    if update_type == "ATR_SL_HIT":
        if is_option_atr:
            if opt_ctx.get("policy_version") == "option_premium_protection_v2":
                if opt_ctx.get("highest_milestone", 0) >= 2 or opt_ctx.get("phase") == "POST_T2":
                    return "Option Stop Loss Hit. Final 20% Runner Closed (Score: 2 retained)."
                return "Option Stop Loss Hit. Remaining 50% Closed (Score: 1 retained)."
            if opt_ctx.get("highest_milestone", 0) >= 2 or opt_ctx.get("phase") == "POST_T2":
                return "Option Stop Loss Hit on 5-Minute Close. Final 20% Runner Closed (Score: 2 retained)."
            return "Completed 5-minute close crossed Option ATR Stop. Remaining 50% Closed (Score: 1 retained)."
        return "5-minute close crossed ATR Stop Loss. Runner exit triggered."
    if update_type == "OPTION_SL_FLOOR_HIT":
        if is_option_atr and opt_ctx.get("policy_version") == "option_premium_protection_v2":
            if opt_ctx.get("premium_stop_source") == "T1_FLOOR" or (opt_ctx.get("exit") or {}).get("stop_source") == "T1_FLOOR":
                return "T1 Trailing Stop Loss Hit. Final 20% Runner Closed (Score: 2 retained)."
            return "Option SL Floor Hit. Final 20% Runner Closed (Score: 2 retained)."
        return "Option SL Floor Hit on 5-Minute Close. Final 20% Runner Closed (Score: 2 retained)."
    if update_type == "T2_TOUCHED":
        return "Target 2 touched! ATR runner remains active."
    if update_type == "STOPPED_OUT_AT_BE":
        if is_option_atr:
            is_post_t2 = opt_ctx.get("highest_milestone", 0) >= 2 or opt_ctx.get("phase") == "POST_T2"
            pct_closed = "Final 20% Runner Closed (Score: 2 retained)." if is_post_t2 else "Remaining 50% Closed (Score: 1 retained)."
            premium_domain = (opt_ctx.get("exit") or {}).get("stop_domain") == "OPTION_PREMIUM"
            if premium_domain:
                return f"Option-premium break-even stop hit. {pct_closed}"
            return f"Trailing Stop Loss Hit at Entry. {pct_closed}"
        return "Trailing Stop Loss Hit at Entry. T1 Profit Locked; Trade Closed."
    if update_type == "SL_HIT":
        # Pre-TASK-198 rows can still reach here with a trailed stop; keep
        # reporting those as the break-even exit they were.
        if trade.get("state") == "T1_HIT" or trade.get("stop_loss") == trade.get("entry_price"):
            return "Trailing Stop Loss Hit at Entry. Trade Closed."
        if is_option_atr:
            premium_domain = (opt_ctx.get("exit") or {}).get("stop_domain") == "OPTION_PREMIUM"
            if premium_domain:
                return "Initial option-premium SL hit. Trade Closed (Score: 0)."
            return "Index Stop Loss Hit before T1. 100% Closed (Score: 0)."
        return "Stop Loss Hit. Trade Closed."
    if update_type == "MONITORING_UNAVAILABLE":
        return "Option candle data feed delayed (> 60s past candle close). Retaining last locked stop."
    if update_type == "MONITORING_RESTORED":
        return "Option candle data feed restored. Resuming chronological processing."
    if update_type in ("PERSISTENCE_FAILURE", "PERSISTENCE_FAILED"):
        return "Database persistence failure. Memory state active; unconfirmed in database."
    return f"Trade Closed ({update_type})."


def _stale_quote_option_price(opt_ctx, legs, leg_key, event_time=None):
    """Option B fallback: use opt_ctx['last_option_quote'] only if <= 30s old at the target event."""
    quote = opt_ctx.get("last_option_quote")
    if not isinstance(quote, dict) or isinstance(quote.get("price"), bool) or _number(quote.get("price")) == "unavailable":
        return None
    price = float(quote["price"])
    if price <= 0:
        return None
    quote_at = _parse_alert_timestamp(quote.get("observed_at"))
    if quote_at is None:
        return None
    opt_time_key = "t1_at" if leg_key == "T1" else "t2_at"
    ref_candidates = (
        (legs.get(leg_key) or {}).get("event_at"),
        opt_ctx.get(opt_time_key),
        event_time,
    )
    ref_at = None
    for candidate in ref_candidates:
        ref_at = _parse_alert_timestamp(candidate)
        if ref_at is not None:
            break
    if ref_at is None:
        if event_time is not None:
            return None
        ref_at = datetime.now(timezone.utc)
    delta = (ref_at - quote_at).total_seconds()
    return price if -10 <= delta <= 30 else None


def _reference_pnl_lots(sizing):
    """Return effective lot multiplier (1 lot when suggested/final lots is 0 or missing) and label."""
    raw_lots = next(
        (
            sizing.get(key)
            for key in ("final_lots", "lots", "suggested_lots")
            if not isinstance(sizing.get(key), bool) and _number(sizing.get(key)) != "unavailable"
        ),
        None,
    )
    if raw_lots is not None:
        lots_val = float(raw_lots)
        if lots_val > 0:
            if lots_val == 1:
                return 1.0, "(reference accounting)"
            lot_text = int(lots_val) if lots_val.is_integer() else lots_val
            return lots_val, f"(reference accounting; {lot_text} lots)"
        if lots_val == 0:
            return 1.0, "(1-lot reference accounting; 0 lots suggested)"
    return 1.0, "(1-lot reference accounting)"


def _option_lifecycle_estimate(trade, spot, update_type, event_time=None):
    """Project option lifecycle outcomes without mislabelling spot events as fills."""
    opt_ctx = (trade.get("market_context") or {}).get("option_trailing") or {}
    sizing = (trade.get("market_context") or {}).get("options_sizing") or {}
    if not sizing and not opt_ctx:
        return ""
    if update_type == "T2_TOUCHED":
        return (f"\n🎯 **Option T2 reference**: ₹ {_number(sizing.get('target_2'))}. "
                "Reference only; not an observed premium touch or executed exit.")
    entry = opt_ctx.get("original_option_entry") or sizing.get("entry_limit") or sizing.get("premium") or None
    lot_size = sizing.get("lot_size", settings.nifty_lot_size)
    t1 = sizing.get("target_1") or sizing.get("option_target") or None
    is_versioned = opt_ctx.get("policy_version") in {"option_atr_v1", "option_premium_protection_v2"}

    if update_type in ("ATR_ACTIVE", "ATR_SL_UPDATED", "OPTION_SL_RATCHETED"):
        locked_sl = opt_ctx.get("locked_option_sl")
        if locked_sl is not None:
            return f"\n🛡️ **Active Option SL**: ₹ {_number(locked_sl)}"
        greeks = sizing.get("greeks") or {}
        values = (entry, greeks.get("delta"), greeks.get("gamma"), trade.get("stop_loss"), trade.get("entry_price"))
        option_sl = None
        if all(_number(value) != "unavailable" for value in values):
            move = float(trade["stop_loss"]) - float(trade["entry_price"])
            option_sl = float(entry) + float(greeks["delta"]) * move + .5 * float(greeks["gamma"]) * move * move
        return f"\n🛡️ **Estimated Option SL**: ₹ {_number(option_sl)} (model estimate)"

    exit_info = opt_ctx.get("exit") or {}
    exit_price = exit_info.get("reference_exit_price") or exit_info.get("option_close")
    legs = (opt_ctx.get("accounting") or {}).get("legs") or {}
    stale_quote = False
    if exit_price is None:
        exit_price = (legs.get("EXIT") or {}).get("option_price")
    if exit_price is None:
        if update_type in ("T1_HIT", "T2_HIT", "T2_REACHED"):
            leg_key = "T1" if update_type == "T1_HIT" else "T2"
            exit_price = (legs.get(leg_key) or {}).get("option_price")
            if exit_price is None:
                if is_versioned:
                    exit_price = _stale_quote_option_price(opt_ctx, legs, leg_key, event_time=event_time)
                    stale_quote = exit_price is not None
                else:
                    exit_price = t1 if leg_key == "T1" else sizing.get("target_2")
        elif update_type == "STOPPED_OUT_AT_BE":
            exit_price = entry
        else:
            greeks = sizing.get("greeks") or {}
            delta, gamma = greeks.get("delta"), greeks.get("gamma")
            values = (entry, delta, gamma, spot, trade.get("entry_price"))
            if all(_number(value) != "unavailable" for value in values):
                move = float(spot) - float(trade["entry_price"])
                exit_price = float(entry) + float(delta) * move + .5 * float(gamma) * move * move
                if exit_price <= 0:
                    exit_price = None

    pnl_per_lot = None
    if all(_number(value) != "unavailable" for value in (entry, exit_price, lot_size)) and float(lot_size) > 0:
        pnl_per_lot = (float(exit_price) - float(entry)) * float(lot_size)

    stale_suffix = " (stale quote)" if stale_quote else ""
    text = (
        f"\n💰 **Estimated Option Exit**: ₹ {_number(exit_price)} "
        f"(₹ {_number(pnl_per_lot, '+.2f')} / lot){stale_suffix}\n"
        "Option figures are model estimates, not confirmed fills."
    )
    if update_type == "T1_HIT":
        text += f"\n🛡️ **SL Status**: Break-Even Spot {_number(trade.get('entry_price'))}; entry premium reference ₹ {_number(entry)}. 50% partial-booking model."
    elif update_type in ("T2_HIT", "T2_REACHED") and is_versioned:
        if opt_ctx.get("protection_mode") == "ATR" and opt_ctx.get("locked_option_sl") is not None:
            text += f"\n🛡️ **SL Status**: ATR Trailing Option SL ₹ {_number(opt_ctx.get('locked_option_sl'))} retained (above T1 ₹ {_number(t1)})."
        elif opt_ctx.get("protection_mode") == "T1_FLOOR" and opt_ctx.get("locked_option_sl") is not None:
            text += f"\n🛡️ **SL Status**: Moved to T1 Spot {_number(trade.get('target_1'))}; Option SL ₹ {_number(opt_ctx.get('locked_option_sl'))} (ATR activates above this level)."
    show_blended_pnl = update_type == "STOPPED_OUT_AT_BE" or (
        is_versioned
        and opt_ctx.get("phase") == "CLOSED"
        and (opt_ctx.get("highest_milestone") or 0) >= 1
        and update_type in {"ATR_SL_HIT", "OPTION_SL_FLOOR_HIT", "SL_HIT"}
    )
    if show_blended_pnl:
        if is_versioned:
            total_points = (opt_ctx.get("accounting") or {}).get("option_total_points")
            if total_points is not None and _number(lot_size) != "unavailable" and float(lot_size) > 0:
                effective_lots, lot_label = _reference_pnl_lots(sizing)
                net = float(total_points) * float(lot_size) * effective_lots
                be_note = " Spot break-even does not guarantee option break-even." if update_type == "STOPPED_OUT_AT_BE" else ""
                text += f"\n💰 **Estimated Trade PnL**: ₹ {_number(net, '+.2f')} {lot_label}.{be_note}"
        else:
            if all(_number(value) != "unavailable" for value in (t1, entry, lot_size)) and float(lot_size) > 0:
                effective_lots, lot_label = _reference_pnl_lots(sizing)
                net = (float(t1) - float(entry)) * float(lot_size) * effective_lots * .5
                model_label = "(1-lot reference accounting; 0 lots suggested; 50% T1 booking model)" if "0 lots suggested" in lot_label else "(50% T1 booking model)"
                text += f"\n💰 **Estimated Trade PnL**: ₹ {_number(net, '+.2f')} {model_label}. Spot break-even does not guarantee option break-even."
    return text


def _lifecycle_event_time(value):
    """Never substitute detection/wall time for a historical event timestamp."""
    timestamp = _parse_alert_timestamp(value)
    if timestamp is None:
        return "unavailable"
    return timestamp.astimezone(timezone(timedelta(hours=5, minutes=30))).strftime("%d-%b-%Y %H:%M:%S IST")


def format_trade_update_payload(trade: dict, spot: float, update_type: str, event_time=None) -> dict:
    """Renders the standard, clean Trade Update embed matching production UI & Discord."""
    is_bullish = trade.get("direction") == "BULLISH"
    color = 3066993 if is_bullish else 15158332  # Green or Red
    if update_type in {"PERSISTENCE_FAILURE", "PERSISTENCE_FAILED"}:
        color = 15158332

    if update_type in {"T1_HIT", "T2_HIT", "T2_REACHED"}:
        icon = "🎯 🟢"
    elif update_type in {"SL_HIT", "STOPPED_OUT_AT_BE", "ATR_SL_HIT", "OPTION_SL_FLOOR_HIT"}:
        icon = "💥 🛑"
    elif update_type in {"PERSISTENCE_FAILURE", "PERSISTENCE_FAILED"}:
        icon = "⚠️"
    else:
        icon = "🚨 🐂 🟢" if is_bullish else "🚨 🐻 🔴"

    ist = timezone(timedelta(hours=5, minutes=30))
    if event_time is not None:
        display_time = _lifecycle_event_time(event_time)
    else:
        display_time = datetime.now(ist).strftime("%d-%b-%Y %H:%M:%S IST")

    action_text = trade_update_action_text(update_type, trade)

    spot_val = _number(spot)
    spot_str = f"**{spot_val}**" if spot_val != "unavailable" else "unavailable"
    entry_val = _number(trade.get("entry_price"))
    entry_str = f"**{entry_val}**" if entry_val != "unavailable" else "unavailable"
    sl_val = _number(trade.get("stop_loss"))
    sl_str = f"**{sl_val}**" if sl_val != "unavailable" else "unavailable"
    # T2_TOUCHED is a non-terminal ATR runner milestone whose DB state stays T1_HIT;
    # display T2_TOUCHED in the alert status line so it does not contradict Action.
    display_status = "T2_TOUCHED" if update_type == "T2_TOUCHED" else trade.get("state", "OPEN")

    description = f"""
🕒 **Time**    : {display_time}
📍 **Spot**    : {spot_str}
⚡ **Action**  : **{action_text}**
✅ **Entry**   : {entry_str}
🛑 **New SL**  : {sl_str}
⭐ **Status**  : **{display_status}**
"""
    opt_trailing = (trade.get("market_context") or {}).get("option_trailing")
    if update_type in {"ATR_SL_UPDATED", "ATR_SL_HIT"} and not (
        opt_trailing and opt_trailing.get("policy_version") in {"option_atr_v1", "option_premium_protection_v2"}
    ):
        atr = (trade.get("market_context") or {}).get("atr_trailing") or {}
        description += f"\n🛑 **Previous SL**: {_number(atr.get('previous_sl', trade.get('stop_loss')))}\n📐 **Method**: 5-minute ATR trailing"

    if update_type in ("T1_HIT", "T2_HIT", "T2_REACHED"):
        trigger_domain = (opt_trailing or {}).get("target_trigger_domain")
        if trigger_domain == "OPTION_PREMIUM":
            quote_price = ((opt_trailing or {}).get("last_option_quote") or {}).get("price")
            description += f"\n🎯 **Trigger Source**: Option Premium Quote (₹ {_number(quote_price)})"
        else:
            description += "\n🎯 **Trigger Source**: Spot Index Touch"

    if update_type == "T2_TOUCHED":
        marker = ((trade.get("market_context") or {}).get("target_milestones") or {}).get("t2") or {}
        touched_at = marker.get("touched_at")
        try:
            touch_time = datetime.fromisoformat(touched_at.replace("Z", "+00:00")).astimezone(ist).strftime("%d-%b-%Y %H:%M:%S IST")
        except (AttributeError, TypeError, ValueError):
            touch_time = "unavailable"
        if marker.get("time_basis") == "candle_start":
            touch_time += " (candle start; exact touch time unknown)"
        elif marker.get("time_basis") == "entry_boundary":
            touch_time += " (entry boundary; exact touch time unknown)"
        description += (f"\n🎯 **Spot T2**: {_number(marker.get('target_spot', trade.get('target_2')))}"
                        f"\n🕒 **Time reference**: {touch_time}"
                        "\n🏃 **Runner**: Active under ATR; no exit or additional booking.")
        if marker.get("spot_points_from_entry") is not None:
            description += f"\n📈 **Spot move to T2**: {_number(marker['spot_points_from_entry'], '+.2f')} points (reference)."

    description += _option_lifecycle_estimate(trade, spot, update_type, event_time=event_time)

    display_id = trade.get("display_id") or trade.get("signal_id", "0000")
    setup_type = trade.get("setup_type", "TRADE")
    direction = trade.get("direction", "NEUTRAL")

    return {
        "embeds": [
            {
                "title": f"{icon} #{display_id} TRADE UPDATE: {setup_type} ({direction})",
                "color": color,
                "description": description.strip(),
            }
        ]
    }


def _prepare_option_lifecycle_inputs(event: dict) -> tuple[dict, Any, str, Any]:
    """Merge top-level lifecycle overrides onto an immutable trade snapshot copy."""
    trade = deepcopy(event.get("trade") or {})
    context = deepcopy(event.get("option_trailing") or (trade.get("market_context") or {}).get("option_trailing") or {})
    kind = event.get("type") or event.get("update_type") or "TRADE_UPDATE"

    mc = trade.setdefault("market_context", {})
    mc["option_trailing"] = context
    if event.get("previous_stop") is not None and "previous_locked_option_sl" not in context:
        context["previous_locked_option_sl"] = event.get("previous_stop")

    spot = event.get("index_price")
    event_time = event.get("event_time") or (context.get("exit") or {}).get("event_at")
    return trade, spot, kind, event_time


def render_option_lifecycle_event(event: dict) -> dict:
    """Render an immutable, committed lifecycle snapshot in clean standard trade update format."""
    trade, spot, kind, event_time = _prepare_option_lifecycle_inputs(event)
    return format_trade_update_payload(trade, spot, kind, event_time)


async def send_option_lifecycle_event(event: dict) -> str:
    """Broadcast a committed lifecycle snapshot to Discord and Telegram independently.

    Returns ``DELIVERED``, ``FAILED``, or ``AMBIGUOUS`` for the durable outbox.
    Each configured channel's outcome is tracked separately via
    ``_OUTBOX_CHANNEL_CONTEXT`` (or ``event["_channel_statuses"]``) so retries
    only dispatch unfinished channels without duplicating or dropping either.
    Monitoring alerts stay silenced.
    """
    kind = event.get("type") or event.get("update_type")
    if kind in {"MONITORING_UNAVAILABLE", "MONITORING_RESTORED"}:
        return "DELIVERED"

    from telegram_alerts import send_telegram_lifecycle_event

    discord_configured = bool(settings.discord_webhook_url)
    telegram_configured = _telegram_configured()
    if not discord_configured and not telegram_configured:
        return "FAILED"

    ctx = _OUTBOX_CHANNEL_CONTEXT.get()
    prior = {}
    if isinstance(ctx, dict) and isinstance(ctx.get("prior"), dict):
        prior = ctx["prior"]
    elif isinstance(event.get("_channel_statuses"), dict):
        prior = event["_channel_statuses"]

    async def _discord_leg() -> str:
        payload = render_option_lifecycle_event(event)
        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(settings.discord_webhook_url, json=payload)
                response.raise_for_status()
            return "DELIVERED"
        except (httpx.ConnectTimeout, httpx.ConnectError, httpx.PoolTimeout, httpx.HTTPStatusError):
            return "FAILED"
        except (httpx.TimeoutException, httpx.TransportError):
            return "AMBIGUOUS"

    channels_to_run = []
    outcomes = {}
    if discord_configured:
        if prior.get("discord") in {"DELIVERED", "AMBIGUOUS"}:
            outcomes["discord"] = prior["discord"]
        else:
            channels_to_run.append(("discord", _discord_leg()))
    if telegram_configured:
        if prior.get("telegram") in {"DELIVERED", "AMBIGUOUS"}:
            outcomes["telegram"] = prior["telegram"]
        else:
            channels_to_run.append(("telegram", send_telegram_lifecycle_event(event)))

    if channels_to_run:
        results = await asyncio.gather(
            *(coro for _, coro in channels_to_run),
            return_exceptions=True,
        )
        for (channel, _), result in zip(channels_to_run, results):
            outcomes[channel] = result if not isinstance(result, BaseException) else "AMBIGUOUS"

    if isinstance(ctx, dict):
        ctx["outcomes"] = outcomes

    statuses = list(outcomes.values())
    if any(state == "FAILED" for state in statuses):
        return "FAILED"
    if any(state == "AMBIGUOUS" for state in statuses):
        return "AMBIGUOUS"
    return "DELIVERED"


async def _send_trade_update_discord_raw(trade: dict, spot: float, update_type: str) -> None:
    """Discord-only transport for a trade lifecycle update."""
    if not settings.discord_webhook_url:
        return

    payload = format_trade_update_payload(trade, spot, update_type)

    async with httpx.AsyncClient() as client:
        try:
            response = await client.post(settings.discord_webhook_url, json=payload)
            response.raise_for_status()
        except Exception as e:
            print(f"[-] Discord trade update alert failed: {type(e).__name__} - {e}")


async def send_trade_update(trade: dict, spot: float, update_type: str) -> None:
    """Broadcast a trade lifecycle update to Discord and Telegram concurrently."""
    from telegram_alerts import send_telegram_trade_update

    discord_task = (
        _send_trade_update_discord_raw(trade, spot, update_type)
        if settings.discord_webhook_url
        else None
    )
    telegram_task = (
        send_telegram_trade_update(trade, spot, update_type)
        if _telegram_configured()
        else None
    )
    await _fan_out(discord_task, telegram_task)


async def send_monitoring_alert(trade: dict, spot: float, status: str, detail: str = "") -> None:
    """Sends monitoring alert."""
    await send_trade_update(trade, spot, f"MONITORING_{status}")


async def send_persistence_alert(trade: dict, spot: float, error_msg: str) -> None:
    """Sends persistence failure alert."""
    await send_trade_update(trade, spot, "PERSISTENCE_FAILURE")
