"""Observable MANM-176 pricing, sizing and provider-boundary regressions."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from config_profiles import EXPIRY_CONFIG, NON_EXPIRY_CONFIG, TuningConfig
from models import AresSignal, Direction, OptionGreeks, SetupType
from options_math import (
    _expected_move_diagnostics, attach_options_sizing, build_option_bracket, calculate_affordable_lots,
    calculate_greek_premium_translation, calculate_lots, calculate_points,
    calculate_risk_amount, fetch_dhan_capital, find_optimal_strike,
    option_sizing_context, option_sizing_summary, process_options_calculation,
    project_option_premium, round_to_tick, select_iv_velocity_samples,
    translate_to_premium, validate_capital,
)


def make_signal(direction=Direction.BULLISH):
    sign = 1 if direction == Direction.BULLISH else -1
    return AresSignal(SetupType.FAILED_BREAKOUT, direction, 24000,
                      24000 - sign * 10, 24000 + sign * 20, 24000 + sign * 40,
                      'HIGH', [], datetime(2026, 10, 15, 10), 24000,
                      'CE' if sign == 1 else 'PE')


def make_row(strike=24000, delta=.5, **overrides):
    row = {'strike': strike, 'expiry_date': '2026-10-15', 'underlying_spot': 24000}
    for side, sign in [('ce', 1), ('pe', -1)]:
        row.update({f'{side}_security_id': '40710' if sign == 1 else '40711',
                    f'{side}_ltp': 100, f'{side}_delta': sign * delta,
                    f'{side}_gamma': .002, f'{side}_theta': -10,
                    f'{side}_vega': 4, f'{side}_iv': 15,
                    f'{side}_bid': 99.95, f'{side}_ask': 100.05})
    row.update(overrides)
    return row


@pytest.mark.parametrize('direction', [Direction.BULLISH, Direction.BEARISH])
def test_atm_selection_is_closest_absolute_delta_without_otm_bias(direction):
    result = find_optimal_strike(direction.value, [make_row(24050, .45), make_row(24000, .51)])
    assert result[0] == 24000
    assert result[3].delta == (.51 if direction == Direction.BULLISH else -.51)


def test_deep_itm_is_eligible_if_no_nearer_atm_exists():
    assert find_optimal_strike('BULLISH', [make_row(delta=.8)])[0] == 24000


@pytest.mark.parametrize('spot,delta,expected', [(50,.5,27.5),(-50,-.5,27.5),(-10,.5,-4.9),(10,-.5,-4.9)])
def test_signed_second_order_projection(spot, delta, expected):
    assert calculate_greek_premium_translation(spot, delta, .002) == pytest.approx(expected)


@pytest.mark.parametrize('capital', [None, -39.19, 0, float('nan'), float('inf'), True, 'invalid'])
def test_invalid_capital_never_produces_lots(capital):
    assert validate_capital(capital) == (0.0, False)
    assert calculate_risk_amount(capital, 4) == 0
    assert calculate_lots(capital, 5, 65) == 0
    assert calculate_affordable_lots(capital, 100, 65) == 0
    bracket = build_option_bracket(make_signal(), [make_row()], capital, TuningConfig())
    assert (bracket.is_valid, bracket.lots, bracket.rejection_reason) == (False, 0, 'NO_AVAILABLE_CAPITAL')


@pytest.mark.parametrize('direction', [Direction.BULLISH, Direction.BEARISH])
@pytest.mark.parametrize('capital', [0, None, -39.19, float('nan'), float('inf'), True, 'invalid', 1])
def test_option_prices_do_not_depend_on_available_capital(direction, capital):
    signal = make_signal(direction)
    funded = build_option_bracket(signal, [make_row()], 100000, TuningConfig())
    unfunded = build_option_bracket(signal, [make_row()], capital, TuningConfig())
    for field in ('security_id', 'expiry_date', 'strike', 'greeks', 'entry_limit',
                  'catastrophic_opt_sl', 'target_1', 'target_2', 'risk_loss_pts'):
        assert getattr(unfunded, field) == getattr(funded, field)
    assert (unfunded.lots, unfunded.affordable_lots, unfunded.is_valid) == (0, 0, False)


@pytest.mark.asyncio
@pytest.mark.parametrize('response, status', [
    ({'status': 'success', 'data': {'availabelBalance': 0}}, 'NO_AVAILABLE_CAPITAL'),
    ({'status': 'failure'}, 'NO_AVAILABLE_CAPITAL'),
    ({'status': 'success', 'data': {'availabelBalance': 1}}, 'INSUFFICIENT_CAPITAL_OR_RISK_BUDGET'),
])
async def test_unfunded_signal_retains_prices_in_context_and_summary(response, status):
    client = MagicMock()
    client.get_fund_limits.return_value = response
    signal = make_signal()
    await process_options_calculation(signal, [make_row()], client, TuningConfig())
    context = signal.market_context['options_sizing']
    assert (context['entry_limit'], signal.option_sl, signal.option_target,
            context['target_2']) == (100.05, 90.5, 110.4, 121.6)
    assert context['suggested_lots'] == 0
    assert signal.options_sizing_status == status
    summary = option_sizing_summary(signal)
    assert 'Option Sizing: 0 lots' in summary
    for price in ('100.05', '90.50', '110.40', '121.60'):
        assert price in summary


@pytest.mark.parametrize('direction', [Direction.BULLISH, Direction.BEARISH])
def test_complete_bracket_uses_signed_greeks_ticks_and_risk_floor(direction):
    bracket = build_option_bracket(make_signal(direction), [make_row()], 100000, TuningConfig())
    assert bracket.is_valid
    assert bracket.entry_limit == 100.05
    assert bracket.catastrophic_opt_sl == 90.5
    assert bracket.target_1 == 110.4
    assert bracket.target_2 == 121.6
    assert bracket.risk_loss_pts >= 5
    for price in (bracket.entry_limit, bracket.catastrophic_opt_sl, bracket.target_1, bracket.target_2):
        assert price / .05 == pytest.approx(round(price / .05))
    assert 0 <= bracket.lots <= 10


@pytest.mark.parametrize('field,value', [('ce_delta',None),('ce_delta',-.5),('ce_delta',1.1),
    ('ce_ltp',0),('ce_ltp',float('nan')),('ce_gamma',None),('ce_gamma',-1),
    ('ce_theta',float('inf')),('ce_vega',None),('ce_iv',None),('ce_security_id',None),
    ('expiry_date',None),('expiry_date','2026-10-14')])
@pytest.mark.parametrize('capital', [0, 100000])
def test_bad_quote_is_rejected_without_fabrication(field,value,capital):
    bracket = build_option_bracket(make_signal(), [make_row(**{field:value})], capital, TuningConfig())
    assert not bracket.is_valid
    assert bracket.lots == 0
    assert bracket.rejection_reason == 'INVALID_DATA'


def test_nearest_current_expiry_is_selected_before_delta_ranking():
    rows = [make_row(24050,.48), make_row(24000,.5,expiry_date='2026-10-22')]
    assert build_option_bracket(make_signal(), rows, 100000, TuningConfig()).strike == 24050


def test_entry_cap_and_spread_are_included_in_risk():
    bracket = build_option_bracket(make_signal(), [make_row(ce_ask=101,ce_bid=99)], 100000, TuningConfig())
    assert bracket.entry_limit == 100.5
    assert bracket.risk_loss_pts >= 7.4


@pytest.mark.parametrize('direction', [Direction.BULLISH, Direction.BEARISH])
@pytest.mark.parametrize('capital', [0, 100000])
def test_theta_rr_does_not_reject_prices_or_lot_suggestion(direction, capital):
    signal = make_signal(direction)
    baseline = build_option_bracket(signal, [make_row()], capital, TuningConfig())
    side = signal.option_type.lower()
    bracket = build_option_bracket(signal, [make_row(**{f'{side}_theta': -200})], capital, TuningConfig())
    assert bracket.projected_target_1 - bracket.entry_limit < bracket.risk_loss_pts
    for field in ('entry_limit', 'catastrophic_opt_sl', 'target_1', 'target_2',
                  'lots', 'is_valid', 'rejection_reason'):
        assert getattr(bracket, field) == getattr(baseline, field)


def test_low_premium_cannot_create_inverted_stop():
    bracket = build_option_bracket(make_signal(), [make_row(ce_ltp=1,ce_ask=1.05,ce_bid=.95)],100000,TuningConfig())
    assert bracket.rejection_reason == 'SL_TOO_TIGHT'
    assert bracket.catastrophic_opt_sl < bracket.entry_limit


def test_iv_velocity_samples_require_fresh_one_and_three_minute_same_strike_history():
    current = datetime(2026, 11, 5, 9, 20)
    history = [
        (current - timedelta(minutes=3), 14.8, 24400.0),
        (current - timedelta(minutes=1), 15.0, 24400.0),
        (current - timedelta(minutes=1), 15.4, 24500.0),
    ]

    assert select_iv_velocity_samples(history, current, 24400.0) == (15.0, 14.8)
    assert select_iv_velocity_samples(history, current, 24500.0) == (15.4, None)


@pytest.mark.parametrize(("history", "expected"), [
    ([], (None, None)),
    ([(datetime(2026, 11, 5, 9, 10), 15.0, 24400.0)], (None, None)),
    ([
        (datetime(2026, 11, 5, 9, 19), 15.0, 24400.0),
        (datetime(2026, 11, 5, 9, 15), 14.8, 24400.0),
    ], (15.0, None)),
])
def test_iv_velocity_samples_reject_missing_or_stale_comparison_points(history, expected):
    assert select_iv_velocity_samples(
        history, datetime(2026, 11, 5, 9, 20), 24400.0
    ) == expected


@pytest.mark.parametrize('field,value', [
    ('options_max_lots_cap', -1), ('options_max_lots_cap', float('inf')),
    ('nifty_lot_size', 0), ('risk_per_trade_pct', float('nan')), ('options_slippage_buffer_pts', -1),
    ('options_delta_min', 0), ('options_delta_max', 0.4), ('options_delta_min', 0.6),
    ('options_max_atm_strikes', 0), ('options_max_atm_strikes', True), ('strike_interval', 0),
])
def test_invalid_sizing_configuration_is_fail_closed(field,value):
    config = TuningConfig()
    setattr(config,field,value)
    bracket = build_option_bracket(make_signal(),[make_row()],100000,config)
    assert not bracket.is_valid
    assert bracket.rejection_reason == 'INVALID_SIZING_CONFIG'
    if field in ('options_delta_min', 'options_delta_max', 'options_max_atm_strikes', 'strike_interval'):
        assert find_optimal_strike('BULLISH', [make_row()], config=config) == (None, None, None, None, None)


@pytest.mark.asyncio
async def test_capital_zero_is_not_overwritten_by_alias_or_default():
    client = MagicMock()
    client.get_fund_limits.return_value = {'status':'success','data':{'availabelBalance':0,'availableBalance':10000}}
    assert await fetch_dhan_capital(client) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('response', [{'status':'failure'},{'status':'success','data':{}},
    {'status':'success','data':{'availabelBalance':'nan'}}])
async def test_capital_failure_has_no_unverified_default(response):
    client=MagicMock()
    client.get_fund_limits.return_value=response
    assert await fetch_dhan_capital(client) is None


@pytest.mark.asyncio
async def test_process_attaches_serializable_sizing_and_clears_stale_values():
    client = MagicMock()
    client.get_fund_limits.return_value={'status':'success','data':{'availabelBalance':100000}}
    signal=make_signal()
    await process_options_calculation(signal,[make_row()],client,TuningConfig())
    assert signal.options_sizing_status == 'VALID'
    assert signal.suggested_lots == signal.bracket.lots
    assert option_sizing_context(signal)['greeks']['gamma'] == .002
    await process_options_calculation(signal,[],client,TuningConfig())
    assert signal.options_sizing_status == 'INVALID_DATA'
    assert signal.suggested_lots == 0
    assert signal.option_premium is None


def test_tick_half_rounds_up():
    assert round_to_tick(100.025) == 100.05


@pytest.mark.parametrize('capital,risk,premium,lot_size', [(100000,4,100,65),(-39.19,4,100,65),(100000,0,100,65),(100000,float('inf'),100,65),(100000,4,0,65),(100000,4,100,0),(100000,4,100,65.5)])
def test_sizing_helpers_never_return_negative_or_fractional_lots(capital,risk,premium,lot_size):
    lots = calculate_lots(calculate_risk_amount(capital,risk),5,lot_size)
    affordable = calculate_affordable_lots(capital,premium,lot_size)
    assert isinstance(lots,int) and lots >= 0
    assert isinstance(affordable,int) and affordable >= 0


def test_lots_obey_cap_risk_and_affordability():
    bracket = build_option_bracket(make_signal(),[make_row()],1000000,TuningConfig(options_max_lots_cap=2))
    assert bracket.lots == 2
    assert bracket.uncapped_suggested_lots > bracket.lots
    assert bracket.lots * bracket.lot_size * bracket.entry_limit <= bracket.capital
    assert bracket.lots * bracket.lot_size * bracket.risk_loss_pts <= bracket.capital * .04


def test_invalid_current_expiry_does_not_fall_through_to_valid_next_expiry():
    rows=[make_row(ce_gamma=None),make_row(expiry_date='2026-10-22')]
    assert not build_option_bracket(make_signal(),rows,100000,TuningConfig()).is_valid


def test_projection_references_chain_spot_and_leaves_engine_geometry_unchanged():
    signal=make_signal()
    bracket=build_option_bracket(signal,[make_row(underlying_spot=24001)],100000,TuningConfig())
    assert bracket.target_1 == round_to_tick(100 + .5 * 19 + .001 * 19 ** 2)
    assert signal.stop_loss == 23990
    assert signal.target_1 == 24020


def test_missing_book_uses_ltp_buffer_without_fabricating_quotes():
    bracket=build_option_bracket(make_signal(),[make_row(ce_ask=None,ce_bid=None)],100000,TuningConfig())
    assert bracket.entry_limit == 100.5
    assert bracket.reference_premium == 100


@pytest.mark.parametrize('updates',[{'ce_bid':101,'ce_ask':100},{'ce_bid':float('nan')}, {'ce_ask':0}])
def test_bad_book_rejects_bracket(updates):
    assert not build_option_bracket(make_signal(),[make_row(**updates)],100000,TuningConfig()).is_valid


def test_rounding_cannot_collapse_targets_into_an_executable_bracket():
    signal=make_signal()
    signal.target_1=24000.01
    signal.target_2=24000.02
    assert build_option_bracket(signal,[make_row()],100000,TuningConfig()).rejection_reason == 'INVALID_BRACKET_ORDERING'


def test_extreme_finite_values_fail_closed_without_projection_overflow():
    signal=make_signal()
    signal.trigger_price=1e308
    signal.stop_loss=1e307
    signal.target_1=1.1e308
    signal.target_2=1.2e308
    bracket=build_option_bracket(signal,[make_row(underlying_spot=1e308,ce_gamma=1e308)],100000,TuningConfig())
    assert not bracket.is_valid


@pytest.mark.asyncio
async def test_provider_exception_is_unavailable_capital():
    client=MagicMock()
    client.get_fund_limits.side_effect=RuntimeError('offline')
    assert await fetch_dhan_capital(client) is None


def test_legacy_sizing_snapshot_preserves_report_inputs_without_bracket():
    signal = make_signal()
    signal.suggested_lots = 2
    signal.capital = 10000
    signal.option_delta = .5
    signal.option_premium = 100
    signal.option_sl = 95
    signal.option_target = 110
    signal.risk_pct = 4
    context = option_sizing_context(signal)
    assert {key: context[key] for key in ('capital', 'delta', 'premium', 'option_sl', 'option_target', 'risk_pct')} == {
        'capital': 10000, 'delta': .5, 'premium': 100, 'option_sl': 95, 'option_target': 110, 'risk_pct': 4,
    }
    assert 'Option Sizing: 2 lots' in option_sizing_summary(signal)


@pytest.mark.parametrize('lots', [None, -1, float('nan'), float('inf'), 1.5, True, '2'])
def test_legacy_snapshot_rejects_invalid_lots_and_handles_absent_status(lots):
    signal = make_signal()
    signal.suggested_lots = lots
    signal.options_sizing_status = None
    assert option_sizing_context(signal)['suggested_lots'] == 0
    assert 'Option Sizing: 0 lots' in option_sizing_summary(signal)


@pytest.mark.asyncio
async def test_bracket_snapshot_exposes_legacy_report_aliases():
    signal = make_signal()
    client = MagicMock()
    client.get_fund_limits.return_value = {'status': 'success', 'data': {'availableBalance': 100000}}
    await process_options_calculation(signal, [make_row()], client, TuningConfig())
    context = option_sizing_context(signal)
    assert context['delta'] == context['option_delta'] == .5
    assert context['premium'] == context['option_premium'] == 100
    assert f'Option Sizing: {signal.bracket.lots} lots' in option_sizing_summary(signal)


def test_high_premium_overflow_fails_closed_without_decimal_exception():
    bracket = build_option_bracket(make_signal(), [make_row(ce_ltp=1e308, ce_ask=None, ce_bid=None)], 100000, TuningConfig())
    assert not bracket.is_valid
    assert bracket.lots == 0


def test_theta_horizon_only_gates_feasibility_without_changing_instantaneous_risk():
    immediate = build_option_bracket(make_signal(), [make_row()], 100000, TuningConfig(options_holding_horizon_minutes=0))
    later = build_option_bracket(make_signal(), [make_row()], 100000, TuningConfig(options_holding_horizon_minutes=30))
    assert immediate.is_valid and later.is_valid
    assert immediate.projected_target_1 > later.projected_target_1
    assert (immediate.lots, immediate.risk_loss_pts, immediate.target_1) == (later.lots, later.risk_loss_pts, later.target_1)


def test_scenario_projection_applies_theta_and_vega_without_mutating_greeks():
    greeks = OptionGreeks(-.5, .002, -10, 4, 15)
    assert project_option_premium(-20, greeks, .04, -2) == pytest.approx(2)
    assert project_option_premium(-20, greeks) == pytest.approx(10.4)


@pytest.mark.parametrize('days,iv_change', [(-1, 0), (float('nan'), 0), (0, float('inf'))])
def test_invalid_scenario_inputs_are_rejected(days, iv_change):
    with pytest.raises(ValueError):
        project_option_premium(20, OptionGreeks(.5, .002, -10, 4, 15), days, iv_change)


def test_expiry_day_iv_diagnostic_uses_fractional_calendar_time_and_is_non_blocking():
    signal = make_signal()
    bracket = build_option_bracket(signal, [make_row(ce_vega=0.0)], 100000, TuningConfig())
    assert bracket.expected_move_iv == pytest.approx(24000 * .15 * ((5 + 40 / 60) / (365 * 24)) ** .5)
    assert bracket.expected_move_straddle == 250
    assert bracket.iv_feed_warning == 'IV_FEED_STALE'
    assert bracket.is_valid
    signal.bracket = bracket
    assert option_sizing_context(signal)['iv_feed_warning'] == 'IV_FEED_STALE'


def test_expiry_day_iv_diagnostic_uses_vega_implied_time_for_live_0dte_chains():
    """Live 0DTE #736 and #738 match straddle move via vega-implied T; stale IV still warns."""
    ist = timezone(timedelta(hours=5, minutes=30))
    sig_736 = AresSignal(
        SetupType.OI_WALL_REJECTION, Direction.BEARISH, 25838.5,
        25854.5, 25813.5, 25798.5, 'MEDIUM', [],
        datetime(2026, 12, 15, 9, 57, tzinfo=ist), 25850, 'PE',
    )
    row_736 = make_row(
        strike=25850, delta=0.51119, expiry_date='2026-12-15', underlying_spot=25838.5,
        ce_ltp=67.80, pe_ltp=76.45, pe_bid=76.20, pe_ask=76.45,
        pe_gamma=0.00216, pe_theta=-74.55872, pe_vega=3.69678, pe_iv=19.87256562672104,
    )
    bracket_736 = build_option_bracket(sig_736, [row_736], 54918.36, EXPIRY_CONFIG)
    assert bracket_736.is_valid
    assert bracket_736.lots == 2
    assert bracket_736.catastrophic_opt_sl == 66.80
    assert bracket_736.iv_feed_warning is None
    assert bracket_736.expected_move_straddle == pytest.approx(180.3125)
    assert abs(bracket_736.expected_move_iv - bracket_736.expected_move_straddle) / bracket_736.expected_move_straddle <= 0.10

    sig_738 = AresSignal(
        SetupType.EXHAUSTION_REVERSAL, Direction.BULLISH, 25857.4,
        25839.4, 25881.4, 25902.4, 'MEDIUM', [],
        datetime(2026, 12, 15, 10, 57, tzinfo=ist), 25850, 'CE',
    )
    row_738 = make_row(
        strike=25850, delta=0.52119, expiry_date='2026-12-15', underlying_spot=25857.4,
        ce_ltp=55.20, pe_ltp=56.20, ce_bid=55.00, ce_ask=55.30,
        ce_gamma=0.00307, ce_theta=-64.17209, ce_vega=3.52664, ce_iv=14.68160429396613,
    )
    bracket_738 = build_option_bracket(sig_738, [row_738], 52804.29, EXPIRY_CONFIG)
    assert bracket_738.is_valid
    assert bracket_738.lots == 1
    assert bracket_738.catastrophic_opt_sl == 44.50
    assert bracket_738.iv_feed_warning is None
    assert bracket_738.expected_move_straddle == pytest.approx(139.25)
    assert abs(bracket_738.expected_move_iv - bracket_738.expected_move_straddle) / bracket_738.expected_move_straddle <= 0.10

    # Stale/corrupted IV still emits IV_FEED_STALE even with valid vega.
    stale_diag = _expected_move_diagnostics(sig_736, [{**row_736, 'pe_iv': 1.0}])
    assert stale_diag['iv_feed_warning'] == 'IV_FEED_STALE'

    # Invalid or boundary delta/vega falls back cleanly to fractional calendar time.
    base_sig = make_signal()
    cal_diag = _expected_move_diagnostics(base_sig, [make_row(ce_vega=None)])
    for overrides in ({'ce_delta': 0.0}, {'ce_delta': 1.0}, {'ce_delta': None}, {'ce_vega': 0.0}):
        fallback_diag = _expected_move_diagnostics(base_sig, [make_row(**overrides)])
        assert fallback_diag['expected_move_iv'] == pytest.approx(cal_diag['expected_move_iv'])


