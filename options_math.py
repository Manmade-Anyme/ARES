"""Pure option projections and fail-closed sizing for MANM-176."""
import asyncio
import math
from dataclasses import asdict, replace
from datetime import date, datetime, time, timezone, timedelta
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_HALF_UP, ROUND_FLOOR
from statistics import NormalDist
from typing import Any, Iterable, Optional, Tuple

from config import settings
from config_profiles import TuningConfig
from fetchers import get_dhan_executor
from models import AresSignal, OptionGreeks, OptionOrderBracket

IST = timezone(timedelta(hours=5, minutes=30))
CAPITAL_SIZING_REJECTIONS = frozenset({'NO_AVAILABLE_CAPITAL', 'INSUFFICIENT_CAPITAL_OR_RISK_BUDGET'})
_STANDARD_NORMAL = NormalDist()


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def validate_capital(capital: Optional[float]) -> Tuple[float, bool]:
    if not _finite(capital) or capital <= 0:
        return 0.0, False
    return float(capital), True


def calculate_risk_amount(capital: float, risk_pct: float) -> float:
    balance, valid = validate_capital(capital)
    if not valid or not _finite(risk_pct) or not 0 < risk_pct <= 100:
        return 0.0
    return balance * (risk_pct / 100.0)


def calculate_points(entry: float, exit: float) -> float:
    return abs(entry - exit)


def translate_to_premium(points: float, delta: float) -> float:
    """Legacy first-order helper, retained for callers outside bracket pricing."""
    return points * abs(delta)


def calculate_greek_premium_translation(spot_delta: float, delta: float, gamma: float) -> float:
    """Signed first- and second-order change; PE spot moves remain negative."""
    if not all(_finite(value) for value in (spot_delta, delta, gamma)) or gamma < 0:
        raise ValueError('Premium projection requires finite inputs and nonnegative gamma')
    return delta * spot_delta + .5 * gamma * spot_delta * spot_delta


def project_option_premium(spot_delta: float, greeks: OptionGreeks,
                           holding_days: float = 0, iv_change: float = 0) -> float:
    """Premium change; theta is per day, vega per IV percentage-point change."""
    if (not all(_finite(v) for v in (holding_days, iv_change, greeks.theta, greeks.vega))
            or holding_days < 0 or greeks.vega < 0):
        raise ValueError('Scenario inputs must be finite with nonnegative time and vega')
    return (calculate_greek_premium_translation(spot_delta, greeks.delta, greeks.gamma)
            + greeks.theta * holding_days + greeks.vega * iv_change)


