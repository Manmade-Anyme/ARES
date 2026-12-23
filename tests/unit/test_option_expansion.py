from datetime import datetime, timedelta
from unittest.mock import MagicMock
from types import SimpleNamespace

import pytest

from oi_watch_context import IST
from option_expansion import ExpansionPublisher

START = datetime(2026, 12, 22, 9, 20, tzinfo=IST)


@pytest.fixture(autouse=True)
def no_real_jev(monkeypatch):
    monkeypatch.delenv('TYPESAFE_API_KEY', raising=False)


def chain(spot=25000):
    return [dict(strike=strike, expiry_date='2026-12-22', underlying_spot=spot, spot_from_chain=True,
                 ce_bid=99, ce_ask=101, ce_ltp=150, pe_ltp=80,
                 ce_delta=.5, pe_delta=-.5)
            for strike in range(24950, 25101, 50)]


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['ready', 'flat', 'timeout', 'partial', 'closing', 'legacy', 'retry', 'disabled',
                                  'ltp_to_mid', 'mid_to_ltp', 'early', 'late',
                                  'pe_switch', 'ce_switch', 'pe_crossed', 'basket_switch', 'otm_switch'])
async def test_jev_pair(monkeypatch, mode):
    import premium_jev as jev
    from postgrest.exceptions import APIError
    from postgrest.types import ReturnMethod
    monkeypatch.setenv('TYPESAFE_API_KEY', 'fake')
    monkeypatch.setenv('JEV_PREMIUM_ENABLED', 'false' if mode == 'disabled' else 'true')
    client = MagicMock()
    monkeypatch.setattr(jev, 'TypeSafeClient', client)
    invoke = client.return_value.__enter__.return_value.system_one
    model = SimpleNamespace(nouls={}, choices={}, scores={})
    for side in ('CE', 'PE'):
        model.nouls[side] = SimpleNamespace(noul=.78 if side == 'CE' else .25)
        model.choices[side + '_regime'] = SimpleNamespace(choice='BUILDING')
        for key in jev.AXES:
            model.scores[side + '_' + key] = SimpleNamespace(score=3)
    if mode == 'partial':
        model.nouls['PE'].noul = float('nan')
    if mode == 'timeout':
        invoke.side_effect = TimeoutError
    invoke.return_value = model
    start = START.replace(hour=15, minute=20) if mode == 'closing' else START
    at = start + timedelta(minutes=5)
    monkeypatch.setattr(jev, 'now', lambda: at + timedelta(seconds=1))
    db = MagicMock()
    upsert = db.table.return_value.upsert
    if mode == 'legacy':
        upsert.return_value.execute.side_effect = [APIError(dict(code='PGRST204', message='forecast missing')), None]
    if mode == 'retry':
        upsert.return_value.execute.side_effect = [TimeoutError(), None]
    worker = ExpansionPublisher()
    for minute in (0, 2, 5, 6):
        rising = minute >= 5 and mode != 'flat'
        rows = chain(25020 if rising else 25000)
        if mode in ('pe_switch', 'pe_crossed', 'ce_switch'):
            rows = chain((24990 if mode == 'ce_switch' else 25010) if rising else 25000)
        for row in rows:
            row.update(ce_oi=400, pe_oi=500, account='private')
            if rising:
                row.update(ce_bid=109, ce_ask=111, pe_ltp=70)
            if mode == 'ltp_to_mid' and not rising:
                row.update(ce_bid=None, ce_ask=None, ce_ltp=100)
            if mode == 'mid_to_ltp' and rising:
                row.update(ce_bid=None, ce_ask=None, ce_ltp=110)
            if mode in ('pe_switch', 'pe_crossed', 'ce_switch'):
                # Only the three-minute ATM comparison changes source.
                row.update(ce_bid=103 if rising else 99, ce_ask=105 if rising else 101,
                           pe_bid=73 if rising else 79, pe_ask=75 if rising else 81, pe_ltp=80)
                if minute == 2 and row['strike'] == 25000:
                    row.update(pe_bid=81 if mode == 'pe_crossed' else None, pe_ask=79)
                if mode == 'ce_switch':
                    for field in ('bid', 'ask', 'ltp'):
                        ce, pe = 'ce_' + field, 'pe_' + field
                        row[ce], row[pe] = row[pe], row[ce]
            if mode == 'basket_switch' and minute == 0 and row['strike'] == 25050:
                row.update(pe_bid=79, pe_ask=81)
            if mode == 'otm_switch' and minute == 2 and row['strike'] == 25050:
                row.update(ce_bid=None, ce_ask=None, ce_ltp=100)
        shift = {'early': 30, 'late': -30}.get(mode, 0) if minute == 2 else 0
        worker.observe(start + timedelta(minutes=minute, seconds=shift), rows, 50, db)
        if worker.pending:
            await worker.pending
    assert worker.published == at
    assert upsert.call_count == (2 if mode in ('legacy', 'retry') else 1)
    assert upsert.call_args.kwargs['returning'] == ReturnMethod.minimal
    ce, pe = upsert.call_args.args[0]
    assert invoke.call_count == (0 if mode in ('closing', 'disabled') else 1)
    if mode == 'legacy':
        assert 'forecast' not in ce
        return
    if mode in ('timeout', 'closing', 'disabled'):
        assert ce['forecast']['inference_status'] == 'UNAVAILABLE'
        return
    assert 'private' not in str(invoke.call_args)
    assert len(invoke.call_args.kwargs['questions']) == 14
    state = invoke.call_args.kwargs['state']
    if mode == 'otm_switch':
        flags = ce['forecast']['data_quality']
        assert flags['fallback_derived'] and flags['measured_movement']
        assert not flags['favourable_movement']
        assert state['strikes'][2]['ce']['prior'] is None
        assert ce['forecast']['evidence'][0].startswith('ATM premium changed by +10.00')
        return
    if mode in ('pe_switch', 'ce_switch', 'pe_crossed', 'basket_switch'):
        affected = pe if mode == 'ce_switch' else ce
        assert affected['status'] == 'EXPANSION'
        if mode != 'basket_switch':
            assert affected['score'] == 85
        flags = affected['forecast']['data_quality']
        assert flags['measured_movement'] and flags['favourable_movement']
        assert flags['fallback_derived']
        return
    if mode in ('ltp_to_mid', 'mid_to_ltp'):
        assert ce['forecast']['data_quality']['fallback_derived']
        assert not ce['forecast']['data_quality']['measured_movement']
        assert not ce['forecast']['data_quality']['favourable_movement']
        assert state['strikes'][1]['ce']['prior'] is None
        assert pe['forecast']['data_quality']['measured_movement']
        return
    assert state['prior_seconds'] == {'early': 150, 'late': 210}.get(mode, 180)
    assert ce['forecast']['expansion_probability'] == .78
    assert ce['forecast']['readiness_score'] == 75
    assert ce['forecast']['data_quality']['measured_movement'] == (mode != 'flat')
    assert ce['forecast']['data_quality']['fallback_derived'] == (mode == 'flat')
    assert ce['forecast']['observed_at'] == ce['updated_at']
    assert ce['forecast']['expires_at'] == (at + timedelta(minutes=10)).isoformat()
    if mode == 'partial':
        assert pe['forecast']['inference_status'] == 'UNAVAILABLE'
    else:
        assert pe['forecast']['expansion_probability'] == .25