def test_diagnostic_timezone_conversion_preserves_same_instant():
    signal = make_signal()
    naive = build_option_bracket(signal, [make_row(ce_vega=0.0)], 100000, TuningConfig())
    signal.timestamp = signal.timestamp.replace(tzinfo=timezone(timedelta(hours=5, minutes=30))).astimezone(timezone.utc)
    aware = build_option_bracket(signal, [make_row(ce_vega=0.0)], 100000, TuningConfig())
    assert aware.expected_move_iv == naive.expected_move_iv


def test_missing_iv_keeps_straddle_diagnostic_without_fabricated_execution_iv():
    bracket = build_option_bracket(make_signal(), [make_row(ce_iv=None)], 100000, TuningConfig())
    assert bracket.expected_move_straddle == 250
    assert bracket.expected_move_iv is None
    assert bracket.greeks is None
    assert not bracket.is_valid


def test_contract_cannot_execute_at_or_after_expiry_close():
    signal = make_signal()
    signal.timestamp = datetime(2026, 10, 15, 15, 40)
    bracket = build_option_bracket(signal, [make_row()], 100000, TuningConfig())
    assert not bracket.is_valid
    assert bracket.expected_move_iv is None


def test_entry_tick_rounding_never_exceeds_slippage_ceiling():
    config = TuningConfig(options_slippage_buffer_pts=.53)
    result = build_option_bracket(make_signal(),[make_row(ce_ask=101,ce_bid=100)],100000,config)
    assert result.is_valid
    assert result.entry_limit == 100.5


