from datetime import date, datetime, timezone

import pytest

import reports
from reports import (
    build_report_embed,
    compute_metrics,
    is_last_trading_day_of_month,
    is_performance_report_window,
)


@pytest.mark.asyncio
async def test_report_read_waiting_for_client_lock_keeps_event_loop_responsive(monkeypatch):
    import asyncio
    import threading
    from unittest.mock import AsyncMock, MagicMock

    lock = threading.Lock()
    started = asyncio.Event()
    loop = asyncio.get_running_loop()
    acquired = []

    def read_trades(*args, client_lock):
        loop.call_soon_threadsafe(started.set)
        acquired.append(client_lock.acquire(timeout=2))
        if acquired[-1]:
            client_lock.release()
        return []

    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.post = AsyncMock(return_value=MagicMock())
    monkeypatch.setattr(reports, "fetch_closed_trades", read_trades)
    monkeypatch.setattr(reports.httpx, "AsyncClient", lambda: client)
    monkeypatch.setattr(reports.settings, "discord_webhook_url", "https://example.test/report")
    with lock:
        task = asyncio.create_task(
            reports.send_performance_report(None, datetime(2026, 11, 6), "weekly", client_lock=lock)
        )
        await asyncio.wait_for(started.wait(), timeout=3)
    assert await task
    assert acquired == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_stage", ["build", "post"])
async def test_report_failure_notifies_health(monkeypatch, failure_stage):
    from unittest.mock import AsyncMock, MagicMock
    import alerts

    monkeypatch.setattr(reports.settings, "discord_webhook_url", "https://example.test/secret")
    alert = AsyncMock()
    monkeypatch.setattr(alerts, "send_error_alert", alert)
    if failure_stage == "build":
        monkeypatch.setattr(reports, "fetch_closed_trades", MagicMock(side_effect=ValueError("secret")))
    else:
        monkeypatch.setattr(reports, "fetch_closed_trades", MagicMock(return_value=[]))
        client = MagicMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=None)
        client.post = AsyncMock(side_effect=ValueError("secret"))
        monkeypatch.setattr(reports.httpx, "AsyncClient", MagicMock(return_value=client))

    assert not await reports.send_performance_report(None, datetime(2026, 11, 6), "weekly")
    alert.assert_awaited_once_with("WEEKLY performance report failed: ValueError")


@pytest.mark.asyncio
async def test_health_alert_failure_logs_type_without_secrets(monkeypatch, capsys):
    from unittest.mock import AsyncMock, MagicMock
    import httpx
    import alerts

    report_url = "https://example.test/report-token"
    health_url = "https://example.test/health-token"
    monkeypatch.setattr(reports.settings, "discord_webhook_url", report_url)
    monkeypatch.setattr(reports.settings, "discord_health_webhook_url", health_url)
    monkeypatch.setattr(reports, "fetch_closed_trades", MagicMock(side_effect=ValueError("secret")))
    response = httpx.Response(500, request=httpx.Request("POST", health_url))
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    client.post = AsyncMock(return_value=response)
    monkeypatch.setattr(alerts.httpx, "AsyncClient", MagicMock(return_value=client))

    assert not await reports.send_performance_report(None, datetime(2026, 11, 6), "weekly")
    output = capsys.readouterr().out
    assert "Discord error alert failed: HTTPStatusError" in output
    assert "report-token" not in output
    assert "health-token" not in output


@pytest.mark.parametrize(
    ("now_ist", "expected"),
    [
        (datetime(2026, 10, 30, 15, 37, 59), False),
        (datetime(2026, 10, 30, 15, 38), True),
        (datetime(2026, 10, 30, 15, 39, 59), True),
        (datetime(2026, 10, 30, 15, 40), False),
        (datetime(2026, 10, 30, 10, 8, tzinfo=timezone.utc), True),
    ],
)
def test_performance_report_window_starts_at_1538_ist_and_ends_before_1540(now_ist, expected):
    assert is_performance_report_window(now_ist) is expected


