import asyncio
from asyncio import sleep as _quote_retry_sleep
import datetime as datetime_module
from datetime import datetime, time, timedelta, timezone
import logging
import signal
from time import monotonic
from math import isfinite
from inspect import iscoroutinefunction
from typing import Optional, Tuple

from option_expansion import ExpansionPublisher
from market_context import MarketContextPublisher
from market_outlook import Outlook as MarketOutlookPublisher
from engine import AresEngine
from fetchers.price_fetcher import PriceFetcher, ReferencePriceDeferred
from fetchers.oi_fetcher import OIFetcher
from fetchers.level_fetcher import LevelFetcher
from fetchers.tick_feed import TickFeed
from storage import Storage, PredictionLogger, load_dhan_credentials_from_supabase
from position_manager import PositionManager
from config import settings, detector_names, SESSION_DISPLAY
from oi_watch_context import IST, normalize_ist_timestamp
from config_profiles import EXPIRY_CONFIG, NON_EXPIRY_CONFIG
from detectors.expiry_detector import is_expiry_day_from_api, is_expiry_day_simple, days_to_expiry
from alerts import _number, send_discord, send_startup_alert, send_error_alert, dispatch_oi_wall_watch_alerts
from reports import (
    send_performance_report,
    is_last_trading_day_of_month,
    is_performance_report_window,
)
from ml_signal.collector import MLCollector
from ml_signal.predictor import SignalPredictor
from options_math import process_options_calculation, option_sizing_summary
from execution.order_manager import OrderManager
from execution.signal_dispatch import SignalDispatcher
from oi_watch_outbox import initialize_oi_watch_outbox

logger = logging.getLogger("ares.main")

# ANSI Color Codes for Premium Terminal UI
G = "\033[92m"  # Green
Y = "\033[93m"  # Yellow
R = "\033[91m"  # Red
C = "\033[96m"  # Cyan
B = "\033[1m"   # Bold
W = "\033[97m"  # White
RESET = "\033[0m"

def print_banner(pdh: float, pdl: float, profile_name: str = "DEFAULT", ml_active: bool = False):
    """Prints the ARES startup banner with configuration details."""
    print(f"{C}{'=' * 65}{RESET}")
    print(f"{C}{B}  ARES (Adaptive Reversal & Entry Signal) - Initialization{RESET}")
    print(f"{C}{'=' * 65}{RESET}")
    profile_color = Y if profile_name == "EXPIRY" else G
    print(f"{profile_color}[+] Config       : {W}{B}{profile_name} DAY PROFILE{RESET}")
    print(f"{G}[+] Target Asset : {W}{settings.yahoo_symbol} (1-minute timeframe){RESET}")
    print(f"{G}[+] Detectors    : {W}{', '.join(detector_names())}{RESET}")
    print(f"{G}[+] Session      : {W}{SESSION_DISPLAY}{RESET}")
    print(f"{G}[+] Cooldown     : {W}{settings.signal_cooldown_minutes} minutes between signals{RESET}")
    print(f"{G}[+] PDH / PDL    : {W}{pdh:.2f} / {pdl:.2f}{RESET}")
    ml_status = f"{G}ACTIVE (recording 50+ features per cycle)" if ml_active else f"{Y}inactive"
    # Label padded to match the lines above; "ML Data Collection" overshot the
    # colon column every other row lines up on.
    print(f"{G}[+] ML Collection: {W}{ml_status}{RESET}")
    print(f"{C}{'=' * 65}{RESET}")

def format_signal_console(signal, spot):
    """Formats and prints a detailed signal alert to the console."""
    color = G if signal.direction.value == "BULLISH" else R
    emoji = "🐂 🟢" if signal.direction.value == "BULLISH" else "🐻 🔴"
    print("\n" + f"{color}{B}━" * 65 + RESET)
    print(f"{color}{B}🚨 {emoji} #{getattr(signal, 'signal_id', '0000')} SIGNAL DETECTED: {signal.setup_type.value} ({signal.direction.value}){RESET}")
    print(f"   {W}Spot  : {spot:.2f}{RESET}")
    print(f"   {W}Trade : {B}{signal.strike_to_trade} {signal.option_type}{RESET}")
    print(f"   {W}Entry : {G}{_number(signal.trigger_price)}{RESET}")
    print(f"   {W}SL    : {R}{signal.stop_loss:.2f} (Spot Ref){RESET}")
    print(f"   {W}Targets: T1={G}{signal.target_1:.2f}{W} | T2={G}{signal.target_2:.2f}{RESET}")
    print(f"   {W}Confidence: {B}{signal.confidence}{RESET}")
    if getattr(signal, "suggested_lots", None) is not None:
        print(f"   {W}{option_sizing_summary(signal)}{RESET}")
    print(f"   {W}Reasons:{RESET}")
    for r in signal.reasons:
        print(f"     {W}• {r}{RESET}")
    print(f"{color}{B}━" * 65 + RESET + "\n")


def _attach_ml_prediction_to_signal(signal, prediction):
    """Carry an ML confidence suppression into the signal's persisted audit."""
    signal.ml_prediction = prediction
    context = prediction.get("market_context") or {}
    if context.get("uncalibrated_high_suppressed") is not True:
        return
    signal.reasons.extend(
        f"[ML PREDICTION] {reason}" for reason in prediction.get("reasons", [])
    )
    signal.market_context["uncalibrated_high_suppressed"] = True
    signal.market_context["ml_confidence_gate"] = {
        "tentative_confidence": context.get("tentative_confidence"),
        "emitted_confidence": prediction.get("confidence_tier"),
        "model_version": prediction.get("model_version"),
        "calibrator_applied": context.get("calibrator_applied"),
        "uncalibrated_high_suppressed": True,
    }


def compute_iv_change_pct(
    current_iv: Optional[float],
    prev_iv: Optional[float],
    current_strike: Optional[float] = None,
    prev_strike: Optional[float] = None,
    require_strike_match: bool = False,
) -> Tuple[Optional[float], Optional[float]]:
    """Compute percentage change in ATM IV without corrupting state on missing readings.

    Returns:
        tuple[iv_change_pct, next_prev_iv]:
        - If current IV is missing or invalid: returns (None, prev_iv), keeping prior state intact.
        - If strike identity changes or prior IV is invalid: returns (0.0, current_iv).
        - Otherwise: returns (((current_iv - prev_iv) / prev_iv) * 100.0, current_iv).
    """
    if (
        not isinstance(current_iv, (int, float))
        or isinstance(current_iv, bool)
        or not isfinite(current_iv)
        or current_iv <= 0
    ):
        return None, prev_iv
    if require_strike_match or current_strike is not None or prev_strike is not None:
        valid_strikes = all(
            isinstance(strike, (int, float))
            and not isinstance(strike, bool)
            and isfinite(strike)
            and strike > 0
            for strike in (current_strike, prev_strike)
        )
        if not valid_strikes or current_strike != prev_strike:
            return 0.0, current_iv
    if (
        not isinstance(prev_iv, (int, float))
        or isinstance(prev_iv, bool)
        or not isfinite(prev_iv)
        or prev_iv <= 0
    ):
        return 0.0, current_iv
    return ((current_iv - prev_iv) / prev_iv) * 100.0, current_iv


async def _persist_ml_snapshot_before_exit_checks(collector, **snapshot):
    """Keep risk-management checks live when ML persistence is unavailable."""
    try:
        await collector.snapshot(**snapshot)
        return True
    except Exception as exc:
        print(f"MLCollector: signal-bound snapshot persistence failed: {exc}")
        return False

def _has_open_trades(position_manager) -> bool:
    return any(
        isinstance(trade, dict) and trade.get("state") not in {"CLOSED", "STOPPED_OUT"}
        for trade in getattr(position_manager, "active_trades", ()) or ()
    )


def _has_open_spot_atr_trades(position_manager) -> bool:
    for trade in getattr(position_manager, "active_trades", ()) or ():
        if not isinstance(trade, dict) or trade.get("state") != "T1_HIT":
            continue
        context = trade.get("market_context")
        option = context.get("option_trailing") if isinstance(context, dict) else None
        if not (isinstance(option, dict) and option.get("policy_version") in {
                "option_atr_v1", "option_premium_protection_v2"}):
            return True
    return False


def _has_option_policy_trades(position_manager):
    for trade in getattr(position_manager, "active_trades", ()) or ():
        if not isinstance(trade, dict) or trade.get("state") in {"CLOSED", "STOPPED_OUT"}:
            continue
        context = trade.get("market_context")
        option = context.get("option_trailing") if isinstance(context, dict) else None
        if isinstance(option, dict) and option.get("policy_version") in {
                "option_atr_v1", "option_premium_protection_v2"}:
            return True
    return False


def _has_pending_option_execution_routes(position_manager):
    """Keep terminal paper exits monitored after restart, even with no active trades."""
    return bool(getattr(position_manager, "_option_execution_route_trades", []))


def _read_buffered_spot_ticks(tick_feed, position_manager):
    """Drain ticks once, separating exchange-time replay from receipt fallback."""
    from options_candles import parse_candle_timestamp

    tick_reader = getattr(tick_feed, "get_observations_since", None)
    tick_batch = tick_reader() if callable(tick_reader) else None
    ordered_ticks = []
    receipt_ticks = []
    if isinstance(tick_batch, list):
        valid_ticks = [item for item in tick_batch if isinstance(item, dict)
                       and isinstance(item.get("received_at"), datetime)
                       and item["received_at"].tzinfo is not None
                       and isinstance(item.get("price"), (int, float))
                       and not isinstance(item.get("price"), bool)
                       and isfinite(item["price"]) and item["price"] > 0]
        for original in valid_ticks:
            item = dict(original)
            source_at = item.get("exchange_at")
            if source_at is not None:
                try:
                    receipt_at = parse_candle_timestamp(item["received_at"])
                    source_at = parse_candle_timestamp(source_at)
                    if source_at > receipt_at + timedelta(seconds=5):
                        source_at = None
                except (TypeError, ValueError, OverflowError, OSError):
                    source_at = None
            item["exchange_at"] = source_at
            if source_at is None:
                receipt_ticks.append(item)
            else:
                ordered_ticks.append(item)
    quote_recorder = getattr(position_manager, "record_reference_spot_quote", None)
    if callable(quote_recorder):
        for tick in ordered_ticks + receipt_ticks:
            observed_at = tick.get("exchange_at") or tick["received_at"]
            source = tick.get("source") or (
                "dhan_websocket_tick" if tick.get("exchange_at") else "dhan_websocket_receipt"
            )
            quote_recorder(float(tick["price"]), observed_at, source)
    return tick_batch, ordered_ticks, receipt_ticks


def _buffered_spot_event_time(tick):
    from options_candles import parse_candle_timestamp
    try:
        return parse_candle_timestamp(tick.get("exchange_at") or tick["received_at"])
    except (TypeError, ValueError, OverflowError, OSError):
        return parse_candle_timestamp(tick["received_at"])


def _is_fresh_receipt_tick(tick):
    age = (datetime.now(timezone.utc) - tick["received_at"].astimezone(timezone.utc)).total_seconds()
    return 0 <= age <= 5