def test_calculate_points():
    assert calculate_points(100.0, 95.0) == 5.0
    assert calculate_points(95.0, 100.0) == 5.0


def test_translate_to_premium():
    assert translate_to_premium(10.0, 0.5) == 5.0
    assert translate_to_premium(10.0, -0.5) == 5.0


@pytest.mark.parametrize("spot_delta,delta,gamma", [
    (float("nan"), 0.5, 0.002),
    (10.0, float("inf"), 0.002),
    (10.0, 0.5, -0.001),
])
def test_calculate_greek_premium_translation_invalid(spot_delta, delta, gamma):
    with pytest.raises(ValueError, match="requires finite inputs and nonnegative gamma"):
        calculate_greek_premium_translation(spot_delta, delta, gamma)


@pytest.mark.parametrize("price,tick_size", [
    (float("nan"), 0.05),
    (100.0, float("nan")),
    (100.0, 0.0),
    (100.0, -0.05),
])
def test_round_to_tick_invalid(price, tick_size):
    with pytest.raises(ValueError, match="Price and positive tick size must be finite"):
        round_to_tick(price, tick_size)


@pytest.mark.asyncio
async def test_fetch_dhan_capital_data_not_dict():
    client = MagicMock()
    client.get_fund_limits.return_value = {"status": "success", "data": "invalid_not_a_dict"}
    assert await fetch_dhan_capital(client) is None