def _closed_trade(
    *,
    setup_type="FAILED_BREAKOUT",
    spot_points=12.0,
    entry_premium=100.0,
    exit_premium=115.0,
    contract_lot_size=65,
    approximate_entry=False,
    approximate_exit=False,
    milestones=None,
    include_reference=True,
):
    market_context = {
        "options_sizing": {
            "option_delta": 0.5,
            "suggested_lots": 9,
            "final_lots": 7,
            "lot_size": 77,
            "entry_limit": 101.0,
            "option_sl": 90.0,
            "option_target": 120.0,
        }
    }
    row = {
        "id": "trade-1",
        "setup_type": setup_type,
        "pnl_points": spot_points,
        "result_state": "SL_HIT",
        "exit_timestamp": "2026-10-30T04:10:00Z",
        "market_context": market_context,
    }
    if include_reference:
        premium_points = exit_premium - entry_premium
        market_context["option_reference"] = {
            "formula_version": "one_lot_hold_to_exit_v1",
            "status": "CLOSED",
            "reference_lots": 1,
            "contract": {
                "security_id": "51333",
                "exchange_segment": "NSE_FNO",
                "expiry_date": "2026-11-03",
                "strike": 22550,
                "option_type": "PE",
                "lot_size": contract_lot_size,
            },
            "entry_event_at": "2026-10-30T09:20:00+05:30",
            "entry": {
                "price": entry_premium,
                "observed_at": (
                    "2026-10-30T09:21:00+05:30" if approximate_entry
                    else "2026-10-30T09:20:01+05:30"
                ),
                "source": "completed_1m_close" if approximate_entry else "dhan_last_trade",
                "approximate": approximate_entry,
            },
            "milestones": milestones or {},
            "exit_event_at": "2026-10-30T09:40:00+05:30",
            "exit_reason": "SL_HIT",
            "exit": {
                "price": exit_premium,
                "observed_at": (
                    "2026-10-30T09:41:00+05:30" if approximate_exit
                    else "2026-10-30T09:40:01+05:30"
                ),
                "source": "completed_1m_close" if approximate_exit else "dhan_last_trade",
                "approximate": approximate_exit,
            },
            "premium_points": premium_points,
        }
        row["option_reference_pnl_points"] = premium_points
    return row


def test_compute_metrics_calculates_full_one_lot_option_move_from_captured_contract():
    metrics = compute_metrics([_closed_trade()])
    overall = metrics["overall"]
    reference = overall["option_reference"]

    assert overall["net_points"] == 12.0
    assert reference["net_premium_points"] == 15.0
    assert reference["net_rupees"] == 975.0
    assert reference["priced_trades"] == reference["eligible_trades"] == 1
    assert reference["coverage_pct"] == 100.0
    assert reference["exact"] == {"trades": 1, "premium_points": 15.0, "rupees": 975.0}
    # The contract lot-size snapshot (65) applies; planned lots and sizing lot size do not.


def test_compute_metrics_keeps_exact_and_approximate_subtotals_labeled():
    approximate = _closed_trade(
        setup_type="TREND_CONTINUATION",
        entry_premium=80.0,
        exit_premium=72.0,
        contract_lot_size=50,
        approximate_exit=True,
    )
    metrics = compute_metrics([_closed_trade(), approximate])
    reference = metrics["overall"]["option_reference"]

    assert reference["net_premium_points"] == 7.0
    assert reference["net_rupees"] == 575.0
    assert reference["exact"] == {"trades": 1, "premium_points": 15.0, "rupees": 975.0}
    assert reference["approximate"] == {"trades": 1, "premium_points": -8.0, "rupees": -400.0}
    assert reference["priced_trades"] == reference["eligible_trades"] == 2

    embed = build_report_embed("WEEKLY", "26 Oct – 30 Oct 2026", metrics)
    overall = next(field["value"] for field in embed["fields"] if field["name"] == "📋 Overall")
    assert "Exact" in overall
    assert "Approximate" in overall
    assert "Exact subtotal: +15.0 pts / +₹975" in overall
    assert "Approximate subtotal: -8.0 pts / -₹400" in overall


