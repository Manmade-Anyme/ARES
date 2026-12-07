"""Unit tests for Pre-T1 Time-Stop / Half-SL Tightening (0-1 DTE)."""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch
import pytest

from position_manager import PositionManager


IST = timezone(timedelta(hours=5, minutes=30))


def _make_pm():
    """Create a PositionManager with Supabase mocked out."""
    mock_client = MagicMock()
    mock_client.table.return_value.select.return_value.execute.return_value.data = []
    mock_client.table.return_value.select.return_value.eq.return_value.execute.return_value.data = [
        {"market_context": {}}
    ]
    mock_client.table.return_value.update.return_value.eq.return_value.execute.return_value.data = [
        {"id": "t1"}
    ]
    with patch("position_manager.create_client", return_value=mock_client), patch(
        "position_manager.AnalyticsLogger"
    ):
        pm = PositionManager()
    pm.is_initialized = True
    return pm


def _make_trade(
    *,
    trade_id="trade-1",
    direction="BULLISH",
    entry_price=24000.0,
    stop_loss=23960.0,
    target_1=24080.0,
    target_2=24160.0,
    state="OPEN",
    entry_ts="2026-04-07T04:30:00+00:00",  # 10:00 IST on 2026-04-07
    expiry_date="2026-04-07",  # 0 DTE
    option_entry=200.0,
    option_sl=160.0,
    locked_option_sl=160.0,
    initial_sl=None,
    include_option_trailing=True,
):
    market_context = {
        "options_sizing": {
            "expiry_date": expiry_date,
            "entry_limit": option_entry,
            "option_sl": option_sl,
        }
    }
    if include_option_trailing:
        market_context["option_trailing"] = {
            "policy_version": "option_premium_protection_v2",
            "phase": "PRE_T1" if state == "OPEN" else "POST_T1",
            "contract": {
                "security_id": "12345",
                "exchange_segment": "NSE_FNO",
                "expiry": expiry_date,
                "strike": 24000,
                "option_type": "CE" if direction == "BULLISH" else "PE",
            },
            "original_option_entry": option_entry,
            "original_option_sl": option_sl,
            "locked_option_sl": locked_option_sl,
            "index_guard_stop": stop_loss,
            "activated_at": entry_ts,
        }
    trade = {
        "id": trade_id,
        "direction": direction,
        "entry_price": entry_price,
        "stop_loss": stop_loss,
        "target_1": target_1,
        "target_2": target_2,
        "state": state,
        "entry_timestamp": entry_ts,
        "market_context": market_context,
    }
    if initial_sl is not None:
        trade["initial_sl"] = initial_sl
    return trade


@pytest.mark.asyncio
async def test_bullish_0dte_tightens_spot_and_option_sl_and_is_idempotent():
    pm = _make_pm()
    entry_dt = datetime(2026, 4, 7, 10, 0, tzinfo=IST)
    trade = _make_trade(
        direction="BULLISH",
        entry_price=24000.0,
        stop_loss=23960.0,
        target_1=24080.0,
        entry_ts=entry_dt.astimezone(timezone.utc).isoformat(),
        expiry_date="2026-04-07",  # 0 DTE
        option_entry=200.0,
        option_sl=160.0,
        locked_option_sl=160.0,
    )
    pm.active_trades = [trade]

    # At exactly 35 minutes elapsed, price is still between entry and tightened SL
    t_35 = entry_dt + timedelta(minutes=35)
    await pm.update_trades(24010.0, event_time=t_35)

    assert trade["stop_loss"] == 23980.0
    opt = trade["market_context"]["option_trailing"]
    assert opt["original_option_sl"] == 180.0
    assert opt["locked_option_sl"] == 180.0
    assert opt["index_guard_stop"] == 23980.0
    assert trade["market_context"]["pre_t1_sl_tightened"] is True

    # Repeat ticks at 40m and 50m must NOT halve again (idempotent)
    await pm.update_trades(24010.0, event_time=entry_dt + timedelta(minutes=40))
    await pm.update_trades(24010.0, event_time=entry_dt + timedelta(minutes=50))
    assert trade["stop_loss"] == 23980.0
    assert opt["original_option_sl"] == 180.0
    assert opt["locked_option_sl"] == 180.0