@pytest.mark.parametrize("direction,chain_arg", [
    ("SIDEWAYS", [make_row()]),
    ("BULLISH", "not_a_list"),
])
def test_find_optimal_strike_invalid_direction_or_chain(direction, chain_arg):
    assert find_optimal_strike(direction, chain_arg) == (None, None, None, None, None)


def test_expected_move_diagnostics_edge_cases():
    signal = make_signal()
    # 1. full_chain not a list (line 173)
    assert _expected_move_diagnostics(signal, "not_a_list") == {}

    # 2. No matching expiry rows with strike > 0 (line 184)
    row_no_strike = {"strike": 0, "expiry_date": "2026-10-15"}
    assert _expected_move_diagnostics(signal, [row_no_strike]) == {}

    # 3. underlying_spot non-finite or <= 0 (line 188)
    row_bad_spot = make_row(underlying_spot=-100)
    assert _expected_move_diagnostics(signal, [row_bad_spot]) == {}

    # 4. Non-finite iv_move (line 196)
    row_huge = make_row(underlying_spot=1e300, ce_iv=1e300)
    diag = _expected_move_diagnostics(signal, [row_huge])
    assert diag.get("expected_move_iv") is None


def test_build_option_bracket_invalid_levels_and_geometry():
    # line 226: non-finite or non-positive levels
    sig_bad_sl = make_signal()
    sig_bad_sl.stop_loss = -10
    bracket_bad = build_option_bracket(sig_bad_sl, [make_row()], 100000, TuningConfig())
    assert bracket_bad.rejection_reason == "INVALID_DATA"

    # line 231: misordered geometry
    sig_bad_geo = make_signal()
    sig_bad_geo.stop_loss = 24005
    bracket_geo = build_option_bracket(sig_bad_geo, [make_row()], 100000, TuningConfig())
    assert bracket_geo.rejection_reason == "INVALID_BRACKET_ORDERING"


def test_option_sizing_summary_invalid_bracket():
    signal = make_signal()
    signal.bracket = replace(build_option_bracket(signal, [make_row()], 100000, TuningConfig()),
                             is_valid=False, rejection_reason="SL_TOO_TIGHT")
    assert "Limit 100.05" in option_sizing_summary(signal)


