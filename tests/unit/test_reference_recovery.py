from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from execution.reference_recovery import _retry_deferred, run_reference_recovery
from fetchers.price_fetcher import PriceFetcher, ReferencePriceDeferred
from tests.unit.test_option_atr_lifecycle_comprehensive import _make_pm, _make_signal, _mock_trade_from_signal

IST = timezone(timedelta(hours=5, minutes=30))
T1 = datetime(2026, 10, 23, 10, 30, tzinfo=IST)
EXIT = datetime(2026, 10, 23, 10, 35, tzinfo=IST)


def bar(at, close):
    return {"timestamp": at.isoformat(), "sampled_at": (at + timedelta(minutes=1)).isoformat(),
            "complete": True, "open": close, "high": close + 2, "low": close - 2, "close": close}


def closed_row(trade_id="trade-1950"):
    trade = _mock_trade_from_signal(_make_signal(), trade_id=trade_id)
    trade["state"] = "CLOSED"
    opt = trade["market_context"]["option_trailing"]
    opt.update(accounting_formula_version="one_lot_reference_v1", phase="CLOSED", highest_milestone=1, revision=3)
    opt["accounting"] = {"legs": {
        "T1": {"source_minute": T1.isoformat(), "event_at": None, "spot_price": 22527.1},
        "EXIT": {"event_at": EXIT.isoformat(), "spot_price": None, "option_price": 155,
                 "option_source": "completed_5m_close"}}}
    return {"active_trade": trade, "option_trailing": opt, "result_state": "ATR_SL_HIT"}


def client():
    return SimpleNamespace(fetch_option_minutes=AsyncMock(return_value=[bar(T1, 150)]),
                           fetch_option_observation=AsyncMock(return_value=None),
                           fetch_spot_minutes=AsyncMock(return_value=[bar(EXIT - timedelta(minutes=1), 22520)]))


def test_minute_cache_keeps_explicitly_requested_old_bar_past_capacity():
    from execution.reference_recovery import _merge_minutes

    target = T1 - timedelta(days=8)
    newer = [bar(target + timedelta(minutes=index + 1), 22000 + index) for index in range(2001)]
    merged = _merge_minutes(newer, [bar(target, 21999)], preserve=(target,))
    assert len(merged) == 2001
    assert any(row["timestamp"] == target.isoformat() for row in merged)


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", ["option_atr_v1", "option_premium_protection_v2"])
async def test_recovery_restores_closed_evidence_and_submits_revisioned_correction(policy):
    pm = _make_pm()
    row = closed_row()
    row["option_trailing"]["policy_version"] = policy
    original = deepcopy(row)
    logger = SimpleNamespace(list_incomplete_option_accounting=Mock(return_value=[row]),
                             apply_option_accounting_correction=Mock(return_value={"success": True}))
    logger.sync_option_reference_ml_label = Mock(return_value={"success": True, "matched": 1})
    fetcher = client()
    result = await run_reference_recovery(pm, fetcher, logger)
    assert result == {"rows_seen": 1, "corrected": 1}
    assert row == original
    args = logger.apply_option_accounting_correction.call_args.args
    assert args[0:2] == ("trade-1950", 3)
    assert args[2].startswith("reference-recovery-")
    accounting = args[3]
    assert accounting["legs"]["T1"]["option_price"] == 150
    assert accounting["legs"]["T1"]["approximate"] is True
    assert accounting["legs"]["EXIT"]["spot_price"] == 22520
    assert args[4] == accounting["spot_total_points"]
    assert args[5] == accounting["option_total_points"]
    fetcher.fetch_option_observation.assert_not_awaited()


