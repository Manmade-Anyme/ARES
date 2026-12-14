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

from config import settings
from alerts import (
    _number,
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

def _rupee(value: Any) -> str:
    """Format an option premium as ``₹ <price>``, or ``unavailable``."""
    formatted = _number(value)
    return f"₹ {_esc(formatted)}" if formatted != "unavailable" else "unavailable"


def _format_telegram_option_lines(signal) -> list[str]:
    """Return compact HTML lines for option Entry, SL, T1, and T2."""
    bracket = getattr(signal, "bracket", None)
    status = getattr(signal, "options_sizing_status", "PENDING")
    sizing_ctx = (getattr(signal, "market_context", None) or {}).get("options_sizing") or {}

    if bracket is not None and getattr(bracket, "greeks", None) is not None:
        opt_entry = getattr(bracket, "entry_limit", None)
        opt_ltp = getattr(signal, "option_premium", None)
        if opt_ltp is None:
            opt_ltp = getattr(bracket, "reference_premium", None)
        opt_sl = getattr(bracket, "catastrophic_opt_sl", None)
        opt_t1 = getattr(bracket, "target_1", None)
        opt_t2 = getattr(bracket, "target_2", None)
    else:
        opt_entry = getattr(signal, "option_premium", None)
        opt_ltp = None
        opt_sl = getattr(signal, "option_sl", None)
        opt_t1 = getattr(signal, "option_target", None)
        opt_t2 = sizing_ctx.get("target_2")
        if bracket is not None or not any(v is not None for v in (opt_entry, opt_sl, opt_t1, opt_t2)):
            if bracket is not None or status != "PENDING":
                reason = sizing_ctx.get("rejection_reason") or getattr(bracket, "rejection_reason", None) or status
                return [f"📐 <b>Option:</b> Option prices unavailable ({_esc(reason)})."]
            return []

    ltp_text = _rupee(opt_ltp)
    entry_suffix = f" (LTP: {ltp_text})" if ltp_text != "unavailable" else ""
    return [
        f"✅ <b>Option Entry:</b> <b>{_rupee(opt_entry)}</b>{entry_suffix}",
        f"🛑 <b>Option SL:</b> <b>{_rupee(opt_sl)}</b>",
        f"🎯 <b>Option Target:</b> <b>T1={_rupee(opt_t1)} | T2={_rupee(opt_t2)}</b>",
    ]


def format_telegram_signal(signal, spot: float, now: Optional[datetime] = None) -> str:
    """Compact HTML signal alert for Telegram."""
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
    sl_text = f"<b>{_esc(_number(sl_val))}</b>" if is_num_sl else f"<b>{_esc(sl_val)}</b>"

    sig_id = _esc(getattr(signal, "signal_id", "0000"))
    lines = [
        f"{emoji} <b>#{sig_id} SIGNAL DETECTED</b>",
        (
            f"🕒 <b>Time:</b> {_esc(time_str)} "
            f"📍 <b>Spot:</b> <b>{_esc(_number(spot))}</b> "
            f"⚡ <b>Trade:</b> <b>{_esc(signal.strike_to_trade)} {_esc(signal.option_type)}</b>"
        ),
        f"✅ <b>Entry:</b> <b>{_esc(_number(signal.trigger_price))}</b>",
        f"🛑 <b>SL:</b> {sl_text}",
        f"🎯 <b>Target:</b> <b>T1={_esc(_number(signal.target_1))} | T2={_esc(_number(signal.target_2))}</b>",
    ]
    lines.extend(_format_telegram_option_lines(signal))
    return "\n".join(lines)


def format_telegram_trade_update(
    trade: dict,
    spot: Optional[float],
    update_type: str,
    event_time=None,
    now: Optional[datetime] = None,
) -> str:
    """Compact HTML trade lifecycle update for Telegram.

    Retains `Active Option SL` updates on ``ATR_ACTIVE``, ``ATR_SL_UPDATED``,
    and ``OPTION_SL_RATCHETED`` while omitting estimated option exit and trade
    PnL blocks on exit/closure alerts.
    """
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
    opt_trailing = (trade.get("market_context") or {}).get("option_trailing")

    if update_type in {"T1_HIT", "T2_HIT", "T2_REACHED"}:
        trigger_domain = (opt_trailing or {}).get("target_trigger_domain")
        if trigger_domain == "OPTION_PREMIUM":
            quote_price = ((opt_trailing or {}).get("last_option_quote") or {}).get("price")
            trigger_line = f"🎯 <b>Trigger Source:</b> Option Premium Quote (₹ {_esc(_number(quote_price))})"
        else:
            trigger_line = "🎯 <b>Trigger Source:</b> Spot Index Touch"
        lines = [
            f"{icon} <b>#{display_id} TRADE UPDATE:</b>",
            f"🕒 <b>Time:</b> {_esc(display_time)}",
            f"📍 <b>Spot:</b> <b>{_esc(spot_val)}</b>",
            f"⚡ <b>Action:</b> <b>{_esc(action_text)}</b>",
            f"✅ <b>Entry:</b> <b>{_esc(entry_val)}</b>",
            f"🛑 <b>New SL:</b> <b>{_esc(sl_val)}</b>",
            f"⭐ <b>Status:</b> <b>{_esc(trade.get('state', 'OPEN'))}</b>",
            trigger_line,
        ]
        if update_type in {"T2_HIT", "T2_REACHED"} and isinstance(opt_trailing, dict):
            locked_opt_sl = opt_trailing.get("locked_option_sl")
            mode = opt_trailing.get("protection_mode")
            if locked_opt_sl is not None and mode == "ATR":
                lines.append(f"🛡️ <b>Option SL:</b> <b>₹ {_esc(_number(locked_opt_sl))}</b> (ATR Trailing retained)")
            elif locked_opt_sl is not None and mode == "T1_FLOOR":
                lines.append(f"🛡️ <b>Option SL:</b> <b>₹ {_esc(_number(locked_opt_sl))}</b> (Moved to T1; ATR above)")
        return "\n".join(lines)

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
        return "\n".join([
            f"{icon} <b>#{display_id} TRADE UPDATE:</b>",
            f"🛑 <b>New SL:</b> <b>{_esc(sl_val)}</b>",
            f"⭐ <b>Status:</b> <b>{_esc(trade.get('state', 'OPEN'))}</b>",
            f"🎯 <b>Spot T2:</b> {_esc(_number(marker.get('target_spot', trade.get('target_2'))))}",
            f"🕒 <b>Time reference:</b> {_esc(touch_time)}",
        ])

    lines = [
        f"{icon} <b>#{display_id} TRADE UPDATE:</b>",
        "",
        f"🕒 <b>Time:</b> {_esc(display_time)}",
        f"📍 <b>Spot:</b> <b>{_esc(spot_val)}</b>",
        f"⚡ <b>Action:</b> <b>{_esc(action_text)}</b>",
        f"✅ <b>Entry:</b> <b>{_esc(entry_val)}</b>",
        f"🛑 <b>New SL:</b> <b>{_esc(sl_val)}</b>",
        f"⭐ <b>Status:</b> <b>{_esc(trade.get('state', 'OPEN'))}</b>",
    ]

    if update_type in {"ATR_SL_UPDATED", "ATR_SL_HIT"} and not (
        opt_trailing and opt_trailing.get("policy_version") in {"option_atr_v1", "option_premium_protection_v2"}
    ):
        atr = (trade.get("market_context") or {}).get("atr_trailing") or {}
        lines.append(f"🛑 <b>Previous SL:</b> {_esc(_number(atr.get('previous_sl', trade.get('stop_loss'))))}")
        lines.append("📐 <b>Method:</b> 5-minute ATR trailing")

    if update_type in {"ATR_ACTIVE", "ATR_SL_UPDATED", "OPTION_SL_RATCHETED"}:
        estimate = _option_lifecycle_estimate(trade, spot, update_type, event_time=event_time)
        if estimate:
            lines.append("")
            lines.append(_markdown_bold_to_html(estimate.strip()))

    return "\n".join(lines)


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


async def send_telegram_lifecycle_event(event: dict) -> str:
    """Telegram leg of the durable option lifecycle outbox (tri-state)."""
    if not telegram_configured():
        return "FAILED"
    trade, spot, kind, event_time = _prepare_option_lifecycle_inputs(event)
    text = format_telegram_trade_update(trade, spot, kind, event_time=event_time)
    return await send_telegram_raw_status(getattr(settings, "telegram_bot_token", ""), getattr(settings, "telegram_chat_id", ""), text)