async def _apply_buffered_spot_ticks_in_event_order(ticks, position_manager, engine=None):
    """Apply buffered checks when candle history is unavailable."""
    for tick in sorted(ticks, key=_buffered_spot_event_time):
        if not position_manager.active_trades:
            continue
        received_at = tick["received_at"]
        source_at = tick.get("exchange_at")
        kwargs = {"event_time": received_at}
        if source_at is not None:
            kwargs["market_event_time"] = source_at
        elif not _is_fresh_receipt_tick(tick):
            kwargs.update(include_option_policy=False, allow_t2_milestone=False)
        await position_manager.update_trades(float(tick["price"]), **kwargs)


def _completed_spot_candles_through(candles, event_at):
    """Limit spot history to source minutes closed by an observation time."""
    from options_candles import parse_candle_timestamp

    completed = []
    for candle in candles or ():
        if not isinstance(candle, dict) or candle.get("complete") is not True:
            continue
        try:
            source_at = parse_candle_timestamp(candle["timestamp"])
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            continue
        if source_at + timedelta(minutes=1) <= event_at:
            completed.append(candle)
    return completed


async def _replay_spot_atr_with_ticks(candles, position_manager, index_ticks):
    """Replay spot runners with candles and both tick timestamp classes."""
    if not _has_open_trades(position_manager):
        return []
    ticks = [(_buffered_spot_event_time(tick), tick) for tick in index_ticks or ()]
    events = []
    for event_at, tick in sorted(ticks, key=lambda item: item[0]):
        if _has_open_spot_atr_trades(position_manager):
            events.extend(await position_manager.update_atr_trailing(
                _completed_spot_candles_through(candles, event_at)))
        tick_kwargs = {"event_time": tick["received_at"], "include_option_policy": False}
        if tick.get("exchange_at") is not None:
            tick_kwargs["market_event_time"] = event_at
        elif not _is_fresh_receipt_tick(tick):
            tick_kwargs["allow_t2_milestone"] = False
        events.extend(await position_manager.update_trades(
            float(tick["price"]), **tick_kwargs))
    if _has_open_spot_atr_trades(position_manager):
        events.extend(await position_manager.update_atr_trailing(candles))
    return events


def _reference_recovery_signature(position_manager, price_fetcher):
    """Identify pending reference-accounting work, including closed-bar updates."""
    from execution.reference_recovery import missing_reference_legs

    watch_candles = getattr(price_fetcher, "watch_candles", None)
    latest_completed_candle = None
    if isinstance(watch_candles, (list, tuple)):
        for row in reversed(watch_candles):
            if isinstance(row, dict) and row.get("complete") is True and row.get("timestamp") is not None:
                latest_completed_candle = str(row["timestamp"])
                break
    signatures = []
    has_incomplete_closed = False
    for trade in getattr(position_manager, "active_trades", ()) or ():
        option = (trade.get("market_context") or {}).get("option_trailing") or {}
        if option.get("accounting_formula_version") != "one_lot_reference_v1":
            continue
        accounting = option.get("accounting") or {}
        legs = accounting.get("legs") or {}
        leg_keys = tuple(sorted(legs))
        if option.get("phase") == "CLOSED" or trade.get("state") in {"CLOSED", "STOPPED_OUT"}:
            missing = missing_reference_legs(option, accounting)
            if (missing or accounting.get("spot_total_points") is None
                    or accounting.get("option_total_points") is None):
                has_incomplete_closed = True
                signatures.append((
                    str(trade.get("id")), leg_keys, "CLOSED_INCOMPLETE",
                    missing, latest_completed_candle,
                ))
                continue
        signatures.append((str(trade.get("id")), leg_keys))
    return tuple(sorted(signatures)), has_incomplete_closed


def _schedule_reference_recovery(position_manager, price_fetcher):
    """Run evidence retrieval independently of time-critical protection."""
    if price_fetcher is None:
        return
    analytics = getattr(position_manager, "analytics", None)
    if getattr(analytics, "_option_backend_configured", False) is not True:
        return
    signature, has_incomplete_closed = _reference_recovery_signature(position_manager, price_fetcher)
    task = getattr(position_manager, "_reference_recovery_task", None)
    recovery_running = task is not None and not task.done()
    if not recovery_running:
        loop = asyncio.get_running_loop()
        now = loop.time()
        last = getattr(position_manager, "_reference_recovery_last", 0.0)
        signature_changed = signature != getattr(position_manager, "_reference_recovery_signature", None)
        if signature_changed and has_incomplete_closed:
            position_manager._reference_recovery_fast_until = now + 65.0
        elif not has_incomplete_closed:
            position_manager._reference_recovery_fast_until = 0.0
        fast_until = getattr(position_manager, "_reference_recovery_fast_until", 0.0)
        cooldown = 5 if (has_incomplete_closed and now < fast_until) else 60
        if signature_changed or now - last >= cooldown:
            from execution.reference_recovery import run_reference_recovery
            position_manager._reference_recovery_signature = signature
            position_manager._reference_recovery_last = now
            position_manager._reference_recovery_task = loop.create_task(
                run_reference_recovery(position_manager, price_fetcher, analytics))
            recovery_running = True
            _schedule_stranded_exit_heal(position_manager)
    if not has_incomplete_closed or not recovery_running:
        _schedule_option_reference_capture(position_manager, price_fetcher, analytics)


def _schedule_stranded_exit_heal(position_manager):
    """Close recorded exits that outlived ambiguity resolution, off the hot path."""
    healer = getattr(position_manager, "heal_stranded_option_exits", None)
    if not callable(healer):
        return
    task = getattr(position_manager, "_stranded_exit_heal_task", None)
    if isinstance(task, asyncio.Task) and not task.done():
        return
    loop = asyncio.get_running_loop()
    if loop.time() - getattr(position_manager, "_stranded_exit_heal_last", 0.0) < 15:
        return
    position_manager._stranded_exit_heal_last = loop.time()

    async def heal():
        try:
            healed = await healer(apply=True)
            if healed:
                logger.warning("Closed stranded reference exits: %s", healed)
        except Exception as exc:
            logger.warning("Stranded reference exit heal failed: %s", exc)

    position_manager._stranded_exit_heal_task = loop.create_task(heal())


def _schedule_quote_flush(position_manager, quote_service):
    """Flush quote writes in one coalesced task, outside protective checks."""
    task = getattr(position_manager, "_quote_flush_task", None)
    if isinstance(task, asyncio.Task) and not task.done():
        position_manager._quote_flush_requested = True
        return task

    async def flush_pending_quotes():
        while True:
            position_manager._quote_flush_requested = False
            try:
                await quote_service.flush(wait_for_throttle=True)
            except Exception as exc:
                logger.warning("Quote persistence flush failed: %s", exc)
            if not position_manager._quote_flush_requested:
                return
            # Updates arriving during a write need a later snapshot.

    position_manager._quote_flush_requested = False
    task = asyncio.create_task(flush_pending_quotes())
    position_manager._quote_flush_task = task
    return task


async def _drain_quote_flush(position_manager, timeout_seconds=5.0):
    """Give pending quote writes one bounded chance to finish during shutdown."""
    task = getattr(position_manager, "_quote_flush_task", None)
    if isinstance(task, asyncio.Task) and not task.done():
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout_seconds)
        except asyncio.TimeoutError:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            logger.warning("Quote persistence shutdown drain timed out")
            return False

    try:
        from quote_service import get_quote_service
        await asyncio.wait_for(
            get_quote_service().flush(force=True), timeout=timeout_seconds
        )
    except asyncio.TimeoutError:
        logger.warning("Final quote persistence flush timed out")
        return False
    except Exception as exc:
        logger.warning("Final quote persistence flush failed: %s", exc)
        return False
    return True


def _schedule_option_reference_capture(position_manager, price_fetcher, analytics=None):
    """Schedule report-only premium capture outside trade protection updates."""
    if (not settings.option_reference_accounting_enabled or price_fetcher is None):
        return
    analytics = analytics or getattr(position_manager, "analytics", None)
    if getattr(analytics, "_option_backend_configured", False) is not True:
        return
    task = getattr(position_manager, "_option_reference_capture_task", None)
    if isinstance(task, asyncio.Task) and not task.done():
        return
    loop = asyncio.get_running_loop()
    last = getattr(position_manager, "_option_reference_capture_last", 0.0)
    if loop.time() - last < 10:
        return
    from execution.option_reference_capture import run_option_reference_capture
    position_manager._option_reference_capture_last = loop.time()
    position_manager._option_reference_capture_task = loop.create_task(
        run_option_reference_capture(position_manager, price_fetcher, analytics))


async def _resolve_reference_ambiguities(position_manager, tick_feed):
    resolver = getattr(position_manager, "resolve_reference_ambiguities_from_feed", None)
    if not iscoroutinefunction(resolver):
        return
    try:
        await resolver(tick_feed)
    except Exception as exc:
        print(f"[-] Reference ambiguity resolution deferred: {exc}")


def _latest_feed_observation(tick_feed):
    """Return a validated fresh observation tuple from a tick feed, or None."""
    from datetime import datetime as real_datetime

    observation_fn = getattr(tick_feed, "get_latest_observation", None)
    observation = observation_fn(max_age_seconds=5) if callable(observation_fn) else None
    if (isinstance(observation, tuple) and len(observation) in {2, 3}
            and isinstance(observation[0], (int, float)) and not isinstance(observation[0], bool)
            and isfinite(observation[0]) and observation[0] > 0
            and isinstance(observation[1], real_datetime) and observation[1].tzinfo is not None):
        market_event_time = (
            observation[2]
            if (len(observation) == 3 and isinstance(observation[2], real_datetime)
                and observation[2].tzinfo is not None)
            else None
        )
        return observation[0], observation[1], market_event_time
    return None


def _tick_feed_is_live(tick_feed, max_age_seconds: float = 15.0) -> bool:
    """Return True when the WebSocket tick feed is active and delivering fresh ticks."""
    if not getattr(tick_feed, "is_active", False):
        return False
    fresh_fn = getattr(tick_feed, "has_fresh_ticks", None)
    if callable(fresh_fn):
        fresh = fresh_fn(max_age_seconds=max_age_seconds)
        if isinstance(fresh, bool):
            return fresh
    return True


def _record_reference_spot_quote(position_manager, price, observed_at, source):
    """Forward a validated live spot observation to PositionManager reference cache."""
    quote_recorder = getattr(position_manager, "record_reference_spot_quote", None)
    if callable(quote_recorder):
        try:
            quote_recorder(price, observed_at, source)
        except Exception:
            pass