def test_compute_metrics_marks_period_option_totals_unavailable_when_any_trade_lacks_prices():
    metrics = compute_metrics([_closed_trade(), _closed_trade(include_reference=False)])
    reference = metrics["overall"]["option_reference"]

    assert reference["priced_trades"] == 1
    assert reference["eligible_trades"] == 2
    assert reference["coverage_pct"] == 50.0
    assert reference["net_premium_points"] is None
    assert reference["net_rupees"] is None

    embed = build_report_embed("WEEKLY", "26 Oct – 30 Oct 2026", metrics)
    overall = next(field["value"] for field in embed["fields"] if field["name"] == "📋 Overall")
    assert "Unavailable" in overall
    assert "Exact subtotal: unavailable (incomplete coverage)" in overall
    assert "Approximate subtotal: unavailable (incomplete coverage)" in overall
    assert "15.0 pts / +₹975" not in overall
    assert "1/2" in overall
    assert "50%" in overall


def test_compute_metrics_reports_zero_priced_and_unavailable_when_no_option_prices_exist():
    metrics = compute_metrics([_closed_trade(include_reference=False)])
    reference = metrics["overall"]["option_reference"]

    assert reference["priced_trades"] == 0
    assert reference["eligible_trades"] == 1
    assert reference["coverage_pct"] == 0.0
    assert reference["net_premium_points"] is None
    assert reference["net_rupees"] is None

    embed = build_report_embed("WEEKLY", "26 Oct – 30 Oct 2026", metrics)
    overall = next(field["value"] for field in embed["fields"] if field["name"] == "📋 Overall")
    assert "Unavailable" in overall
    assert "0/1" in overall
    assert "0%" in overall


def test_spot_t1_t2_milestones_do_not_change_hold_to_final_exit_option_pnl():
    without_milestones = compute_metrics([_closed_trade()])["overall"]["option_reference"]
    with_milestones = compute_metrics(
        [
            _closed_trade(
                milestones={
                    "T1": {
                        "event_at": "2026-10-30T09:30:00+05:30",
                        "spot_target": 22870.0,
                        "spot_price": 22871.2,
                        "source": "completed_candle_touch",
                    },
                    "T2": {
                        "event_at": "2026-10-30T09:35:00+05:30",
                        "spot_target": 22900.0,
                        "spot_price": 22901.0,
                        "source": "completed_candle_touch",
                    },
                }
            )
        ]
    )["overall"]["option_reference"]

    assert with_milestones["net_premium_points"] == without_milestones["net_premium_points"] == 15.0
    assert with_milestones["net_rupees"] == without_milestones["net_rupees"] == 975.0


def test_report_embed_shows_spot_and_option_points_without_old_or_setup_rupee_estimates():
    metrics = compute_metrics([_closed_trade()])
    embed = build_report_embed("WEEKLY", "26 Oct – 30 Oct 2026", metrics)
    all_text = "\n".join(
        [embed["title"], embed["description"]]
        + [field["name"] + "\n" + field["value"] for field in embed["fields"]]
        + [embed["footer"]["text"]]
    )

    assert "Net Spot Points" in all_text
    assert "Net Option Premium Points" in all_text
    assert "One-Lot Option P&L" in all_text
    assert "Est. Spot movement P&L" not in all_text
    assert "Est. Bracket 1-Lot P&L" not in all_text
    assert "delta-based estimate" not in all_text
    setup_value = next(field["value"] for field in embed["fields"] if field["name"] == "Failed Breakout")
    assert "Net +12.0 spot pts" in setup_value
    assert "₹" not in setup_value


@pytest.mark.asyncio
async def test_send_performance_report_alerts_health_webhook_on_failure(monkeypatch):
    from unittest.mock import AsyncMock, MagicMock, patch
    import reports
    from config import settings

    monkeypatch.setattr(settings, "discord_webhook_url", "http://example.com/webhook")
    
    mock_supabase = MagicMock()
    mock_supabase.table.return_value.select.return_value.gte.return_value.lte.return_value.eq.return_value.order.return_value.order.return_value.range.return_value.execute.side_effect = RuntimeError("DB connection dropped")

    with patch("alerts.send_error_alert", new_callable=AsyncMock) as mock_alert:
        ok = await reports.send_performance_report(mock_supabase, datetime(2026, 11, 6, 15, 29), "weekly")
        assert ok is False
        mock_alert.assert_awaited_once()
        assert "WEEKLY performance report failed" in mock_alert.await_args[0][0]