@pytest.mark.asyncio
async def test_pages_are_read_before_correction_and_guard_exit_gets_matching_option_minute():
    pm = _make_pm()
    first, second = closed_row("one"), closed_row("two")
    for row in (first, second):
        leg = row["option_trailing"]["accounting"]["legs"]["EXIT"]
        leg.update(option_price=None, option_source=None, spot_price=22552.1,
                   event_at=EXIT.isoformat())
    pages = [first, second]
    actions = []
    def read(*, limit, offset):
        actions.append(("read", offset))
        return pages[offset:offset + limit]
    def correct(*args):
        actions.append(("correct", args[0]))
        return {"success": True}
    logger = SimpleNamespace(list_incomplete_option_accounting=read, apply_option_accounting_correction=correct)
    logger.sync_option_reference_ml_label = Mock(return_value={"success": True, "matched": 1})
    fetcher = client()
    fetcher.fetch_option_minutes.return_value = [bar(T1, 150), bar(EXIT, 145)]
    result = await run_reference_recovery(pm, fetcher, logger, limit=1)
    assert result["corrected"] == 2
    assert actions == [("read", 0), ("read", 1), ("read", 2), ("correct", "one"), ("correct", "two")]
    fetcher.fetch_option_minutes.assert_awaited_once()
    fetcher.fetch_spot_minutes.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", ["option_atr_v1", "option_premium_protection_v2"])
async def test_closed_query_failure_does_not_stop_open_enrichment(policy):
    pm = _make_pm()
    row = closed_row()
    trade = row["active_trade"]
    trade["state"] = "T1_HIT"
    trade["market_context"]["option_trailing"].update(phase="POST_T1", policy_version=policy)
    pm.active_trades = [trade]
    pm.enrich_reference_accounting = AsyncMock()
    logger = SimpleNamespace(list_incomplete_option_accounting=Mock(side_effect=RuntimeError("offline")),
                             apply_option_accounting_correction=Mock())
    logger.sync_option_reference_ml_label = Mock(return_value={"success": True, "matched": 1})
    fetcher = client()
    result = await run_reference_recovery(pm, fetcher, logger)
    assert result["rows_seen"] == 0
    pm.enrich_reference_accounting.assert_awaited_once()
    fetcher.fetch_option_minutes.assert_awaited_once()
    logger.apply_option_accounting_correction.assert_not_called()


@pytest.mark.asyncio
async def test_failed_fetch_and_unenrolled_rows_do_not_trigger_corrections():
    pm = _make_pm()
    row = closed_row()
    pm._reference_totals(row["active_trade"])
    legacy = closed_row("legacy")
    legacy["option_trailing"]["accounting_formula_version"] = None
    logger = SimpleNamespace(list_incomplete_option_accounting=Mock(return_value=[row, legacy]),
                             apply_option_accounting_correction=Mock())
    logger.sync_option_reference_ml_label = Mock(return_value={"success": True, "matched": 1})
    fetcher = client()
    fetcher.fetch_option_minutes.side_effect = OSError("offline")
    fetcher.fetch_spot_minutes.side_effect = OSError("offline")
    await run_reference_recovery(pm, fetcher, logger)
    logger.apply_option_accounting_correction.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("accounting_totals_present", [False, True])
async def test_complete_legs_recover_missing_totals_without_new_market_prices(accounting_totals_present):
    pm = _make_pm()
    row = closed_row()
    opt = row["option_trailing"]
    legs = opt["accounting"]["legs"]
    legs["T1"].update(option_price=150, option_source="completed_1m_close")
    legs["EXIT"].update(spot_price=22520, spot_source="completed_1m_close")
    if accounting_totals_present:
        pm._reference_totals(row["active_trade"])
    # The terminal columns still need to be repaired even when the accounting
    # JSON already contains totals.
    row.update(pnl_points=None, option_pnl_points=None)
    original = deepcopy(row)
    logger = SimpleNamespace(list_incomplete_option_accounting=Mock(return_value=[row]),
                             apply_option_accounting_correction=Mock(return_value={"success": True}))
    logger.sync_option_reference_ml_label = Mock(return_value={"success": True, "matched": 1})
    fetcher = client()
    result = await run_reference_recovery(pm, fetcher, logger)
    assert result["corrected"] == 1
    args = logger.apply_option_accounting_correction.call_args.args
    assert args[4] is not None and args[5] is not None
    assert row == original
    fetcher.fetch_option_minutes.assert_not_awaited()
    fetcher.fetch_spot_minutes.assert_not_awaited()