async def _sleep_with_tick_exits(total_seconds, tick_feed, position_manager, engine, dispatcher=None, *, respect_close=False, price_fetcher=None):
    """
    Sleeps for `total_seconds` (the REST poll interval), but when the
    WebSocket TickFeed is active, wakes every `tick_exit_check_interval_seconds`
    to run a tick-driven exit check against the feed's latest LTP — SL/T1/T2
    hits are caught between candle closes instead of waiting up to 60s
    (TASK-173, audit item 18). Falls back to a single plain sleep when the
    feed isn't active, identical to the pre-TASK-173 loop. The main session
    opts into clipping each timer delay at close, while protective callbacks finish.
    """
    if not tick_feed.is_active:
        delay = _close_bounded_delay(total_seconds) if respect_close else total_seconds
        if delay > 0 or not respect_close:
            await asyncio.sleep(delay)
        return

    interval = settings.tick_exit_check_interval_seconds
    start_time = monotonic()
    elapsed = 0.0
    while elapsed < total_seconds:
        step = min(interval, total_seconds - elapsed)
        if respect_close:
            step = _close_bounded_delay(step)
            if step <= 0:
                return
        await asyncio.sleep(step)
        try:
            price = tick_feed.get_latest_price()
            option_policy = _has_option_policy_trades(position_manager)
            tick_batch, ordered_ticks, receipt_ticks = _read_buffered_spot_ticks(tick_feed, position_manager)
            buffered_ticks = ordered_ticks + receipt_ticks
            fallback_observation = None if buffered_ticks else _latest_feed_observation(tick_feed)
            if fallback_observation is not None:
                obs_price, obs_received_at, obs_market_at = fallback_observation
                obs_source = "dhan_websocket_tick" if obs_market_at else "dhan_websocket_receipt"
                _record_reference_spot_quote(
                    position_manager, obs_price, obs_market_at or obs_received_at, obs_source
                )
            option_ticks_replayed = False
            has_active_or_pending = (
                _has_open_trades(position_manager)
                or _has_pending_option_execution_routes(position_manager)
            )
            if buffered_ticks and price_fetcher is None and has_active_or_pending:
                try:
                    await _apply_buffered_spot_ticks_in_event_order(buffered_ticks, position_manager, engine)
                except Exception as exc:
                    print(f"[-] Buffered tick exit check failed: {exc}")
            if (price_fetcher is not None
                    and has_active_or_pending
                    and (buffered_ticks or option_policy
                         or _has_pending_option_execution_routes(position_manager))):
                option_ticks_replayed = await _monitor_completed_atr(
                    price_fetcher.watch_candles, position_manager,
                    dispatcher, price_fetcher=price_fetcher, engine=engine,
                    index_ticks=buffered_ticks if buffered_ticks else None,
                    tick_feed=tick_feed,
                )
                if option_policy and buffered_ticks and not option_ticks_replayed:
                    for tick in sorted(buffered_ticks, key=_buffered_spot_event_time):
                        if tick.get("exchange_at") is None and not _is_fresh_receipt_tick(tick):
                            continue
                        kwargs = {"event_time": tick["received_at"], "only_option_policy": True}
                        if tick.get("exchange_at") is not None:
                            kwargs["market_event_time"] = tick["exchange_at"]
                        try:
                            await position_manager.update_trades(float(tick["price"]), **kwargs)
                        except Exception as exc:
                            print(f"[-] Buffered option tick fallback deferred: {exc}")
            if isinstance(tick_batch, list):
                if buffered_ticks:
                    if dispatcher is not None:
                        latest_tick = max(buffered_ticks, key=lambda item: item["received_at"])
                        try:
                            await dispatcher.on_spot(float(latest_tick["price"]))
                        except Exception as exc:
                            print(f"[-] Pending order spot update failed: {exc}")
                    if position_manager.active_trades:
                        _schedule_reference_recovery(position_manager, price_fetcher)
                    await _resolve_reference_ambiguities(position_manager, tick_feed)
                    try:
                        from quote_service import get_quote_service
                        _schedule_quote_flush(position_manager, get_quote_service())
                    except Exception:
                        pass
                    continue
            if fallback_observation is not None:
                price, received_at, market_event_time = fallback_observation
                tick_kwargs = {"event_time": received_at}
                if market_event_time is not None:
                    tick_kwargs["market_event_time"] = market_event_time
            else:
                # Keep legacy stop monitoring, but a stale price cannot mark T2.
                tick_kwargs = {"allow_t2_milestone": False}
            if price is not None and dispatcher is not None:
                try:
                    await dispatcher.on_spot(price)
                except Exception as e:
                    print(f"[-] Pending order spot update failed: {e}")
            if price is not None and tick_kwargs.get("event_time") is not None:
                try:
                    from quote_service import get_quote_service
                    qs = get_quote_service()
                    market_event_time = tick_kwargs.get("market_event_time")
                    qs.record_spot_quote(
                        price,
                        market_event_time or tick_kwargs["event_time"],
                        source="dhan_websocket_tick" if market_event_time else "dhan_websocket_receipt",
                    )
                    _schedule_quote_flush(position_manager, qs)
                except Exception:
                    pass
            if price is not None and _has_open_trades(position_manager):
                try:
                    await position_manager.update_trades(price, **tick_kwargs)
                    _schedule_reference_recovery(position_manager, price_fetcher)
                except Exception as e:
                    print(f"[-] Tick-driven exit check failed: {e}")
            await _resolve_reference_ambiguities(position_manager, tick_feed)
        finally:
            elapsed = max(elapsed + step, monotonic() - start_time)


def _pre_market_sleep_seconds(now: datetime, max_step: float = 30.0) -> float:
    """Sleep up to `max_step` seconds, clamping so wakeup hits 09:15:00 sharp."""
    if not isinstance(now, datetime_module.datetime):
        return float(max_step)
    remaining = (now.replace(hour=9, minute=15, second=0, microsecond=0) - now).total_seconds()
    return min(float(max_step), max(0.0, remaining))


_SAME_MINUTE_RETRY_BACKOFF = (5.0, 10.0, 15.0)


def _aligned_poll_delay(
    now: datetime,
    poll_interval: float,
    *,
    retry_attempt: Optional[int] = None,
    offset_seconds: float = 1.5,
) -> float:
    """Target wall-clock :01.5 past each minute, or bounded same-minute retry when behind."""
    if not isinstance(now, datetime_module.datetime) or float(poll_interval) < 60.0:
        return float(poll_interval)
    minute_start = now.replace(second=0, microsecond=0)
    next_boundary = minute_start + timedelta(minutes=1, seconds=offset_seconds)
    until_next = max(0.5, (next_boundary - now).total_seconds())
    if retry_attempt is not None and now.time() >= time(9, 16):
        current_target = minute_start + timedelta(seconds=offset_seconds)
        if now < current_target:
            return max(0.1, (current_target - now).total_seconds())
        attempt_idx = int(retry_attempt)
        if 0 <= attempt_idx < len(_SAME_MINUTE_RETRY_BACKOFF):
            return min(_SAME_MINUTE_RETRY_BACKOFF[attempt_idx], until_next)
    return until_next


def _cycle_poll_sleep(
    now: datetime,
    cycle_start_mono: float,
    poll_interval: float,
    retry_attempt: int,
    *,
    retrying: bool,
) -> tuple[float, int]:
    """Compute wall-clock sleep delay using elapsed monotonic time since cycle start."""
    if not isinstance(now, datetime_module.datetime):
        return float(poll_interval), retry_attempt
    now_after = now + timedelta(seconds=max(0.0, monotonic() - cycle_start_mono))
    active_retry = retrying and now_after.time() >= time(9, 16)
    delay = _aligned_poll_delay(
        now_after,
        poll_interval,
        retry_attempt=retry_attempt if active_retry else None,
    )
    next_retry = retry_attempt + 1 if (active_retry and int(retry_attempt) < len(_SAME_MINUTE_RETRY_BACKOFF)) else 0
    return delay, next_retry


def _session_now():
    return datetime.now(IST)


def _close_bounded_delay(requested_seconds):
    now = _session_now()
    close = now.replace(hour=15, minute=40, second=0, microsecond=0)
    return max(0.0, min(requested_seconds, (close - now).total_seconds()))


async def _ensure_performance_reports_sent(
    supabase,
    now,
    report_sent: dict[str, bool],
    *,
    client_lock=None,
) -> None:
    """Ensure weekly and monthly digests are delivered once per period."""
    kwargs = {"client_lock": client_lock} if client_lock is not None else {}
    if now.weekday() == 4 and not report_sent["weekly"]:
        report_sent["weekly"] = await send_performance_report(supabase, now, "weekly", **kwargs)
    if is_last_trading_day_of_month(now.date()) and not report_sent["monthly"]:
        report_sent["monthly"] = await send_performance_report(supabase, now, "monthly", **kwargs)


async def _run_in_session_report_scheduler(
    supabase,
    report_sent: dict[str, bool],
    *,
    client_lock=None,
) -> None:
    """
    Dedicated in-session background task for weekly & monthly performance reports.
    Runs concurrently while the Fly machine is activated by the 09:07–15:40 cron job.
    Guarantees trigger at 15:38:00 IST without being blocked by candle fetching or poll sleeps.
    """
    try:
        now = _session_now()
        target = now.replace(hour=15, minute=38, second=0, microsecond=0)
        delay = (target - now).total_seconds()
        if delay > 0:
            await asyncio.sleep(delay)

        active_now = _session_now()
        if time(15, 38) <= active_now.time() < time(15, 40):
            await _ensure_performance_reports_sent(supabase, active_now, report_sent, client_lock=client_lock)
            # If report failed due to transient error, retry once after 5s before session close
            needs_weekly = active_now.weekday() == 4 and not report_sent.get("weekly", False)
            needs_monthly = is_last_trading_day_of_month(active_now.date()) and not report_sent.get("monthly", False)
            if needs_weekly or needs_monthly:
                await asyncio.sleep(5.0)
                retry_now = _session_now()
                if time(15, 38) <= retry_now.time() < time(15, 40):
                    await _ensure_performance_reports_sent(
                        supabase,
                        retry_now,
                        report_sent,
                        client_lock=client_lock,
                    )
    except asyncio.CancelledError:
        pass
    except Exception as exc:
        logger.warning("In-session report scheduler encountered error: %s", exc)


def _mark_signal_session_closed(signal):
    signal.bracket = None
    signal.suggested_lots = 0
    signal.options_sizing_status = "SESSION_CLOSED"
    signal.trade_binding_status = "SESSION_CLOSED"
    signal.market_context["session_status"] = "SESSION_CLOSED"
    signal.market_context["analysis_only"] = True
    signal.market_context["options_sizing"] = {
        "status": "SESSION_CLOSED", "final_lots": 0,
        "rejection_reason": "SESSION_CLOSED",
    }
    reason = "Session closed: completed bar is analysis only; no trade entry."
    if reason not in signal.reasons:
        signal.reasons.append(reason)


