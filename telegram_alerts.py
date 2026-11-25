"""telegram_alerts — Dedicated Telegram Bot API delivery for ARES.

Encapsulates pure HTML formatters and the async transport layer so `alerts.py`
stays a thin multi-channel broadcast facade (ADR-20261124, Option 2).

Design rules (from ADR-20261124):
  * HTML `parse_mode` (not MarkdownV2) — only `<`, `>`, `&` need escaping, so
    strike prices, signs, and parentheses can never crash the API with a 400.
  * Every variable input passes through `html.escape()`.
  * Telegram's 4096-character message limit is defended with a 4000-char
    truncation fence.
  * Transport is fully exception-contained: a Telegram failure never propagates
    into the trading loop or blocks Discord delivery.

Import direction: this module imports shared helpers from `alerts` at module
scope, while `alerts` imports this module lazily inside its dispatch functions.
`alerts` has no top-level import of `telegram_alerts`, so neither direction can
form a cycle regardless of which module is imported first.
"""

from __future__ import annotations

import html
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import httpx

from config import settings, detector_names, SESSION_DISPLAY
from alerts import (
    _number,
    _option_bracket_fields,
    _format_wall_event_time,
    _wall_role,
    _watch_title,
    _watch_guidance,
    trade_update_action_text,
    _lifecycle_event_time,
    _option_lifecycle_estimate,
    _prepare_option_lifecycle_inputs,
    is_telegram_configured,
)

logger = logging.getLogger("telegram_alerts")

TELEGRAM_SEND_MESSAGE = "https://api.telegram.org/bot{token}/sendMessage"
# Telegram hard limit is 4096 characters; truncate at 4000 to leave headroom.
MAX_MESSAGE_LENGTH = 4000
TRUNCATION_TAIL = "\n...[truncated]"

IST = timezone(timedelta(hours=5, minutes=30))


def _esc(val: Any) -> str:
    """Escape a value for Telegram HTML mode."""
    return html.escape(str(val) if val is not None else "")


def _markdown_bold_to_html(text: str) -> str:
    """Convert Discord ``**bold**`` markers to Telegram ``<b>`` tags (escaped).

    Applied to helper output reused from `alerts` (e.g. the option lifecycle
    estimate) that still carries Discord markdown. Escape first, then map the
    ``**...**`` pairs that never span a newline.
    """
    text = html.escape(str(text))
    return re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)


def telegram_configured() -> bool:
    """True only when Telegram delivery is enabled and minimally configured."""
    return is_telegram_configured(settings)


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------

_HTML_TAG_RE = re.compile(r"<(/?)([a-zA-Z0-9]+)[^>]*>")


def _open_html_tags(fragment: str) -> list[str]:
    stack: list[str] = []
    for closing, name in _HTML_TAG_RE.findall(fragment):
        if closing:
            if stack and stack[-1] == name:
                stack.pop()
        else:
            stack.append(name)
    return stack


def _truncate_html(
    html_text: str,
    max_len: int = MAX_MESSAGE_LENGTH,
    tail: str = TRUNCATION_TAIL,
) -> str:
    """Truncate HTML while closing any open tags so Telegram never returns 400."""
    if len(html_text) <= max_len:
        return html_text
    limit = max(0, max_len - len(tail))
    while True:
        snippet = html_text[:limit]
        last_lt = snippet.rfind("<")
        if last_lt > snippet.rfind(">"):
            snippet = snippet[:last_lt]
        last_amp = snippet.rfind("&")
        if last_amp > snippet.rfind(";") and len(snippet) - last_amp <= 10:
            snippet = snippet[:last_amp]
        closing = "".join(f"</{tag}>" for tag in reversed(_open_html_tags(snippet))) + tail
        if len(snippet) + len(closing) <= max_len or limit == 0:
            return snippet + closing
        limit = max(0, max_len - len(closing))