@pytest.mark.asyncio
async def test_correction_conflict_does_not_mutate_row_and_retries_idempotently():
    pm = _make_pm()
    row = closed_row()
    original = deepcopy(row)
    logger = SimpleNamespace(list_incomplete_option_accounting=Mock(return_value=[row]),
                             apply_option_accounting_correction=Mock(side_effect=[RuntimeError("revision conflict"),
                                                                                  {"success": True}]))
    logger.sync_option_reference_ml_label = Mock(return_value={"success": True, "matched": 1})
    fetcher = client()
    first = await run_reference_recovery(pm, fetcher, logger)
    second = await run_reference_recovery(pm, fetcher, logger)
    assert first["corrected"] == 0 and second["corrected"] == 1
    calls = logger.apply_option_accounting_correction.call_args_list
    assert calls[0].args == calls[1].args
    assert row == original


@pytest.mark.asyncio
async def test_bounded_cursor_advances_past_unrecoverable_rows_when_other_rows_disappear():
    pm = _make_pm()
    rows = [closed_row(str(index)) for index in range(4)]
    # This trade has no event timestamp for its missing target price, so the
    # historical source cannot recover it and it remains in the scan.
    target = rows[1]["option_trailing"]["accounting"]["legs"]["T1"]
    target.update(source_minute=None, event_at=None)
    offsets = []
    corrections = []
    def read(*, limit, offset):
        offsets.append(offset)
        return deepcopy(rows[offset:offset + limit])
    def correct(trade_id, revision, event_id, accounting, spot, option):
        corrections.append(trade_id)
        if spot is not None and option is not None:
            rows[:] = [row for row in rows if row["active_trade"]["id"] != trade_id]
        return {"success": True}
    logger = SimpleNamespace(list_incomplete_option_accounting=read, apply_option_accounting_correction=correct)
    logger.sync_option_reference_ml_label = Mock(return_value={"success": True, "matched": 1})
    fetcher = client()
    for _ in range(5):
        await run_reference_recovery(pm, fetcher, logger, limit=1, max_pages=1)
    assert offsets == [0, 0, 1, 1, 1]
    assert {"0", "2", "3"} <= set(corrections)
    assert [row["active_trade"]["id"] for row in rows] == ["1"]
    assert pm._reference_recovery_offset == 0


@pytest.mark.asyncio
async def test_recovery_limits_page_reads_and_resumes_next_pass():
    pm = _make_pm()
    rows = [closed_row(str(index)) for index in range(8)]
    # Suppress corrections so the changing offset is easy to inspect.
    for row in rows:
        opt = row["option_trailing"]
        opt["accounting"]["legs"]["T1"].update(source_minute=None, event_at=None)
        pm._reference_totals(row["active_trade"])
    offsets = []
    def read(*, limit, offset):
        offsets.append(offset)
        return deepcopy(rows[offset:offset + limit])
    logger = SimpleNamespace(list_incomplete_option_accounting=read,
                             apply_option_accounting_correction=Mock())
    logger.sync_option_reference_ml_label = Mock(return_value={"success": True, "matched": 1})
    fetcher = client()
    fetcher.fetch_spot_minutes.return_value = []
    await run_reference_recovery(pm, fetcher, logger, limit=2, max_pages=2)
    assert offsets == [0, 2] and pm._reference_recovery_offset == 4
    await run_reference_recovery(pm, fetcher, logger, limit=2, max_pages=2)
    assert offsets == [0, 2, 4, 6] and pm._reference_recovery_offset == 8
    await run_reference_recovery(pm, fetcher, logger, limit=2, max_pages=2)
    assert offsets[-1] == 8 and pm._reference_recovery_offset == 0