async def _record_selected_option_quote(position_manager, price_fetcher, quote_service, nearest_expiry, full_chain,
                                        *, observed_at=None, dispatcher=None):
    """Record a matching quote; report deferral or selection changes for retry."""
    from quote_service import are_option_contracts_equal, match_option_quote_from_chain

    selected_contract = position_manager.get_selected_option_contract()
    quote_service.reconcile_selected_contract(selected_contract)
    if not isinstance(selected_contract, dict) or not selected_contract.get("expiry"):
        return

    if selected_contract["expiry"] == nearest_expiry:
        observation = match_option_quote_from_chain(
            selected_contract, full_chain, timestamp=observed_at or datetime_module.datetime.now(timezone.utc)
        )
        source = "dhan_option_chain"
    else:
        # The strategy chain is NIFTY NSE_FNO; query this pinned security ID directly
        # so an alternate expiry cannot mutate OI baselines or supply a wrong premium.
        quote_contract = {**selected_contract, "exchange_segment": "NSE_FNO"}
        try:
            observation = await price_fetcher.fetch_option_observation(quote_contract)
        except ReferencePriceDeferred as exc:
            logger.debug("Selected option quote deferred: %s", exc)
            return ("deferred", selected_contract)
        except Exception as exc:
            logger.warning("Selected option quote fetch failed: %s", exc)
            return
        current_contract = position_manager.get_selected_option_contract()
        if not are_option_contracts_equal(selected_contract, current_contract):
            quote_service.reconcile_selected_contract(current_contract)
            return ("selection_changed", current_contract)
        source = (observation or {}).get("source") or "dhan_last_trade"

    if observation is not None:
        quote_service.record_option_quote(
            selected_contract, observation["price"], observation["observed_at"], source=source
        )
        execution_observation = {
            **observation,
            "contract": {**selected_contract,
                         "exchange_segment": selected_contract.get("exchange_segment") or "NSE_FNO"},
            "received_at": observation.get("received_at") or datetime_module.datetime.now(
                timezone.utc).isoformat(),
            "source": source,
        }
        observe = getattr(dispatcher, "on_option_observations", None)
        if callable(observe):
            await observe([execution_observation], as_of=datetime_module.datetime.now(timezone.utc))


def _schedule_selected_option_quote(position_manager, price_fetcher, quote_service, expiry, chain, *, dispatcher=None):
    """Coalesce dashboard quote requests without delaying trade monitoring."""
    position_manager._selected_option_quote_pending = (
        price_fetcher, quote_service, expiry, chain, datetime_module.datetime.now(timezone.utc), dispatcher
    )
    task = getattr(position_manager, "_selected_option_quote_task", None)
    if isinstance(task, asyncio.Task) and not task.done():
        return task

    async def capture_latest():
        while position_manager._selected_option_quote_pending is not None:
            fetcher, service, current_expiry, current_chain, observed_at, current_dispatcher = (
                position_manager._selected_option_quote_pending)
            position_manager._selected_option_quote_pending = None
            try:
                result = await _record_selected_option_quote(
                    position_manager, fetcher, service, current_expiry, current_chain,
                    observed_at=observed_at, dispatcher=current_dispatcher,
                )
                _schedule_quote_flush(position_manager, service)
                if result is not None and position_manager._selected_option_quote_pending is None:
                    status, previous_contract = result
                    if status == "deferred":
                        await _quote_retry_sleep(1.1)
                    if position_manager._selected_option_quote_pending is None:
                        from quote_service import are_option_contracts_equal, validate_option_contract
                        current = position_manager.get_selected_option_contract()
                        if status == "deferred" and are_option_contracts_equal(previous_contract, current):
                            position_manager._selected_option_quote_pending = (
                                fetcher, service, current_expiry, current_chain, observed_at, current_dispatcher
                            )
                        else:
                            service.reconcile_selected_contract(current)
                            _schedule_quote_flush(position_manager, service)
                            if validate_option_contract(current) is not None:
                                position_manager._selected_option_quote_pending = (
                                    fetcher, service, None, None,
                                    datetime_module.datetime.now(timezone.utc), current_dispatcher
                                )
            except Exception as exc:
                logger.warning("Selected option quote capture failed: %s", exc)

    task = asyncio.create_task(capture_latest())
    position_manager._selected_option_quote_task = task
    return task


async def _drain_selected_option_quote(position_manager, timeout_seconds=5.0):
    """Allow an outstanding dashboard quote to finish before persistence drains."""
    task = getattr(position_manager, "_selected_option_quote_task", None)
    if not isinstance(task, asyncio.Task) or task.done():
        return True
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=timeout_seconds)
        return True
    except asyncio.TimeoutError:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        logger.warning("Selected option quote shutdown drain timed out")
        return False


async def _monitor_rest_without_candle(
    price_fetcher, oi_fetcher, position_manager, engine, dispatcher,
    *, run_atr_monitor: bool = True, tick_feed=None,
):
    """Keep exits and pending orders live without replaying a detector candle."""
    if run_atr_monitor and (
        _has_option_policy_trades(position_manager)
        or _has_pending_option_execution_routes(position_manager)
    ):
        await _monitor_completed_atr(price_fetcher.watch_candles, position_manager,
                                     dispatcher, price_fetcher=price_fetcher, engine=engine,
                                     tick_feed=tick_feed)
    spot = await price_fetcher.fetch_latest_spot()
    rest_observed_at = datetime_module.datetime.now(timezone.utc)
    _record_reference_spot_quote(position_manager, spot, rest_observed_at, "dhan_rest_ltp")
    try:
        from quote_service import get_quote_service
        qs = get_quote_service()
        qs.record_spot_quote(spot, rest_observed_at, source="dhan_rest_ltp")
        _schedule_quote_flush(position_manager, qs)
    except Exception:
        pass
    # Risk checks must survive an independent option-chain outage.
    try:
        await position_manager.update_trades(spot)
        _schedule_reference_recovery(position_manager, price_fetcher)
    except Exception as exc:
        logger.warning("REST exit check failed: %s", exc)
    await dispatcher.on_spot(spot)
    if _session_now().time() >= time(15, 40):
        return
    if oi_fetcher is None:
        try:
            from quote_service import get_quote_service
            qs = get_quote_service()
            _schedule_selected_option_quote(
                position_manager, price_fetcher, qs, None, None, dispatcher=dispatcher
            )
        except Exception:
            pass
        return
    expiry = None
    full_chain = None
    try:
        expiry = await oi_fetcher.get_nearest_expiry()
        _, full_chain = await oi_fetcher.fetch_chain(spot, expiry=expiry)
    except Exception:
        # A selected contract can still be quoted by pinned security ID if the
        # strategy's nearest-expiry chain is unavailable.
        try:
            from quote_service import get_quote_service
            qs = get_quote_service()
            _schedule_selected_option_quote(
                position_manager, price_fetcher, qs, None, None, dispatcher=dispatcher
            )
        except Exception:
            pass
        raise
    try:
        from quote_service import get_quote_service
        qs = get_quote_service()
        _schedule_selected_option_quote(position_manager, price_fetcher, qs, expiry, full_chain,
                                        dispatcher=dispatcher)
    except Exception:
        pass
    if _session_now().time() < time(15, 40):
        await dispatcher.on_snapshot(full_chain, spot)


async def _retry_option_lifecycle_outbox(position_manager):
    """Deliver durable terminal events even without active trades or market I/O."""
    retry = getattr(position_manager, "retry_option_lifecycle_writes", None)
    if not iscoroutinefunction(retry):
        return
    try:
        await retry(defer_for_protection=True)
    except Exception as exc:
        logger.warning("Option lifecycle outbox retry failed: %s", exc)


async def _retry_reference_entries(position_manager):
    """Registration outages must not suppress market monitoring or entry alerts."""
    try:
        await position_manager.retry_reference_registrations()
    except Exception as exc:
        logger.warning("Reference registration retry failed: %s", exc)


