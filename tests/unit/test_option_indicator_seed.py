"""Provider warmup truncation must never reseed a live Wilder runner."""
from copy import deepcopy
from datetime import datetime, timedelta

import pytest

from atr_trailing import calculate_option_atr_bars
from models import OptionTrailingContext
from options_candles import OptionCandle
from tests.unit.test_option_conflict_recovery import post_t1
from tests.unit.test_option_lifecycle_commit_boundary import IST, make_pm


def history():
    start = datetime(2026, 10, 23, 9, 15, tzinfo=IST)
    return [OptionCandle(start+timedelta(minutes=5*i), start+timedelta(minutes=5*(i+1)),
                         200, 250 if i < 6 else 201, 150 if i < 6 else 199,
                         200, 1, '51333') for i in range(20)]


async def ingest(pm, bars, api):
    if api == 'timeline':
        return await pm.update_option_market_events([], {'51333': bars}, current_time=bars[-1].end)
    return await pm.update_option_atr_trailing({'51333': bars}, current_time=bars[-1].end)


@pytest.mark.parametrize('restart', [False, True])
@pytest.mark.parametrize('api', ['direct', 'timeline'])
@pytest.mark.asyncio
async def test_truncated_seed_cannot_raise_stop_or_false_exit_and_backfill_resumes(monkeypatch, restart, api):
    pm, trade, _ = make_pm(monkeypatch)
    option = post_t1(trade)
    bars = history()
    await ingest(pm, bars, api)
    original_stop = option['locked_option_sl']
    assert original_stop == pytest.approx(185.22, abs=.01)
    assert calculate_option_atr_bars(bars[6:])[-1].raw_line == 196
    original_watermark = option['last_processed_option_bar_end']
    if restart:
        restored, restored_trade, _ = make_pm(monkeypatch)
        restored_trade.update(state=trade['state'], stop_loss=trade['stop_loss'])
        restored_trade['market_context']['option_trailing'] = OptionTrailingContext.from_dict(
            deepcopy(pm.analytics.rows[-1]['option_trailing'])).to_dict()
        restored.analytics = pm.analytics
        pm, trade = restored, restored_trade
        option = trade['market_context']['option_trailing']
    else:
        # Adopt the cached original seed for already loaded, unanchored context.
        option.pop('indicator_seed_start', None)
    end = bars[-1].end+timedelta(minutes=5)
    bars.append(OptionCandle(end-timedelta(minutes=5), end, 200, 201, 199, 200, 1, '51333'))
    await ingest(pm, bars[6:], api)
    assert option['locked_option_sl'] == original_stop
    assert option['last_processed_option_bar_end'] == original_watermark
    assert option['indicator_seed_start'] == bars[0].start.isoformat()
    assert trade['id'] not in pm._option_available_until
    if not restart:
        assert len(pm._option_history[trade['id']]) == 20
    end += timedelta(minutes=5)
    bars.append(OptionCandle(end-timedelta(minutes=5), end, 200, 201, 192, 193, 1, '51333'))
    await ingest(pm, bars[6:], api)
    assert trade['state'] == 'T1_HIT'
    assert option['locked_option_sl'] == original_stop
    assert option['last_processed_option_bar_end'] == original_watermark
    # Recover the exact original warmup; replay should match a continuous feed.
    await ingest(pm, bars, api)
    assert trade['state'] == 'T1_HIT'
    assert option['locked_option_sl'] == calculate_option_atr_bars(bars)[-1].raw_line
    assert original_stop < option['locked_option_sl'] < 193
    assert option['last_processed_option_bar_end'] == bars[-1].end.isoformat()
    assert option['indicator_seed_start'] == bars[0].start.isoformat()
    assert pm.analytics.rows[-1]['option_trailing']['indicator_seed_start'] == bars[0].start.isoformat()


@pytest.mark.asyncio
async def test_seed_pinned_before_t1_survives_serialization_and_ignores_earlier_prefix(monkeypatch):
    pm, trade, _ = make_pm(monkeypatch)
    bars = history()
    await ingest(pm, bars, 'direct')
    await pm.update_trades(22525, event_time=bars[-1].end+timedelta(minutes=1))
    durable = OptionTrailingContext.from_dict(pm.analytics.rows[-1]['option_trailing']).to_dict()
    assert durable['indicator_seed_start'] == bars[0].start.isoformat()
    restored, restored_trade, _ = make_pm(monkeypatch)
    restored_trade['market_context']['option_trailing'] = durable
    # A provider may later return more prior-session data than it initially did.
    earlier_end = datetime(2026, 10, 22, 15, 30, tzinfo=IST)
    earlier = OptionCandle(earlier_end-timedelta(minutes=5), earlier_end, 200, 400, 1, 200, 1, '51333')
    result = restored._prepare_option_history({'51333': [earlier]+bars}, bars[-1].end)
    assert result[trade['id']] == calculate_option_atr_bars(bars)
    assert durable['indicator_seed_start'] == bars[0].start.isoformat()