def round_to_tick(price: float, tick_size: float = .05) -> float:
    if not _finite(price) or not _finite(tick_size) or tick_size <= 0:
        raise ValueError('Price and positive tick size must be finite')
    try:
        ticks = (Decimal(str(price)) / Decimal(str(tick_size))).quantize(Decimal('1'), rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise ValueError('Price exceeds supported tick precision') from exc
    return float(ticks * Decimal(str(tick_size)))


def _lots(numerator: float, points: float, lot_size: int) -> int:
    if (not all(_finite(v) and v > 0 for v in (numerator, points, lot_size))
            or int(lot_size) != lot_size):
        return 0
    ratio = numerator / points / lot_size
    return max(0, math.floor(ratio)) if math.isfinite(ratio) else 0


def calculate_lots(risk_amt: float, sl_points: float, lot_size: int) -> int:
    return _lots(risk_amt, sl_points, lot_size)


def calculate_affordable_lots(capital: float, premium: float, lot_size: int) -> int:
    return _lots(capital, premium, lot_size)


async def fetch_dhan_capital(dhan_client: Any) -> Optional[float]:
    """Return actual finite balance, preserving zero; never use an unverified default."""
    try:
        loop = asyncio.get_running_loop()
        response = await asyncio.wait_for(
            loop.run_in_executor(get_dhan_executor(), dhan_client.get_fund_limits),
            timeout=10.0,
        )
        if not isinstance(response, dict) or response.get('status') != 'success':
            return None
        data = response.get('data')
        if not isinstance(data, dict):
            return None
        balance = data.get('availabelBalance')
        if balance is None:
            balance = data.get('availableBalance')
        if balance is None or isinstance(balance, bool):
            return None
        balance = float(balance)
        return balance if math.isfinite(balance) else None
    except Exception:
        # A broker failure is unavailable capital, not permission to trade a default account.
        return None


def _expiry(row: dict) -> Optional[date]:
    try:
        return date.fromisoformat(row['expiry_date'])
    except (KeyError, TypeError, ValueError):
        return None


def _validated_strike_window(config: TuningConfig) -> Optional[Tuple[float, float, float]]:
    delta_min = config.options_delta_min
    delta_max = config.options_delta_max
    max_atm_strikes = config.options_max_atm_strikes
    strike_interval = config.strike_interval
    if (not all(_finite(v) for v in (delta_min, delta_max, max_atm_strikes, strike_interval))
            or not 0 < delta_min <= delta_max <= 1
            or max_atm_strikes <= 0 or int(max_atm_strikes) != max_atm_strikes
            or strike_interval <= 0):
        return None
    return float(delta_min), float(delta_max), float(max_atm_strikes * strike_interval)


def _select_contract(direction: str, full_chain: list, as_of: Optional[date] = None,
                     spot: Optional[float] = None, config: Optional[TuningConfig] = None):
    if direction not in ('BULLISH', 'BEARISH') or not isinstance(full_chain, list):
        return None
    window = _validated_strike_window(config if config is not None else settings)
    if window is None:
        return None
    delta_min, delta_max, max_atm_distance = window
    timestamp = as_of if isinstance(as_of, datetime) else None
    if timestamp is not None:
        timestamp = timestamp.replace(tzinfo=IST) if timestamp.tzinfo is None else timestamp.astimezone(IST)
        as_of = timestamp.date()
    rows = [row for row in full_chain if isinstance(row, dict) and _expiry(row) is not None
            and (as_of is None or _expiry(row) >= as_of)]
    if not rows:
        return None
    # Select expiry before validating quotes: missing current-week quotes must not
    # silently switch the strategy into a less liquid later expiry.
    expiry = min(_expiry(row) for row in rows)
    if timestamp is not None and timestamp >= datetime.combine(expiry, time(15, 40), tzinfo=IST):
        return None
    side = 'ce' if direction == 'BULLISH' else 'pe'
    candidates = []
    for row in rows:
        if _expiry(row) != expiry:
            continue
        values = [row.get(f'{side}_{name}') for name in ('delta', 'gamma', 'theta', 'vega', 'iv')]
        premium, strike = row.get(f'{side}_ltp'), row.get('strike')
        security_id = row.get(f'{side}_security_id')
        if (not all(_finite(value) for value in values)
                or not _finite(premium) or premium <= 0
                or not _finite(strike) or strike <= 0 or int(strike) != strike
                or not isinstance(security_id, (str, int)) or isinstance(security_id, bool)
                or not str(security_id).isdigit() or int(security_id) <= 0):
            continue
        ask, bid = row.get(f'{side}_ask'), row.get(f'{side}_bid')
        if ((ask is not None and (not _finite(ask) or ask <= 0))
                or (bid is not None and (not _finite(bid) or bid <= 0))
                or (ask is not None and bid is not None and bid > ask)):
            continue
        delta, gamma, theta, vega, iv = values
        abs_delta = abs(delta)
        if (not delta_min <= abs_delta <= 1 or (side == 'ce') != (delta > 0)
                or gamma < 0 or vega < 0 or iv <= 0):
            continue
        row_spot = row.get('underlying_spot')
        if spot is not None and _finite(spot) and spot > 0:
            if abs(float(strike) - float(spot)) > max_atm_distance:
                continue
        ref_spot = row_spot if _finite(row_spot) and row_spot > 0 else (
            spot if _finite(spot) and spot > 0 else None
        )
        if ref_spot is not None:
            strike_distance = abs(float(strike) - float(ref_spot))
            if strike_distance > max_atm_distance:
                continue
        else:
            strike_distance = 0.0
        candidates.append((
            0 if abs_delta <= delta_max else 1,
            abs(abs_delta - .5),
            strike_distance,
            int(strike),
            row,
            OptionGreeks(*values),
        ))
    if not candidates:
        return None
    _, _, _, strike, row, greeks = min(candidates, key=lambda item: (item[0], item[1], item[2], item[3]))
    return row, strike, side.upper(), float(row[f'{side}_ltp']), greeks, str(row[f'{side}_security_id'])


def find_optimal_strike(direction: str, full_chain: list, config: Optional[TuningConfig] = None):
    """Return the complete current-expiry contract nearest absolute delta 0.50."""
    selected = _select_contract(direction, full_chain, config=config)
    return selected[1:] if selected else (None, None, None, None, None)


def _straddle_expected_move(full_chain: list, spot: float, expiry: str) -> Optional[float]:
    pairs = [row for row in full_chain if isinstance(row, dict) and row.get('expiry_date') == expiry
             and all(_finite(row.get(k)) and row[k] > 0 for k in ('strike', 'ce_ltp', 'pe_ltp'))]
    if not pairs:
        return None
    atm = min(pairs, key=lambda row: abs(row['strike'] - spot))
    expected = (atm['ce_ltp'] + atm['pe_ltp']) * 1.25
    return expected if math.isfinite(expected) else None


def _vega_implied_sqrt_t(spot: float, vega: Any, delta: Any) -> Optional[float]:
    """Derive sqrt(T) from ATM Black-Scholes vega and delta to match broker clock."""
    if not (_finite(spot) and spot > 0 and _finite(vega) and vega > 0
            and _finite(delta) and 0.01 < abs(delta) < 0.99):
        return None
    pdf = _STANDARD_NORMAL.pdf(_STANDARD_NORMAL.inv_cdf(abs(delta)))
    sqrt_t = (vega * 100.0) / (spot * pdf)
    return sqrt_t if _finite(sqrt_t) and sqrt_t > 0 else None


def _expected_move_diagnostics(signal: AresSignal, full_chain: list) -> dict:
    """Diagnostic only: derives sqrt(T) from ATM vega/delta, falling back to calendar time."""
    if not isinstance(full_chain, list):
        return {}
    timestamp = signal.timestamp
    timestamp = timestamp.replace(tzinfo=IST) if timestamp.tzinfo is None else timestamp.astimezone(IST)
    rows = [row for row in full_chain if isinstance(row, dict) and _expiry(row) is not None
            and _expiry(row) >= timestamp.date()]
    if not rows or not _finite(signal.trigger_price) or signal.trigger_price <= 0:
        return {}
    expiry = min(_expiry(row) for row in rows)
    expiry_rows = [row for row in rows if _expiry(row) == expiry
                   and _finite(row.get('strike')) and row['strike'] > 0]
    if not expiry_rows:
        return {}
    atm = min(expiry_rows, key=lambda row: abs(row['strike'] - signal.trigger_price))
    spot = atm.get('underlying_spot', signal.trigger_price)
    if not _finite(spot) or spot <= 0:
        return {}
    straddle = _straddle_expected_move(rows, spot, expiry.isoformat())
    seconds = (datetime.combine(expiry, time(15, 40), tzinfo=IST) - timestamp).total_seconds()
    side = 'ce' if signal.direction.value == 'BULLISH' else 'pe'
    iv = atm.get(f'{side}_iv')
    if _finite(iv) and iv > 0 and seconds > 0:
        sqrt_t = _vega_implied_sqrt_t(spot, atm.get(f'{side}_vega'), atm.get(f'{side}_delta'))
        if sqrt_t is None:
            sqrt_t = math.sqrt(seconds / (365 * 86400))
        iv_move = spot * (iv / 100) * sqrt_t
    else:
        iv_move = None
    if iv_move is not None and not _finite(iv_move):
        iv_move = None
    warning = ('IV_FEED_STALE' if straddle and iv_move is not None
               and abs(iv_move - straddle) / straddle > .25 else None)
    return {'expected_move_straddle': straddle, 'expected_move_iv': iv_move, 'iv_feed_warning': warning}


def _chain_spot_stale(spot, trigger, stop, target, bullish: bool) -> bool:
    """Reject drift halfway to either SL or T1, including the exact boundary."""
    if not _finite(spot) or spot <= 0:
        return True
    price, entry, sl, t1 = (Decimal(str(v)) for v in (spot, trigger, stop, target))
    adverse = entry - price if bullish else price - entry
    return 2 * adverse >= abs(entry - sl) or -2 * adverse >= abs(t1 - entry)


def _calculate_entry_limit(premium: float, ask: Optional[float], buffer: float) -> Optional[float]:
    """Compute tick-floored buy entry limit matching build_option_bracket."""
    entry_raw = min(ask, premium + buffer) if ask is not None else premium + buffer
    if not _finite(entry_raw):
        return None
    try:
        entry = round_to_tick(entry_raw)
        if entry > entry_raw:
            entry = float((Decimal(str(entry_raw)) / Decimal('.05')).quantize(
                Decimal('1'), rounding=ROUND_FLOOR) * Decimal('.05'))
    except ValueError:
        return None
    return entry


def build_option_bracket(signal: AresSignal, full_chain: list, capital: Optional[float],
                         config: TuningConfig) -> OptionOrderBracket:
    """Price independently of capital; only positive allocations permit execution."""
    balance, capital_valid = validate_capital(capital)
    bracket = OptionOrderBracket('', '', 0, signal.option_type, 0, 0, 0, 0, None,
                                 0, None, False, signal_id=signal.id, capital=balance)
    bracket = replace(bracket, **_expected_move_diagnostics(signal, full_chain))
    lot_size = config.nifty_lot_size
    cap = config.options_max_lots_cap
    buffer = config.options_slippage_buffer_pts
    horizon = config.options_holding_horizon_minutes
    noise_buffer_base = getattr(config, 'option_sl_noise_buffer_pts', 3.0)
    stale_iv_buffer_pts = getattr(config, 'option_sl_stale_iv_buffer_pts', 1.5)
    max_loss_pct = getattr(config, 'option_sl_max_loss_pct', None)
    if (not all(_finite(v) for v in (lot_size, cap, buffer, horizon, noise_buffer_base,
                                    stale_iv_buffer_pts, config.risk_per_trade_pct))
            or lot_size <= 0 or int(lot_size) != lot_size or cap < 0 or int(cap) != cap
            or buffer < 0 or horizon < 0 or noise_buffer_base < 0 or stale_iv_buffer_pts < 0
            or (max_loss_pct is not None and (not _finite(max_loss_pct) or not 0 < max_loss_pct < 1))
            or not 0 < config.risk_per_trade_pct <= 100
            or _validated_strike_window(config) is None):
        return replace(bracket, rejection_reason='INVALID_SIZING_CONFIG')
    selected = _select_contract(
        signal.direction.value, full_chain, signal.timestamp, spot=signal.trigger_price, config=config,
    )
    if selected is None:
        return replace(bracket, rejection_reason='INVALID_DATA')
    row, strike, option_type, premium, greeks, security_id = selected
    spot = row.get('underlying_spot', signal.trigger_price)
    levels = (spot, signal.trigger_price, signal.stop_loss, signal.target_1, signal.target_2)
    if not all(_finite(value) and value > 0 for value in levels):
        return replace(bracket, rejection_reason='INVALID_DATA')
    bullish = option_type == 'CE'
    geometry = (signal.stop_loss < signal.trigger_price < signal.target_1 < signal.target_2
                if bullish else signal.stop_loss > signal.trigger_price > signal.target_1 > signal.target_2)
    spot_sl_dist = abs(signal.trigger_price - signal.stop_loss)
    if geometry and _chain_spot_stale(spot, signal.trigger_price, signal.stop_loss, signal.target_1, bullish):
        return replace(bracket, rejection_reason='INVALID_BRACKET_STALE_SPOT')
    side = option_type.lower()
    ask, bid = row.get(f'{side}_ask'), row.get(f'{side}_bid')
    # A missing ask can use the documented LTP cap, but a crossed or malformed
    # book must never lower the risk denominator or fabricate a fill price.
    if ((ask is not None and (not _finite(ask) or ask <= 0))
            or (bid is not None and (not _finite(bid) or bid <= 0))
            or (ask is not None and bid is not None and bid > ask)):
        return replace(bracket, rejection_reason='INVALID_DATA')
    entry_raw = min(ask, premium + buffer) if ask is not None else premium + buffer
    spread = ask - bid if ask is not None and bid is not None else buffer
    effective_spot_sl_dist = max(abs(spot - signal.stop_loss), spot_sl_dist)
    noise_buffer = float(noise_buffer_base) + (
        float(stale_iv_buffer_pts) if bracket.iv_feed_warning == 'IV_FEED_STALE' else 0.0
    )
    adverse_move = -effective_spot_sl_dist if bullish else effective_spot_sl_dist
    linear_loss = abs(greeks.delta) * effective_spot_sl_dist
    # Beyond the quadratic turning point a larger adverse move would predict
    # a smaller loss. Fall back to the linear estimate outside that range.
    projected_loss = linear_loss
    if greeks.gamma * effective_spot_sl_dist <= abs(greeks.delta):
        projected_loss = -calculate_greek_premium_translation(adverse_move, greeks.delta, greeks.gamma)
    raw_opt_sl_drop = projected_loss + spread + noise_buffer
    sl_raw = max(0.05, premium - raw_opt_sl_drop)
    projected_targets = [
        premium + calculate_greek_premium_translation(level - spot, greeks.delta, greeks.gamma)
        for level in (signal.target_1, signal.target_2)
    ]
    if not all(_finite(value) for value in (entry_raw, spread, sl_raw, *projected_targets)):
        return replace(bracket, rejection_reason='INVALID_DATA')
    entry = _calculate_entry_limit(premium, ask, buffer)
    if entry is None:
        return replace(bracket, rejection_reason='INVALID_DATA')
    try:
        sl, t1, t2 = [round_to_tick(value) for value in (sl_raw, *projected_targets)]
    except ValueError:
        return replace(bracket, rejection_reason='INVALID_DATA')
    d_entry = Decimal(str(entry))
    min_sl_drop = max(Decimal('4.0'), min(Decimal('8.0'), Decimal('0.08') * d_entry))
    if max_loss_pct is not None:
        # Cap initial option SL drop as a fraction of entry, floored at min_sl_drop
        # on the tick grid so low-premium 0DTE contracts are not rejected as SL_TOO_TIGHT.
        tick = Decimal('.05')
        min_drop_tick = (min_sl_drop / tick).quantize(Decimal('1'), rounding=ROUND_CEILING) * tick
        pct_drop_tick = (Decimal(str(max_loss_pct)) * d_entry / tick).quantize(
            Decimal('1'), rounding=ROUND_FLOOR) * tick
        cap_sl = float(d_entry - max(min_drop_tick, pct_drop_tick))
        sl = max(sl, cap_sl)
    bracket = replace(bracket, security_id=security_id, expiry_date=row['expiry_date'],
                      strike=strike, option_type=option_type, entry_limit=entry,
                      synthetic_spot_sl=signal.stop_loss, catastrophic_opt_sl=sl,
                      target_1=t1, target_2=t2, greeks=greeks, lot_size=int(lot_size),
                      spot_entry=signal.trigger_price, spot_target_1=signal.target_1,
                      spot_target_2=signal.target_2, reference_premium=premium,
                      expected_move_straddle=_straddle_expected_move(full_chain, spot, row['expiry_date']))
    # Keep linear loss as a sizing floor. Include the
    # entry premium uplift and adverse executable exit spread before sizing.
    risk_loss = max(linear_loss, entry - sl + spread)
    projected_t1 = premium + project_option_premium(signal.target_1 - spot, greeks, horizon / 375.0)
    bracket = replace(bracket, risk_loss_pts=risk_loss,
                      projected_target_1=projected_t1 if _finite(projected_t1) else None)
    suggested = calculate_lots(calculate_risk_amount(balance, config.risk_per_trade_pct), risk_loss, lot_size)
    affordable = calculate_affordable_lots(balance, entry, lot_size)
    lots = max(0, min(suggested, affordable, int(cap)))
    bracket = replace(bracket, lots=lots, uncapped_suggested_lots=suggested, affordable_lots=affordable)
    if not geometry or not .05 <= sl < entry < t1 < t2:
        return replace(bracket, rejection_reason='INVALID_BRACKET_ORDERING')
    # Cap the 8% cushion floor at 8.0 pts so 5-7 DTE options (~₹200+) with valid 16pt
    # spot SLs are not rejected as SL_TOO_TIGHT (TASK-20261202d).
    if (d_entry - Decimal(str(sl))) < min_sl_drop:
        return replace(bracket, rejection_reason='SL_TOO_TIGHT')
    return replace(bracket, is_valid=lots > 0,
                   rejection_reason=(None if lots > 0 else 'NO_AVAILABLE_CAPITAL' if not capital_valid
                                     else 'INSUFFICIENT_CAPITAL_OR_RISK_BUDGET'))


def option_sizing_context(signal: AresSignal) -> dict:
    """JSON-safe snapshot; legacy suggested_lots always means final allocation."""
    bracket = signal.bracket
    if bracket is None:
        lots = signal.suggested_lots
        lots = int(lots) if _finite(lots) and lots >= 0 and int(lots) == lots else 0
        return {'status': signal.options_sizing_status or 'PENDING', 'suggested_lots': lots,
                'capital': signal.capital, 'delta': signal.option_delta, 'premium': signal.option_premium,
                'option_sl': signal.option_sl, 'option_target': signal.option_target, 'risk_pct': signal.risk_pct}
    return {
        'status': signal.options_sizing_status, 'is_valid': bracket.is_valid,
        'security_id': bracket.security_id, 'expiry_date': bracket.expiry_date,
        'strike': bracket.strike, 'option_type': bracket.option_type,
        'entry_limit': bracket.entry_limit, 'option_premium': bracket.reference_premium,
        'premium': bracket.reference_premium, 'delta': bracket.greeks.delta if bracket.greeks else None,
        'option_sl': bracket.catastrophic_opt_sl, 'synthetic_spot_sl': bracket.synthetic_spot_sl,
        'option_target': bracket.target_1, 'target_1': bracket.target_1, 'target_2': bracket.target_2,
        'suggested_lots': bracket.lots, 'lots': bracket.lots, 'final_lots': bracket.lots,
        'uncapped_suggested_lots': bracket.uncapped_suggested_lots,
        'affordable_lots': bracket.affordable_lots, 'lot_size': bracket.lot_size,
        'capital': bracket.capital, 'risk_pct': signal.risk_pct,
        'risk_loss_pts': bracket.risk_loss_pts, 'option_delta': bracket.greeks.delta if bracket.greeks else None,
        'greeks': asdict(bracket.greeks) if bracket.greeks else None,
        'projected_target_1': bracket.projected_target_1,
        'expected_move_straddle': bracket.expected_move_straddle,
        'expected_move_iv': bracket.expected_move_iv, 'iv_feed_warning': bracket.iv_feed_warning,
        'rejection_reason': bracket.rejection_reason,
    }


def option_sizing_summary(signal: AresSignal) -> str:
    bracket = signal.bracket
    if bracket is None:
        context = option_sizing_context(signal)
        return f"Option Sizing: {context['suggested_lots']} lots | {context['status']}"
    if bracket.greeks is None:
        return f'Option sizing unavailable: {bracket.rejection_reason}'
    return (f'Option Sizing: {bracket.lots} lots | {bracket.strike} {bracket.option_type} | '
            f'Limit {bracket.entry_limit:.2f} | Emergency SL {bracket.catastrophic_opt_sl:.2f} | '
            f'T1 {bracket.target_1:.2f} | T2 {bracket.target_2:.2f}')


def attach_options_sizing(signal: AresSignal, bracket: OptionOrderBracket, config: TuningConfig) -> None:
    signal.bracket = bracket
    signal.options_sizing_status = ('VALID' if bracket.is_valid else
                                    bracket.rejection_reason if bracket.rejection_reason in CAPITAL_SIZING_REJECTIONS
                                    else 'INVALID_DATA')
    signal.suggested_lots = bracket.lots
    signal.capital = bracket.capital
    signal.risk_pct = config.risk_per_trade_pct if _finite(config.risk_per_trade_pct) else None
    signal.option_premium = bracket.reference_premium
    signal.option_delta = bracket.greeks.delta if bracket.greeks else None
    signal.option_sl = bracket.catastrophic_opt_sl if bracket.greeks else None
    signal.option_target = bracket.target_1 if bracket.greeks else None
    window = _validated_strike_window(config)
    if (bracket.strike and signal.options_sizing_status != 'INVALID_DATA'
            and window is not None and _finite(signal.trigger_price)
            and abs(float(bracket.strike) - float(signal.trigger_price)) <= window[2]):
        signal.strike_to_trade = bracket.strike
        signal.option_type = bracket.option_type
    signal.market_context['options_sizing'] = option_sizing_context(signal)


async def process_options_calculation(signal: AresSignal, full_chain: list, dhan_client: Any,
                                      config: Optional[TuningConfig] = None) -> None:
    active_config = config if config is not None else settings
    capital = await fetch_dhan_capital(dhan_client)
    attach_options_sizing(signal, build_option_bracket(signal, full_chain, capital, active_config), active_config)


def evaluate_iv_velocity(
    iv_current: Optional[float],
    iv_prev_1m: Optional[float] = None,
    iv_prev_3m: Optional[float] = None,
    vwap_zscore: float = 0.0,
    crush_1m_threshold: float = -0.30,
    crush_3m_threshold: float = -0.40,
    require_iv: bool = True,
    dt_1m_seconds: Optional[float] = None,
    dt_3m_seconds: Optional[float] = None,
) -> Tuple[bool, str]:
    """
    Evaluates Call/Put IV velocity to confirm gamma squeeze or reject institutional vol-crush.
    IV differences are measured in IV points. When require_iv is True (default),
    missing current IV or either comparison sample fails closed as NO_IV_DATA.
    When dt_1m_seconds / dt_3m_seconds are positive finite durations, deltas are
    normalized to standard 60s / 180s window equivalents.
    """
    if iv_current is None or not _finite(iv_current) or iv_current <= 0:
        return (False, "NO_IV_DATA") if require_iv else (True, "NO_IV_DATA")

    if require_iv and (
        not _finite(iv_prev_1m) or iv_prev_1m <= 0
        or not _finite(iv_prev_3m) or iv_prev_3m <= 0
    ):
        return False, "NO_IV_DATA"

    if iv_prev_1m is not None and _finite(iv_prev_1m):
        raw_d1 = iv_current - iv_prev_1m
        d1 = raw_d1 / (dt_1m_seconds / 60.0) if (_finite(dt_1m_seconds) and dt_1m_seconds > 0) else raw_d1
    else:
        d1 = 0.0
    if iv_prev_3m is not None and _finite(iv_prev_3m):
        raw_d3 = iv_current - iv_prev_3m
        d3 = raw_d3 / (dt_3m_seconds / 180.0) if (_finite(dt_3m_seconds) and dt_3m_seconds > 0) else raw_d3
    else:
        d3 = d1

    # 1. Vol-Crush Bull Trap Rejection
    if d1 <= crush_1m_threshold or d3 <= crush_3m_threshold or (d1 < 0.0 and d3 <= -0.30):
        return False, "VOL_CRUSH_BULL_TRAP"

    # 2. Late-Stage Climax Chase Rejection
    if vwap_zscore > 2.2 and d1 <= 0.0:
        return False, "LATE_STAGE_EXHAUSTION"

    return True, "IV_EXPANSION_CONFIRMED"


def select_iv_velocity_samples_with_age(
    history: Iterable[tuple],
    timestamp: datetime,
    strike: Optional[float],
    tolerance_seconds: int = 30,
) -> Tuple[Tuple[Optional[float], Optional[float]], Tuple[Optional[float], Optional[float]]]:
    """Return fresh same-strike IV samples and exact ages near one and three minutes before a candle."""
    if (
        not isinstance(timestamp, datetime)
        or not _finite(strike)
        or strike <= 0
        or not isinstance(tolerance_seconds, int)
        or tolerance_seconds < 0
    ):
        return (None, None), (None, None)

    selected: dict[int, tuple[float, float, float]] = {}
    for entry in history:
        if not isinstance(entry, tuple) or len(entry) < 3:
            continue
        sample_time, sample_iv, sample_strike = entry[:3]
        if (
            not isinstance(sample_time, datetime)
            or not _finite(sample_iv)
            or sample_iv <= 0
            or not _finite(sample_strike)
            or sample_strike != strike
        ):
            continue
        try:
            age_seconds = (timestamp - sample_time).total_seconds()
        except TypeError:
            continue
        if age_seconds <= 0:
            continue

        for target_seconds in (60, 180):
            distance = abs(age_seconds - target_seconds)
            if distance <= tolerance_seconds:
                previous = selected.get(target_seconds)
                if previous is None or distance < previous[0]:
                    selected[target_seconds] = (distance, float(sample_iv), float(age_seconds))

    one_minute = selected.get(60)
    three_minute = selected.get(180)
    return (
        (one_minute[1], one_minute[2]) if one_minute is not None else (None, None),
        (three_minute[1], three_minute[2]) if three_minute is not None else (None, None),
    )


def select_iv_velocity_samples(
    history: Iterable[tuple],
    timestamp: datetime,
    strike: Optional[float],
    tolerance_seconds: int = 30,
) -> Tuple[Optional[float], Optional[float]]:
    """Return fresh same-strike IV samples near one and three minutes before a candle."""
    (iv_1m, _), (iv_3m, _) = select_iv_velocity_samples_with_age(
        history, timestamp, strike, tolerance_seconds
    )
    return iv_1m, iv_3m


def compute_3strike_expansion(
    symbol: str, spot_now: float, spot_3m: float, atm_strike: float, strike_step: float,
    side: int, strikes_now: dict, strikes_3m: dict, basket_now: float, basket_5m: float,
    actual_dt_sec: float = 180.0,
    *, quality=None,
) -> dict:
    """Score validated same-expiry quotes keyed by absolute strike. Theta is daily."""
    if side not in (-1, 1) or not 150 <= actual_dt_sec <= 210:
        raise ValueError('Invalid option side or three-minute sample age')
    leg = 'ce' if side == 1 else 'pe'

    def synthetic(quotes: dict) -> float:
        atm = quotes[atm_strike]
        return atm_strike + atm['ce_mid'] - atm['pe_mid']

    d_spot = (spot_now - spot_3m) * side
    d_synth = (synthetic(strikes_now) - synthetic(strikes_3m)) * side
    sync = 1.0
    if d_spot >= 5.0 * actual_dt_sec / 180.0:
        sync = min(1.3, max(0.0, d_synth / d_spot))

    pulse = (basket_now - basket_5m) / basket_5m * 100 if basket_5m > 0 else 0.0
    basket_score = min(1.0, max(0.0, 1.0 + pulse / 3.5))

    cap, gain = {}, {}
    measured_caps = 0
    for k in (-1, 0, 1):
        strike = atm_strike + side * k * strike_step
        now, old = strikes_now[strike], strikes_3m[strike]
        prior = old[leg + '_mid']
        change = now[leg + '_mid'] - prior
        delta = (abs(now[leg + '_delta']) + abs(old[leg + '_delta'])) / 2
        theta_cost = abs(now.get(leg + '_theta', 0.0)) * (3.0 / 1440.0)
        expected = delta * max(d_synth, 0.0) - theta_cost
        cap[k] = 0.70
        if d_synth >= 5.0 and expected >= 1.5:
            measured_caps += 1
            cap[k] = min(1.5, max(0.0, change / expected))
        gain[k] = change / prior if prior > 0 else 0.0

    accel = gain[1] / gain[-1] if d_synth >= 5.0 and gain[-1] > 0.01 else 1.0
    accel_score = min(1.0, max(0.0, accel / 1.15))
    score = round(min(sum(cap.values()) / 3, 1.0) * 35 + min(sync, 1.0) * 30
                  + basket_score * 20 + accel_score * 15)

    if score < 45 or sync < 0.70:
        status, color = 'SUPPRESSED', 'rose'
    elif score >= 75 and sync >= 0.85:
        status, color = 'EXPANSION', 'emerald'
    else:
        status, color = 'NEUTRAL', 'amber'

    if quality is not None:
        quality.update(
            measured_movement=abs(gain[0]) >= .001,
            favourable_movement=gain[0] >= .001 and sum(g > 0 for g in gain.values()) >= 2,
            fallback_derived=status == 'EXPANSION' and (
                d_spot < 5.0 * actual_dt_sec / 180.0 or measured_caps < 2),
        )

    if status == 'SUPPRESSED':
        best = 'SKIP (SUPPRESSED)'
    elif cap[1] >= 0.75 and accel >= 1.10:
        best = 'ATM / ATM+1'
    elif cap[-1] >= 0.70:
        best = 'ATM-1 ONLY'
    else:
        best = 'ATM'

    return {
        'id': f'{symbol}:{leg.upper()}', 'symbol': symbol, 'option_type': leg.upper(),
        'score': score, 'status': status, 'border_color': color, 'best_strike': best,
        'synth_sync': round(sync, 2), 'basket_chg_pct': round(pulse, 2),
        'cap_itm1': round(cap[-1], 2), 'cap_atm': round(cap[0], 2),
        'cap_otm1': round(cap[1], 2), 'otm_accel': round(accel, 2),
    }