def test_summary_reports_genuinely_unavailable_quote_data():
    signal = make_signal()
    signal.bracket = build_option_bracket(signal, [], 100000, TuningConfig())
    assert option_sizing_summary(signal) == 'Option sizing unavailable: INVALID_DATA'


@pytest.mark.parametrize('capital', [0, 100000])
@pytest.mark.parametrize('theta', [-1e308, 1e308])
def test_overflowed_diagnostic_does_not_reject_or_hide_option_values(capital, theta):
    import json
    signal = make_signal()
    config = TuningConfig(options_holding_horizon_minutes=1e308)
    baseline = build_option_bracket(signal, [make_row()], capital, TuningConfig())
    bracket = build_option_bracket(signal, [make_row(ce_theta=theta)], capital, config)
    assert bracket.projected_target_1 is None
    for field in ('entry_limit', 'catastrophic_opt_sl', 'target_1', 'target_2',
                  'lots', 'is_valid', 'rejection_reason'):
        assert getattr(bracket, field) == getattr(baseline, field)
    signal.bracket = bracket
    json.dumps(option_sizing_context(signal), allow_nan=False)
    assert 'Limit 100.05' in option_sizing_summary(signal)


@pytest.mark.parametrize('spot_ordering', [True, False])
def test_ordering_check_does_not_hide_calculated_prices_or_lots(spot_ordering):
    signal = make_signal()
    row = make_row()
    if spot_ordering:
        signal.stop_loss = 24005
    else:
        row.update(ce_ltp=0.05, ce_ask=0.05, ce_bid=0.05)
    signal.bracket = build_option_bracket(signal, [row], 100000, TuningConfig())
    assert signal.bracket.rejection_reason == 'INVALID_BRACKET_ORDERING'
    assert signal.bracket.lots == (8 if spot_ordering else 10)
    assert not signal.bracket.is_valid
    assert ('8 lots' if spot_ordering else '10 lots') in option_sizing_summary(signal)


def test_stale_deep_itm_with_detached_ltp_never_beats_atm_045_055_strike():
    """Regression for Signal #669: deep-ITM 27950 PE with stale LTP and inverted ask must be rejected."""
    signal = AresSignal(
        SetupType.OI_WALL_REJECTION, Direction.BEARISH, 25890.45,
        25906.45, 25865.45, 25619.0, 'MEDIUM', [],
        datetime(2026, 11, 26, 12, 53), 25900, 'PE',
    )
    deep_itm_stale = make_row(
        strike=27950, delta=.51458, expiry_date='2026-12-01', underlying_spot=25890.45,
        pe_ltp=4864.70, pe_ask=2097.35, pe_bid=2090.0, pe_iv=291.91, pe_gamma=.00004,
    )
    atm_row = make_row(
        strike=25900, delta=.52, expiry_date='2026-12-01', underlying_spot=25890.45,
        pe_ltp=150.0, pe_ask=150.5, pe_bid=149.5, pe_iv=15.0, pe_gamma=.0008,
    )
    strike, opt_type, _, _, _ = find_optimal_strike('BEARISH', [deep_itm_stale, atm_row])
    assert (strike, opt_type) == (25900, 'PE')

    bracket = build_option_bracket(signal, [deep_itm_stale, atm_row], 100000, TuningConfig())
    assert bracket.is_valid
    assert bracket.strike == 25900
    assert bracket.catastrophic_opt_sl < bracket.entry_limit < bracket.target_1 < bracket.target_2


def test_deep_itm_outside_configured_atm_window_is_rejected():
    deep_itm_stale = make_row(
        strike=27950, delta=.51458, expiry_date='2026-10-15', underlying_spot=25890.45,
        pe_ltp=4864.70, pe_ask=2097.35, pe_bid=2090.0, pe_iv=291.91,
    )
    assert find_optimal_strike('BEARISH', [deep_itm_stale]) == (None, None, None, None, None)

    two_strikes_away = make_row(
        strike=26000, delta=.52, expiry_date='2026-10-15', underlying_spot=25900.0,
        pe_ltp=240.0, pe_ask=240.5, pe_bid=239.5,
    )
    assert find_optimal_strike(
        'BEARISH', [two_strikes_away], config=TuningConfig(options_max_atm_strikes=1, strike_interval=50),
    ) == (None, None, None, None, None)
    assert find_optimal_strike(
        'BEARISH', [two_strikes_away], config=TuningConfig(options_max_atm_strikes=2, strike_interval=50),
    )[0] == 26000


def test_045_055_delta_band_preferred_over_higher_delta_and_expiry_atm_fallback_works():
    band_row = make_row(strike=25950, delta=.54, underlying_spot=25890.0, pe_ltp=210.0, pe_ask=210.5, pe_bid=209.5)
    higher_delta = make_row(strike=25900, delta=.58, underlying_spot=25890.0, pe_ltp=190.0, pe_ask=190.5, pe_bid=189.5)
    # Closer to 0.50 and within 0.45-0.55 beats 0.58 even if 0.58 is closer in strike points.
    assert find_optimal_strike('BEARISH', [higher_delta, band_row])[0] == 25950

    # Expiry-day ATM strike slightly above 0.55 still falls back cleanly when no [0.45, 0.55] exists.
    expiry_atm = make_row(strike=25350, delta=.561, underlying_spot=25362.45, ce_ltp=63.35, ce_ask=63.5, ce_bid=63.2)
    assert find_optimal_strike('BULLISH', [expiry_atm])[0] == 25350


def test_attach_options_sizing_preserves_detector_strike_on_invalid_data():
    signal = make_signal()
    signal.strike_to_trade = 24000
    signal.option_type = 'CE'
    bad_bracket = build_option_bracket(
        signal, [make_row(strike=24050, ce_ltp=1, ce_ask=1.05, ce_bid=.95)], 100000, TuningConfig(),
    )
    assert bad_bracket.strike == 24050
    assert bad_bracket.rejection_reason == 'SL_TOO_TIGHT'
    attach_options_sizing(signal, bad_bracket, TuningConfig())
    assert signal.options_sizing_status == 'INVALID_DATA'
    assert signal.strike_to_trade == 24000


def test_trade_4353_favorable_stale_spot_rejects_with_invalid_bracket_stale_spot():
    """Live trade #4353 (2026-12-02 12:50 IST): +17.25pt (+69% of 25pt T1) drift before fetch_chain."""
    signal = AresSignal(
        SetupType.OI_WALL_REJECTION, Direction.BULLISH, 25614.50,
        25598.50, 25639.50, 25669.50, 'HIGH', [], datetime(2026, 12, 2, 12, 50), 25600, 'CE',
    )
    row = make_row(
        strike=25600, delta=0.50, expiry_date='2026-12-03', underlying_spot=25631.75,
        ce_ltp=193.60, ce_bid=193.10, ce_ask=194.10, ce_gamma=0.002,
    )
    bracket = build_option_bracket(signal, [row], 100000, TuningConfig())
    assert not bracket.is_valid
    assert bracket.lots == 0
    assert bracket.rejection_reason == 'INVALID_BRACKET_STALE_SPOT'

    attach_options_sizing(signal, bracket, TuningConfig())
    assert signal.options_sizing_status == 'INVALID_DATA'