async def _monitor_completed_atr(candles, position_manager, dispatcher, *, price_fetcher=None, current_time=None,
                                engine=None, index_ticks=None, tick_feed=None):
    """Run independent protection paths, including polls with no new index bar.

    Option history is contract-pinned and independent of chain availability.
    PositionManager owns source-time ordering across index and premium candles.
    """
    candle_recorder = getattr(position_manager, "record_reference_spot_candles", None)
    if callable(candle_recorder):
        candle_recorder(candles)
    option_ticks_replayed = False
    option_stop_events = []
    option_quotes = []
    if price_fetcher is not None:
        contracts = {}
        quote_contracts = {}
        pending_execution_sids = set()
        pending_route_trades = list(getattr(position_manager, "_option_execution_route_trades", []))
        seen_trades = set()
        for trade in [*position_manager.active_trades, *pending_route_trades]:
            if id(trade) in seen_trades:
                continue
            seen_trades.add(id(trade))
            context = trade.get("market_context") or {}
            option = context.get("option_trailing") or {}
            if not isinstance(option, dict):
                continue
            if option.get("policy_version") not in {"option_atr_v1", "option_premium_protection_v2"}:
                continue
            execution = context.get("execution") or {}
            if not isinstance(execution, dict):
                execution = {}
            pending_execution = (option.get("execution_route_pending") is True
                                 or (execution.get("mode") == "PAPER"
                                     and execution.get("status") == "EXIT_PENDING"))
            terminal = trade.get("state") in {"CLOSED", "STOPPED_OUT"}
            if terminal and not pending_execution:
                continue
            contract = option.get("contract") or {}
            security_id = str(contract.get("security_id") or "")
            if security_id:
                if option.get("policy_version") == "option_premium_protection_v2":
                    quote_contracts[security_id] = contract
                    if pending_execution:
                        pending_execution_sids.add(security_id)
                needs_atr_history = (not terminal and (option.get("policy_version") == "option_atr_v1"
                                     or (option.get("policy_version") == "option_premium_protection_v2"
                                         and option.get("atr_enabled") is True)))
                if not needs_atr_history:
                    continue
                history_from = option.get("indicator_history_from")
                existing_from = (contracts.get(security_id) or {}).get("history_from")
                if existing_from and (not history_from or existing_from < history_from):
                    history_from = existing_from
                contracts[security_id] = {**contract, "history_from": history_from}
        sync_subs = getattr(tick_feed, "sync_option_subscriptions", None)
        if callable(sync_subs):
            sync_subs(quote_contracts)
        if contracts or quote_contracts or index_ticks is not None:
            try:
                option_quotes = []
                quote_freshness_at = None
                if quote_contracts:
                    ws_quotes = []
                    skip_rest_ws_ids = set()
                    valid_ws_ids = set()
                    ws_fresh_max_age = (
                        3.0 if (len(quote_contracts) > 1 or pending_execution_sids) else 5.0
                    )
                    if tick_feed is not None and getattr(tick_feed, "is_active", False):
                        drain_ws = getattr(tick_feed, "get_option_observations_since", None)
                        if callable(drain_ws):
                            ws_quotes = drain_ws(quote_contracts, as_of=current_time) or []
                        ws_ids = {
                            str((q.get("contract") or {}).get("security_id"))
                            for q in ws_quotes if isinstance(q, dict)
                        }
                        observed_at = current_time or datetime.now(IST)
                        fresh_ws = getattr(tick_feed, "has_fresh_option_ticks", None)
                        if callable(fresh_ws):
                            for sid in quote_contracts:
                                try:
                                    is_skip_fresh = bool(fresh_ws(sid, max_age_seconds=ws_fresh_max_age, as_of=observed_at))
                                    is_valid_fresh = bool(fresh_ws(sid, max_age_seconds=5.0, as_of=observed_at))
                                except TypeError:
                                    is_skip_fresh = bool(fresh_ws(sid, max_age_seconds=ws_fresh_max_age))
                                    is_valid_fresh = bool(fresh_ws(sid, max_age_seconds=5.0))
                                if is_skip_fresh:
                                    skip_rest_ws_ids.add(sid)
                                if is_valid_fresh:
                                    valid_ws_ids.add(sid)
                            valid_ws_ids.update(ws_ids)
                        else:
                            skip_rest_ws_ids = set(ws_ids)
                            valid_ws_ids = set(ws_ids)
                    else:
                        observed_at = current_time or datetime.now(IST)

                    rest_contracts = {
                        sid: contract for sid, contract in quote_contracts.items()
                        if sid in pending_execution_sids or sid not in skip_rest_ws_ids
                    }
                    rest_quotes = []
                    if rest_contracts:
                        quote_fetch = getattr(price_fetcher, "fetch_option_observations", None)
                        if callable(quote_fetch):
                            try:
                                rest_quotes = await quote_fetch(list(rest_contracts.values())) or []
                            except Exception as exc:
                                logger.error("Pinned option stop quotes unavailable: %s", exc)
                            rest_ids = {
                                str((q.get("contract") or {}).get("security_id"))
                                for q in rest_quotes if isinstance(q, dict)
                            }
                            missing_quotes = {
                                sid: contract for sid, contract in quote_contracts.items()
                                if sid not in valid_ws_ids and sid not in rest_ids
                            }
                            if missing_quotes:
                                marker = getattr(position_manager, "mark_option_quote_unavailable", None)
                                if callable(marker):
                                    await marker(missing_quotes, "No fresh quote for the pinned contract", observed_at)
                        else:
                            missing_quotes = {
                                sid: contract for sid, contract in quote_contracts.items()
                                if sid not in valid_ws_ids
                            }
                            if missing_quotes:
                                marker = getattr(position_manager, "mark_option_quote_unavailable", None)
                                if callable(marker):
                                    await marker(missing_quotes, "Quote provider has no pinned-contract batch API", observed_at)
                    option_quotes = [*ws_quotes, *rest_quotes]
                    quote_freshness_at = (current_time or datetime.now(IST)) if rest_quotes else observed_at
                    pm_option_quotes = (
                        [({**q, "freshness_at": observed_at.isoformat()} if isinstance(q, dict) else q) for q in ws_quotes]
                        + rest_quotes
                        if (ws_quotes and rest_quotes)
                        else option_quotes
                    )
                else:
                    observed_at = current_time or datetime.now(IST)
                    pm_option_quotes = option_quotes
                histories = {}
                for security_id, contract in contracts.items():
                    try:
                        histories[security_id] = await price_fetcher.fetch_option_candles(
                            contract, observed_at=observed_at)
                    except Exception as exc:
                        histories[security_id] = []
                        logger.warning("Pinned option history unavailable for %s: %s", security_id, exc)
                replayed_at = current_time or datetime.now(IST)
                events = await position_manager.update_option_market_events(
                    candles, histories, current_time=replayed_at, index_ticks=index_ticks,
                    option_quotes=pm_option_quotes, quote_freshness_at=quote_freshness_at or replayed_at)
                option_stop_events.extend(events)
                option_ticks_replayed = index_ticks is not None
            except Exception as exc:
                logger.warning("Option lifecycle monitoring failed: %s", exc)
    if dispatcher is not None:
        on_option_stop = getattr(dispatcher, "on_option_stop", None)
        if callable(on_option_stop):
            routes = list(option_stop_events)
            seen_routes = {(str(trade_id), reason) for trade_id, reason in routes}
            route_trades = [
                *position_manager.active_trades,
                *getattr(position_manager, "_option_execution_route_trades", []),
            ]
            for trade in route_trades:
                context = trade.get("market_context") or {}
                option = context.get("option_trailing") or {}
                execution = context.get("execution") or {}
                if not isinstance(execution, dict):
                    execution = {}
                if option.get("execution_route_pending"):
                    reason = option.get("execution_route_reason")
                    key = (str(trade.get("id")), reason)
                    if reason and key not in seen_routes:
                        routes.append((trade.get("id"), reason))
                        seen_routes.add(key)
                elif (option.get("policy_version") == "option_premium_protection_v2"
                      and execution.get("mode") == "PAPER"
                      and execution.get("status") == "EXIT_PENDING"):
                    reason = execution.get("exit_reason")
                    key = (str(trade.get("id")), reason)
                    if reason and key not in seen_routes:
                        routes.append((trade.get("id"), reason))
                        seen_routes.add(key)
            trades_by_id = {str(trade.get("id")): trade for trade in route_trades}
            for trade_id, reason in routes:
                trade = trades_by_id.get(str(trade_id))
                option = ((trade or {}).get("market_context") or {}).get("option_trailing") or {}
                route_trigger = option.get("execution_route_trigger")
                if route_trigger is not None and not isinstance(route_trigger, dict):
                    logger.error("Invalid option execution route trigger for trade %s", trade_id)
                    continue
                exit_state = (route_trigger or option.get("exit")
                              or (option.get("ambiguous_index_touch") or {}).get("protective_option_exit")
                              or (option.get("ambiguous_premium_bar") or {}).get("protective_option_exit")
                              or (option.get("ambiguous_premium_quote") or {}).get("protective_option_exit")
                              or option.get("deferred_option_exit")
                              or {})
                stop_domain = exit_state.get("stop_domain")
                index_stop = (stop_domain == "SPOT_INDEX"
                              and ((reason == "STOPPED_OUT_AT_BE" and (
                                  option.get("highest_milestone") == 1 or option.get("execution_route_trigger") is not None))
                                   or (reason == "SL_HIT" and option.get("highest_milestone") == 0)))
                route_pending = (option.get("execution_route_pending")
                                 and option.get("execution_route_reason") == reason)
                execution_stop = stop_domain == "OPTION_PREMIUM" or index_stop
                if (option.get("policy_version") != "option_premium_protection_v2"
                        or not execution_stop
                        or (exit_state.get("reason") != reason and not route_pending)):
                    continue
                try:
                    routed = await on_option_stop(trade, reason)
                    if routed is True and route_pending:
                        acknowledge = getattr(position_manager, "acknowledge_option_execution_route", None)
                        if callable(acknowledge):
                            await acknowledge(trade_id, reason)
                except Exception:
                    logger.exception("Option stop execution routing failed for trade %s; retry retained", trade_id)
        on_option_observations = getattr(dispatcher, "on_option_observations", None)
        if option_quotes and callable(on_option_observations):
            try:
                await on_option_observations(
                    option_quotes, as_of=current_time or datetime.now(timezone.utc))
            except Exception:
                logger.exception("Pinned option quote execution observation failed; pending exits retained")
    try:
        if index_ticks is None:
            await position_manager.update_atr_trailing(candles)
        else:
            await _replay_spot_atr_with_ticks(candles, position_manager, index_ticks)
    except Exception as exc:
        logger.warning("Completed ATR monitoring failed: %s", exc)
    if dispatcher is not None:
        try:
            await dispatcher.on_candles(candles)
        except Exception as exc:
            logger.warning("Completed ATR monitoring failed: %s", exc)
    _schedule_reference_recovery(position_manager, price_fetcher)
    return option_ticks_replayed