def _contiguous_session(day, start_hm, end_hm, base_price=200.0, high_override=None):
    start = datetime(day.year, day.month, day.day, start_hm[0], start_hm[1], tzinfo=IST)
    end_dt = datetime(day.year, day.month, day.day, end_hm[0], end_hm[1], tzinfo=IST)
    bars = []
    cur = start
    while cur < end_dt:
        nxt = cur + timedelta(minutes=5)
        hi = high_override.get(cur.strftime("%H:%M"), base_price + 5.0) if high_override else base_price + 5.0
        cl = hi - 2.0 if high_override and cur.strftime("%H:%M") in high_override else base_price + 2.0
        lo = base_price - 5.0
        bars.append(OptionCandle(cur, nxt, base_price, hi, lo, cl, 100, '47894'))
        cur = nxt
    return bars


@pytest.mark.parametrize('api', ['direct', 'timeline'])
@pytest.mark.asyncio
async def test_prior_session_illiquid_gaps_do_not_block_current_session_atr_activation(monkeypatch, api):
    pm, trade, _ = make_pm(monkeypatch)
    day_old = datetime(2026, 11, 16, tzinfo=IST).date()
    day_gap = datetime(2026, 11, 17, tzinfo=IST).date()
    day_cont_prev = datetime(2026, 11, 23, tzinfo=IST).date()
    today = datetime(2026, 11, 25, tzinfo=IST).date()

    entry_at = datetime(2026, 11, 25, 12, 28, tzinfo=IST)
    t1_at = datetime(2026, 11, 25, 12, 30, 15, tzinfo=IST)
    trade.update(
        state='T1_HIT',
        entry_timestamp=entry_at.isoformat(),
    )
    opt = trade['market_context']['option_trailing']
    opt.update(
        policy_version='option_premium_protection_v2',
        contract={'security_id': '47894', 'exchange_segment': 'NSE_FNO',
                  'expiry': '2026-12-01', 'strike': 25950, 'option_type': 'PE'},
        phase='POST_T1',
        highest_milestone=1,
        booked_fraction=0.5,
        remaining_fraction=0.5,
        t1_at=t1_at.isoformat(),
        activated_at=entry_at.isoformat(),
        original_option_entry=237.3,
        original_option_sl=229.85,
        locked_option_sl=237.3,
        protection_mode='BREAK_EVEN_COST',
        premium_stop_source='BREAK_EVEN_COST',
        atr_enabled=True,
        atr_eligible=False,
        indicator_history_from='2026-11-15',
    )

    old_bars = _contiguous_session(day_old, (12, 10), (15, 40), base_price=690.0)
    gap_bars = _contiguous_session(day_gap, (10, 10), (15, 40), base_price=600.0)
    prev_bars = _contiguous_session(day_cont_prev, (9, 20), (15, 40), base_price=350.0)
    today_bars = _contiguous_session(
        today, (9, 15), (12, 40), base_price=240.0,
        high_override={'12:30': 302.3, '12:35': 315.0},
    )
    all_bars = old_bars + gap_bars + prev_bars + today_bars

    if api == 'timeline':
        await pm.update_option_market_events([], {'47894': all_bars}, current_time=today_bars[-1].end)
    else:
        await pm.update_option_atr_trailing({'47894': all_bars}, current_time=today_bars[-1].end)

    expected_bars = calculate_option_atr_bars(prev_bars + today_bars, reset_on_session=True)
    expected_stop = expected_bars[-1].raw_line
    assert expected_stop > 237.3
    assert opt['protection_mode'] == 'ATR'
    assert opt['atr_eligible'] is True
    assert opt['locked_option_sl'] == pytest.approx(expected_stop)
    assert opt['indicator_seed_start'] == prev_bars[0].start.isoformat()
    assert opt['last_processed_option_bar_end'] == today_bars[-1].end.isoformat()
    assert opt['monitoring_status'] == 'ACTIVE'