@pytest.mark.parametrize('direction', [Direction.BULLISH, Direction.BEARISH])
def test_favorable_stale_spot_guard_and_sub_half_boundary(direction):
    sign = 1 if direction == Direction.BULLISH else -1
    opt_type = 'CE' if sign == 1 else 'PE'
    trigger = 25614.55
    signal = AresSignal(
        SetupType.OI_WALL_REJECTION, direction, trigger,
        trigger - sign * 16.0, trigger + sign * 25.10, trigger + sign * 50.10,
        'HIGH', [], datetime(2026, 12, 2, 12, 50), 25600, opt_type,
    )
    # Exact 0.50 * spot_t1_dist (12.55 pts) must reject with INVALID_BRACKET_STALE_SPOT.
    at_half_row = make_row(
        strike=25600, delta=0.50, expiry_date='2026-12-03',
        underlying_spot=trigger + sign * 12.55,
        ce_ltp=150.0, ce_bid=149.5, ce_ask=150.5, pe_ltp=150.0, pe_bid=149.5, pe_ask=150.5,
    )
    bracket_half = build_option_bracket(signal, [at_half_row], 100000, TuningConfig())
    assert not bracket_half.is_valid
    assert bracket_half.rejection_reason == 'INVALID_BRACKET_STALE_SPOT'

    # 0.49 * spot_t1_dist must NOT trigger stale-spot rejection and allows low option R:R.
    below_half_row = make_row(
        strike=25600, delta=0.50, expiry_date='2026-12-03',
        underlying_spot=round(trigger + sign * (0.49 * 25.10), 2),
        ce_ltp=150.0, ce_bid=149.5, ce_ask=150.5, pe_ltp=150.0, pe_bid=149.5, pe_ask=150.5,
    )
    bracket_049 = build_option_bracket(signal, [below_half_row], 100000, TuningConfig())
    assert bracket_049.is_valid
    assert bracket_049.rejection_reason is None
    assert (bracket_049.target_1 - bracket_049.entry_limit) < 0.5 * (bracket_049.entry_limit - bracket_049.catastrophic_opt_sl)

    # With sufficient remaining R:R (1:4 spot geometry), 0.49 * spot_t1_dist produces a valid bracket.
    wide_signal = AresSignal(
        SetupType.FAILED_BREAKOUT, direction, 24000.0,
        24000.0 - sign * 10.0, 24000.0 + sign * 40.0, 24000.0 + sign * 80.0,
        'HIGH', [], datetime(2026, 10, 15, 10), 24000, opt_type,
    )
    wide_row = make_row(strike=24000, delta=0.50, underlying_spot=24000.0 + sign * (0.49 * 40.0))
    bracket_wide = build_option_bracket(wide_signal, [wide_row], 100000, TuningConfig())
    assert bracket_wide.is_valid
    assert bracket_wide.rejection_reason is None


@pytest.mark.parametrize('direction', [Direction.BULLISH, Direction.BEARISH])
def test_low_static_option_t1_rr_is_allowed(direction):
    """MANM-176 ADR: low static option T1 R:R (0.45x drift or gamma-blast setup) must remain valid."""
    sign = 1 if direction == Direction.BULLISH else -1
    opt_type = 'CE' if sign == 1 else 'PE'

    # Case 1: 0.45x favorable drift (< 0.5 * spot_t1_dist) with (t1 - entry) < 0.5 * (entry - sl).
    trigger = 25614.50
    drift_signal = AresSignal(
        SetupType.OI_WALL_REJECTION, direction, trigger,
        trigger - sign * 16.0, trigger + sign * 25.0, trigger + sign * 50.0,
        'HIGH', [], datetime(2026, 12, 2, 12, 50), 25650, opt_type,
    )
    drift_row = make_row(
        strike=25600, delta=0.50, expiry_date='2026-12-03',
        underlying_spot=trigger + sign * (0.45 * 25.0),
        ce_ltp=150.0, ce_bid=149.50, ce_ask=150.50, ce_gamma=0.001,
        pe_ltp=150.0, pe_bid=149.50, pe_ask=150.50, pe_gamma=0.001,
    )
    drift_bracket = build_option_bracket(drift_signal, [drift_row], 100000, TuningConfig())
    assert drift_bracket.is_valid
    assert drift_bracket.rejection_reason is None
    assert drift_bracket.lots > 0
    assert (drift_bracket.target_1 - drift_bracket.entry_limit) < 0.5 * (
        drift_bracket.entry_limit - drift_bracket.catastrophic_opt_sl
    )
    attach_options_sizing(drift_signal, drift_bracket, TuningConfig())
    assert drift_signal.options_sizing_status == 'VALID'

    # Case 2: zero-drift gamma-blast setup with tight T1 and wide structural SL + runner T2.
    gamma_signal = AresSignal(
        SetupType.IV_GATED_BREAKOUT, direction, 25900.0,
        25900.0 - sign * 24.0, 25900.0 + sign * 15.0, 25900.0 + sign * 70.0,
        'HIGH', [], datetime(2026, 12, 1, 10, 0), 25900, opt_type,
    )
    gamma_row = make_row(
        strike=25900, delta=0.50, expiry_date='2026-12-03', underlying_spot=25900.0,
        ce_ltp=105.0, ce_bid=105.0, ce_ask=105.10, ce_gamma=0.001, ce_iv=14.0,
        pe_ltp=105.0, pe_bid=105.0, pe_ask=105.10, pe_gamma=0.001, pe_iv=14.0,
    )
    gamma_bracket = build_option_bracket(gamma_signal, [gamma_row], 100000, TuningConfig())
    assert gamma_bracket.is_valid
    assert gamma_bracket.rejection_reason is None
    assert gamma_bracket.lots > 0
    assert (gamma_bracket.target_1 - gamma_bracket.entry_limit) < 0.5 * (
        gamma_bracket.entry_limit - gamma_bracket.catastrophic_opt_sl
    )
    attach_options_sizing(gamma_signal, gamma_bracket, TuningConfig())
    assert gamma_signal.options_sizing_status == 'VALID'