def _build_send_request(bot_token: str, chat_id: str, html_text: str):
    """Return (url, payload) for a sendMessage POST, or None if not sendable."""
    if not bot_token or not chat_id or not html_text:
        return None
    html_text = _truncate_html(html_text)
    url = TELEGRAM_SEND_MESSAGE.format(token=bot_token)
    payload = {
        "chat_id": chat_id,
        "text": html_text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    return url, payload


async def send_telegram_raw(
    bot_token: str,
    chat_id: str,
    html_text: str,
    timeout: float = 5.0,
) -> bool:
    """Dispatch an HTML message to a Telegram chat, swallowing all failures.

    Returns True on a 2xx response, False on any failure (including 429 rate
    limits, timeouts, and malformed payloads). Never raises.
    """
    request = _build_send_request(bot_token, chat_id, html_text)
    if request is None:
        return False
    url, payload = request
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(url, json=payload)
            if resp.status_code == 429:
                try:
                    retry_after = resp.json().get("parameters", {}).get("retry_after", 5)
                except Exception:
                    retry_after = 5
                logger.warning("Telegram rate limited. Retry after %ss.", retry_after)
                return False
            resp.raise_for_status()
            return True
    except Exception as exc:  # noqa: BLE001 - transport must never raise
        logger.warning("[-] Telegram alert delivery failed: %s - %s", type(exc).__name__, exc)
        return False


async def send_telegram_raw_status(
    bot_token: str,
    chat_id: str,
    html_text: str,
    timeout: float = 5.0,
) -> str:
    """Tri-state transport for the durable option lifecycle outbox.

    Returns ``DELIVERED``, ``FAILED``, or ``AMBIGUOUS`` mirroring the contract in
    `alerts.send_option_lifecycle_event`: timeouts are ambiguous (the message may
    have been received), deterministic 4xx/5xx are failed, 2xx is delivered.
    """
    request = _build_send_request(bot_token, chat_id, html_text)
    if request is None:
        return "FAILED"
    url, payload = request
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(url, json=payload)
            if resp.status_code == 429:
                logger.warning("Telegram rate limited; outbox delivery marked FAILED (retryable).")
                return "FAILED"
            resp.raise_for_status()
            return "DELIVERED"
    except (httpx.ConnectTimeout, httpx.ConnectError, httpx.PoolTimeout, httpx.HTTPStatusError):
        return "FAILED"
    except (httpx.TimeoutException, httpx.TransportError):
        return "AMBIGUOUS"
    except Exception:  # noqa: BLE001
        logger.warning("[-] Telegram lifecycle delivery failed unexpectedly.")
        return "AMBIGUOUS"


# ---------------------------------------------------------------------------
# Formatters (pure — operate on immutable copies, mutate nothing)
# ---------------------------------------------------------------------------

def format_telegram_signal(signal, spot: float, now: Optional[datetime] = None) -> str:
    """HTML signal alert mirroring `alerts.send_discord` field-for-field."""
    is_bullish = signal.direction.value == "BULLISH"
    emoji = "🚨 🐂 🟢" if is_bullish else "🚨 🐻 🔴"
    when = (now or datetime.now(IST)).strftime("%d-%b-%Y %H:%M:%S")
    time_str = f"{when} IST"
    option_context = (getattr(signal, "market_context", None) or {}).get("option_trailing") or {}
    if option_context.get("policy_version") in {"option_atr_v1", "option_premium_protection_v2"}:
        signal_time = getattr(signal, "timestamp", None)
        if isinstance(signal_time, datetime) and signal_time.tzinfo is None:
            signal_time = signal_time.replace(tzinfo=IST)
        time_str = _lifecycle_event_time(signal_time)

    sl_val = getattr(signal, "stop_loss", 0.0)
    is_num_sl = isinstance(sl_val, (int, float)) and not isinstance(sl_val, bool)
    sl_line = f"<b>{sl_val:.2f}</b> (Spot Ref)" if is_num_sl else f"<b>{_esc(sl_val)}</b> (Spot Ref)"
    oi_ctx = getattr(signal, "oi_wall_context", None)
    if (
        isinstance(oi_ctx, dict)
        and isinstance(oi_ctx.get("wall_strike"), (int, float))
        and is_num_sl
    ):
        w_strike = float(oi_ctx["wall_strike"])
        sl_diff = abs(sl_val - w_strike)
        sl_line = f"<b>{sl_val:.2f}</b> (Spot Ref, {sl_diff:.1f} pts from wall {w_strike:.0f})"

    sig_id = _esc(getattr(signal, "signal_id", "0000"))
    lines = [
        f"{emoji} <b>#{sig_id} SIGNAL DETECTED: {_esc(signal.setup_type.value)} ({_esc(signal.direction.value)})</b>",
        "",
        f"🕒 <b>Time:</b> {_esc(time_str)}",
        f"📍 <b>Spot:</b> <b>{_esc(_number(spot))}</b>",
        f"⚡ <b>Trade:</b> <b>{_esc(signal.strike_to_trade)} {_esc(signal.option_type)}</b>",
        f"⭐ <b>Confidence:</b> <b>{_esc(signal.confidence)}</b>",
        f"✅ <b>Entry:</b> <b>{_esc(_number(signal.entry_zone[0]))} - {_esc(_number(signal.entry_zone[1]))}</b>",
        f"🛑 <b>SL:</b> {sl_line}",
        f"🎯 <b>Target:</b> <b>T1={_esc(_number(signal.target_1))} | T2={_esc(_number(signal.target_2))}</b>",
    ]

    # OI Wall Context + Retest (mirror send_discord inline logic).
    if isinstance(oi_ctx, dict) and isinstance(oi_ctx.get("wall_strike"), (int, float)):
        w_strike = float(oi_ctx["wall_strike"])
        w_opt = str(oi_ctx.get("wall_option_type", ""))
        raw_oi = oi_ctx.get("wall_oi")
        w_oi = (float(raw_oi) if isinstance(raw_oi, (int, float)) else 0.0) / 100000.0
        raw_change = oi_ctx.get("wall_oi_change_pct")
        w_change = float(raw_change) if isinstance(raw_change, (int, float)) else 0.0
        raw_snaps = oi_ctx.get("persistence_snapshots")
        snaps = int(raw_snaps) if isinstance(raw_snaps, (int, float)) else 0
        wall_text = (
            f"<b>{w_strike:.0f} {_esc(w_opt)}</b> ({w_oi:.1f}L contracts, +{w_change:.1f}%) "
            f"| {snaps}/3 snapshots persistent"
        )
        lines.append("")
        lines.append(f"🛡️ <b>Wall Context:</b> {wall_text}")

        retest_time = _format_wall_event_time(oi_ctx.get("retest_timestamp"))
        if retest_time:
            retest_text = (
                f"At <b>{_esc(retest_time)}</b>, spot closed <b>{_esc(_number(signal.trigger_price))}</b> "
                f"near <b>{w_strike:.0f} {_esc(w_opt)}</b>."
            )
            interaction_time = _format_wall_event_time(oi_ctx.get("initial_interaction_timestamp"))
            if interaction_time:
                retest_text += f"\nInitial wall interaction: <b>{_esc(interaction_time)}</b>"
            excursion = oi_ctx.get("favourable_excursion_pts")
            if isinstance(excursion, (int, float)):
                retest_text += f" | Favourable excursion: <b>{excursion:.2f} pts</b>"
            lines.append(f"🔁 <b>Retest Confirmation:</b> {retest_text}")

    # Option bracket details (reuse the shared field builder — plain text, no md).
    bracket_fields = _option_bracket_fields(signal)
    if bracket_fields:
        lines.append("")
        for field in bracket_fields:
            lines.append(f"<b>{_esc(field['name'])}:</b> {_esc(field['value'])}")
    elif getattr(signal, "suggested_lots", None) is not None:
        lines.append("")
        lines.append(f"📐 <b>Option Sizing Calculator (Risk: {_esc(_number(signal.risk_pct, '.1f'))}%)</b>")
        lines.append(f"🔢 Lots: <b>{_esc(signal.suggested_lots)}</b> (Nifty Lot Size: {_esc(settings.nifty_lot_size)})")
        lines.append(f"✅ Entry: <b>₹ {_esc(_number(signal.option_premium))}</b> (Delta: {_esc(_number(signal.option_delta, '+.4f'))})")
        lines.append(f"🛑 SL: <b>₹ {_esc(_number(signal.option_sl))}</b>")
        lines.append(f"🎯 Target: <b>₹ {_esc(_number(signal.option_target))}</b>")

    if hasattr(signal, "ml_prediction") and signal.ml_prediction:
        prob = int(signal.ml_prediction.get("probability", 0) * 100)
        version = signal.ml_prediction.get("model_version", "v1")
        lines.append("")
        lines.append(f"🤖 <b>ML Prediction:</b> {prob}% (proxy model, {_esc(version)})")

    if signal.reasons:
        lines.append("")
        lines.append("📝 <b>Reasons:</b>")
        for reason in signal.reasons:
            lines.append(f"   • {_esc(reason)}")

    return "\n".join(lines)


def format_telegram_trade_update(
    trade: dict,
    spot: Optional[float],
    update_type: str,
    event_time=None,
    now: Optional[datetime] = None,
) -> str:
    """HTML trade lifecycle update mirroring `alerts.format_trade_update_payload`."""
    is_bullish = trade.get("direction") == "BULLISH"
    if update_type in {"T1_HIT", "T2_HIT", "T2_REACHED"}:
        icon = "🎯 🟢"
    elif update_type in {"SL_HIT", "STOPPED_OUT_AT_BE", "ATR_SL_HIT", "OPTION_SL_FLOOR_HIT"}:
        icon = "💥 🛑"
    elif update_type in {"PERSISTENCE_FAILURE", "PERSISTENCE_FAILED"}:
        icon = "⚠️"
    else:
        icon = "🚨 🐂 🟢" if is_bullish else "🚨 🐻 🔴"

    if event_time is not None:
        display_time = _lifecycle_event_time(event_time)
    else:
        display_time = (now or datetime.now(IST)).strftime("%d-%b-%Y %H:%M:%S IST")

    action_text = trade_update_action_text(update_type, trade)

    spot_val = _number(spot)
    entry_val = _number(trade.get("entry_price"))
    sl_val = _number(trade.get("stop_loss"))

    display_id = _esc(trade.get("display_id") or trade.get("signal_id", "0000"))
    setup_type = trade.get("setup_type", "TRADE")
    direction = trade.get("direction", "NEUTRAL")

    lines = [
        f"{icon} <b>#{display_id} TRADE UPDATE: {_esc(setup_type)} ({_esc(direction)})</b>",
        "",
        f"🕒 <b>Time:</b> {_esc(display_time)}",
        f"📍 <b>Spot:</b> <b>{_esc(spot_val)}</b>",
        f"⚡ <b>Action:</b> <b>{_esc(action_text)}</b>",
        f"✅ <b>Entry:</b> <b>{_esc(entry_val)}</b>",
        f"🛑 <b>New SL:</b> <b>{_esc(sl_val)}</b>",
        f"⭐ <b>Status:</b> <b>{_esc(trade.get('state', 'OPEN'))}</b>",
    ]

    opt_trailing = (trade.get("market_context") or {}).get("option_trailing")
    if update_type in {"ATR_SL_UPDATED", "ATR_SL_HIT"} and not (
        opt_trailing and opt_trailing.get("policy_version") in {"option_atr_v1", "option_premium_protection_v2"}
    ):
        atr = (trade.get("market_context") or {}).get("atr_trailing") or {}
        lines.append(f"🛑 <b>Previous SL:</b> {_esc(_number(atr.get('previous_sl', trade.get('stop_loss'))))}")
        lines.append("📐 <b>Method:</b> 5-minute ATR trailing")

    if update_type in ("T1_HIT", "T2_HIT", "T2_REACHED"):
        trigger_domain = (opt_trailing or {}).get("target_trigger_domain")
        if trigger_domain == "OPTION_PREMIUM":
            quote_price = ((opt_trailing or {}).get("last_option_quote") or {}).get("price")
            lines.append(f"🎯 <b>Trigger Source:</b> Option Premium Quote (₹ {_esc(_number(quote_price))})")
        else:
            lines.append("🎯 <b>Trigger Source:</b> Spot Index Touch")

    if update_type == "T2_TOUCHED":
        marker = ((trade.get("market_context") or {}).get("target_milestones") or {}).get("t2") or {}
        touched_at = marker.get("touched_at")
        try:
            touched_str = touched_at.replace("Z", "+00:00") if isinstance(touched_at, str) else ""
            touch_time = datetime.fromisoformat(touched_str).astimezone(IST).strftime("%d-%b-%Y %H:%M:%S IST")
        except (AttributeError, TypeError, ValueError):
            touch_time = "unavailable"
        if marker.get("time_basis") == "candle_start":
            touch_time += " (candle start; exact touch time unknown)"
        elif marker.get("time_basis") == "entry_boundary":
            touch_time += " (entry boundary; exact touch time unknown)"
        lines.append(f"🎯 <b>Spot T2:</b> {_esc(_number(marker.get('target_spot', trade.get('target_2'))))}")
        lines.append(f"🕒 <b>Time reference:</b> {_esc(touch_time)}")
        lines.append("🏃 <b>Runner:</b> Active under ATR; no exit or additional booking.")
        if marker.get("spot_points_from_entry") is not None:
            lines.append(f"📈 <b>Spot move to T2:</b> {_esc(_number(marker['spot_points_from_entry'], '+.2f'))} points (reference).")

    estimate = _option_lifecycle_estimate(trade, spot, update_type, event_time=event_time)
    if estimate:
        lines.append("")
        lines.append(_markdown_bold_to_html(estimate.strip()))

    return "\n".join(lines)


def format_telegram_watchlist(bias, spot: float, observed_at=None) -> str:
    """HTML watchlist observation mirroring `alerts.build_watchlist_payload`."""
    timestamp = observed_at or datetime.now(IST)
    timestamp = timestamp.replace(tzinfo=IST) if timestamp.tzinfo is None else timestamp.astimezone(IST)
    now_ist = timestamp.strftime("%d-%b-%Y %H:%M:%S")

    wall_oi_lakhs = bias.wall_oi / 100000.0
    wall = f"{bias.wall_option_type} {bias.wall_strike:.0f}"

    lines = [
        f"⚠️ <b>{_esc(_watch_title(bias))}</b>",
        "",
        f"🕒 <b>Time:</b> {now_ist} IST",
        f"📍 <b>Current Spot:</b> <b>{_esc(_number(spot))}</b>",
        (
            f"🛡️ <b>Wall Barrier:</b> <b>{_esc(wall)}</b> — {_esc(_wall_role(bias))}. "
            f"{_esc(bias.direction.value)} setup -&gt; trade side <b>{_esc(bias.trade_option_type)}</b>. "
            f"OI {wall_oi_lakhs:.1f}L, {bias.wall_oi_change_pct:+.1f}%/evaluation. "
            "Strike chosen on confirmed signal."
        ),
        f"⏱️ <b>Persistence:</b> {bias.persistence_snapshots} evaluations ({bias.persistence_duration_seconds:.0f}s duration)",
        f"💡 <b>Trader Guidance:</b> {_esc(_watch_guidance(bias))}",
    ]
    jev_enabled = getattr(settings, "oi_watch_jev_enabled", False)
    minimum = getattr(settings, "oi_watch_jev_minimum_move_points", None)
    if (
        isinstance(jev_enabled, bool)
        and jev_enabled
        and isinstance(minimum, (int, float))
        and not isinstance(minimum, bool)
    ):
        threshold = spot - minimum if bias.direction.value == "BEARISH" else spot + minimum
        comparison = "below" if bias.direction.value == "BEARISH" else "above"
        lines.append(
            f"🧠 <b>JEV Prediction:</b> Chance of closing {comparison} {_esc(_number(threshold))}: unavailable\n"
            f"{minimum:g}+ points beyond watch price.\n"
            "Outlook: Unavailable\nSupporting evidence: Assessment unavailable\n"
            f"Assessment time: {now_ist} IST\n"
            "Experimental model estimate."
        )
    return "\n".join(lines)


def format_telegram_cancellation(event) -> str:
    """HTML watch cancellation mirroring `alerts.build_cancellation_payload`."""
    def event_time(value):
        value = value.replace(tzinfo=IST) if value.tzinfo is None else value.astimezone(IST)
        return value.strftime("%d-%b-%Y %H:%M:%S IST")

    guidance = (
        "No entry from this watch. Await a fresh setup watch and confirmed signal. "
        "This cancels the watch, not an existing trade."
    )
    if event.reason.startswith("Final signal"):
        guidance = (
            "Final signal alert was not delivered. Check recorded signals and any existing trade. "
            "This cancels the watch and does not close a trade."
        )

    bias = event.bias
    wall = f"{bias.wall_option_type} {bias.wall_strike:.0f}"

    lines = [
        f"🛑 <b>WATCH CANCELLED — {_esc(bias.direction.value)} | BUY {_esc(bias.trade_option_type)} | {_esc(wall)} WALL</b>",
        "",
        (
            f"<b>Wall:</b> {_esc(wall)} — {_esc(_wall_role(bias))} • "
            f"{_esc(bias.direction.value)} setup -&gt; trade side {_esc(bias.trade_option_type)}"
        ),
        f"<b>Watch armed:</b> {_esc(event_time(event.watch_timestamp))}",
        f"<b>Cancelled at:</b> {_esc(event_time(event.timestamp))}",
        f"<b>Spot at cancellation:</b> {_esc(_number(event.spot))}",
        f"<b>Reason:</b> {_esc(event.reason)}",
        f"<b>Trader Guidance:</b> {_esc(guidance)}",
    ]
    return "\n".join(lines)


def format_telegram_startup(
    pdh: float,
    pdl: float,
    profile_name: str = "DEFAULT",
    ml_active: bool = False,
    predictor_active: bool = False,
    predictor_model_name: str = "v1.joblib",
) -> str:
    """HTML startup banner mirroring `alerts.send_startup_alert`."""
    ml_line = "ACTIVE (recording 50+ features per cycle)" if ml_active else "inactive (table not found)"
    predictor_line = f"ACTIVE ({predictor_model_name})" if predictor_active else "inactive (model not loaded)"

    body = (
        f"[+] Config       : {profile_name} DAY PROFILE\n"
        f"[+] Target Asset : {settings.yahoo_symbol} (1-minute timeframe)\n"
        f"[+] Detectors    : {', '.join(detector_names())}\n"
        f"[+] Session      : {SESSION_DISPLAY}\n"
        f"[+] Cooldown     : {settings.signal_cooldown_minutes} minutes between signals\n"
        f"[+] PDH / PDL    : {pdh:.2f} / {pdl:.2f}\n"
        f"[+] ML Collection: {ml_line}\n"
        f"[+] ML Predictor : {predictor_line}\n"
    )
    return (
        f"🤖 <b>ARES (Adaptive Reversal &amp; Entry Signal) - Initialization</b>\n"
        f"<pre>{_esc(body)}</pre>"
    )


def format_telegram_error(error_msg: str, now: Optional[datetime] = None) -> str:
    """HTML system error alert mirroring `alerts.send_error_alert`."""
    now_ist = (now or datetime.now(IST)).strftime("%H:%M:%S")
    body = (
        f"❌ Error  : {error_msg}\n"
        f"🕒 Time   : {now_ist} IST\n"
        f"🛠️ Action : Check logs and restart system.\n"
    )
    return f"🚨 <b>SYSTEM ALERT — ACTION REQUIRED</b>\n<pre>{_esc(body)}</pre>"


# ---------------------------------------------------------------------------
# High-level senders (read config, format, dispatch)
# ---------------------------------------------------------------------------

async def send_telegram_signal(signal, spot: float) -> bool:
    if not telegram_configured():
        return False
    text = format_telegram_signal(signal, spot)
    return await send_telegram_raw(getattr(settings, "telegram_bot_token", ""), getattr(settings, "telegram_chat_id", ""), text)


async def send_telegram_trade_update(
    trade: dict, spot: Optional[float], update_type: str, event_time=None
) -> bool:
    if not telegram_configured():
        return False
    text = format_telegram_trade_update(trade, spot, update_type, event_time=event_time)
    return await send_telegram_raw(getattr(settings, "telegram_bot_token", ""), getattr(settings, "telegram_chat_id", ""), text)


async def send_telegram_watchlist(bias, spot: float, observed_at=None) -> bool:
    if not telegram_configured():
        return False
    text = format_telegram_watchlist(bias, spot, observed_at)
    return await send_telegram_raw(getattr(settings, "telegram_bot_token", ""), getattr(settings, "telegram_chat_id", ""), text)


async def send_telegram_cancellation(event) -> bool:
    if not telegram_configured():
        return False
    text = format_telegram_cancellation(event)
    return await send_telegram_raw(getattr(settings, "telegram_bot_token", ""), getattr(settings, "telegram_chat_id", ""), text)


async def send_telegram_startup(
    pdh: float,
    pdl: float,
    profile_name: str = "DEFAULT",
    ml_active: bool = False,
    predictor_active: bool = False,
    predictor_model_name: str = "v1.joblib",
) -> bool:
    if not telegram_configured():
        return False
    text = format_telegram_startup(pdh, pdl, profile_name, ml_active, predictor_active, predictor_model_name)
    return await send_telegram_raw(getattr(settings, "telegram_bot_token", ""), getattr(settings, "telegram_chat_id", ""), text)


async def send_telegram_error(error_msg: str) -> bool:
    if not telegram_configured():
        return False
    text = format_telegram_error(error_msg)
    return await send_telegram_raw(getattr(settings, "telegram_bot_token", ""), getattr(settings, "telegram_chat_id", ""), text)


async def send_telegram_lifecycle_event(event: dict) -> str:
    """Telegram leg of the durable option lifecycle outbox (tri-state)."""
    if not telegram_configured():
        return "FAILED"
    trade, spot, kind, event_time = _prepare_option_lifecycle_inputs(event)
    text = format_telegram_trade_update(trade, spot, kind, event_time=event_time)
    return await send_telegram_raw_status(getattr(settings, "telegram_bot_token", ""), getattr(settings, "telegram_chat_id", ""), text)