async def _fetch_candle_with_protection(price_fetcher, position_manager, dispatcher, *, finalizing=False,
                                        engine=None, tick_feed=None):
    """Index provider failure must not suppress an independent premium stop."""
    candle = None
    try:
        request = price_fetcher.fetch_latest_candle(auto_ack=False)
        timeout = 10 if finalizing else 20
        try:
            candle = await asyncio.wait_for(request, timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning("Price fetcher candle request timed out after %ds", timeout)
            candle = None
        return candle
    finally:
        if candle is not None:
            try:
                from quote_service import get_quote_service
                qs = get_quote_service()
                qs.record_spot_quote(candle.close, candle.timestamp, source="completed_candle")
                _schedule_quote_flush(position_manager, qs)
            except Exception:
                pass
        if (candle is not None or _has_option_policy_trades(position_manager)
                or _has_pending_option_execution_routes(position_manager)):
            buffered_ticks = []
            has_active_or_pending = (
                _has_open_trades(position_manager)
                or _has_pending_option_execution_routes(position_manager)
            )
            if tick_feed is not None and (has_active_or_pending or getattr(dispatcher, "_signals", None)):
                _, ordered_ticks, receipt_ticks = _read_buffered_spot_ticks(tick_feed, position_manager)
                buffered_ticks = ordered_ticks + receipt_ticks
            option_policy = _has_option_policy_trades(position_manager)
            option_ticks_replayed = await _monitor_completed_atr(
                price_fetcher.watch_candles, position_manager, dispatcher,
                price_fetcher=price_fetcher, engine=engine,
                index_ticks=buffered_ticks if (buffered_ticks and has_active_or_pending) else None,
                tick_feed=tick_feed,
            )
            if option_policy and buffered_ticks and not option_ticks_replayed:
                for tick in sorted(buffered_ticks, key=_buffered_spot_event_time):
                    if tick.get("exchange_at") is None and not _is_fresh_receipt_tick(tick):
                        continue
                    try:
                        kwargs = {"event_time": tick["received_at"], "only_option_policy": True}
                        if tick.get("exchange_at") is not None:
                            kwargs["market_event_time"] = tick["exchange_at"]
                        await position_manager.update_trades(
                            float(tick["price"]), **kwargs)
                    except Exception as exc:
                        logger.warning("Option tick replay deferred: %s", exc)
            if buffered_ticks and dispatcher is not None:
                latest_tick = max(buffered_ticks, key=lambda item: item["received_at"])
                try:
                    await dispatcher.on_spot(float(latest_tick["price"]))
                except Exception as exc:
                    logger.warning("Pending order spot update failed: %s", exc)


async def _record_ml_snapshot(ml_collector, signal, wait_for_completion: bool = False, **snapshot_fields):
    """Persist signal snapshots before exits can label them.

    Ordinary feature snapshots remain fire-and-forget so the polling loop does
    not acquire a database round trip on every cycle. Final or close-of-session
    snapshots await persistence to avoid cancellation during loop shutdown.
    """
    try:
        if wait_for_completion:
            snapshot_fields["wait_for_completion"] = True
        insert_coro = ml_collector.snapshot(signal=signal, **snapshot_fields)
        if insert_coro is not None:
            if signal is not None or wait_for_completion:
                await insert_coro
            else:
                asyncio.ensure_future(insert_coro)
    except Exception as e:
        print(f"[-] _record_ml_snapshot failed: {e}")


async def _deliver_signal_alert(signal, spot, persisted, entry_filter, candle, *, outbox=None):
    """Confirm final Discord delivery before resolving a delivered OI watch."""
    delivered = False
    reason = "Signal persistence failed; trade entry was aborted"
    if persisted:
        episode_id = entry_filter.watch_episode_id if signal.setup_type.value == "OI_WALL_REJECTION" else None
        if outbox is not None and episode_id is not None:
            # Persist CONSUME before publishing the confirmed alert. This waits
            # only for application writes, never Jev inference or delivery.
            await dispatch_oi_wall_watch_alerts(entry_filter, spot, outbox=outbox)
            # ponytail: five-second fence ceiling keeps trade alerts available
            # during database failures; ordering is degraded if writes remain.
            try:
                fenced = await outbox.flush(5.0)
            except Exception:
                fenced = False
            if not fenced:
                logger.warning("OI watch terminal persistence fence failed; confirmed alert ordering degraded")
            try:
                settled = await outbox.wait_for_delivery(episode_id, timeout=6.0)
            except Exception:
                settled = False
            if not settled:
                logger.warning("OI watch delivery ordering barrier failed; confirmed alert ordering degraded")
        reason = "Final signal Discord delivery failed; a trade may already be tracked"
        try:
            delivered = await send_discord(signal, spot)
        except Exception as alert_err:
            print(f"[-] Discord alert failed: {alert_err}")
    if signal.setup_type.value == "OI_WALL_REJECTION":
        context = signal.oi_wall_context or {}
        wall_key = context.get("wall_key")
        if wall_key:
            episode_id = entry_filter.watch_episode_id
            entry_filter.acknowledge_signal_alert(wall_key, delivered, candle, reason)
            await dispatch_oi_wall_watch_alerts(entry_filter, spot, outbox=outbox)
            if outbox is not None and episode_id is not None:
                # Do not return with a healthy writer still holding the final
                # outcome. This waits only for persistence, never Jev inference.
                try:
                    final_persisted = await outbox.flush(5.0)
                except Exception:
                    final_persisted = False
                if not final_persisted:
                    logger.warning("OI watch final lifecycle persistence failed; restart recovery may lack the signal delivery outcome")


async def run(shutdown_started=None):
    """
    Main entry point for the ARES Trading System.
    """
    # ── Step 0: Fetch Dhan credentials from Supabase ──
    load_dhan_credentials_from_supabase()

    # ── Step 1: Detect expiry day and apply config profile ──
    try:
        is_expiry = await is_expiry_day_from_api()
    except Exception:
        is_expiry = is_expiry_day_simple()

    if is_expiry:
        profile_name = "EXPIRY"
        settings.apply_profile(EXPIRY_CONFIG)
        print(f"{Y}{B}[ARES] 📅 EXPIRY DAY detected — applying aggressive config profile.{RESET}")
    else:
        profile_name = "NON-EXPIRY"
        settings.apply_profile(NON_EXPIRY_CONFIG)
        print(f"{G}{B}[ARES] 📅 Non-expiry day — applying standard config profile.{RESET}")

    engine = AresEngine()
    price_fetcher = PriceFetcher()
    oi_fetcher = OIFetcher()
    expansion = ExpansionPublisher()
    market_context = MarketContextPublisher()
    market_outlook = MarketOutlookPublisher()
    level_fetcher = LevelFetcher()
    storage = Storage()
    position_manager = PositionManager(candle_source=price_fetcher)
    try:
        from quote_service import get_quote_service
        qs = get_quote_service()
        selected_contract = position_manager.get_selected_option_contract()
        if qs.reconcile_selected_contract(selected_contract):
            await qs.flush(force=True)
    except Exception:
        pass
    try:
        # A recorded stop is authoritative even when broker execution was never
        # attempted (0 lots / reference-only). Repair before the first poll.
        healed = await position_manager.heal_stranded_option_exits(apply=True)
        if healed:
            logger.warning("Closed stranded reference exits at startup: %s", healed)
    except Exception as exc:
        logger.warning("Startup stranded reference exit heal failed: %s", exc)
    await _retry_option_lifecycle_outbox(position_manager)
    # Explicit paper execution: no broker account is activated by deployment.
    order_dispatcher = SignalDispatcher(OrderManager(), position_manager)
    ml_collector = MLCollector(settings.supabase_url, settings.supabase_key)
    tick_feed = TickFeed()
    
    ml_predictor = SignalPredictor()
    try:
        ml_predictor.load_model()
    except Exception:
        ml_predictor = None

    try:
        prediction_logger = PredictionLogger()
    except Exception as pl_err:
        print(f"{Y}[!] PredictionLogger: inactive ({pl_err}){RESET}")
        prediction_logger = None

    # Make this dynamic via Yahoo Finance Oracle
    previous_day_verified = True
    try:
        pdh, pdl, pdc = await price_fetcher.fetch_previous_day_context()
        if pdc is None:
            print(f"{Y}[!] Previous-day close unavailable; Gated Trend Expansion will retry on the first live candle.{RESET}")
    except Exception as e:
        print(f"{Y}[-] WARNING: Dynamic PDH/PDL fetch failed ({e}). Using last known safe defaults.{RESET}")
        pdh, pdl = 24100.0, 23900.0
        pdc = None
        previous_day_verified = False
    pdc_retry_attempted = pdc is not None
        
    level_fetcher.set_previous_day_levels(high=pdh, low=pdl)
    
    # Initialize ML Data Collection Logger
    ml_table_ok = ml_collector.check_table_exists()
    
    print_banner(pdh, pdl, profile_name, ml_active=ml_table_ok)

    if ml_table_ok:
        print(f"{G}[+] ML Data Collection Logger: {B}ACTIVE{RESET} (recording 50+ features per cycle)")
    else:
        print(f"{Y}[!] ML Data Collection Logger: table 'ml_collection' not found{RESET}")
        print(f"{Y}    Run ml_signal/schema.sql in Supabase SQL Editor to enable.{RESET}")

    import threading

    # Start WebSocket exit monitoring before optional startup DB reads so open
    # positions are protected immediately across mid-session restarts.
    volume_seed_task = None
    volume_seed_stop = threading.Event()
    watch_outbox = None
    last_watch_candle = None
    session_activity_date = None
    report_sent = {"weekly": False, "monthly": False}
    report_scheduler_task = None
    try:
        predictor_name = ml_predictor.model_filename if ml_predictor else "v1.joblib"
        if ml_predictor:
            print(f"{G}[+] ML Predictor     : {B}ACTIVE{RESET} ({predictor_name})")
        else:
            print(f"{Y}[!] ML Predictor     : inactive (model not found){RESET}")

        # WebSocket tick feed for exit monitoring (TASK-173, audit item 18).
        # Best-effort: on failure the loop just falls back to REST-only 60s
        # exit checks, exactly as before this feature existed.
        if tick_feed.start():
            print(f"{G}[+] Tick Feed       : {B}ACTIVE{RESET} (WebSocket exit checks every {settings.tick_exit_check_interval_seconds:.0f}s)")
        else:
            print(f"{Y}[!] Tick Feed       : unavailable — falling back to REST-only exit monitoring{RESET}")

        # Seed strict 10m cooldown across mid-session restarts (TASK-20270101).
        # Pass `as_of=session_now` so a future-dated row cannot hide a valid active cooldown;
        # keep it single-attempt and interruptible so startup stays responsive.
        session_now = _session_now()
        session_today = session_now.date()
        try:
            from datetime import datetime as _dt_cls
            latest_sig_ts = await asyncio.to_thread(
                storage.fetch_latest_signal_timestamp,
                session_today,
                as_of=session_now,
                max_attempts=1,
                stop_event=volume_seed_stop,
            )
            if isinstance(latest_sig_ts, _dt_cls):
                restored_ts = normalize_ist_timestamp(latest_sig_ts).replace(second=0, microsecond=0)
                if restored_ts <= normalize_ist_timestamp(session_now):
                    engine.last_signal_time = restored_ts
                    print(f"{G}[+] Cooldown State  : {B}restored{RESET} (last signal {restored_ts.strftime('%H:%M IST')})")
                else:
                    print(f"{Y}[!] Cooldown State  : ignored future signal timestamp {restored_ts.isoformat()}{RESET}")
        except Exception as cd_err:
            if not volume_seed_stop.is_set():
                print(f"{Y}[!] Cooldown State  : restore unavailable ({cd_err}) — failing open{RESET}")

        # Load thin-liquidity baseline in the background so slow Supabase pagination
        # never delays WebSocket/REST exit monitoring on a mid-session restart; the
        # gate fails open until seeding finishes, and seed_history() preserves live bars.
        if (
            ml_table_ok
            and getattr(settings, "thin_liquidity_gate_enabled", True)
            and hasattr(engine, "thin_liquidity_tracker")
        ):
            async def _seed_volume_baseline():
                try:
                    recent_volume_rows = await asyncio.to_thread(
                        storage.fetch_recent_volume_history,
                        settings.thin_liquidity_baseline_days,
                        current_date=session_today,
                        stop_event=volume_seed_stop,
                    )
                    if volume_seed_stop.is_set():
                        return
                    if isinstance(recent_volume_rows, list):
                        seeded = engine.thin_liquidity_tracker.seed_history(
                            recent_volume_rows,
                            current_date=session_today,
                        )
                        print(
                            f"{G}[+] Volume Baseline : {B}{engine.thin_liquidity_tracker.baseline_day_count}d loaded{RESET} "
                            f"({seeded} bars seeded; rv10<{settings.thin_liquidity_min_session_rel_vol:.2f}x "
                            f"AND rv30m<{settings.thin_liquidity_min_recent_rel_vol:.2f}x)"
                        )
                except Exception as vol_err:
                    if not volume_seed_stop.is_set():
                        print(f"{Y}[!] Volume Baseline : unavailable ({vol_err}) — thin-liquidity gate failing open{RESET}")

            volume_seed_task = asyncio.create_task(_seed_volume_baseline())

        await send_startup_alert(
            pdh, pdl, profile_name,
            ml_active=ml_table_ok,
            predictor_active=ml_predictor is not None,
            predictor_model_name=predictor_name,
        )

        watch_outbox = await initialize_oi_watch_outbox()
        prev_iv = None
        prev_iv_strike = None
        prev_iv_session_date = None
        last_vwap_reset_date = None
        waiting_printed = False
        buffers_full_printed = False
        last_error_msg = None
        last_heartbeat_time = None
        candle_retry_attempt = 0
        if _session_now().time() < time(15, 40):
            report_scheduler_task = asyncio.create_task(
                _run_in_session_report_scheduler(
                    storage.supabase,
                    report_sent,
                    client_lock=storage._client_lock() if hasattr(storage, "_client_lock") else None,
                )
            )

        while True:
            await _retry_option_lifecycle_outbox(position_manager)
            cycle_start_mono = monotonic()
            now = datetime.now(IST)
            current_time = now.time()
            finalizing = False
            session_closed = False
            final_exit_checked = False
            cycle_failed = False
            if time(9, 15) <= current_time < time(15, 40):
                session_activity_date = now.date()
        
            # Reset VWAP at 09:15 once per day
            if current_time >= time(9, 15) and now.date() != last_vwap_reset_date:
                price_fetcher.reset_vwap()
                last_vwap_reset_date = now.date()
                candle_retry_attempt = 0
                print(f"{C}[{now.strftime('%H:%M:%S')}] 🔄 VWAP reset for the new session.{RESET}")
            
            # Session gate: only run between 09:15 and 15:40
            # Post the digest once during the final two live minutes (15:38 inclusive, 15:40 exclusive).
            # The upper bound keeps an after-hours cold start out of this window. The
            # close fallback also requires evidence that this process observed today's
            # session. The *_sent flags are in-memory and reset on reboot; failed
            # deliveries remain eligible for retry on the next poll in the window.
            # ponytail: trades closing after delivery are excluded; the extra minute
            # gives the 60s poll another chance, though a longer delayed cycle can still miss.
            # Persist a per-period marker if missed deliveries or in-window restarts matter.
            if is_performance_report_window(now):
                await _ensure_performance_reports_sent(
                    storage.supabase,
                    now,
                    report_sent,
                    client_lock=storage._client_lock() if hasattr(storage, "_client_lock") else None,
                )

            if current_time >= time(15, 40):
                # One bounded drain belongs only to an already-running session.
                # Cold starts and stale provider rows must never replay old bars.
                finalizing = (
                    current_time < time(15, 41)
                    and session_activity_date == now.date()
                    and (last_watch_candle is None
                         or last_watch_candle.timestamp.date() != now.date()
                         or last_watch_candle.timestamp.time() < time(15, 39))
                )
                if not finalizing:
                    print(f"{G}[{now.strftime('%H:%M:%S')}] 🛑 Session ended. Shutting down to scale to zero...{RESET}")
                    break
            
            if current_time < time(9, 15):
                if not waiting_printed:
                    print(f"{Y}[{now.strftime('%H:%M:%S')}] ⏸️ Pre-market (09:15 start). Sleeping...{RESET}")
                    waiting_printed = True
                await asyncio.sleep(_pre_market_sleep_seconds(now))
                continue
            
            if waiting_printed:
                print(f"{G}[{now.strftime('%H:%M:%S')}] ▶️ Session Active. Starting market monitoring...{RESET}")
                waiting_printed = False
            
            candle_fetched = False
            candle_acked = False
            try:
                await _retry_reference_entries(position_manager)
                # Fetch latest price candle
                if finalizing:
                    candle = await _fetch_candle_with_protection(
                        price_fetcher, position_manager, order_dispatcher, finalizing=True,
                        engine=engine, tick_feed=tick_feed,
                    )
                    if (candle is None or candle.timestamp.date() != now.date()
                            or candle.timestamp.time() != time(15, 39)):
                        break
                    # Final wicks protect carried trades before optional chain I/O.
                    candle_fetched = True
                    final_exit_checked = True
                    try:
                        await position_manager.update_trades(
                            candle.close, candle_high=candle.high, candle_low=candle.low,
                            candle_timestamp=candle.timestamp,
                        )
                    except Exception as exc:
                        logger.warning("Final candle exit check failed: %s", exc)
                else:
                    candle = await _fetch_candle_with_protection(
                        price_fetcher, position_manager, order_dispatcher, engine=engine,
                        tick_feed=tick_feed,
                    )
                    candle_fetched = True
                if candle is None:
                    if not _tick_feed_is_live(tick_feed):
                        await _monitor_rest_without_candle(
                            price_fetcher, oi_fetcher, position_manager, engine, order_dispatcher,
                            tick_feed=tick_feed,
                        )
                    if _session_now().time() >= time(15, 40):
                        continue
                    delay, candle_retry_attempt = _cycle_poll_sleep(
                        now,
                        cycle_start_mono,
                        settings.poll_interval_seconds,
                        candle_retry_attempt,
                        retrying=True,
                    )
                    await _sleep_with_tick_exits(
                        delay, tick_feed, position_manager,
                        engine, order_dispatcher, respect_close=True, price_fetcher=price_fetcher,
                    )
                    continue
                # ATR exits use completed source history, even if the option
                # chain later fails. Paper exits wait for an observed quote.
                spot = candle.close
                session_closed = finalizing or _session_now().time() >= time(15, 40)
            
                # Fetch option chain dynamically
                if finalizing:
                    expiry_date = await asyncio.wait_for(oi_fetcher.get_nearest_expiry(), timeout=10)
                    atm, full_chain = await asyncio.wait_for(
                        oi_fetcher.fetch_chain(spot, expiry=expiry_date), timeout=10,
                    )
                else:
                    expiry_date = await asyncio.wait_for(oi_fetcher.get_nearest_expiry(), timeout=15.0)
                    atm, full_chain = await asyncio.wait_for(
                        oi_fetcher.fetch_chain(spot, expiry=expiry_date), timeout=15.0,
                    )
                    observed_at = _session_now()
                    session_closed = session_closed or observed_at.time() >= time(15, 40)
                    if not session_closed:
                        await order_dispatcher.on_snapshot(full_chain, spot)

                try:
                    from quote_service import get_quote_service
                    qs = get_quote_service()
                    if not session_closed:
                        try:
                            expansion.observe(observed_at, full_chain, settings.strike_interval, qs.supabase)
                        except Exception as exc:
                            logger.warning("Option expansion sample failed (%s)", type(exc).__name__)
                        try:
                            market_context.observe(observed_at, spot, expiry_date, full_chain, atm, qs.supabase)
                        except Exception as exc:
                            logger.warning("Market context sample failed (%s)", type(exc).__name__)
                        try:
                            market_outlook.observe(
                                observed_at,
                                candle.timestamp + timedelta(minutes=1),
                                spot,
                                expiry_date,
                                full_chain,
                                db=qs.supabase,
                            )
                        except Exception as exc:
                            logger.warning("Market outlook sample failed (%s)", type(exc).__name__)
                    qs.record_spot_quote(
                        spot,
                        candle.timestamp,
                        source="completed_candle",
                    )
                    _schedule_quote_flush(position_manager, qs)
                    _schedule_selected_option_quote(
                        position_manager, price_fetcher, qs, expiry_date, full_chain,
                        dispatcher=order_dispatcher,
                    )
                except Exception as quote_err:
                    logger.warning("Quote persistence sync failed: %s", quote_err)
            
                if (
                    settings.trend_expansion_enabled
                    and pdc is None
                    and not pdc_retry_attempted
                ):
                    pdc_retry_attempted = True
                    try:
                        pdh, pdl, pdc = await price_fetcher.fetch_previous_day_context()
                        previous_day_verified = pdc is not None
                        level_fetcher.set_previous_day_levels(high=pdh, low=pdl)
                        if pdc is None:
                            logger.warning(
                                "Previous-day close still unavailable on the first live-candle retry"
                            )
                    except Exception as exc:
                        logger.warning("Trend Expansion previous-day context retry failed: %s", exc)

                # Build levels after the optional context retry so refreshed PDH/PDL apply immediately.
                levels = level_fetcher.build_levels(
                    spot_price=spot,
                    full_chain=full_chain,
                    oi_wall_threshold=settings.oi_wall_min_oi
                )

                current_session_date = _session_now().date()
                if current_session_date != prev_iv_session_date:
                    prev_iv = None
                    prev_iv_strike = None
                    prev_iv_session_date = current_session_date

                # Compare ATM IV only when the contract strike is unchanged.
                current_iv = atm.ce.iv if (atm and atm.ce) else None
                current_iv_strike = atm.ce.strike if (atm and atm.ce) else None
                iv_change_pct, prev_iv = compute_iv_change_pct(
                    current_iv,
                    prev_iv,
                    current_strike=current_iv_strike,
                    prev_strike=prev_iv_strike,
                    require_strike_match=True,
                )
                if (
                    isinstance(current_iv, (int, float))
                    and not isinstance(current_iv, bool)
                    and isfinite(current_iv)
                    and current_iv > 0
                ):
                    prev_iv_strike = current_iv_strike
            
                # Once prerequisites succeed, consume before the stateful engine:
                # a detector exception can occur after its rolling buffers mutate.
                price_fetcher.acknowledge_candle(candle)
                candle_acked = True
                signal = engine.tick(candle, full_chain, atm, iv_change_pct, levels, pdh, pdl, pdc)

                # Close expired watches before publishing fresh watches, retrying failures.
                last_watch_candle = candle
                session_closed = session_closed or _session_now().time() >= time(15, 40)
                if not session_closed:
                    await dispatch_oi_wall_watch_alerts(
                        engine.oi_wall_filter, spot, outbox=watch_outbox,
                        candles=price_fetcher.watch_candles, full_chain=full_chain,
                        levels=levels if previous_day_verified else [
                            level for level in levels if level.price not in (pdh, pdl)
                        ],
                        pdh=pdh if previous_day_verified else None,
                        pdl=pdl if previous_day_verified else None,
                        expiry_date=expiry_date,
                    )

                # Terminal UI: Track Warmup State
                buffer_len = len(engine.candle_buffer)
                if buffer_len == settings.candle_buffer_size and not buffers_full_printed:
                    print(f"{G}{B}[{now.strftime('%H:%M:%S')}] ✅ BUFFERS FULL: ARES is now actively scoring all setups.{RESET}", flush=True)
                    buffers_full_printed = True
                
                # Heartbeat logging every 15 minutes
                if last_heartbeat_time is None or (now - last_heartbeat_time).total_seconds() >= 900:
                    ml_stats = ml_collector.stats
                    print(f"{C}[{now.strftime('%H:%M:%S')}] 💓 HEARTBEAT: Spot={spot:.2f} | Buffers={buffer_len}/{settings.candle_buffer_size} | ML Snapshots={ml_stats['total_snapshots']} (Signals: {ml_stats['signals_recorded']}){RESET}", flush=True)
                    last_heartbeat_time = now
            
                # Process signal
                if signal:
                    if ml_predictor:
                        try:
                            candle_dict = MLCollector._candle_to_dict(candle)
                            atm_ce_dict = MLCollector._option_row_to_dict(atm.ce)
                            atm_pe_dict = MLCollector._option_row_to_dict(atm.pe)
                            oi_totals = ml_collector._compute_totals_from_chain(full_chain)
                            level_prices = MLCollector._levels_to_prices(levels)
                        
                            ml_pred = ml_predictor.predict_from_raw(
                                candle=candle_dict,
                                volume_history=list(ml_collector.volume_history),
                                iv_history=list(ml_collector.iv_history),
                                atm_ce=atm_ce_dict,
                                atm_pe=atm_pe_dict,
                                total_ce_oi=oi_totals["total_ce_oi"],
                                total_pe_oi=oi_totals["total_pe_oi"],
                                all_ce_oi=oi_totals["all_ce_oi"],
                                all_pe_oi=oi_totals["all_pe_oi"],
                                levels=level_prices,
                                timestamp=now,
                                spot=spot,
                                pdh=pdh,
                                pdl=pdl,
                                dte=days_to_expiry(expiry_date),
                                is_expiry=is_expiry,
                                direction=signal.direction.value,
                                setup_type=signal.setup_type.value,
                            )
                            _attach_ml_prediction_to_signal(signal, ml_pred)
                        except Exception as pred_err:
                            print(f"{Y}[{now.strftime('%H:%M:%S')}] ⚠️ ML Prediction failed: {pred_err}{RESET}")

                    session_closed = session_closed or _session_now().time() >= time(15, 40)
                    if session_closed:
                        _mark_signal_session_closed(signal)
                    else:
                        # Run options calculations (sizing, optimal strike selection)
                        try:
                            await process_options_calculation(signal, full_chain, price_fetcher.dhan)
                        except Exception as sizing_err:
                            signal.bracket = None
                            signal.options_sizing_status = "INVALID_DATA"
                            signal.suggested_lots = 0
                            signal.market_context["options_sizing"] = {
                                "status": "INVALID_DATA", "final_lots": 0,
                                "rejection_reason": "CALCULATION_FAILED",
                            }
                            print(f"{Y}[{now.strftime('%H:%M:%S')}] ⚠️ Option sizing calculation failed: {sizing_err}{RESET}")
                    session_closed = session_closed or _session_now().time() >= time(15, 40)
                    if session_closed:
                        _mark_signal_session_closed(signal)
                        logger.info("SESSION_CLOSED: completed-bar observation %s; analysis only", signal.id)
                    else:
                        format_signal_console(signal, spot)
                    trade_executed = False
                    try:
                        if await storage.log_signal(signal, spot):
                            trade_executed = True
                        else:
                            print(f"{R}[{now.strftime('%H:%M:%S')}] ⚠️ Engine: Failed to log signal, aborting trade entry.{RESET}")
                    except Exception as db_err:
                        print(f"{Y}[{now.strftime('%H:%M:%S')}] ⚠️ Database log failed: {db_err}{RESET}")

                    session_closed = session_closed or _session_now().time() >= time(15, 40)
                    if session_closed:
                        _mark_signal_session_closed(signal)
                    if trade_executed and not session_closed:
                        try:
                            # Signal-reference tracking is independent of lot
                            # allocation and paper/broker order eligibility.
                            signal.market_context["tracking_mode"] = "SIGNAL_REFERENCE"
                            signal.trade_id, signal.trade_binding_status = await position_manager.add_trade(signal, spot, atm=atm)
                            _schedule_option_reference_capture(position_manager, price_fetcher)
                        except Exception as pm_err:
                            # Registration may have succeeded before telemetry sync
                            # failed. Preserve that binding so the next poll retries
                            # only persistence, not order/trade creation.
                            print(f"{R}[{now.strftime('%H:%M:%S')}] ⚠️ Trade tracking or paper telemetry sync failed: {pm_err}{RESET}")

                    # Log ML prediction asynchronously if model scored this signal (ADR-153)
                    # Invariant: Persists on every inference event even if storage.log_signal fails or trade is aborted.
                    ml_pred = getattr(signal, "ml_prediction", None)
                    if prediction_logger and ml_predictor and ml_pred:
                        try:
                            prediction_logger.log_prediction(
                                probability=ml_pred["probability"],
                                confidence_tier=ml_pred["confidence_tier"],
                                model_version=ml_pred["model_version"],
                                spot=spot,
                                feature_snapshot=ml_pred.get("features", {}),
                                signal_id=getattr(signal, "id", None),
                                trade_id=getattr(signal, "trade_id", None) or None,
                                source="event_triggered",
                                timestamp=now,
                            )
                        except Exception as log_err:
                            logger.warning("Non-blocking prediction dispatch error: %s", log_err)
                            print(f"{Y}[{now.strftime('%H:%M:%S')}] ⚠️ Non-blocking prediction dispatch error: {log_err}{RESET}")

                    session_closed = session_closed or _session_now().time() >= time(15, 40)
                    if not session_closed:
                        await _deliver_signal_alert(
                            signal, spot, trade_executed, engine.oi_wall_filter, candle,
                            outbox=watch_outbox,
                        )

                # ML Data Collection: log a feature snapshot every cycle, signal or not.
                #
                # Deliberately AFTER the `if signal:` block: storage.log_signal sets
                # signal.db_id, and db_id is the key ml_collection rows are joined to
                # trade_analytics by. Snapshotting before that (as this did) captured
                # db_id=None on every row, which is why the label columns were never
                # writable. Nothing in that block mutates candle/atm/full_chain/levels
                # — only the signal's own sizing fields — so the features are identical.
                await _record_ml_snapshot(
                    ml_collector,
                    signal,
                    wait_for_completion=finalizing or _session_now().time() >= time(15, 40),
                    candle=candle,
                    atm=atm,
                    full_chain=full_chain,
                    levels=levels,
                    spot=spot,
                    pdh=pdh,
                    pdl=pdl,
                    is_expiry=is_expiry,
                    dte=days_to_expiry(expiry_date),
                    timestamp=now,
                    oi_wall_context=engine.latest_oi_wall_context,
                    trade_id=getattr(signal, "trade_id", None) if signal else None,
                    trade_binding_status=(
                        getattr(signal, "trade_binding_status", "UNRESOLVED")
                        if signal else "NOT_APPLICABLE"
                    ),
                    iv_gate_result=engine.latest_iv_gate_result,
                    thin_liquidity_result=engine.latest_thin_liquidity_result,
                )

                # Update active trades with new spot price. Candle high/low enable
                # intrabar SL/target detection (TASK-172, audit item 11).
                if not final_exit_checked:
                    try:
                        await position_manager.update_trades(
                            spot, candle_high=candle.high, candle_low=candle.low, candle_timestamp=candle.timestamp,
                        )
                        _schedule_option_reference_capture(position_manager, price_fetcher)
                    except Exception as pm_update_err:
                        print(f"{R}[{now.strftime('%H:%M:%S')}] ⚠️ Position manager update_trades failed: {pm_update_err}{RESET}")
            
                # Clear error tracking on successful cycle
                if last_error_msg is not None:
                    print(f"{G}[{now.strftime('%H:%M:%S')}] ✅ Connection Recovered: Market data fetch successful.{RESET}")
                    last_error_msg = None
                
            except Exception as e:
                cycle_failed = True
                current_error = str(e) or type(e).__name__
                error_str = current_error.lower()

                if finalizing:
                    logger.warning("Final completed-bar drain failed: %s", current_error)
                    await send_error_alert(f"Final completed-bar drain failed: {current_error}")
                elif "401" in error_str or "auth" in error_str:
                    print(f"{R}[{now.strftime('%H:%M:%S')}] ❌ ERROR: Dhan API Authentication failed.{RESET}")
                    print(f"   {W}Details: {current_error}{RESET}")
                    print(f"   {W}Action : Reloading credentials from Supabase...{RESET}")

                    try:
                        load_dhan_credentials_from_supabase()
                        from dhanhq import DhanContext, dhanhq
                        context = DhanContext(settings.dhan_client_id, settings.dhan_access_token)
                        price_fetcher.dhan = dhanhq(context)
                        oi_fetcher.dhan = dhanhq(context)
                        # Restart the WS feed too — it authenticated with the now-stale token.
                        tick_feed.stop()
                        tick_feed.start()
                        print(f"{G}   [+] Credentials reloaded successfully.{RESET}")
                    except Exception as reload_err:
                        print(f"{R}   [!] Supabase credentials reload failed: {reload_err}{RESET}")

                    if last_error_msg != current_error:
                        await send_error_alert(f"Dhan API Authentication failed: {current_error}")
                        last_error_msg = current_error

                    retry_delay = _close_bounded_delay(60)
                    if retry_delay > 0:
                        print(f"   {Y}Retrying in {retry_delay:g}s...\n{RESET}")
                        await asyncio.sleep(retry_delay)
                else:
                    print(f"{Y}[{now.strftime('%H:%M:%S')}] ⚠️ Warning: Fetch cycle error - {current_error}{RESET}")
                    if last_error_msg != current_error:
                        await send_error_alert(f"Fetch cycle error - {current_error}")
                        last_error_msg = current_error
                    if (
                        not candle_fetched
                        and not _tick_feed_is_live(tick_feed)
                        and _session_now().time() < time(15, 40)
                    ):
                        try:
                            await _monitor_rest_without_candle(
                                price_fetcher, None, position_manager, engine, order_dispatcher,
                                run_atr_monitor=False,
                            )
                        except Exception as fallback_err:
                            logger.warning("Fallback REST spot check after fetch error failed: %s", fallback_err)
            
            if finalizing:
                break
            if session_closed or _session_now().time() >= time(15, 40):
                continue
            delay, candle_retry_attempt = _cycle_poll_sleep(
                now,
                cycle_start_mono,
                settings.poll_interval_seconds,
                candle_retry_attempt,
                retrying=cycle_failed and not candle_acked,
            )
            await _sleep_with_tick_exits(
                delay, tick_feed, position_manager,
                engine, order_dispatcher, respect_close=True, price_fetcher=price_fetcher,
            )
    finally:
        if shutdown_started is not None:
            shutdown_started.set()
        if volume_seed_stop is not None:
            volume_seed_stop.set()
        try:
            if last_watch_candle is not None:
                engine.oi_wall_filter.reset_session(last_watch_candle)
                await dispatch_oi_wall_watch_alerts(
                    engine.oi_wall_filter, last_watch_candle.close, outbox=watch_outbox,
                )
        finally:
            try:
                if watch_outbox is not None:
                    await watch_outbox.close()
            finally:
                try:
                    if report_scheduler_task is not None and not report_scheduler_task.done():
                        report_scheduler_task.cancel()
                        try:
                            await report_scheduler_task
                        except asyncio.CancelledError:
                            pass
                    recovery_task = getattr(position_manager, "_reference_recovery_task", None)
                    if isinstance(recovery_task, asyncio.Task) and not recovery_task.done():
                        recovery_task.cancel()
                        try:
                            await recovery_task
                        except asyncio.CancelledError:
                            pass
                    capture_task = getattr(position_manager, "_option_reference_capture_task", None)
                    if isinstance(capture_task, asyncio.Task) and not capture_task.done():
                        try:
                            await asyncio.wait_for(asyncio.shield(capture_task), timeout=5.0)
                        except asyncio.TimeoutError:
                            capture_task.cancel()
                            try:
                                await capture_task
                            except asyncio.CancelledError:
                                pass
                    await position_manager.flush_pending_trade_updates()
                    await _drain_selected_option_quote(position_manager)
                    await _drain_quote_flush(position_manager)
                except Exception as drain_err:
                    logger.warning("Trade update shutdown drain failed: %s", drain_err)
                finally:
                    try:
                        report_time = _session_now()
                        if session_activity_date == report_time.date():
                            await _ensure_performance_reports_sent(
                                storage.supabase,
                                report_time,
                                report_sent,
                                client_lock=storage._client_lock() if hasattr(storage, "_client_lock") else None,
                            )
                    except Exception as report_err:
                        logger.warning("Performance report shutdown fallback failed: %s", report_err)
                    finally:
                        try:
                            market_outlook.close()
                            tick_feed.stop()
                        finally:
                            if volume_seed_task is not None and not volume_seed_task.done():
                                volume_seed_task.cancel()
                                try:
                                    await volume_seed_task
                                except asyncio.CancelledError:
                                    pass


async def _run_with_sigterm():
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    shutdown_started = asyncio.Event()
    terminated = False

    def terminate():
        nonlocal terminated
        if not terminated and not shutdown_started.is_set():
            terminated = True
            task.cancel()

    loop.add_signal_handler(signal.SIGTERM, terminate)
    try:
        await run(shutdown_started)
    except asyncio.CancelledError:
        if not terminated:
            raise
        print("\n⏹️ ARES monitoring stopped by SIGTERM.", flush=True)
    finally:
        loop.remove_signal_handler(signal.SIGTERM)


if __name__ == "__main__":
    try:
        asyncio.run(_run_with_sigterm())
    except KeyboardInterrupt:
        print("\n⏹️ ARES monitoring stopped by user.", flush=True)
    except Exception as fatal_error:
        print(f"\n{R}🚨 FATAL ERROR: ARES crashed! {fatal_error}{RESET}", flush=True)
        try:
            asyncio.run(send_error_alert(f"FATAL SYSTEM CRASH: {fatal_error}"))
        except Exception:
            pass