@pytest.mark.asyncio
async def test_closed_label_sync_runs_without_price_correction_and_retries_outage():
    pm = _make_pm()
    row = closed_row()
    legs = row["option_trailing"]["accounting"]["legs"]
    legs["T1"].update(option_price=150, option_source="completed_1m_close")
    legs["EXIT"].update(spot_price=22520, spot_source="completed_1m_close")
    totals = pm._reference_totals(row["active_trade"])
    row.update(pnl_points=totals["spot_total_points"], option_pnl_points=totals["option_total_points"])
    original = deepcopy(row)
    logger = SimpleNamespace(list_incomplete_option_accounting=Mock(return_value=[row]),
                             apply_option_accounting_correction=Mock(),
                             sync_option_reference_ml_label=Mock(side_effect=[RuntimeError("offline"),
                                                                               {"success": True, "matched": 1}]))
    fetcher = client()
    await run_reference_recovery(pm, fetcher, logger)
    await run_reference_recovery(pm, fetcher, logger)
    assert logger.sync_option_reference_ml_label.call_count == 2
    logger.sync_option_reference_ml_label.assert_called_with("trade-1950")
    logger.apply_option_accounting_correction.assert_not_called()
    fetcher.fetch_option_minutes.assert_not_awaited()
    assert row == original


@pytest.mark.asyncio
async def test_label_sync_attempted_even_when_correction_conflicts():
    pm = _make_pm()
    row = closed_row()
    logger = SimpleNamespace(list_incomplete_option_accounting=Mock(return_value=[row]),
                             apply_option_accounting_correction=Mock(side_effect=RuntimeError("conflict")),
                             sync_option_reference_ml_label=Mock(return_value={"success": True, "matched": 1}))
    await run_reference_recovery(pm, client(), logger)
    logger.sync_option_reference_ml_label.assert_called_once_with("trade-1950")


@pytest.mark.asyncio
async def test_spot_history_gets_a_turn_when_option_history_never_recovers():
    pm = _make_pm()
    row = closed_row()
    logger = SimpleNamespace(list_incomplete_option_accounting=Mock(return_value=[row]),
                             apply_option_accounting_correction=Mock(return_value={"success": True}),
                             sync_option_reference_ml_label=Mock(return_value={"success": True, "matched": 0}))
    first_calls = []
    slot = {"used": False}
    async def option(*args):
        if slot["used"]:
            raise ReferencePriceDeferred()
        slot["used"] = True
        first_calls.append("option")
        return []
    async def spot(*args):
        if slot["used"]:
            raise ReferencePriceDeferred()
        slot["used"] = True
        first_calls.append("spot")
        return [bar(EXIT - timedelta(minutes=1), 22520)]
    fetcher = SimpleNamespace(fetch_option_minutes=option, fetch_spot_minutes=spot,
                              fetch_option_observation=AsyncMock(return_value=None))
    with patch("execution.reference_recovery.asyncio.sleep", new=AsyncMock()):
        await run_reference_recovery(pm, fetcher, logger)
        slot["used"] = False
        await run_reference_recovery(pm, fetcher, logger)
    assert first_calls == ["option", "spot"]
    assert logger.apply_option_accounting_correction.call_count >= 1
    assert logger.apply_option_accounting_correction.call_args.args[3]["legs"]["EXIT"]["spot_price"] == 22520