@pytest.mark.asyncio
async def test_persisted_pre_trade_stale_seed_recovers_on_restart(monkeypatch):
    pm, trade, _ = make_pm(monkeypatch)
    day_old = datetime(2026, 11, 16, tzinfo=IST).date()
    day_cont_prev = datetime(2026, 11, 20, tzinfo=IST).date()
    today = datetime(2026, 11, 25, tzinfo=IST).date()

    entry_at = datetime(2026, 11, 25, 12, 28, tzinfo=IST)
    t1_at = datetime(2026, 11, 25, 12, 30, 15, tzinfo=IST)
    trade.update(state='T1_HIT', entry_timestamp=entry_at.isoformat())
    opt = trade['market_context']['option_trailing']
    opt.update(
        policy_version='option_premium_protection_v2',
        contract={'security_id': '47894', 'exchange_segment': 'NSE_FNO',
                  'expiry': '2026-12-01', 'strike': 25950, 'option_type': 'PE'},
        phase='POST_T1',
        highest_milestone=1,
        booked_fraction=0.5,
        remaining_fraction=0.5,
        t1_at=t1_at.isoformat(),
        activated_at=entry_at.isoformat(),
        original_option_entry=237.3,
        original_option_sl=229.85,
        locked_option_sl=237.3,
        protection_mode='BREAK_EVEN_COST',
        premium_stop_source='BREAK_EVEN_COST',
        atr_enabled=True,
        atr_eligible=False,
        indicator_history_from='2026-11-15',
        indicator_seed_start='2026-11-16T12:10:00+05:30',
        last_valid_option_bar_end=None,
        last_processed_option_bar_end=None,
        monitoring_status='UNAVAILABLE',
        monitoring_unavailable_sources=['OPTION_HISTORY'],
    )

    old_bars = _contiguous_session(day_old, (12, 10), (15, 40), base_price=690.0)
    prev_bars = _contiguous_session(day_cont_prev, (9, 20), (15, 40), base_price=350.0)
    today_bars = _contiguous_session(
        today, (9, 15), (12, 40), base_price=240.0,
        high_override={'12:30': 302.3, '12:35': 315.0},
    )
    all_bars = old_bars + prev_bars + today_bars

    await pm.update_option_atr_trailing({'47894': all_bars}, current_time=today_bars[-1].end)

    assert opt['protection_mode'] == 'ATR'
    assert opt['atr_eligible'] is True
    assert opt['locked_option_sl'] > 237.3
    assert opt['indicator_seed_start'] == prev_bars[0].start.isoformat()
    assert opt['monitoring_status'] == 'ACTIVE'


@pytest.mark.asyncio
async def test_post_entry_gap_still_blocks_advancement_when_prior_sessions_have_gaps(monkeypatch):
    pm, trade, _ = make_pm(monkeypatch)
    day_old = datetime(2026, 11, 16, tzinfo=IST).date()
    today = datetime(2026, 11, 25, tzinfo=IST).date()

    entry_at = datetime(2026, 11, 25, 12, 28, tzinfo=IST)
    t1_at = datetime(2026, 11, 25, 12, 30, 15, tzinfo=IST)
    trade.update(state='T1_HIT', entry_timestamp=entry_at.isoformat())
    opt = trade['market_context']['option_trailing']
    opt.update(
        policy_version='option_premium_protection_v2',
        contract={'security_id': '47894', 'exchange_segment': 'NSE_FNO',
                  'expiry': '2026-12-01', 'strike': 25950, 'option_type': 'PE'},
        phase='POST_T1',
        highest_milestone=1,
        booked_fraction=0.5,
        remaining_fraction=0.5,
        t1_at=t1_at.isoformat(),
        activated_at=entry_at.isoformat(),
        original_option_entry=237.3,
        original_option_sl=229.85,
        locked_option_sl=237.3,
        protection_mode='BREAK_EVEN_COST',
        premium_stop_source='BREAK_EVEN_COST',
        atr_enabled=True,
        atr_eligible=False,
        indicator_history_from='2026-11-15',
    )

    old_bars = _contiguous_session(day_old, (12, 10), (15, 40), base_price=690.0)
    today_before_gap = _contiguous_session(today, (9, 15), (12, 30), base_price=240.0)
    today_after_gap = _contiguous_session(
        today, (12, 35), (12, 40), base_price=240.0, high_override={'12:35': 315.0}
    )
    pm._option_confirmed_sessions = {today}
    poll_at = today_after_gap[-1].end + timedelta(seconds=61)

    await pm.update_option_atr_trailing(
        {'47894': old_bars + today_before_gap + today_after_gap},
        current_time=poll_at,
    )

    # Must NOT jump over the missing 12:30-12:35 post-entry bar.
    assert opt['protection_mode'] == 'BREAK_EVEN_COST'
    assert opt['locked_option_sl'] == 237.3
    assert opt['last_processed_option_bar_end'] is None
    assert opt['monitoring_status'] == 'UNAVAILABLE'