@pytest.mark.asyncio
async def test_bearish_1dte_tightens_spot_and_option_sl_and_is_idempotent():
    pm = _make_pm()
    entry_dt = datetime(2026, 4, 7, 10, 0, tzinfo=IST)
    trade = _make_trade(
        direction="BEARISH",
        entry_price=24000.0,
        stop_loss=24050.0,
        target_1=23900.0,
        target_2=23800.0,
        entry_ts=entry_dt.astimezone(timezone.utc).isoformat(),
        expiry_date="2026-04-08",  # 1 DTE
        option_entry=180.0,
        option_sl=140.0,
        locked_option_sl=140.0,
    )
    pm.active_trades = [trade]

    t_36 = entry_dt + timedelta(minutes=36)
    await pm.update_trades(23990.0, event_time=t_36)

    # BEARISH: SL moves DOWN toward entry: 24000 + 0.5 * 50 = 24025.0
    assert trade["stop_loss"] == 24025.0
    opt = trade["market_context"]["option_trailing"]
    assert opt["original_option_sl"] == 160.0
    assert opt["locked_option_sl"] == 160.0
    assert opt["index_guard_stop"] == 24025.0
    assert trade["market_context"]["pre_t1_sl_tightened"] is True

    # Idempotent on subsequent ticks
    await pm.update_trades(23990.0, event_time=entry_dt + timedelta(minutes=45))
    assert trade["stop_loss"] == 24025.0
    assert opt["original_option_sl"] == 160.0
    assert opt["locked_option_sl"] == 160.0


@pytest.mark.asyncio
async def test_under_35_minutes_untouched():
    pm = _make_pm()
    entry_dt = datetime(2026, 4, 7, 10, 0, tzinfo=IST)
    trade = _make_trade(
        direction="BULLISH",
        entry_price=24000.0,
        stop_loss=23960.0,
        entry_ts=entry_dt.astimezone(timezone.utc).isoformat(),
        expiry_date="2026-04-07",  # 0 DTE
        option_entry=200.0,
        option_sl=160.0,
        locked_option_sl=160.0,
    )
    pm.active_trades = [trade]

    t_34 = entry_dt + timedelta(minutes=34, seconds=59)
    await pm.update_trades(24010.0, event_time=t_34)

    assert trade["stop_loss"] == 23960.0
    opt = trade["market_context"]["option_trailing"]
    assert opt["original_option_sl"] == 160.0
    assert opt["locked_option_sl"] == 160.0
    assert not trade["market_context"].get("pre_t1_sl_tightened")


@pytest.mark.asyncio
async def test_over_1_dte_untouched():
    pm = _make_pm()
    entry_dt = datetime(2026, 4, 7, 10, 0, tzinfo=IST)
    trade = _make_trade(
        direction="BULLISH",
        entry_price=24000.0,
        stop_loss=23960.0,
        entry_ts=entry_dt.astimezone(timezone.utc).isoformat(),
        expiry_date="2026-04-09",  # 2 DTE (> max_dte=1)
        option_entry=200.0,
        option_sl=160.0,
        locked_option_sl=160.0,
    )
    pm.active_trades = [trade]

    await pm.update_trades(24010.0, event_time=entry_dt + timedelta(minutes=45))

    assert trade["stop_loss"] == 23960.0
    opt = trade["market_context"]["option_trailing"]
    assert opt["original_option_sl"] == 160.0
    assert opt["locked_option_sl"] == 160.0
    assert not trade["market_context"].get("pre_t1_sl_tightened")