@pytest.mark.parametrize('direction', [Direction.BULLISH, Direction.BEARISH])
def test_high_premium_6dte_16pt_spot_sl_not_rejected_as_sl_too_tight(direction):
    """Live #4163 / #8069 (6-DTE ~₹200 options): 8% floor capped at 8.0 pts avoids SL_TOO_TIGHT."""
    sign = 1 if direction == Direction.BULLISH else -1
    opt_type = 'CE' if sign == 1 else 'PE'
    trigger = 25612.30
    signal = AresSignal(
        SetupType.OI_WALL_REJECTION, direction, trigger,
        trigger - sign * 16.0, trigger + sign * 25.0, trigger + sign * 37.70,
        'MEDIUM', [], datetime(2026, 12, 2, 13, 55), 25600, opt_type,
    )
    row = make_row(
        strike=25650, delta=0.50595, expiry_date='2026-12-08', underlying_spot=25612.30,
        ce_ltp=198.60, ce_bid=198.65, ce_ask=198.85, ce_gamma=0.00081, ce_vega=13.2, ce_iv=14.70,
        pe_ltp=198.60, pe_bid=198.65, pe_ask=198.85, pe_gamma=0.00081, pe_vega=13.2, pe_iv=14.70,
    )
    # 11.45pt SL drop (>= 8.0pt cap) must pass both with low capital (reference) and funded capital.
    ref_bracket = build_option_bracket(signal, [row], 149.38, TuningConfig())
    assert ref_bracket.rejection_reason == 'INSUFFICIENT_CAPITAL_OR_RISK_BUDGET'
    assert round(ref_bracket.entry_limit - ref_bracket.catastrophic_opt_sl, 2) == 11.45

    funded_bracket = build_option_bracket(signal, [row], 100000.0, TuningConfig())
    assert funded_bracket.is_valid
    assert funded_bracket.rejection_reason is None

    attach_options_sizing(signal, ref_bracket, TuningConfig())
    assert signal.options_sizing_status == 'INSUFFICIENT_CAPITAL_OR_RISK_BUDGET'
    assert signal.strike_to_trade == 25650


def test_sl_too_tight_8pt_cap_boundary_on_high_premium():
    """On entry=200.0, drop=8.00 passes while drop=7.95 rejects as SL_TOO_TIGHT."""
    # drop = 0.50 * spot_sl_dist + 0.10 (spread) + 3.00 (noise) -> spot_sl_dist=9.8 => drop=8.00; 9.6 => 7.90
    row = make_row(
        strike=25650, delta=0.50, expiry_date='2026-12-08', underlying_spot=25650.0,
        ce_ltp=200.0, ce_bid=199.90, ce_ask=200.0, ce_gamma=0.0, ce_vega=13.2, ce_iv=14.0,
        pe_ltp=200.0, pe_vega=13.2,
    )
    ok_sig = AresSignal(
        SetupType.OI_WALL_REJECTION, Direction.BULLISH, 25650.0,
        25650.0 - 9.8, 25675.0, 25700.0, 'HIGH', [], datetime(2026, 12, 2, 13, 55), 25650, 'CE',
    )
    ok_bracket = build_option_bracket(ok_sig, [row], 100000.0, TuningConfig())
    assert ok_bracket.is_valid
    assert round(ok_bracket.entry_limit - ok_bracket.catastrophic_opt_sl, 2) == 8.00

    tight_sig = replace(ok_sig, stop_loss=25650.0 - 9.6)
    tight_bracket = build_option_bracket(tight_sig, [row], 100000.0, TuningConfig())
    assert not tight_bracket.is_valid
    assert tight_bracket.rejection_reason == 'SL_TOO_TIGHT'
    assert round(tight_bracket.entry_limit - tight_bracket.catastrophic_opt_sl, 2) == 7.90


def test_expiry_option_sl_max_loss_pct_caps_0dte_drop_and_skips_stale_iv_surcharge():
    """Live #702 scenario: EXPIRY_CONFIG drops stale-IV surcharge and caps SL drop at 20%."""
    ist = timezone(timedelta(hours=5, minutes=30))
    signal = AresSignal(
        SetupType.OI_WALL_REJECTION, Direction.BEARISH, 25991.65,
        26007.65, 25966.65, 25951.65, 'MEDIUM', [],
        datetime(2026, 12, 8, 13, 40, tzinfo=ist), 26000, 'PE',
    )
    row = make_row(
        strike=26000, delta=0.55742, expiry_date='2026-12-08', underlying_spot=25991.65,
        pe_ltp=41.0, pe_bid=37.50, pe_ask=41.0, pe_gamma=0.002, pe_iv=1.0,
    )
    bracket = build_option_bracket(signal, [row], 100000.0, EXPIRY_CONFIG)
    assert bracket.is_valid
    assert bracket.iv_feed_warning == 'IV_FEED_STALE'
    assert bracket.entry_limit == 41.0
    # 20% of 41.00 = 8.20 -> SL capped at 32.80 (instead of 22.60 / 44.9% drop)
    assert bracket.catastrophic_opt_sl == 32.80
    assert bracket.risk_loss_pts >= abs(-0.55742) * 16.0

    # Non-expiry profile still applies the +1.5 IV_FEED_STALE surcharge and has no % cap.
    non_exp_row = make_row(
        strike=26000, delta=0.55742, expiry_date='2026-12-10', underlying_spot=25991.65,
        pe_ltp=41.0, pe_bid=37.50, pe_ask=41.0, pe_gamma=0.002, pe_iv=1.0,
    )
    non_exp_bracket = build_option_bracket(signal, [non_exp_row], 100000.0, NON_EXPIRY_CONFIG)
    # 0.55742 * 16 - 0.256 + 3.5 (spread) + 3.0 (noise) + 1.5 (stale IV) = 16.66 -> 24.35
    assert non_exp_bracket.iv_feed_warning == 'IV_FEED_STALE'
    assert non_exp_bracket.catastrophic_opt_sl == 24.35


def test_expiry_profile_skips_stale_iv_surcharge_even_below_pct_cap():
    """On EXPIRY_CONFIG when natural SL drop is under 20%, IV_FEED_STALE adds 0.0 pts."""
    ist = timezone(timedelta(hours=5, minutes=30))
    signal = AresSignal(
        SetupType.OI_WALL_REJECTION, Direction.BULLISH, 26000.0,
        25984.0, 26025.0, 26040.0, 'MEDIUM', [],
        datetime(2026, 12, 8, 10, 0, tzinfo=ist), 26000, 'CE',
    )
    row = make_row(
        strike=26000, delta=0.50, expiry_date='2026-12-08', underlying_spot=26000.0,
        ce_ltp=100.0, ce_bid=99.5, ce_ask=100.5, ce_gamma=0.002, ce_iv=1.0,
    )
    bracket = build_option_bracket(signal, [row], 100000.0, EXPIRY_CONFIG)
    assert bracket.is_valid
    assert bracket.iv_feed_warning == 'IV_FEED_STALE'
    # 0.50 * 16 - 0.256 + 1.0 (spread) + 1.5 (expiry noise, 0.0 stale IV) = 10.244 -> 89.75
    assert bracket.catastrophic_opt_sl == 89.75


