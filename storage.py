"""
SQL to create the ares_signals table:

CREATE TABLE ares_signals (
  id bigserial primary key,
  setup_type text,
  direction text,
  confidence text,
  trigger_price numeric,
  spot_at_signal numeric,
  stop_loss numeric,
  target_1 numeric,
  target_2 numeric,
  strike integer,
  option_type text,
  reasons jsonb,
  timestamp timestamptz,
  created_at timestamptz default now()
);
"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import date, datetime, time as dt_time, timezone, timedelta
import httpx
import logging
import math
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple, Union
import numpy as np
from postgrest.exceptions import APIError
from supabase import ClientOptions, create_client, Client
from supabase._sync.client import Client as SyncSupabaseClient

from options_math import option_sizing_context, option_sizing_summary
from models import AresSignal
from config import settings

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))
_TRANSIENT_HTTP_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524})


def _is_transient_rpc_error(exc: Exception) -> bool:
    """Return True only for transient transport errors or retryable gateway HTTP statuses."""
    if isinstance(exc, (httpx.TransportError, ConnectionError, TimeoutError)):
        return True
    if isinstance(exc, APIError):
        raw_error = getattr(exc, "_raw_error", None)
        raw_code = exc.code if exc.code is not None else (raw_error.get("code") if isinstance(raw_error, dict) else None)
        if isinstance(raw_code, bool):
            return False
        try:
            return int(str(raw_code).strip()) in _TRANSIENT_HTTP_STATUS_CODES
        except (TypeError, ValueError):
            return False
    return False


def _supabase_client_options() -> ClientOptions:
    """Return Supabase client options enforcing a 10s PostgREST HTTP timeout."""
    return ClientOptions(postgrest_client_timeout=10)


def _configure_http1_client(client: Any) -> Any:
    """Use an HTTP/1.1 httpx.Client on real Supabase clients to avoid shared-HTTP/2 stream resets."""
    if (
        isinstance(client, SyncSupabaseClient)
        and getattr(client, "_postgrest", None) is None
        and getattr(getattr(client, "options", None), "httpx_client", None) is None
    ):
        client.options.httpx_client = httpx.Client(
            http2=False,
            timeout=httpx.Timeout(10.0, connect=10.0),
            follow_redirects=True,
        )
    return client


def execute_with_retry(
    op,
    *,
    lock: Optional[threading.RLock] = None,
    max_attempts: int = 3,
    base_delay: float = 0.15,
    stop_event: Optional[threading.Event] = None,
):
    """Execute a blocking Supabase call with optional serialization and transient retries."""
    for attempt in range(max_attempts):
        try:
            with (lock if lock is not None else nullcontext()):
                if stop_event is not None and stop_event.is_set():
                    raise InterruptedError("Supabase request stopped before execution")
                return op()
        except Exception as exc:
            if (
                not _is_transient_rpc_error(exc)
                or attempt >= max_attempts - 1
                or (stop_event is not None and stop_event.is_set())
            ):
                raise
            delay = base_delay * (attempt + 1)
            logger.warning(
                "Transient Supabase RPC error (attempt %d/%d, retrying in %.2fs): %s",
                attempt + 1, max_attempts, delay, exc,
            )
            if stop_event is not None:
                if stop_event.wait(delay):
                    raise
            else:
                time.sleep(delay)



def to_utc_iso(ts: Any) -> str:
    """
    Normalize a timestamp for Supabase timestamptz columns (TASK-172, audit
    item 13/18). Candle timestamps arrive as naive IST wall-clock from the Dhan
    feed; storing them unlabeled made Postgres read them as UTC, putting entry
    timestamps 5h30m ahead of the real-UTC exit timestamps and breaking every
    hold-time analysis. Naive values are labeled IST, then converted to UTC.
    """
    if isinstance(ts, str):
        if ts.endswith("Z") or ts.endswith("z"):
            ts = ts[:-1] + "+00:00"
        ts = datetime.fromisoformat(ts)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=IST)
    return ts.astimezone(timezone.utc).isoformat()


def get_supabase_client() -> Client:
    """Return an authenticated Supabase client for backend persistence operations."""
    url = getattr(settings, "supabase_url", "")
    key = getattr(settings, "supabase_service_role_key", "") or getattr(settings, "supabase_key", "")
    if not url or not key:
        raise ValueError("Supabase URL and Key must be configured.")
    return _configure_http1_client(create_client(url, key, options=_supabase_client_options()))


class Storage:
    """
    Storage handles persisting ARES signals to a Supabase PostgreSQL database
    for post-session review and backtesting.
    """

    def __init__(self):
        """
        Initialize the Supabase client using credentials from settings.
        """
        self.supabase: Client = _configure_http1_client(create_client(
            settings.supabase_url,
            settings.supabase_key,
            options=_supabase_client_options(),
        ))
        self._supabase_lock = threading.RLock()

    def _client_lock(self) -> threading.RLock:
        """Return the shared-client lock, lazily creating one for __new__-constructed instances."""
        lock = getattr(self, "_supabase_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._supabase_lock = lock
        return lock

    async def log_signal(self, signal: AresSignal, spot: float) -> bool:
        """
        Asynchronously logs a signal to the 'ares_signals' table in Supabase.
        
        Args:
            signal: The generated AresSignal object.
            spot: The current NIFTY spot price when the signal was generated.
        """
        def _insert():
            reasons = list(signal.reasons)
            if getattr(signal, "suggested_lots", None) is not None:
                reasons.append(option_sizing_summary(signal))
            data = {
                "setup_type": signal.setup_type.value,
                "direction": signal.direction.value,
                "confidence": signal.confidence,
                "trigger_price": signal.trigger_price,
                "spot_at_signal": spot,
                "stop_loss": signal.stop_loss,
                "target_1": signal.target_1,
                "target_2": signal.target_2,
                "strike": signal.strike_to_trade,
                "option_type": signal.option_type,
                "reasons": reasons,  # Supabase handles list -> jsonb serialization
                "timestamp": to_utc_iso(signal.timestamp),
                "oi_wall_context": getattr(signal, "oi_wall_context", None),
            }
            mode = settings.signal_schema_mode
            if mode == "bridge":
                data.update({
                    "signal_uuid": str(signal.id),
                    "display_id": signal.display_id,
                })
            elif mode == "greenfield":
                data.update({
                    "id": str(signal.id),
                    "display_id": signal.display_id,
                })
            else:
                raise ValueError(f"Unsupported signal schema mode: {mode}")
            # Require the database to echo the persisted canonical UUID. A
            # successful HTTP response without the expected parent row is not
            # sufficient to let downstream trade writers proceed.
            with self._client_lock():
                response = self.supabase.table("ares_signals").insert(data).execute()
            rows = getattr(response, "data", None)
            if not rows or not isinstance(rows[0], dict):
                raise RuntimeError("Signal insert returned no persisted row")
            row = rows[0]
            if mode == "bridge":
                if str(row.get("signal_uuid")) != str(signal.id):
                    raise RuntimeError("Signal insert returned a mismatched canonical UUID")
                signal.db_id = row.get("id")
                if signal.db_id is None:
                    raise RuntimeError("Bridge signal insert returned no legacy row id")
            elif str(row.get("id")) != str(signal.id):
                raise RuntimeError("Signal insert returned a mismatched canonical UUID")
            return True

        try:
            # Run the synchronous Supabase insert in an executor to avoid blocking the event loop
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(None, _insert)
        except Exception as e:  # pragma: no cover
            raise RuntimeError(f"Failed to persist signal: {e}") from e

    def fetch_latest_signal_timestamp(
        self,
        session_date: date,
        *,
        as_of: Optional[datetime] = None,
        max_attempts: int = 1,
        stop_event: Optional[threading.Event] = None,
    ) -> Optional[datetime]:
        """Return the latest emitted signal's IST timestamp for ``session_date`` (<= ``as_of``), or None."""
        from oi_watch_context import normalize_ist_timestamp
        from thin_liquidity_gate import parse_ist_datetime

        start_ist = datetime.combine(session_date, dt_time(0, 0), tzinfo=IST)
        day_end_ist = start_ist + timedelta(days=1)
        start_utc = to_utc_iso(start_ist)
        if as_of is not None:
            as_of_ist = normalize_ist_timestamp(as_of)
            if as_of_ist < day_end_ist:
                upper_utc, upper_inclusive = to_utc_iso(as_of_ist), True
            else:
                upper_utc, upper_inclusive = to_utc_iso(day_end_ist), False
        else:
            upper_utc, upper_inclusive = to_utc_iso(day_end_ist), False

        def _query():
            query = (
                self.supabase.table("ares_signals")
                .select("timestamp")
                .gte("timestamp", start_utc)
            )
            query = query.lte("timestamp", upper_utc) if upper_inclusive else query.lt("timestamp", upper_utc)
            return query.order("timestamp", desc=True).limit(1).execute()

        response = execute_with_retry(
            _query,
            lock=self._client_lock(),
            max_attempts=max_attempts,
            stop_event=stop_event,
        )
        rows = getattr(response, "data", None) or []
        if not rows or not isinstance(rows[0], dict):
            return None
        return parse_ist_datetime(rows[0].get("timestamp"))

    def fetch_recent_volume_history(
        self,
        baseline_days: int = 10,
        *,
        current_date: Optional[date] = None,
        page_size: int = 1000,
        max_rows: int = 15000,
        stop_event: Optional[threading.Event] = None,
    ) -> List[Tuple[datetime, float]]:
        """Paginate recent ``ml_collection`` volume rows newest-first, keyed by IST candle start."""
        from thin_liquidity_gate import extract_volume_observation

        today = current_date or datetime.now(IST).date()
        calendar_days = max(25, int(baseline_days) * 2 + 5)
        cutoff_utc = to_utc_iso(datetime.combine(today - timedelta(days=calendar_days), dt_time(0, 0), tzinfo=IST))
        observations: List[Tuple[datetime, float]] = []
        legacy_count = 0
        offset = 0
        truncated = False
        log = logging.getLogger(__name__)

        while offset < max_rows:
            if stop_event is not None and stop_event.is_set():
                break
            end = min(offset + page_size - 1, max_rows - 1)

            def _query(start_idx=offset, end_idx=end):
                return (
                    self.supabase.table("ml_collection")
                    .select("id,timestamp,candle_features")
                    .gte("timestamp", cutoff_utc)
                    .order("timestamp", desc=True)
                    .order("id", desc=True)
                    .range(start_idx, end_idx)
                    .execute()
                )

            try:
                response = execute_with_retry(_query, lock=self._client_lock(), stop_event=stop_event)
            except Exception:
                if stop_event is not None and stop_event.is_set():
                    break
                raise
            batch = getattr(response, "data", None) or []
            if not batch:
                break
            for row in batch:
                obs = extract_volume_observation(row)
                if obs is None:
                    continue
                candle_ts, vol, used_legacy = obs
                if used_legacy:
                    legacy_count += 1
                observations.append((candle_ts, vol))
            if len(batch) < (end - offset + 1):
                break
            offset += len(batch)
            if offset >= max_rows:
                truncated = True

        observations.reverse()
        if truncated:
            log.warning(
                "Thin-liquidity baseline hit max_rows=%d; oldest sessions may be truncated.",
                max_rows,
            )
        if legacy_count:
            log.info(
                "Thin-liquidity baseline loaded %d legacy ml_collection row(s) via poll-time minus 1m fallback.",
                legacy_count,
            )
        return observations