@pytest.mark.asyncio
async def test_post_t1_trade_untouched():
    pm = _make_pm()
    entry_dt = datetime(2026, 4, 7, 10, 0, tzinfo=IST)
    trade = _make_trade(
        direction="BULLISH",
        entry_price=24000.0,
        stop_loss=24000.0,  # Moved to BE on T1
        state="T1_HIT",
        entry_ts=entry_dt.astimezone(timezone.utc).isoformat(),
        expiry_date="2026-04-07",
        option_entry=200.0,
        option_sl=160.0,
        locked_option_sl=200.0,
    )
    pm.active_trades = [trade]

    await pm.update_trades(24050.0, event_time=entry_dt + timedelta(minutes=45))

    assert trade["stop_loss"] == 24000.0
    opt = trade["market_context"]["option_trailing"]
    assert opt["locked_option_sl"] == 200.0
    assert not trade["market_context"].get("pre_t1_sl_tightened")


@pytest.mark.asyncio
async def test_existing_tighter_stop_never_loosened():
    pm = _make_pm()
    entry_dt = datetime(2026, 4, 7, 10, 0, tzinfo=IST)
    # Initial SL was 23960 (risk=40, half-risk tightened=23980),
    # but current SL is already tighter at 23990, and locked_option_sl is already 190 (> 180).
    trade = _make_trade(
        direction="BULLISH",
        entry_price=24000.0,
        stop_loss=23990.0,
        initial_sl=23960.0,
        entry_ts=entry_dt.astimezone(timezone.utc).isoformat(),
        expiry_date="2026-04-07",
        option_entry=200.0,
        option_sl=160.0,
        locked_option_sl=190.0,
    )
    pm.active_trades = [trade]

    await pm.update_trades(24010.0, event_time=entry_dt + timedelta(minutes=40))

    assert trade["stop_loss"] == 23990.0
    opt = trade["market_context"]["option_trailing"]
    assert opt["locked_option_sl"] == 190.0
    assert opt["original_option_sl"] == 180.0
    assert trade["market_context"]["pre_t1_sl_tightened"] is True


@pytest.mark.asyncio
async def test_disabled_flag_untouched():
    pm = _make_pm()
    entry_dt = datetime(2026, 4, 7, 10, 0, tzinfo=IST)
    trade = _make_trade(
        direction="BULLISH",
        entry_price=24000.0,
        stop_loss=23960.0,
        entry_ts=entry_dt.astimezone(timezone.utc).isoformat(),
        expiry_date="2026-04-07",
        option_entry=200.0,
        option_sl=160.0,
        locked_option_sl=160.0,
    )
    pm.active_trades = [trade]

    with patch("position_manager.settings.pre_t1_sl_tighten_enabled", False, create=True):
        await pm.update_trades(24010.0, event_time=entry_dt + timedelta(minutes=45))

    assert trade["stop_loss"] == 23960.0
    opt = trade["market_context"]["option_trailing"]
    assert opt["original_option_sl"] == 160.0
    assert opt["locked_option_sl"] == 160.0
    assert not trade["market_context"].get("pre_t1_sl_tightened")


@pytest.mark.asyncio
async def test_tightened_sl_triggers_sl_hit_on_breach():
    pm = _make_pm()
    entry_dt = datetime(2026, 4, 7, 10, 0, tzinfo=IST)
    trade = _make_trade(
        direction="BULLISH",
        entry_price=24000.0,
        stop_loss=23960.0,
        entry_ts=entry_dt.astimezone(timezone.utc).isoformat(),
        expiry_date="2026-04-07",
        include_option_trailing=False,
    )
    pm.active_trades = [trade]

    # At 35m, SL tightens to 23980; price at 23975 breaches tightened SL -> SL_HIT
    events = await pm.update_trades(23975.0, event_time=entry_dt + timedelta(minutes=35))

    assert trade["stop_loss"] == 23980.0
    assert trade["state"] == "CLOSED"
    assert ("trade-1", "SL_HIT") in events