@pytest.mark.asyncio
async def test_opening_0915_gap_blocks_pre_0920_entry_while_later_entry_uses_0920_segment(monkeypatch):
    day_prev = datetime(2026, 11, 23, tzinfo=IST).date()
    today = datetime(2026, 11, 25, tzinfo=IST).date()
    prev_bars = _contiguous_session(day_prev, (9, 20), (15, 40), base_price=350.0)
    today_bars = _contiguous_session(
        today, (9, 20), (10, 40), base_price=240.0, high_override={'10:30': 302.3, '10:35': 315.0}
    )

    # Entry during 09:15-09:20 must NOT jump over a potentially missing 09:15 bar.
    pm_early, trade_early, _ = make_pm(monkeypatch)
    early_at = datetime(2026, 11, 25, 9, 18, tzinfo=IST)
    trade_early.update(state='T1_HIT', entry_timestamp=early_at.isoformat())
    opt_early = trade_early['market_context']['option_trailing']
    opt_early.update(
        policy_version='option_premium_protection_v2',
        contract={'security_id': '47894', 'exchange_segment': 'NSE_FNO',
                  'expiry': '2026-12-01', 'strike': 25950, 'option_type': 'PE'},
        phase='POST_T1', highest_milestone=1, booked_fraction=0.5, remaining_fraction=0.5,
        t1_at=datetime(2026, 11, 25, 10, 31, tzinfo=IST).isoformat(),
        activated_at=early_at.isoformat(),
        original_option_entry=237.3, original_option_sl=229.85, locked_option_sl=237.3,
        protection_mode='BREAK_EVEN_COST', premium_stop_source='BREAK_EVEN_COST',
        atr_enabled=True, atr_eligible=False, indicator_history_from='2026-11-15',
    )
    pm_early._option_confirmed_sessions = {today}
    await pm_early.update_option_atr_trailing(
        {'47894': prev_bars + today_bars}, current_time=today_bars[-1].end + timedelta(seconds=61)
    )
    assert opt_early['indicator_seed_start'] == prev_bars[0].start.isoformat()
    assert opt_early['monitoring_status'] == 'UNAVAILABLE'

    # Entry at/after 09:20 cleanly selects today's contiguous 09:20 segment.
    pm, trade, _ = make_pm(monkeypatch)
    entry_at = datetime(2026, 11, 25, 9, 25, tzinfo=IST)
    t1_at = datetime(2026, 11, 25, 10, 31, tzinfo=IST)
    trade.update(state='T1_HIT', entry_timestamp=entry_at.isoformat())
    opt = trade['market_context']['option_trailing']
    opt.update(
        policy_version='option_premium_protection_v2',
        contract={'security_id': '47894', 'exchange_segment': 'NSE_FNO',
                  'expiry': '2026-12-01', 'strike': 25950, 'option_type': 'PE'},
        phase='POST_T1', highest_milestone=1, booked_fraction=0.5, remaining_fraction=0.5,
        t1_at=t1_at.isoformat(), activated_at=entry_at.isoformat(),
        original_option_entry=237.3, original_option_sl=229.85, locked_option_sl=237.3,
        protection_mode='BREAK_EVEN_COST', premium_stop_source='BREAK_EVEN_COST',
        atr_enabled=True, atr_eligible=False, indicator_history_from='2026-11-15',
    )
    await pm.update_option_atr_trailing({'47894': prev_bars + today_bars}, current_time=today_bars[-1].end)
    assert opt['indicator_seed_start'] == today_bars[0].start.isoformat()
    assert opt['protection_mode'] == 'ATR'
    assert opt['locked_option_sl'] > 237.3
    assert opt['last_processed_option_bar_end'] == today_bars[-1].end.isoformat()


def test_select_option_seed_segment_edge_branches():
    from position_manager import _select_option_seed_segment

    day_old = datetime(2026, 11, 16, tzinfo=IST).date()
    today = datetime(2026, 11, 25, tzinfo=IST).date()
    old_bars = _contiguous_session(day_old, (12, 10), (12, 25))
    today_bars = _contiguous_session(today, (9, 15), (9, 30))
    multi = old_bars + today_bars

    assert _select_option_seed_segment([], {}) == []
    assert _select_option_seed_segment(
        multi, {'last_processed_option_bar_end': today_bars[0].end.isoformat()}
    ) == today_bars
    assert _select_option_seed_segment(
        multi, {'last_processed_option_bar_end': '2026-11-26T09:20:00+05:30'}
    ) == today_bars
    assert _select_option_seed_segment(multi, {}) == today_bars
    assert _select_option_seed_segment(
        multi, {}, anchor_raw='2026-11-16T09:15:00+05:30'
    ) == old_bars