@pytest.mark.asyncio
async def test_recovery_retries_after_protection_cooldown_without_another_poll():
    pm = _make_pm()
    row = closed_row()
    logger = SimpleNamespace(list_incomplete_option_accounting=Mock(return_value=[row]),
                             apply_option_accounting_correction=Mock(return_value={"success": True}),
                             sync_option_reference_ml_label=Mock(return_value={"success": True, "matched": 1}))
    gate = PriceFetcher.__new__(PriceFetcher)
    await gate._protective_request(lambda: None)

    async def option(*args):
        return await gate._reference_request(lambda: [bar(T1, 150)])

    async def spot(*args):
        return await gate._reference_request(lambda: [bar(EXIT - timedelta(minutes=1), 22520)])

    fetcher = SimpleNamespace(fetch_option_minutes=option, fetch_spot_minutes=spot,
                              fetch_option_observation=AsyncMock(return_value=None))
    result = await run_reference_recovery(pm, fetcher, logger)
    assert result["corrected"] == 1
    accounting = logger.apply_option_accounting_correction.call_args.args[3]
    assert accounting["legs"]["T1"]["option_price"] == 150
    assert accounting["legs"]["EXIT"]["spot_price"] == 22520


@pytest.mark.asyncio
async def test_persistent_deferral_is_bounded():
    request = AsyncMock(side_effect=ReferencePriceDeferred())
    with patch("execution.reference_recovery.asyncio.sleep", new=AsyncMock()) as sleep:
        with pytest.raises(ReferencePriceDeferred):
            await _retry_deferred(request)
    assert request.await_count == 3
    assert sleep.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('source,seconds', [('dhan_last_trade', 23), ('completed_5m_option_close', 0)])
async def test_premium_trigger_recovery_fetches_missing_spot_without_changing_trigger(source, seconds):
    pm = _make_pm()
    row = closed_row()
    opt = row['option_trailing']
    opt.update(policy_version='option_premium_protection_v2', exit={'stop_domain': 'OPTION_PREMIUM'})
    leg = opt['accounting']['legs']['EXIT']
    event = EXIT + timedelta(seconds=seconds)
    leg.update(event_at=event.isoformat(), option_source=source, option_approximate=False,
               trigger_price=155, effective_stop=156, stop_source='ATR_TRAILING')
    before = deepcopy(leg)
    logger = SimpleNamespace(list_incomplete_option_accounting=Mock(return_value=[row]),
                             apply_option_accounting_correction=Mock(return_value={'success': True}),
                             sync_option_reference_ml_label=Mock())
    fetcher = client()
    start = EXIT if seconds else EXIT - timedelta(minutes=1)
    fetcher.fetch_spot_minutes.return_value = [bar(start, 22520)]
    result = await run_reference_recovery(pm, fetcher, logger)
    assert result['corrected'] == 1
    fetcher.fetch_spot_minutes.assert_awaited_once()
    recovered = logger.apply_option_accounting_correction.call_args.args[3]['legs']['EXIT']
    assert recovered['spot_price'] == 22520
    assert recovered['spot_approximate'] is True
    for key, value in before.items():
        if key != 'spot_price':
            assert recovered[key] == value