class AnalyticsLogger:
    """
    AnalyticsLogger handles permanent storage of trade results and detailed
    market context in the 'trade_analytics' table for post-session analysis
    and machine learning.
    """

    def __init__(self):
        """
        Initialize the Supabase client using credentials from settings.
        """
        service_key = getattr(settings, "supabase_service_role_key", "")
        self._option_backend_configured = bool(service_key)
        self.supabase: Client = _configure_http1_client(create_client(
            settings.supabase_url, service_key or settings.supabase_key,
            options=_supabase_client_options(),
        ))
        self._entry_futures = {}
        self._supabase_lock = threading.RLock()

    def _execute_with_retry(self, op, *, max_attempts: int = 3, base_delay: float = 0.15):
        """Serialize PostgREST calls on the shared client and retry transient transport/5xx errors."""
        lock = getattr(self, "_supabase_lock", None)
        if lock is None:
            # Support instances constructed via AnalyticsLogger.__new__ in offline tests.
            lock = threading.RLock()
            self._supabase_lock = lock
        return execute_with_retry(op, lock=lock, max_attempts=max_attempts, base_delay=base_delay)

    def _rpc_execute(self, fn_name: str, params: Dict[str, Any]) -> Any:
        """Execute an idempotent Supabase RPC under client lock with short transient retries."""
        return self._execute_with_retry(lambda: self.supabase.rpc(fn_name, params).execute())

    def log_entry(self, trade_id: str, signal: AresSignal, spot: float, atm: Any = None) -> None:
        """
        Creates a new entry in 'trade_analytics' at the moment a trade is opened.
        
        Args:
            trade_id: The unique UUID of the trade.
            signal: The AresSignal object that triggered the trade.
            spot: The current spot price at entry.
            atm: The ATMStrikes context at entry (optional).
        """
        oi_data = {}
        if atm:
            try:
                # Calculate implied PCR for the ATM strike
                ce_oi = atm.ce.oi if atm.ce else None
                pe_oi = atm.pe.oi if atm.pe else None
                pcr = round(pe_oi / ce_oi, 4) if (ce_oi is not None and pe_oi is not None and ce_oi > 0) else None
                ce_change = round(atm.ce.oi_change_pct, 2) if (atm.ce and atm.ce.oi_change_pct is not None) else None
                pe_change = round(atm.pe.oi_change_pct, 2) if (atm.pe and atm.pe.oi_change_pct is not None) else None

                oi_data = {
                    "pcr": pcr,
                    "atm_ce_oi": ce_oi,
                    "atm_pe_oi": pe_oi,
                    "ce_oi_change_pct": ce_change,
                    "pe_oi_change_pct": pe_change
                }
            except Exception as e:  # pragma: no cover
                print(f"AnalyticsLogger: Failed to parse OI data for entry: {e}")

        db_reasons = list(signal.reasons)
        if getattr(signal, "suggested_lots", None) is not None:
            db_reasons.append(option_sizing_summary(signal))

        market_context = {
            "reasons": db_reasons,
            "spot_at_signal": float(signal.trigger_price),
            "confidence": signal.confidence,
            "entry_spot": float(spot)
        }
        market_context.update(getattr(signal, "market_context", {}) or {})

        # Add Option Sizing calculations if populated
        if getattr(signal, "suggested_lots", None) is not None:
            market_context["options_sizing"] = {
                **option_sizing_context(signal),
                **market_context.get("options_sizing", {}),
            }

        # Add OI Wall Telemetry Context (TASK-073)
        if getattr(signal, "oi_wall_context", None) is not None:
            market_context["oi_wall"] = signal.oi_wall_context

        if getattr(signal, "db_id", None) is not None:
            market_context["signal_db_id"] = signal.db_id

        mode = settings.signal_schema_mode
        if mode == "bridge":
            signal_fields = {
                "signal_id": getattr(signal, "db_id", None),
                "signal_uuid": str(signal.id),
            }
        elif mode == "greenfield":
            signal_fields = {"signal_id": str(signal.id)}
        else:
            raise ValueError(f"Unsupported signal schema mode: {mode}")

        data = {
            "id": trade_id,
            "setup_type": signal.setup_type.value,
            "direction": signal.direction.value,
            "entry_timestamp": to_utc_iso(signal.timestamp),
            "entry_price": float(spot),
            "result_state": "OPEN",
            "market_context": market_context,
            "oi_data": oi_data
        }
        data.update(signal_fields)

        def _insert():
            self._execute_with_retry(
                lambda: self.supabase.table("trade_analytics").insert(data).execute(),
                max_attempts=1,
            )

        try:
            loop = asyncio.get_running_loop()
            self._entry_futures[trade_id] = loop.run_in_executor(None, _insert)
        except RuntimeError:
            try:
                _insert()
            except Exception as e:
                print(f"Failed to log trade analytics entry: {e}")
        except Exception as e:
            print(f"Failed to log trade analytics entry: {e}")

    def log_exit(
        self,
        trade_id: str,
        exit_price: float,
        final_state: str,
        exit_timestamp: str | None = None,
        pnl_points_override: float | None = None,
        score_override: int | None = None,
    ) -> None:
        """
        Updates an existing entry in 'trade_analytics' with exit details.
        
        Args:
            trade_id: The unique UUID of the trade.
            exit_price: The spot price at exit.
            final_state: The final state of the trade (e.g., SL_HIT, T1_HIT).
            exit_timestamp: Optional exit timestamp ISO string.
            pnl_points_override: Optional P&L points to persist instead of
                calculating from the fill price. Used for BE stops after T1,
                where the fill remains at entry but T1 profit was locked.
            score_override: Optional milestone score override (e.g., 2 for runner exits).
        """
        def _update():
            mode = settings.signal_schema_mode
            if mode == "bridge":
                fields = "entry_price,direction,signal_id,signal_uuid,setup_type,entry_timestamp,score"
            else:
                fields = "entry_price,direction,signal_id,setup_type,entry_timestamp,score"
                
            for _ in range(3):
                response = self._execute_with_retry(
                    lambda: self.supabase.table("trade_analytics").select(fields).eq("id", trade_id).execute()
                )
                if response.data:
                    break
                time.sleep(0.1)
            if not response.data:
                return

            record = response.data[0]
            
            # Timestamp validation
            if exit_timestamp:
                try:
                    event_ts = to_utc_iso(exit_timestamp)
                except Exception:
                    event_ts = exit_timestamp
            else:
                event_ts = datetime.now(timezone.utc).isoformat()
                
            entry_ts = record.get("entry_timestamp")
            time_metrics_excluded = False
            if entry_ts and event_ts < entry_ts:
                print(f"AnalyticsLogger: Exit timestamp {event_ts} precedes entry {entry_ts} for {trade_id}")
                time_metrics_excluded = True

            entry_price = float(record["entry_price"])
            direction = record["direction"]

            # Calculate P&L points based on spot price unless the caller has a
            # more accurate economic result for a state whose fill is not the
            # realized profit (e.g. a trailed BE stop after T1).
            if pnl_points_override is not None:
                pnl = float(pnl_points_override)
            elif direction == "BULLISH":
                pnl = exit_price - entry_price
            else:
                pnl = entry_price - exit_price

            pnl = round(pnl, 2)
            
            score = None
            if score_override is not None:
                score = score_override
            elif final_state == "T2_HIT":
                score = 2
            elif final_state in ("T1_HIT", "STOPPED_OUT_AT_BE", "ATR_SL_HIT", "OPTION_SL_FLOOR_HIT"):
                prior_score = record.get("score")
                score = prior_score if (prior_score is not None and prior_score >= 2) else 1
            elif final_state in ("SL_HIT", "STOPPED_OUT"):
                score = 0
            else:
                score = record.get("score")

            update_data = {
                "exit_timestamp": event_ts,
                "exit_price": float(exit_price),
                "pnl_points": pnl,
                "score": score,
                "result_state": final_state
            }
            if time_metrics_excluded:
                update_data["time_metrics_excluded"] = True

            self._execute_with_retry(
                lambda: self.supabase.table("trade_analytics").update(update_data).eq("id", trade_id).execute()
            )

            # Back-fill the ml_collection label columns. schema.sql always said
            # "Trade outcomes are back-filled when trades close" — the code to do
            # it was never written, so trade_id/trade_outcome/trade_pnl were NULL
            # on all 9,102 collected rows and the table could train nothing.
            #
            # Skipped when signal_id is NULL (log_signal failed): there is no row
            # to attribute the outcome to, and guessing one would poison the label.
            if mode == "greenfield":
                signal_val = record.get("signal_id")
                signal_col = "signal_id"
            else:
                signal_val = record.get("signal_uuid")
                signal_col = "signal_uuid"

            if signal_val is None:
                # Fallback to legacy logic for old rows when not in greenfield
                signal_id = record.get("signal_id")
                if signal_id is None:
                    return
                try:
                    res = self._execute_with_retry(lambda: self.supabase.table("ml_collection").update({
                        "trade_id": trade_id,
                        "trade_outcome": final_state,
                        "trade_pnl": pnl,
                        "trade_score": score,
                    }).eq("signal_id", str(signal_id)).execute())
                    if not res.data:
                        print(f"Storage: zero rows updated in ml_collection for signal_id {signal_id}")
                except Exception as ml_err:
                    print(f"Failed to back-fill ml_collection label: {ml_err}")
                return
            # Retry logic for ML outcome binding
            max_retries = 3
            for attempt in range(max_retries):
                try:
                    res = self._execute_with_retry(
                        lambda: self.supabase.table("ml_collection").update({
                            "trade_outcome": final_state,
                            "trade_pnl": pnl,
                            "trade_score": score,
                        }).eq("trade_id", trade_id).eq(signal_col, str(signal_val)).execute(),
                        max_attempts=1,
                    )
                    if res.data:
                        break
                    else:
                        if attempt < max_retries - 1:
                            time.sleep(0.5 * (attempt + 1))
                        else:
                            print(f"Storage: Terminal reconciliation error - zero rows updated in ml_collection for trade {trade_id} after {max_retries} attempts")
                except Exception as ml_err:
                    print(f"Failed to back-fill ml_collection label: {ml_err}")
                    if attempt < max_retries - 1:
                        time.sleep(0.5 * (attempt + 1))

        try:
            loop = asyncio.get_running_loop()
            entry_future = self._entry_futures.pop(trade_id, None)
            if entry_future is not None and not entry_future.done():
                def _update_after_entry(_future):
                    try:
                        loop.run_in_executor(None, _update)
                    except RuntimeError:
                        pass

                entry_future.add_done_callback(_update_after_entry)
            else:
                loop.run_in_executor(None, _update)
        except RuntimeError:
            # No running loop (sync caller, tests, backfill scripts). Previously
            # this branch only printed, so log_exit silently did nothing at all
            # outside async context. Mirrors MLCollector._insert's fallback.
            #
            # Guarded separately: run_in_executor above only schedules the work,
            # so the outer handler never sees _update's own failures. Calling it
            # inline here would otherwise raise straight into the caller — a
            # different failure mode for the same function depending on context.
            try:
                _update()
            except Exception as e:  # pragma: no cover
                print(f"Failed to log trade analytics exit: {e}")  # pragma: no cover
        except Exception as e:  # pragma: no cover
            print(f"Failed to log trade analytics exit: {e}")  # pragma: no cover

    def apply_option_lifecycle_transition(
        self,
        trade_id: str,
        expected_revision: int,
        event_id: str,
        transition_payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Commit through the backend-only transaction, or propagate failure.

        Offline tests inject a client implementing the same RPC contract. Never
        substitute independent table writes for a missing or failed migration.
        """
        if type(expected_revision) is not int or expected_revision < 1:
            raise ValueError("expected_revision must be a positive integer")
        if not isinstance(event_id, str) or not event_id.strip():
            raise ValueError("event_id must identify a stable source event")
        if not getattr(self, "_option_backend_configured", False):
            raise RuntimeError("Option lifecycle requires SUPABASE_SERVICE_ROLE_KEY")
        response = self._rpc_execute(
            "apply_option_lifecycle_transition",
            {
                "p_trade_id": str(trade_id),
                "p_expected_revision": expected_revision,
                "p_event_id": event_id,
                "p_transition": transition_payload,
            },
        )
        result = getattr(response, "data", None)
        if not isinstance(result, dict) or result.get("success") is not True:
            raise RuntimeError("Option lifecycle transaction did not confirm a commit")
        return result

    def acknowledge_option_lifecycle_alert(
        self, trade_id: str, event_id: str, status: str, detail: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Persist transport outcome without advancing lifecycle revision."""
        if status not in {"SENDING", "DELIVERED", "FAILED", "AMBIGUOUS", "SUPPRESSED"}:
            raise ValueError("Unsupported lifecycle alert acknowledgement")
        if not getattr(self, "_option_backend_configured", False):
            raise RuntimeError("Option lifecycle requires SUPABASE_SERVICE_ROLE_KEY")
        response = self._rpc_execute(
            "acknowledge_option_lifecycle_alert",
            {"p_trade_id": str(trade_id), "p_event_id": event_id,
             "p_status": status, "p_detail": detail},
        )
        result = getattr(response, "data", None)
        if not isinstance(result, dict) or result.get("success") is not True:
            raise RuntimeError("Option alert acknowledgement did not confirm a commit")
        return result

    def acknowledge_option_execution_route(self, trade_id: str, reason: str) -> Dict[str, Any]:
        """Persist execution retry completion without mutating finalized lifecycle state."""
        if reason not in {"SL_HIT", "STOPPED_OUT_AT_BE", "ATR_SL_HIT", "OPTION_SL_FLOOR_HIT"}:
            raise ValueError("Unsupported option execution route reason")
        if not getattr(self, "_option_backend_configured", False):
            raise RuntimeError("Option lifecycle requires SUPABASE_SERVICE_ROLE_KEY")
        response = self._rpc_execute(
            "acknowledge_option_execution_route",
            {"p_trade_id": str(trade_id), "p_reason": reason},
        )
        result = getattr(response, "data", None)
        if not isinstance(result, dict) or result.get("success") is not True:
            raise RuntimeError("Option execution route acknowledgement did not confirm a commit")
        return result

    def _option_capability_ready(self, rpc_name: str, schema_version: str, label: str) -> bool:
        if not getattr(self, "_option_backend_configured", False):
            return False
        try:
            response = self._rpc_execute(rpc_name, {})
            result = getattr(response, "data", None)
            return (isinstance(result, dict) and result.get("ready") is True
                    and result.get("schema_version") == schema_version)
        except Exception:
            logger.warning("%s capability check failed", label, exc_info=True)
            return False

    def option_reference_accounting_ready(self) -> bool:
        """Check the installed schema and backend privileges before enrollment."""
        return self._option_capability_ready(
            "option_reference_accounting_capabilities", "option_reference_accounting_v1", "Option reference accounting"
        )

    def option_premium_protection_ready(self) -> bool:
        """Check the dedicated v2 stop lifecycle contract before enrollment."""
        return self._option_capability_ready(
            "option_premium_protection_capabilities", "option_premium_protection_v2", "Option premium protection"
        )

    def option_reference_capture_ready(self) -> bool:
        """Check the independent hold-to-exit capture schema and backend privileges."""
        return self._option_capability_ready(
            "option_reference_capture_capabilities", "one_lot_hold_to_exit_v1", "Option reference capture"
        )

    def apply_option_reference_capture(
        self, trade_id: str, expected_revision: int, event_id: str, event: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Atomically persist one immutable reference-price or spot-milestone event."""
        if type(expected_revision) is not int or expected_revision < 1:
            raise ValueError("expected_revision must be a positive integer")
        if not isinstance(event_id, str) or not event_id.strip():
            raise ValueError("event_id must identify a stable source event")
        if not isinstance(event, dict):
            raise ValueError("event must be a JSON object")
        if not getattr(self, "_option_backend_configured", False):
            raise RuntimeError("Option reference capture requires SUPABASE_SERVICE_ROLE_KEY")
        response = self._rpc_execute(
            "apply_option_reference_capture",
            {"p_trade_id": str(trade_id), "p_expected_revision": expected_revision,
             "p_event_id": event_id, "p_event": event},
        )
        result = getattr(response, "data", None)
        if not isinstance(result, dict) or result.get("success") is not True:
            raise RuntimeError("Option reference capture transaction did not confirm a commit")
        return result

    def apply_option_reference_weekly_backfill(self, rows: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Apply only the guarded, exact 26–30 Oct 2026 reference backfill cohort."""
        if not getattr(self, "_option_backend_configured", False):
            raise RuntimeError("Weekly option-reference backfill requires SUPABASE_SERVICE_ROLE_KEY")
        if not isinstance(rows, list) or len(rows) != 16:
            raise ValueError("Weekly option-reference backfill requires exactly 16 rows")
        ids = [row.get("id") for row in rows if isinstance(row, dict)]
        if (len(ids) != 16 or any(not isinstance(value, str) or not value for value in ids)
                or len(set(ids)) != 16):
            raise ValueError("Weekly option-reference backfill requires 16 unique trade ids")
        for row in rows:
            if (not isinstance(row.get("contract"), dict)
                    or not isinstance(row.get("entry"), dict)
                    or not isinstance(row.get("exit"), dict)
                    or not row.get("entry_event_at")
                    or not row.get("exit_event_at")
                    or not row.get("exit_reason")):
                raise ValueError("Every weekly backfill row requires a contract, both marks and terminal event")
        if not self.option_reference_capture_ready():
            raise RuntimeError("Weekly option-reference backfill migration/capability is not ready")
        response = self._rpc_execute(
            "apply_option_reference_weekly_backfill", {"p_rows": rows},
        )
        result = getattr(response, "data", None)
        if (not isinstance(result, dict) or result.get("success") is not True
                or result.get("backfilled") != 16):
            raise RuntimeError("Supabase did not confirm the full weekly option-reference backfill")
        return result

    def list_incomplete_option_reference(self, limit: int = 100, offset: int = 0) -> List[Dict[str, Any]]:
        """List a bounded page of independently enrolled trades missing premium evidence."""
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("limit must be an integer between 1 and 500")
        if type(offset) is not int or offset < 0:
            raise ValueError("offset must be a non-negative integer")
        if not getattr(self, "_option_backend_configured", False):
            raise RuntimeError("Option reference capture requires SUPABASE_SERVICE_ROLE_KEY")
        response = self._rpc_execute(
            "list_incomplete_option_reference", {"p_limit": limit, "p_offset": offset},
        )
        result = getattr(response, "data", None)
        if not isinstance(result, list) or any(not isinstance(row, dict) for row in result):
            raise RuntimeError("Option reference recovery scan returned invalid data")
        return result

    def list_incomplete_option_accounting(self, limit: int = 100, offset: int = 0) -> List[Dict[str, Any]]:
        """List a bounded page of new-policy closed trades needing evidence."""
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("limit must be an integer between 1 and 500")
        if type(offset) is not int or offset < 0:
            raise ValueError("offset must be a non-negative integer")
        if not getattr(self, "_option_backend_configured", False):
            raise RuntimeError("Option lifecycle requires SUPABASE_SERVICE_ROLE_KEY")
        response = self._rpc_execute(
            "list_incomplete_option_accounting", {"p_limit": limit, "p_offset": offset},
        )
        result = getattr(response, "data", None)
        if not isinstance(result, list) or any(not isinstance(row, dict) for row in result):
            raise RuntimeError("Option accounting recovery scan returned invalid data")
        return result

    def sync_option_reference_ml_label(self, trade_id: str) -> Dict[str, Any]:
        """Retry a closed trade's exact-bound ML label without changing its lifecycle."""
        if not getattr(self, "_option_backend_configured", False):
            raise RuntimeError("Option lifecycle requires SUPABASE_SERVICE_ROLE_KEY")
        response = self._rpc_execute("sync_option_reference_ml_label", {"p_trade_id": str(trade_id)})
        result = getattr(response, "data", None)
        if not isinstance(result, dict) or result.get("success") is not True:
            raise RuntimeError("Option reference ML label sync did not confirm a commit")
        return result

    def apply_option_accounting_correction(
        self, trade_id: str, expected_revision: int, event_id: str,
        accounting: Dict[str, Any], spot_pnl_points: Optional[float],
        option_pnl_points: Optional[float],
    ) -> Dict[str, Any]:
        """Fill missing evidence on a closed trade without changing its outcome."""
        if type(expected_revision) is not int or expected_revision < 1:
            raise ValueError("expected_revision must be a positive integer")
        if not isinstance(event_id, str) or not event_id.strip():
            raise ValueError("event_id must identify a stable source event")
        if not isinstance(accounting, dict):
            raise ValueError("accounting must be an object")
        if not getattr(self, "_option_backend_configured", False):
            raise RuntimeError("Option lifecycle requires SUPABASE_SERVICE_ROLE_KEY")
        response = self._rpc_execute(
            "apply_option_accounting_correction",
            {"p_trade_id": str(trade_id), "p_expected_revision": expected_revision,
             "p_event_id": event_id, "p_accounting": accounting,
             "p_spot_pnl_points": spot_pnl_points,
             "p_option_pnl_points": option_pnl_points},
        )
        result = getattr(response, "data", None)
        if not isinstance(result, dict) or result.get("success") is not True:
            raise RuntimeError("Option accounting correction did not confirm a commit")
        return result

    def get_option_lifecycle_state(self, trade_id: str) -> Dict[str, Any]:
        """Read committed canonical state after a revision conflict or restart."""
        def _select():
            analytics = self.supabase.table("trade_analytics").select(
                "market_context,result_state,score,exit_price,pnl_points,exit_timestamp"
            ).eq("id", str(trade_id)).execute()
            active = self.supabase.table("active_trades").select(
                "state,stop_loss"
            ).eq("id", str(trade_id)).execute()
            return analytics, active

        analytics, active = self._execute_with_retry(_select)
        if not analytics.data or not active.data:
            raise RuntimeError(f"Missing lifecycle rows for trade {trade_id}")
        row = analytics.data[0]
        return {"option_trailing": (row.get("market_context") or {}).get("option_trailing"),
                "active_state": active.data[0]["state"],
                "stop_loss": active.data[0]["stop_loss"],
                "result_state": row.get("result_state"), "score": row.get("score"),
                "exit_price": row.get("exit_price"), "pnl_points": row.get("pnl_points"),
                "exit_timestamp": row.get("exit_timestamp")}


def load_dhan_credentials_from_supabase() -> None:
    """
    Fetch Dhan client_id and access_token from Supabase and update settings.
    """
    from supabase import create_client
    from config import settings

    print("[+] Connecting to Supabase to fetch Dhan credentials...")
    supabase = _configure_http1_client(
        create_client(settings.supabase_url, settings.supabase_key, options=_supabase_client_options())
    )
    response = supabase.table("api_keys").select("client_id, access_token").eq("provider", "DHAN").execute()
    if not response.data:
        raise ValueError("No DHAN credentials found in Supabase api_keys table")

    data = response.data[0]
    settings.dhan_client_id = data["client_id"]
    settings.dhan_access_token = data["access_token"]
    print("[+] Successfully loaded Dhan credentials from Supabase.")


PROHIBITED_FEATURE_KEYS: frozenset = frozenset({
    "access_token",
    "token",
    "client_id",
    "dhan_client_id",
    "dhan_access_token",
    "api_key",
    "api_secret",
    "secret",
    "password",
    "account_id",
    "user_id",
    "broker_id",
    "ip_address",
    "ip",
    "credentials",
    "auth",
    "authorization",
    "session_id",
    "email",
    "name",
    "phone",
    "mobile",
    "identity",
})

SENSITIVE_KEY_SUBSTRINGS: tuple = (
    "token",
    "secret",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "client_id",
    "account_id",
    "broker_id",
    "user_id",
    "credentials",
    "credential",
    "auth",
    "session",
    "jwt",
    "email",
    "name",
    "phone",
    "mobile",
    "identity",
    "ip_address",
    "ip_addr",
    "ipv4",
    "ipv6",
)

# Legitimate quantitative market/timing features exempt from auth/PII redaction
ALLOWED_MARKET_FEATURE_KEYS: frozenset = frozenset({
    "session_phase",
    "meta_features__session_phase",
})


def _is_prohibited_key(key: Any) -> bool:
    """Returns True if key matches prohibited PII, credential, or identity names."""
    if not isinstance(key, str):
        key = str(key)
    normalized = key.strip().lower()
    # Exempt legitimate market session features before checking sensitive substrings
    if normalized in ALLOWED_MARKET_FEATURE_KEYS:
        return False
    if normalized in PROHIBITED_FEATURE_KEYS:
        return True
    if any(sub in normalized for sub in SENSITIVE_KEY_SUBSTRINGS):
        return True
    tokens = set(re.split(r"[^a-z0-9]+", normalized))
    if "ip" in tokens:
        return True
    return False


def _sanitize_value(val: Any) -> Any:
    """Helper to convert NumPy and special values into PostgreSQL JSONB safe types."""
    if val is None:
        return None
    if isinstance(val, datetime):
        return to_utc_iso(val)
    if isinstance(val, (bool, np.bool_)):
        return bool(val)
    if isinstance(val, (float, np.floating)):
        f_val = float(val)
        if math.isnan(f_val) or math.isinf(f_val):
            return None
        return round(f_val, 6)
    if isinstance(val, (int, np.integer)):
        return int(val)
    if isinstance(val, dict):
        return {
            str(k): _sanitize_value(v)
            for k, v in val.items()
            if not _is_prohibited_key(k)
        }
    if isinstance(val, (list, tuple, set, np.ndarray)):
        return [_sanitize_value(x) for x in val]
    return str(val) if not isinstance(val, str) else val


def sanitize_feature_snapshot(features: Dict[str, Any]) -> Dict[str, Any]:
    """Sanitizes feature dictionary for safe JSONB serialization in PostgreSQL.

    Rules:
    - Strips/redacts prohibited credentials and PII (tokens, secrets, client_id, etc.).
    - NumPy float/int converted to built-in float/int.
    - NaN and Inf converted to None (JSON null).
    - Float values rounded to 6 decimal places.
    - Datetime objects converted to UTC ISO-8601 strings.
    """
    if not isinstance(features, dict):
        return {}
    return {
        str(k): _sanitize_value(v)
        for k, v in features.items()
        if not _is_prohibited_key(k)
    }


@dataclass
class PredictionRecord:
    """Represents a validated, strongly-typed ML prediction record."""
    probability: float
    confidence_tier: str
    model_version: str
    spot: float
    feature_snapshot: Dict[str, Any]
    signal_id: Optional[str] = None
    trade_id: Optional[str] = None
    source: str = "event_triggered"
    timestamp: Optional[Union[datetime, str]] = None


class PredictionLogger:
    """Handles asynchronous, non-blocking persistence of ML predictions to Supabase."""

    def __init__(
        self,
        supabase_client: Optional[Client] = None,
        supabase_url: Optional[str] = None,
        supabase_service_role_key: Optional[str] = None,
        max_workers: int = 2,
    ):
        if supabase_client is not None:
            # Enforce backend-only credential contract: reject anon-key client
            anon_key = getattr(settings, "supabase_key", None)
            client_key = getattr(supabase_client, "supabase_key", None)
            if anon_key and client_key and client_key == anon_key:
                raise ValueError(
                    "PredictionLogger requires supabase_service_role_key; anon key client is not permitted."
                )
            self.supabase = supabase_client
        else:
            url = supabase_url or getattr(settings, "supabase_url", "")
            service_key = (
                supabase_service_role_key
                or getattr(settings, "supabase_service_role_key", None)
            )
            if not service_key:
                raise ValueError(
                    "PredictionLogger requires supabase_service_role_key; anon key is not permitted."
                )
            self.supabase = _configure_http1_client(
                create_client(url, service_key, options=_supabase_client_options())
            )

        self._executor = ThreadPoolExecutor(
            max_workers=max_workers,
            thread_name_prefix="ml_pred_logger",
        )

    def log_record(self, record: PredictionRecord) -> None:
        """Dispatches an insert using a PredictionRecord instance."""
        self.log_prediction(
            probability=record.probability,
            confidence_tier=record.confidence_tier,
            model_version=record.model_version,
            spot=record.spot,
            feature_snapshot=record.feature_snapshot,
            signal_id=record.signal_id,
            trade_id=record.trade_id,
            source=record.source,
            timestamp=record.timestamp,
        )

    def log_prediction(
        self,
        probability: float,
        confidence_tier: str,
        model_version: str,
        spot: float,
        feature_snapshot: Dict[str, Any],
        signal_id: Optional[str] = None,
        trade_id: Optional[str] = None,
        source: str = "event_triggered",
        timestamp: Optional[Union[datetime, str]] = None,
    ) -> None:
        """Dispatches an asynchronous insert to ml_predictions.

        Guaranteed non-blocking and safe against all runtime exceptions.
        """
        try:
            ts = timestamp or datetime.now(timezone.utc)
            record = {
                "timestamp": to_utc_iso(ts),
                "probability": float(probability),
                "confidence_tier": str(confidence_tier),
                "model_version": str(model_version),
                "signal_id": str(signal_id) if signal_id is not None else None,
                "trade_id": str(trade_id) if trade_id is not None else None,
                "spot": float(spot),
                "source": str(source),
                "feature_snapshot": sanitize_feature_snapshot(feature_snapshot),
            }

            self._executor.submit(self._insert_prediction, record)
        except Exception as exc:
            logger.warning("PredictionLogger: dispatch error: %s", exc)

    def _insert_prediction(self, record: Dict[str, Any]) -> None:
        try:
            self.supabase.table("ml_predictions").insert(record).execute()
        except Exception as exc:
            logger.warning("PredictionLogger: failed to persist prediction to ml_predictions: %s", exc)

    def shutdown(self, wait: bool = True) -> None:
        """Shut down the background executor."""
        self._executor.shutdown(wait=wait)