def test_expiry_sl_cap_respects_min_sl_floor_and_does_not_widen_tight_sl():
    """Low premium (₹15) floors cap at 4.0pt min drop; tight SL still rejects as SL_TOO_TIGHT."""
    ist = timezone(timedelta(hours=5, minutes=30))
    signal = AresSignal(
        SetupType.OI_WALL_REJECTION, Direction.BEARISH, 26000.0,
        26020.0, 25975.0, 25960.0, 'MEDIUM', [],
        datetime(2026, 12, 8, 14, 30, tzinfo=ist), 26000, 'PE',
    )
    low_prem_row = make_row(
        strike=26000, delta=0.50, expiry_date='2026-12-08', underlying_spot=26000.0,
        pe_ltp=15.0, pe_bid=14.75, pe_ask=15.25, pe_gamma=0.002, pe_iv=14.0,
    )
    bracket = build_option_bracket(signal, [low_prem_row], 100000.0, EXPIRY_CONFIG)
    assert bracket.is_valid
    assert bracket.entry_limit == 15.25
    # 20% of 15.25 = 3.05 < 4.00 floor -> floored to 4.00 drop -> 11.25
    assert bracket.catastrophic_opt_sl == 11.25

    # Tiny spot SL (4pt) on entry=100 must still fail SL_TOO_TIGHT, never widened by cap.
    tight_sig = AresSignal(
        SetupType.OI_WALL_REJECTION, Direction.BULLISH, 26000.0,
        25996.0, 26025.0, 26040.0, 'MEDIUM', [],
        datetime(2026, 12, 8, 10, 0, tzinfo=ist), 26000, 'CE',
    )
    high_row = make_row(
        strike=26000, delta=0.50, expiry_date='2026-12-08', underlying_spot=26000.0,
        ce_ltp=100.0, ce_bid=99.75, ce_ask=100.25, ce_gamma=0.002, ce_iv=14.0,
    )
    tight_bracket = build_option_bracket(tight_sig, [high_row], 100000.0, EXPIRY_CONFIG)
    assert not tight_bracket.is_valid
    assert tight_bracket.rejection_reason == 'SL_TOO_TIGHT'

    # Premium <= ₹4.00 floor produces negative cap_sl; SL stays >= 0.05 and rejects SL_TOO_TIGHT.
    tiny_row = make_row(
        strike=26000, delta=0.50, expiry_date='2026-12-08', underlying_spot=26000.0,
        pe_ltp=3.50, pe_bid=3.45, pe_ask=3.50, pe_gamma=0.002, pe_iv=14.0,
    )
    tiny_bracket = build_option_bracket(signal, [tiny_row], 100000.0, EXPIRY_CONFIG)
    assert not tiny_bracket.is_valid
    assert tiny_bracket.catastrophic_opt_sl == 0.05
    assert tiny_bracket.rejection_reason == 'SL_TOO_TIGHT'


@pytest.mark.parametrize('bad_pct', [0.0, -0.1, 1.0, 1.2, float('nan')])
def test_invalid_option_sl_max_loss_pct_rejected(bad_pct):
    ist = timezone(timedelta(hours=5, minutes=30))
    signal = AresSignal(
        SetupType.OI_WALL_REJECTION, Direction.BULLISH, 26000.0,
        25984.0, 26025.0, 26040.0, 'MEDIUM', [],
        datetime(2026, 12, 8, 10, 0, tzinfo=ist), 26000, 'CE',
    )
    row = make_row(strike=26000, delta=0.50, expiry_date='2026-12-08', underlying_spot=26000.0)
    bad_cfg = replace(EXPIRY_CONFIG, option_sl_max_loss_pct=bad_pct)
    bracket = build_option_bracket(signal, [row], 100000.0, bad_cfg)
    assert not bracket.is_valid
    assert bracket.rejection_reason == 'INVALID_SIZING_CONFIG'


@pytest.mark.parametrize('bad_stale_buf', [-0.5, float('nan'), float('inf')])
def test_invalid_option_sl_stale_iv_buffer_pts_rejected(bad_stale_buf):
    ist = timezone(timedelta(hours=5, minutes=30))
    signal = AresSignal(
        SetupType.OI_WALL_REJECTION, Direction.BULLISH, 26000.0,
        25984.0, 26025.0, 26040.0, 'MEDIUM', [],
        datetime(2026, 12, 8, 10, 0, tzinfo=ist), 26000, 'CE',
    )
    row = make_row(strike=26000, delta=0.50, expiry_date='2026-12-08', underlying_spot=26000.0)
    bad_cfg = replace(EXPIRY_CONFIG, option_sl_stale_iv_buffer_pts=bad_stale_buf)
    bracket = build_option_bracket(signal, [row], 100000.0, bad_cfg)
    assert not bracket.is_valid
    assert bracket.rejection_reason == 'INVALID_SIZING_CONFIG'


@pytest.mark.parametrize('direction', [Direction.BULLISH, Direction.BEARISH])
@pytest.mark.parametrize('gamma, floor', [(0, 62.35), (.00207, 62.65), (.04, 62.35)])
def test_signal_763_stop_and_mirrored_call(direction, gamma, floor):
    # Reconstruct the put and mirror its adverse move for a call. Extreme
    # gamma puts the quadratic turning point inside the 16-point move.
    signal = make_signal(direction)
    signal.stop_loss = 23984 if direction == Direction.BULLISH else 24016
    row = make_row(delta=.48329, ce_gamma=gamma, pe_gamma=gamma,
                   ce_ltp=73.35, ce_ask=73.35, ce_bid=73.10,
                   pe_ltp=73.35, pe_ask=73.35, pe_bid=73.10)
    config = replace(NON_EXPIRY_CONFIG, option_sl_stale_iv_buffer_pts=0)
    bracket = build_option_bracket(signal, [row], 48261.30, config)
    assert bracket.is_valid
    assert bracket.catastrophic_opt_sl == floor
    assert bracket.risk_loss_pts == pytest.approx(73.35 - floor + .25)
    assert bracket.lots == 2


def test_select_iv_velocity_samples_with_age_and_dt_normalization():
    from options_math import evaluate_iv_velocity, select_iv_velocity_samples_with_age

    ts = datetime(2026, 12, 15, 10, 5, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    history = [
        (ts - timedelta(seconds=160), 16.0, 25900),
        (ts - timedelta(seconds=35), 15.8, 25900),
    ]
    # Backwards-compat 2-tuple preserved
    assert select_iv_velocity_samples(history, ts, 25900, tolerance_seconds=30) == (15.8, 16.0)
    # New age-aware helper returns ((iv_1m, age_1m), (iv_3m, age_3m))
    (iv1, age1), (iv3, age3) = select_iv_velocity_samples_with_age(history, ts, 25900, tolerance_seconds=30)
    assert (iv1, age1) == (15.8, 35.0)
    assert (iv3, age3) == (16.0, 160.0)

    # 35s drop of -0.25 scales to -0.4286/min <= -0.30 -> VOL_CRUSH_BULL_TRAP
    ok_fast, reason_fast = evaluate_iv_velocity(
        iv_current=15.55, iv_prev_1m=15.8, iv_prev_3m=15.7,
        dt_1m_seconds=35.0, dt_3m_seconds=160.0,
    )
    assert (ok_fast, reason_fast) == (False, "VOL_CRUSH_BULL_TRAP")

    # 85s drop of -0.25 scales to -0.1765/min > -0.30 -> IV_EXPANSION_CONFIRMED
    ok_slow, reason_slow = evaluate_iv_velocity(
        iv_current=15.55, iv_prev_1m=15.8, iv_prev_3m=15.7,
        dt_1m_seconds=85.0, dt_3m_seconds=180.0,
    )
    assert (ok_slow, reason_slow) == (True, "IV_EXPANSION_CONFIRMED")