@pytest.mark.asyncio
async def test_fixed_strikes_and_atomic_batch():
    worker = ExpansionPublisher()
    db = MagicMock()
    for minute in (0, 2, 5, 6, 7, 10, 12, 15):
        rows = chain(25050 if minute >= 5 else 25000)
        rows[0]['ce_ltp'] = rows[0]['ce_bid'] = 500 if minute == 0 else 99
        worker.observe(START + timedelta(minutes=minute), rows, 50, db)
        if worker.pending:
            await worker.pending
    db.table.assert_called_with('option_expansion_state')
    writes = db.table.return_value.upsert.call_args_list
    assert [write.args[0][0]['updated_at'] for write in writes] == [
        (START + timedelta(minutes=m)).isoformat() for m in (5, 10, 15)
    ]
    pair = writes[0].args[0]
    assert [r['id'] for r in pair] == ['NIFTY:CE', 'NIFTY:PE']
    assert {r['updated_at'] for r in pair} == {(START + timedelta(minutes=5)).isoformat()}
    assert all(r['basket_chg_pct'] == 0 for r in pair)


@pytest.mark.parametrize('gap', ['expiry', 'delta', 'price', 'strike', 'late'])
def test_incomplete_history(gap):
    worker = ExpansionPublisher()
    db = MagicMock()
    rows = chain()
    if gap == 'expiry':
        for row in rows:
            row['expiry_date'] = '2026-12-23'
    if gap == 'delta':
        rows[1]['pe_delta'] = None
    if gap == 'price':
        rows[1]['pe_ltp'] = 0
    if gap == 'strike':
        rows.pop(0)
    worker.observe(START, chain(), 50, db)
    worker.observe(START + timedelta(seconds=151 if gap == 'late' else 120), rows, 50, db)
    worker.observe(START + timedelta(minutes=5), chain(), 50, db)
    assert worker.pending is None
    db.table.assert_not_called()


@pytest.mark.asyncio
async def test_skip_opening_warmup_and_bound_retries():
    worker = ExpansionPublisher()
    db = MagicMock()
    db.table.return_value.upsert.return_value.execute.side_effect = RuntimeError
    for second in (-300, -180, 0, 120, 300, 310, 320, 330):
        worker.observe(START + timedelta(seconds=second), chain(), 50, db)
        if second < 0:
            assert worker.pending is None
        else:
            await worker.pending
    assert worker.published is None
    assert db.table.call_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize('price', [None, 0, -1, 'nan', True, 'invalid', 25010])
async def test_only_chain_spot_can_enter_expansion_history(price):
    from unittest.mock import patch
    from fetchers.oi_fetcher import OIFetcher

    leg = {'last_price': 100, 'greeks': {'delta': .5}}
    data = {'oc': {str(k): {'ce': leg, 'pe': leg} for k in (24950, 25000, 25050)}}
    if price is not None:
        data['last_price'] = price
    with patch('fetchers.oi_fetcher.dhanhq') as client:
        client.return_value.option_chain.return_value = {'status': 'success', 'data': data}
        _, rows = await OIFetcher().fetch_chain(25000, '2026-12-22')

    valid = price == 25010
    assert all(row['underlying_spot'] == (25010 if valid else 25000) for row in rows)
    worker = ExpansionPublisher()
    db = MagicMock()
    worker.observe(START, chain(), 50, db)
    worker.observe(START + timedelta(minutes=2), rows, 50, db)
    assert len(worker.history) == (2 if valid else 1)
    worker.observe(START + timedelta(minutes=5), chain(), 50, db)
    if valid:
        await worker.pending
        db.table.return_value.upsert.assert_called_once()
    else:
        assert worker.pending is None
        db.table.assert_not_called()
