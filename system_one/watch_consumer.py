"""Independent ready-watch inference and single-message Discord delivery.

Each loop owns its database client. PostgreSQL controls deadlines and claims;
an inference invocation or ambiguous webhook is never replayed after a crash.
No trading modules, signal questions or confirmed-trade delivery are imported.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import html
import logging
import math
import os
import re
from threading import Event, Thread
import time
from typing import Any, Callable
import uuid

import httpx
from config_profiles import OI_WATCH_JEV_CONFIG

from .watch_prediction import FIELD_NAME, format_watch_prediction, invoke_watch_jev

logger = logging.getLogger("system_one.watch_consumer")
WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")
IST = timezone(timedelta(hours=5, minutes=30))


def _rows(client: Any, name: str, params: dict | None = None) -> list[dict]:
    data = client.rpc(name, params or {}).execute().data
    return [data] if isinstance(data, dict) else (data or [])


def _budget(row: dict, elapsed: float) -> float:
    try:
        seconds = float(row["remaining_seconds"]) - elapsed
        return seconds if math.isfinite(seconds) and seconds > 0 else 0.0
    except (KeyError, TypeError, ValueError):
        return 0.0


def compose_watch_payload(row: dict) -> dict:
    """Copy the frozen original embed and append exactly one prediction field.

    Cancellation embeds keep their legacy format. Only the explicit restart
    time marker is filled; real cancellation timestamps remain untouched.
    """
    if row.get("is_cancellation"):
        payload = deepcopy(row["cancellation_payload"])
        stamp = datetime.now(IST).strftime("%d-%b-%Y %H:%M:%S IST")
        for embed in payload.get("embeds", []):
            for field in embed.get("fields", []):
                if field.get("value") == "__WORKER_TIME__":
                    field["value"] = stamp
        return payload
    payload = deepcopy(row["base_payload"])
    prediction = row.get("prediction") if (row.get("prediction_status") == "COMPLETED"
        and row.get("prediction_available_within_deadline") is True) else None
    payload["embeds"][0]["fields"].append({
        "name": FIELD_NAME,
        "value": format_watch_prediction(row["input_state"], prediction),
        "inline": False,
    })
    return payload


def _complete_inference(client: Any, event_id: str, token: str, prediction: dict | None, error: str | None) -> bool:
    # Retry only archival of this exact response. Never repeat the SDK request.
    for _ in range(3):
        try:
            return bool(_rows(client, "complete_oi_watch_inference", {
                "p_event_id": event_id, "p_invocation_token": token,
                "p_prediction": prediction, "p_error": error,
            }))
        except Exception:
            logger.warning("Watch inference archival failed for %s", event_id)
    return False


def process_watch_inference(client: Any, row: dict) -> str:
    """Atomically claim and invoke one fresh ready-watch exactly once."""
    token = str(uuid.uuid4())
    started = time.monotonic()
    try:
        claimed = _rows(client, "claim_oi_watch_inference", {
            "p_event_id": row["event_id"], "p_invocation_token": token,
        })
    except Exception:
        logger.warning("Watch inference claim failed for %s", row["event_id"])
        return "NONE"
    if not claimed:
        return "NONE"
    owned = claimed[0]
    remaining = _budget(owned, time.monotonic() - started)
    if not remaining:
        _complete_inference(client, row["event_id"], token, None, "dispatch_deadline")
        return "FAILED"
    try:
        prediction = invoke_watch_jev(
            owned["input_state"], timeout=min(5.0, remaining),
            dispatch_deadline=time.monotonic() + remaining,
        )
    except Exception as exc:
        # Error class is sufficient for operations; never persist exception text
        # containing provider headers, request bodies or credentials.
        _complete_inference(client, row["event_id"], token, None, type(exc).__name__)
        return "FAILED"
    return "COMPLETED" if _complete_inference(client, row["event_id"], token, prediction, None) else "UNKNOWN"


def _finish_delivery(client: Any, event_id: str, token: str, status: str, is_cancellation: bool, retry_after: float = 0) -> bool:
    # A lost DB acknowledgment authorizes only this same-token persistence retry.
    for _ in range(3):
        try:
            return bool(_rows(client, "finish_oi_watch_delivery", {
                "p_event_id": event_id, "p_delivery_token": token, "p_status": status,
                "p_is_cancellation": is_cancellation, "p_retry_after_seconds": retry_after,
            }))
        except Exception:
            logger.warning("Watch delivery archival failed for %s", event_id)
    return False


def _telegram_target(bot_token: str | None = None, chat_id: str | None = None) -> tuple[str, str]:
    if bot_token is not None or chat_id is not None:
        token, chat = bot_token or "", chat_id or ""
        return (token, chat) if token and chat else ("", "")
    # Read environment variables directly so worker loops never import `config.settings` / `.env`.
    if os.environ.get("TELEGRAM_ALERTS_ENABLED", "true").strip().lower() in {"0", "false", "no", "off"}:
        return "", ""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat = os.environ.get("TELEGRAM_CHAT_ID", "")
    return (token, chat) if token and chat else ("", "")


def _md_bold_html(value: Any) -> str:
    return re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", html.escape(str(value)))


def _strip_partial_html_tail(snippet: str) -> str:
    last_lt = snippet.rfind("<")
    if last_lt > snippet.rfind(">"):
        snippet = snippet[:last_lt]
    last_amp = snippet.rfind("&")
    if last_amp > snippet.rfind(";") and len(snippet) - last_amp <= 10:
        snippet = snippet[:last_amp]
    return snippet


def _truncate_watch_html(text: str, max_len: int = 4000, tail: str = "\n...[truncated]") -> str:
    if len(text) <= max_len:
        return text
    head = _strip_partial_html_tail(text[:max_len - len(tail)])
    if "\n" in head:
        head = head.rsplit("\n", 1)[0]
    unclosed = max(0, head.count("<b>") - head.count("</b>"))
    closing = ("</b>" * unclosed) + tail
    if len(head) + len(closing) > max_len:
        head = _strip_partial_html_tail(head[:max_len - len(closing)])
        unclosed = max(0, head.count("<b>") - head.count("</b>"))
        closing = ("</b>" * unclosed) + tail
    return head + closing


def _embed_to_telegram_html(payload: dict) -> str:
    embeds = payload.get("embeds") or []
    if not embeds:
        lines = [html.escape(str(payload.get("content") or ""))]
    else:
        embed = embeds[0]
        lines = []
        if embed.get("title"):
            lines.append(f"<b>{html.escape(str(embed['title']))}</b>")
        if embed.get("description"):
            lines.append(_md_bold_html(embed["description"]))
        for field in embed.get("fields") or []:
            name = html.escape(str(field.get("name", "")))
            val = _md_bold_html(field.get("value", ""))
            lines.append(f"<b>{name}:</b> {val}" if name else val)
    return _truncate_watch_html("\n".join(lines))


def _post_telegram_watch(http: httpx.Client, token: str, chat_id: str, payload: dict) -> tuple[str, float]:
    response = http.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={
            "chat_id": chat_id,
            "text": _embed_to_telegram_html(payload),
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
    )
    if response.status_code == 200 and response.json().get("ok") is True:
        return "SENT", 0.0
    if response.status_code == 429:
        retry_after = float(response.json().get("parameters", {}).get("retry_after", 5))
        if not math.isfinite(retry_after) or retry_after < 0:
            raise ValueError("Invalid retry-after")
        return "RETRY", retry_after
    return "UNKNOWN", 0.0


def deliver_watch(
    client: Any,
    row: dict,
    *,
    webhook_url: str | None = None,
    telegram_bot_token: str | None = None,
    telegram_chat_id: str | None = None,
) -> str:
    """Send the claimed immutable payload once, or archive an ambiguous outcome.

    Only explicit 429 rejection authorizes a later retry. Discord acceptance
    requires wait=true and a message ID; Telegram acceptance requires HTTP 200
    and ok=true. Neither channel failure blocks the other.
    """
    url = webhook_url if webhook_url is not None else WEBHOOK_URL
    tg_token, tg_chat = _telegram_target(telegram_bot_token, telegram_chat_id)
    if not url and not tg_token:
        return "NONE"
    cancellation = bool(row.get("is_cancellation"))
    token = str(uuid.uuid4())
    claimed = False
    try:
        payload = compose_watch_payload(row)
        # Construct transport before claiming so setup cannot consume freshness.
        with httpx.Client(timeout=5.0, transport=httpx.HTTPTransport(retries=0)) as http:
            started = time.monotonic()
            owned = _rows(client, "begin_oi_watch_delivery", {
                "p_event_id": row["event_id"], "p_delivery_token": token,
                "p_payload": payload, "p_is_cancellation": cancellation,
            })
            if not owned:
                return "NONE"
            claimed = True
            # Pin the transport window to claim start. Payload handling or a
            # suspended thread cannot renew the database-authorized send window.
            deadline = started + min(5.0, _budget(owned[0], 0))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("delivery_deadline")
            payload = owned[0]["cancellation_payload" if cancellation else "delivery_payload"]
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("delivery_deadline")
            http.timeout = httpx.Timeout(min(5.0, remaining))
            if not url:
                status, retry_after = _post_telegram_watch(http, tg_token, tg_chat, payload)
                return status if _finish_delivery(client, row["event_id"], token, status, cancellation, retry_after) else "UNKNOWN"
            response: httpx.Response | None = None
            discord_error: Exception | None = None
            try:
                response = http.post(url, params={"wait": "true"}, json=payload,
                                     headers={"Content-Type": "application/json"})
            except Exception as exc:
                discord_error = exc
            if tg_token:
                # Keep combined Discord + Telegram runtime strictly under PostgreSQL's 10s SENDING reaper.
                tg_budget = (started + 8.0) - time.monotonic()
                if tg_budget > 0:
                    try:
                        http.timeout = httpx.Timeout(min(5.0, tg_budget))
                        _post_telegram_watch(http, tg_token, tg_chat, payload)
                    except Exception:
                        logger.warning("Telegram watch delivery failed for %s", row["event_id"])
            if response is None:
                assert discord_error is not None
                raise discord_error
        status, retry_after = "UNKNOWN", 0.0
        if response.status_code in (200, 201) and response.json().get("id"):
            status = "SENT"
        elif response.status_code == 429:
            retry_after = float(response.json().get("retry_after", response.headers.get("Retry-After", "5")))
            if not math.isfinite(retry_after) or retry_after < 0:
                raise ValueError("Invalid retry-after")
            status = "RETRY"
        return status if _finish_delivery(client, row["event_id"], token, status, cancellation, retry_after) else "UNKNOWN"
    except Exception:
        # Failed/uncertain claim never starts transport. Claimed transport may
        # have reached Discord; never infer rejection from a local exception.
        if claimed:
            _finish_delivery(client, row["event_id"], token, "UNKNOWN", cancellation)
            return "UNKNOWN"
        logger.warning("Watch delivery preparation/claim failed for %s", row["event_id"])
        return "NONE"


def _watch_loop(stop: Event, client_factory: Callable[[], Any], *, inference: bool,
                producer_run_id: str, producer_started_at: str) -> None:
    client = None
    recovered = False
    poll = "poll_oi_watch_inference" if inference else "poll_oi_watch_delivery"
    while not stop.is_set():
        delay = 0.5
        try:
            if client is None:
                client = client_factory()
            if not recovered:
                # The app may still be bootstrapping. Cancel prior runs before
                # polling; the shared UUID preserves any already-current watches.
                _rows(client, "restart_oi_watches", {"p_producer_run_id": producer_run_id,
                    "p_producer_started_at": producer_started_at})
                recovered = True
                logger.info("Watch %s startup recovery completed", "inference" if inference else "delivery")
            rows = _rows(client, poll)
            # Check stop between items. Cancellation recovery still runs after
            # session close; the database gates new watch inference/delivery.
            for row in rows:
                if stop.is_set():
                    break
                if inference:
                    process_watch_inference(client, row)
                else:
                    deliver_watch(client, row)
        except Exception:
            # Missing migration/temporary DB failure affects this worker only.
            logger.warning("Watch %s unavailable; retrying later", "inference" if inference else "delivery")
            delay = 30
        stop.wait(delay)


def start_watch_workers(stop: Event, client_factory: Callable[[], Any]) -> list[Thread]:
    """Start watch loops only for a coordinated app run; caller owns shutdown."""
    if not OI_WATCH_JEV_CONFIG.oi_watch_jev_enabled:
        return []
    try:
        producer_run_id = str(uuid.UUID(os.environ.get("ARES_WATCH_RUN_ID", "")))
        producer_started_at = os.environ.get("ARES_WATCH_RUN_STARTED_AT", "")
        if datetime.fromisoformat(producer_started_at).utcoffset() is None:
            raise ValueError("producer start time requires timezone")
    except ValueError:
        logger.warning("Watch workers disabled: shared launcher run identity unavailable")
        return []
    threads = []
    for inference in (True, False):
        thread = Thread(target=_watch_loop, args=(stop, client_factory),
                        kwargs={"inference": inference, "producer_run_id": producer_run_id,
                                "producer_started_at": producer_started_at},
                        name="jev-watch-inference" if inference else "jev-watch-delivery", daemon=True)
        thread.start()
        threads.append(thread)
    return threads