def _legacy_report_trade(setup, spot_points, entry_premium=None, exit_premium=None, lot_size=65):
    entry_at = "2026-10-30T09:20:00+05:30"
    exit_at = "2026-10-30T09:40:00+05:30"
    context = {}
    row = {
        "setup_type": setup,
        "pnl_points": spot_points,
        "result_state": "SL_HIT",
        "entry_timestamp": entry_at,
        "exit_timestamp": exit_at,
        "market_context": context,
    }
    if entry_premium is not None and exit_premium is not None:
        context["option_reference"] = {
            "formula_version": "one_lot_hold_to_exit_v1",
            "status": "CLOSED",
            "reference_lots": 1,
            "contract": {
                "security_id": "51333", "exchange_segment": "NSE_FNO",
                "expiry_date": "2026-11-03", "strike": 22550,
                "option_type": "PE", "lot_size": lot_size,
            },
            "entry_event_at": entry_at,
            "entry": {"price": entry_premium, "observed_at": "2026-10-30T09:20:01+05:30",
                      "source": "dhan_last_trade", "approximate": False},
            "exit_event_at": exit_at,
            "exit_reason": "SL_HIT",
            "exit": {"price": exit_premium, "observed_at": "2026-10-30T09:40:01+05:30",
                     "source": "dhan_last_trade", "approximate": False},
            "premium_points": round(exit_premium - entry_premium, 8),
        }
    return row


def test_metrics():
    trades = [
        _legacy_report_trade("FAILED_BREAKOUT", 30.0, 100.0, 120.0),
        _legacy_report_trade("FAILED_BREAKOUT", -10.0, 100.0, 90.0),
        _legacy_report_trade("OI_WALL_REJECTION", 20.0),
        _legacy_report_trade("EXHAUSTION_REVERSAL", 0.0, 100.0, 100.0),
        _legacy_report_trade("EXHAUSTION_REVERSAL", 10.0),
    ]
    metrics = compute_metrics(trades)
    overall = metrics["overall"]

    assert overall["trades"] == 5
    assert overall["wins"] == 3
    assert overall["win_rate"] == 60.0
    assert overall["net_points"] == 50.0
    assert overall["best"] == 30.0 and overall["worst"] == -10.0
    reference = overall["option_reference"]
    assert reference["priced_trades"] == 3
    assert reference["eligible_trades"] == 5
    assert reference["net_premium_points"] is None
    assert reference["net_rupees"] is None
    assert reference["exact"] == {"trades": 3, "premium_points": 10.0, "rupees": 650.0}

    fb = metrics["per_setup"]["FAILED_BREAKOUT"]
    assert fb["trades"] == 2 and fb["net_points"] == 20.0
    oi = metrics["per_setup"]["OI_WALL_REJECTION"]
    assert oi["trades"] == 1 and "option_reference" not in oi
    assert metrics["per_setup"]["TREND_CONTINUATION"]["trades"] == 0
    empty = compute_metrics([])["overall"]
    assert empty["trades"] == 0 and empty["win_rate"] == 0.0
    assert empty["option_reference"]["net_rupees"] is None


def test_last_trading_day():
    assert is_last_trading_day_of_month(date(2026, 7, 31)) is True
    assert is_last_trading_day_of_month(date(2026, 7, 30)) is False
    assert is_last_trading_day_of_month(date(2026, 5, 29)) is True


def test_stopped_out_at_be_keeps_spot_outcome_separate_from_option_reference():
    trade = _legacy_report_trade("OI_WALL_REJECTION", 50.0, 100.0, 125.0)
    trade["result_state"] = "STOPPED_OUT_AT_BE"
    trade["market_context"]["option_reference"]["exit_reason"] = "STOPPED_OUT_AT_BE"
    metrics = compute_metrics([trade])["overall"]

    assert metrics["wins"] == 1
    assert metrics["win_rate"] == 100.0
    assert metrics["net_points"] == 50.0
    assert metrics["option_reference"]["net_premium_points"] == 25.0
    assert metrics["option_reference"]["net_rupees"] == 25.0 * 65


