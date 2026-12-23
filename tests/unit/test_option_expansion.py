from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest

from oi_watch_context import IST
from option_expansion import ExpansionPublisher

START = datetime(2026, 12, 22, 9, 20, tzinfo=IST)


def chain(spot=25000):
    return [dict(strike=strike, expiry_date='2026-12-22', underlying_spot=spot, spot_from_chain=True,
                 ce_bid=99, ce_ask=101, ce_ltp=150, pe_ltp=80,
                 ce_delta=.5, pe_delta=-.5)
            for strike in range(24950, 25101, 50)]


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