@pytest.mark.asyncio
async def test_post_expiry_and_incomplete_option_pins_do_not_spam_warnings_or_block_spot_recovery(caplog):
    pm = _make_pm()
    post_expiry_exit = datetime(2026, 12, 9, 9, 20, tzinfo=IST)
    post_expiry = closed_row("post-expiry")
    post_expiry["option_trailing"]["contract"] = {
        "security_id": "42761",
        "exchange_segment": "NSE_FNO",
        "expiry": "2026-12-08",
        "strike": 25950,
        "option_type": "PE",
    }
    post_expiry["option_trailing"]["accounting"] = {"legs": {
        "T1": {"event_at": "2026-12-08T09:58:02+00:00", "spot_price": 25913.2, "option_price": 20.8},
        "EXIT": {"event_at": post_expiry_exit.isoformat(), "spot_price": None,
                 "option_source": "completed_5m_close"},
    }}

    incomplete = closed_row("incomplete-pin")
    incomplete["option_trailing"]["contract"] = {"security_id": "42762"}
    incomplete["option_trailing"]["accounting"] = {"legs": {
        "EXIT": {"event_at": "2026-12-08T09:58:02+00:00", "spot_price": 25900.0},
    }}
    inc_totals = pm._reference_totals(incomplete["active_trade"])
    incomplete.update(
        pnl_points=inc_totals["spot_total_points"],
        option_pnl_points=inc_totals["option_total_points"],
    )

    real_validation = PriceFetcher.__new__(PriceFetcher)

    async def strict_option_minutes(contract, event_at):
        real_validation._reference_contract(contract, event_at)
        return []

    fetcher = SimpleNamespace(
        fetch_option_minutes=AsyncMock(side_effect=strict_option_minutes),
        fetch_option_observation=AsyncMock(side_effect=strict_option_minutes),
        fetch_spot_minutes=AsyncMock(return_value=[bar(post_expiry_exit - timedelta(minutes=1), 25938.2)]),
    )
    logger = SimpleNamespace(
        list_incomplete_option_accounting=Mock(return_value=[post_expiry, incomplete]),
        apply_option_accounting_correction=Mock(return_value={"success": True}),
        sync_option_reference_ml_label=Mock(return_value={"success": True, "matched": 0}),
    )

    with caplog.at_level("WARNING", logger="execution.reference_recovery"):
        result = await run_reference_recovery(pm, fetcher, logger)

    assert result["corrected"] == 1
    args = logger.apply_option_accounting_correction.call_args.args
    assert args[0] == "post-expiry"
    assert args[3]["legs"]["EXIT"]["spot_price"] == 25938.2
    fetcher.fetch_option_minutes.assert_not_awaited()
    fetcher.fetch_option_observation.assert_not_awaited()
    fetcher.fetch_spot_minutes.assert_awaited_once()
    assert not [rec for rec in caplog.records if "reference history unavailable" in rec.message]


@pytest.mark.asyncio
async def test_quote_requests_skipped_when_now_crosses_expiry_midnight():
    pm = _make_pm()
    row = closed_row("midnight-quote")
    opt = row["option_trailing"]
    opt["contract"] = {
        "security_id": "42761",
        "exchange_segment": "NSE_FNO",
        "expiry": "2026-12-08",
        "strike": 25950,
        "option_type": "PE",
    }
    opt["accounting"] = {"legs": {
        "T1": {"source_minute": None, "event_at": "2026-12-08T23:59:58+05:30",
               "spot_price": 25913.2, "option_price": None},
        "EXIT": {"event_at": "2026-12-08T15:30:00+05:30", "spot_price": 25920.0, "option_price": 21.0},
    }}
    totals = pm._reference_totals(row["active_trade"])
    row.update(pnl_points=totals["spot_total_points"], option_pnl_points=totals["option_total_points"])

    real_validation = PriceFetcher.__new__(PriceFetcher)

    async def strict_option_minutes(contract, event_at):
        real_validation._reference_contract(contract, event_at)
        return []

    async def strict_option_observation(contract):
        real_validation._reference_contract(contract, datetime(2026, 12, 8, 18, 30, 2, tzinfo=timezone.utc))
        return None

    fetcher = SimpleNamespace(
        fetch_option_minutes=AsyncMock(side_effect=strict_option_minutes),
        fetch_option_observation=AsyncMock(side_effect=strict_option_observation),
        fetch_spot_minutes=AsyncMock(return_value=[]),
    )
    logger = SimpleNamespace(
        list_incomplete_option_accounting=Mock(return_value=[row]),
        apply_option_accounting_correction=Mock(),
        sync_option_reference_ml_label=Mock(return_value={"success": True, "matched": 0}),
    )

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 8, 18, 30, 2, tzinfo=timezone.utc).astimezone(tz) if tz else datetime(2026, 12, 8, 18, 30, 2)

    with patch("execution.reference_recovery.datetime", _FrozenDatetime):
        await run_reference_recovery(pm, fetcher, logger)

    fetcher.fetch_option_minutes.assert_awaited_once()
    fetcher.fetch_option_observation.assert_not_awaited()


