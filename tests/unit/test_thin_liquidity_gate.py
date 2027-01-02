"""Unit and acceptance tests for Thin-Liquidity Gate & strict 10m cooldown (TASK-20270101)."""

import asyncio
from datetime import date, datetime, time, timedelta
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from config_profiles import EXPIRY_CONFIG, NON_EXPIRY_CONFIG
from detectors.oi_wall_entry import OIWallEntryFilter
from engine import AresEngine
import main
from ml_signal.dataset import _numeric_only
from models import (
    ATMStrikes,
    AresSignal,
    Direction,
    OHLCVCandle,
    OIWallBias,
    OIWallEntryDecision,
    OIWallTelemetry,
    OptionRow,
    SetupType,
)
from oi_watch_context import IST
from storage import Storage
from thin_liquidity_gate import (
    ThinLiquidityTracker,
    extract_volume_observation,
    format_candle_start_ist,
)


def _ist(y, mo, d, h, mi, s=0):
    return datetime(y, mo, d, h, mi, s, tzinfo=IST)


def _make_candle(ts, volume=500_000, close=25300.0):
    return OHLCVCandle(
        timestamp=ts,
        open=close,
        high=close + 5.0,
        low=close - 5.0,
        close=close,
        volume=volume,
        vwap=close,
    )


def _make_atm(spot=25300.0):
    ce = OptionRow(strike=25300, option_type="CE", ltp=100.0, oi=5_000_000, oi_change_pct=2.0, iv=12.0, delta=0.5)
    pe = OptionRow(strike=25300, option_type="PE", ltp=100.0, oi=5_000_000, oi_change_pct=2.0, iv=12.0, delta=-0.5)
    return ATMStrikes(spot_price=spot, ce=ce, pe=pe)


def _no_wall_decision():
    telemetry = OIWallTelemetry(
        bias=None,
        entry_status="NO_WALL",
        filter_state="NO_WALL",
        rejection_reason=None,
        initial_interaction_timestamp=None,
        initial_interaction_price=None,
        favourable_excursion_pts=None,
        retest_timestamp=None,
        reference_price=None,
        vwap=None,
        opening_range=None,
    )
    return OIWallEntryDecision(
        status="NO_WALL",
        wall_key=None,
        decision_id=None,
        bias=None,
        telemetry=telemetry,
        trigger_price=None,
        retest_timestamp=None,
        rejection_reason=None,
        reference_price=None,
    )


def _make_signal(setup_type, direction=Direction.BULLISH, ts=None):
    stop_loss = 25284.0 if direction == Direction.BULLISH else 25316.0
    target_1 = 25325.0 if direction == Direction.BULLISH else 25275.0
    target_2 = 25355.0 if direction == Direction.BULLISH else 25245.0
    return AresSignal(
        setup_type=setup_type,
        direction=direction,
        trigger_price=25300.0,
        stop_loss=stop_loss,
        target_1=target_1,
        target_2=target_2,
        confidence="MEDIUM",
        reasons=["test"],
        timestamp=ts or _ist(2027, 1, 1, 10, 15),
        strike_to_trade=25300,
        option_type="CE" if direction == Direction.BULLISH else "PE",
    )


def _seed_baseline_days(tracker, *, start_date=date(2026, 12, 18), days=10, vol=600_000.0):
    rows = []
    d = start_date
    seeded_days = 0
    while seeded_days < days:
        if d.weekday() < 5:
            cur = datetime.combine(d, time(9, 15), tzinfo=IST)
            end = datetime.combine(d, time(15, 30), tzinfo=IST)
            while cur <= end:
                rows.append((cur, vol))
                cur += timedelta(minutes=1)
            seeded_days += 1
        d += timedelta(days=1)
    tracker.seed_history(rows, current_date=date(2027, 1, 1))


class TestTimestampAndLegacyFallback:
    def test_format_candle_start_ist_handles_utc_z_and_short_offset(self):
        assert format_candle_start_ist("2027-01-01T06:28:45Z") == "2027-01-01T11:58:00+05:30"
        assert format_candle_start_ist("2027-01-01T06:28:45+00") == "2027-01-01T11:58:00+05:30"
        assert format_candle_start_ist("2027-01-01T06:28:45.5+00:00") == "2027-01-01T11:58:00+05:30"
        assert format_candle_start_ist("2027-01-01T06:28:45.12345z") == "2027-01-01T11:58:00+05:30"
        assert format_candle_start_ist("not-a-timestamp") is None

    def test_extract_prefers_candle_timestamp_and_supports_double_encoded_json(self):
        row = {
            "timestamp": "2027-01-01T06:29:02Z",
            "candle_features": json.dumps(json.dumps({
                "volume": 250000,
                "candle_timestamp": "2027-01-01T11:58:00+05:30",
            })),
        }
        ts, vol, used_legacy = extract_volume_observation(row)
        assert ts == _ist(2027, 1, 1, 11, 58)
        assert vol == 250000.0
        assert used_legacy is False

    def test_extract_legacy_fallback_subtracts_one_minute_and_filters_session_bounds(self):
        valid = {
            "timestamp": "2027-01-01T03:46:02Z",  # 09:16 IST poll -> 09:15 IST bar
            "candle_features": {"volume": 500000},
        }
        ts, vol, used_legacy = extract_volume_observation(valid)
        assert ts == _ist(2027, 1, 1, 9, 15)
        assert vol == 500000.0
        assert used_legacy is True

        before_open = {
            "timestamp": "2027-01-01T03:45:02Z",  # 09:15 IST poll -> 09:14 IST (< 09:15)
            "candle_features": {"volume": 500000},
        }
        assert extract_volume_observation(before_open) is None

        zero_vol = {
            "timestamp": "2027-01-01T05:00:02Z",
            "candle_features": {"volume": 0},
        }
        assert extract_volume_observation(zero_vol) is None

    def test_candle_timestamp_string_is_ignored_by_ml_numeric_only(self):
        cleaned = _numeric_only({"volume": 250000, "body_pct": 0.1, "candle_timestamp": "2027-01-01T11:58:00+05:30"})
        assert "candle_timestamp" not in cleaned
        assert cleaned["volume"] == 250000.0


class TestThinLiquidityGateRules:
    def test_jan_01_acceptance_blocks_7_of_8_allows_1337_and_blocks_1439(self):
        """Acceptance test replaying exported real ml_collection volumes
        (2026-12-17..2027-01-01 15:09 IST, legacy poll_minute - 1m candle start):
        blocks 7/8 entries, allows 13:37 (#3335) on ~85% recent-volume recovery,
        and blocks 14:39 (#4814) when trailing 30-positive-candle volume falls to ~48%.
        """
        from pathlib import Path

        fixture_path = Path(__file__).resolve().parent.parent / "fixtures" / "task20270101_jan01_volumes.json"
        payload = json.loads(fixture_path.read_text())
        prior_rows = []
        jan1_rows = []
        for day_str, bars in payload["days"].items():
            d = date.fromisoformat(day_str)
            for hm, vol in bars:
                hh, mm = map(int, hm.split(":"))
                ts = _ist(d.year, d.month, d.day, hh, mm)
                if day_str < "2027-01-01":
                    prior_rows.append((ts, float(vol)))
                else:
                    jan1_rows.append((ts, float(vol)))

        tracker = ThinLiquidityTracker(baseline_days=10)
        tracker.seed_history(prior_rows, current_date=date(2027, 1, 1))
        for ts, vol in jan1_rows:
            tracker.observe(ts, vol)

        entry_times = ["10:13", "10:14", "10:45", "11:17", "12:25", "12:58", "13:37", "14:39"]
        results = {}
        for hm in entry_times:
            hh, mm = map(int, hm.split(":"))
            results[hm] = tracker.evaluate(_ist(2027, 1, 1, hh, mm), config=NON_EXPIRY_CONFIG)

        blocked = [hm for hm, res in results.items() if not res.allowed]
        allowed = [hm for hm, res in results.items() if res.allowed]
        assert blocked == ["10:13", "10:14", "10:45", "11:17", "12:25", "12:58", "14:39"]
        assert allowed == ["13:37"]
        assert results["13:37"].reason_code == "RECENT_VOLUME_RECOVERY"
        assert results["13:37"].metrics["rv30m"] == pytest.approx(0.847, abs=0.002)
        assert results["14:39"].reason_code == "THIN_LIQUIDITY_BLOCKED"
        assert results["14:39"].metrics["rv30m"] == pytest.approx(0.478, abs=0.002)

    def test_rv30m_uses_last_30_strictly_positive_candles_ignoring_zero_glitches(self):
        tracker = ThinLiquidityTracker(baseline_days=10)
        _seed_baseline_days(tracker, start_date=date(2026, 12, 18), days=10, vol=600_000.0)

        # Feed 40 low bars, then 30 high bars (75%), then 15 zero-volume glitch bars.
        cur = _ist(2027, 1, 1, 9, 15)
        for _ in range(40):
            tracker.observe(cur, 200_000.0)
            cur += timedelta(minutes=1)
        for _ in range(30):
            tracker.observe(cur, 450_000.0)  # 75% of 600k
            cur += timedelta(minutes=1)
        for _ in range(15):
            tracker.observe(cur, 0.0)  # glitch bars must be ignored
            cur += timedelta(minutes=1)

        res = tracker.evaluate(cur - timedelta(minutes=1), config=NON_EXPIRY_CONFIG)
        assert res.allowed is True
        assert res.reason_code == "RECENT_VOLUME_RECOVERY"
        assert res.metrics["session_bars"] == 70
        assert res.metrics["rv30m"] == pytest.approx(0.75, abs=0.001)

    def test_fail_open_conditions(self):
        tracker = ThinLiquidityTracker(baseline_days=10)
        # Warmup (< 15 bars)
        for i in range(10):
            tracker.observe(_ist(2027, 1, 1, 9, 15 + i), 100_000.0)
        assert tracker.evaluate(_ist(2027, 1, 1, 9, 24), config=NON_EXPIRY_CONFIG).reason_code == "WARMUP_INSUFFICIENT_BARS"

        # Enough session bars, but < 3 prior days
        for i in range(10, 20):
            tracker.observe(_ist(2027, 1, 1, 9, 15 + i), 100_000.0)
        assert tracker.evaluate(_ist(2027, 1, 1, 9, 34), config=NON_EXPIRY_CONFIG).reason_code == "BASELINE_UNAVAILABLE"

        # Invalid timestamp
        assert tracker.evaluate("bad", config=NON_EXPIRY_CONFIG).reason_code == "BASELINE_UNAVAILABLE"

        # Pre-market and post-close bars must be ignored by observe() and seed_history()
        t2 = ThinLiquidityTracker(baseline_days=10)
        assert t2.seed_history([(_ist(2027, 1, 1, 9, 14), 500_000.0), (_ist(2027, 1, 1, 15, 40), 500_000.0)], current_date=date(2027, 1, 1)) == 0
        t2.observe(_ist(2027, 1, 1, 9, 14), 500_000.0)
        t2.observe(_ist(2027, 1, 1, 15, 40), 500_000.0)
        assert t2.current_bar_count == 0

        # Low rv10 with < 5 trailing positive baseline bars fails open as BASELINE_UNAVAILABLE
        t3 = ThinLiquidityTracker(baseline_days=10)
        prior = []
        for day_offset in (1, 2, 3):
            d = date(2026, 12, 28) + timedelta(days=day_offset)
            for i in range(4):
                prior.append((_ist(d.year, d.month, d.day, 9, 15 + i), 600_000.0))
        t3.seed_history(prior, current_date=date(2027, 1, 1))
        for i in range(20):
            t3.observe(_ist(2027, 1, 1, 9, 15 + i), 200_000.0)
        assert t3.evaluate(_ist(2027, 1, 1, 9, 34), config=NON_EXPIRY_CONFIG).reason_code == "BASELINE_UNAVAILABLE"

    def test_mid_session_restart_seeding_matches_live_and_rolls_over(self):
        tracker = ThinLiquidityTracker(baseline_days=10)
        _seed_baseline_days(tracker, start_date=date(2026, 12, 18), days=10, vol=600_000.0)
        today_rows = [(_ist(2027, 1, 1, 9, 15) + timedelta(minutes=i), 250_000.0) for i in range(45)]
        tracker.seed_history(today_rows, current_date=date(2027, 1, 1))
        # Re-observing duplicate minute overwrites idempotently without growing count.
        tracker.observe(_ist(2027, 1, 1, 9, 59), 250_000.0)
        assert tracker.current_bar_count == 45
        res = tracker.evaluate(_ist(2027, 1, 1, 9, 59), config=NON_EXPIRY_CONFIG)
        assert res.allowed is False
        assert res.reason_code == "THIN_LIQUIDITY_BLOCKED"

        # Next trading day rolls completed session into history (capped at 10 days).
        tracker.observe(_ist(2027, 1, 4, 9, 15), 600_000.0)
        assert tracker.baseline_day_count == 10
        assert tracker.current_bar_count == 1

    def test_profiles_share_default_gate_thresholds(self):
        assert NON_EXPIRY_CONFIG.thin_liquidity_gate_enabled is True
        assert EXPIRY_CONFIG.thin_liquidity_gate_enabled is True
        assert NON_EXPIRY_CONFIG.thin_liquidity_min_session_rel_vol == 0.60
        assert EXPIRY_CONFIG.thin_liquidity_min_recent_rel_vol == 0.70


class TestEngineCommonGateAndDec09Cooldown:
    def _build_thin_engine(self):
        engine = AresEngine()
        engine.iv_option_tracker.observe = MagicMock()
        _seed_baseline_days(engine.thin_liquidity_tracker, start_date=date(2026, 12, 18), days=10, vol=600_000.0)
        for i in range(40):
            engine.thin_liquidity_tracker.observe(_ist(2027, 1, 1, 9, 15 + i), 250_000.0)
        return engine

    @pytest.mark.parametrize("setup_type,detector_attr", [
        (SetupType.FAILED_BREAKOUT, "breakout_detector"),
        (SetupType.IV_GATED_BREAKOUT, "iv_breakout_detector"),
        (SetupType.TREND_EXPANSION_BREAKOUT, "trend_expansion_detector"),
        (SetupType.TREND_EXPANSION_RECLAIM, "trend_expansion_detector"),
        (SetupType.TREND_CONTINUATION, "continuation_detector"),
        (SetupType.EXHAUSTION_REVERSAL, "exhaustion_detector"),
    ])
    def test_gate_blocks_every_setup_reaching_step_6a(self, setup_type, detector_attr):
        engine = self._build_thin_engine()
        ts = _ist(2027, 1, 1, 10, 0)
        candle = _make_candle(ts, volume=250_000.0)
        sig = _make_signal(setup_type, ts=ts)
        engine.oi_wall_detector.update = MagicMock(return_value=None)
        engine.oi_wall_filter.update = MagicMock(return_value=_no_wall_decision())
        engine.breakout_detector.update = MagicMock(return_value=None)
        engine.continuation_detector.update = MagicMock(return_value=None)
        engine.trend_expansion_detector.update = MagicMock(return_value=None)
        engine.iv_breakout_detector.update = MagicMock(return_value=None)
        engine.exhaustion_detector.update = MagicMock(return_value=None)
        getattr(engine, detector_attr).update = MagicMock(return_value=sig)

        with patch("engine.evaluate_iv_option_gate") as mock_iv, \
             patch.object(engine, "_release_suppressed_detector_quota") as mock_release:
            mock_iv.return_value = SimpleNamespace(
                allowed=True, reason_code="IV_HEALTHY", summary="ok", to_dict=lambda: {"allowed": True},
            )
            result = engine.tick(candle, [], _make_atm(), 0.0, [])

        assert result is None
        assert engine.latest_thin_liquidity_result["reason_code"] == "THIN_LIQUIDITY_BLOCKED"
        mock_release.assert_called_once_with(sig)

    def test_oi_wall_rejection_acknowledges_thin_liquidity_and_releases_wall(self):
        engine = self._build_thin_engine()
        ts = _ist(2027, 1, 1, 10, 0)
        candle = _make_candle(ts, volume=250_000.0)
        bias = OIWallBias(
            wall_key="PE:25300",
            wall_strike=25300.0,
            wall_option_type="PE",
            direction=Direction.BULLISH,
            trade_option_type="CE",
            wall_oi=8_000_000,
            wall_oi_change_pct=6.0,
            relative_percentile=95.0,
            first_seen=ts - timedelta(minutes=10),
            last_seen=ts,
            persistence_snapshots=10,
            persistence_duration_seconds=600.0,
            state="RETEST_READY",
            initial_interaction_timestamp=ts - timedelta(minutes=5),
            initial_interaction_price=25305.0,
            favourable_excursion_pts=25.0,
            reasons=("wall",),
        )
        qualified = OIWallEntryDecision(
            status="QUALIFIED",
            wall_key="PE:25300",
            decision_id="d1",
            bias=bias,
            telemetry=OIWallTelemetry(
                bias=bias,
                entry_status="QUALIFIED",
                filter_state="RETEST_READY",
                rejection_reason=None,
                initial_interaction_timestamp=ts - timedelta(minutes=5),
                initial_interaction_price=25305.0,
                favourable_excursion_pts=25.0,
                retest_timestamp=ts,
                reference_price=25300.0,
                vwap=25295.0,
                opening_range=None,
            ),
            trigger_price=25300.0,
            retest_timestamp=ts,
            rejection_reason=None,
            reference_price=25300.0,
        )
        entry_filter = OIWallEntryFilter()
        ack = entry_filter.acknowledge(qualified, "REJECTED_BY_THIN_LIQUIDITY")
        assert ack.status == "EXPIRED"
        assert ack.rejection_reason == "Rejected by thin-liquidity gate"

        engine.oi_wall_detector.update = MagicMock(return_value=bias)
        engine.oi_wall_filter.update = MagicMock(return_value=qualified)
        engine.oi_wall_filter.acknowledge = MagicMock(return_value=ack)
        engine.breakout_detector.update = MagicMock(return_value=None)
        engine.continuation_detector.update = MagicMock(return_value=None)
        engine.trend_expansion_detector.update = MagicMock(return_value=None)
        engine.iv_breakout_detector.update = MagicMock(return_value=None)
        engine.exhaustion_detector.update = MagicMock(return_value=None)

        with patch("engine.evaluate_iv_option_gate") as mock_iv:
            mock_iv.return_value = SimpleNamespace(
                allowed=True, reason_code="IV_HEALTHY", summary="ok", to_dict=lambda: {"allowed": True},
            )
            result = engine.tick(candle, [], _make_atm(), 0.0, [])

        assert result is None
        engine.oi_wall_filter.acknowledge.assert_called_once_with(qualified, "REJECTED_BY_THIN_LIQUIDITY")

    @pytest.mark.asyncio
    async def test_dec_09_incident_1205_sl_does_not_clear_1225_cooldown(self):
        """#9620 (12:05) hits SL at 12:30:51 while #9111 (12:25) is open.
        12:32 (#4046) and 12:34 stay blocked; cooldown expires at 12:35:00.
        """
        engine = AresEngine()
        assert not hasattr(engine, "clear_cooldown")
        engine.oi_wall_detector.update = MagicMock(return_value=None)
        engine.oi_wall_filter.update = MagicMock(return_value=_no_wall_decision())
        engine.continuation_detector.update = MagicMock(return_value=None)
        engine.trend_expansion_detector.update = MagicMock(return_value=None)
        engine.iv_breakout_detector.update = MagicMock(return_value=None)
        engine.exhaustion_detector.update = MagicMock(return_value=None)

        with patch("engine.evaluate_iv_option_gate") as mock_iv, \
             patch.object(engine.thin_liquidity_tracker, "evaluate") as mock_tl:
            mock_iv.return_value = SimpleNamespace(
                allowed=True, reason_code="IV_HEALTHY", summary="ok", to_dict=lambda: {"allowed": True},
            )
            mock_tl.return_value = SimpleNamespace(
                allowed=True, reason_code="VOLUME_HEALTHY", summary="ok", to_dict=lambda: {"allowed": True},
            )
            # Emit #9620 at 12:05, then #9111 at 12:25.
            engine.breakout_detector.update = MagicMock(
                return_value=_make_signal(SetupType.TREND_CONTINUATION, Direction.BEARISH, ts=_ist(2026, 12, 9, 12, 5))
            )
            assert engine.tick(_make_candle(_ist(2026, 12, 9, 12, 5)), [], _make_atm(), 0.0, []) is not None
            engine.breakout_detector.update = MagicMock(
                return_value=_make_signal(SetupType.TREND_CONTINUATION, Direction.BEARISH, ts=_ist(2026, 12, 9, 12, 25))
            )
            assert engine.tick(_make_candle(_ist(2026, 12, 9, 12, 25)), [], _make_atm(), 0.0, []) is not None
            assert engine.last_signal_time == _ist(2026, 12, 9, 12, 25)

            # Simulate #9620 (12:05) stopping out at 12:30:51 via tick exit path.
            pm = MagicMock()
            pm.active_trades = [{"id": "trade-9620"}, {"id": "trade-9111"}]
            pm.update_trades = AsyncMock(return_value=[("trade-9620", "SL_HIT")])
            tick_feed = MagicMock()
            tick_feed.is_active = True
            tick_feed.get_latest_price.return_value = 25420.0
            with patch("main.asyncio.sleep", new=AsyncMock()), patch("main.settings") as mock_settings:
                mock_settings.tick_exit_check_interval_seconds = 2.0
                await main._sleep_with_tick_exits(2, tick_feed, pm, engine)

            assert engine.last_signal_time == _ist(2026, 12, 9, 12, 25)

            # 12:32 (#4046) blocked
            sig_1232 = _make_signal(SetupType.FAILED_BREAKOUT, ts=_ist(2026, 12, 9, 12, 32))
            engine.breakout_detector.update = MagicMock(return_value=sig_1232)
            assert engine.tick(_make_candle(_ist(2026, 12, 9, 12, 32)), [], _make_atm(), 0.0, []) is None

            # 12:34 blocked
            sig_1234 = _make_signal(SetupType.FAILED_BREAKOUT, ts=_ist(2026, 12, 9, 12, 34))
            engine.breakout_detector.update = MagicMock(return_value=sig_1234)
            assert engine.tick(_make_candle(_ist(2026, 12, 9, 12, 34)), [], _make_atm(), 0.0, []) is None

            # 12:35:00 allowed
            sig_1235 = _make_signal(SetupType.FAILED_BREAKOUT, ts=_ist(2026, 12, 9, 12, 35))
            engine.breakout_detector.update = MagicMock(return_value=sig_1235)
            allowed = engine.tick(_make_candle(_ist(2026, 12, 9, 12, 35)), [], _make_atm(), 0.0, [])
            assert allowed is not None


class TestStorageHelpers:
    def _make_storage(self, responses):
        st = object.__new__(Storage)
        st.supabase = MagicMock()
        gt = st.supabase.table.return_value.select.return_value.gte.return_value
        lt_order = gt.lt.return_value.order.return_value
        lt_order.limit.return_value.execute.side_effect = responses if len(responses) == 1 else None
        lte_order = gt.lte.return_value.order.return_value
        lte_order.limit.return_value.execute.side_effect = responses if len(responses) == 1 else None
        gt.order.return_value.order.return_value.range.return_value.execute.side_effect = responses
        return st

    def test_fetch_latest_signal_timestamp_parses_variable_fractional_and_bounds_day(self):
        resp = SimpleNamespace(data=[{"timestamp": "2026-12-09T06:55:00.5+00:00"}])
        st = self._make_storage([resp])
        assert st.fetch_latest_signal_timestamp(date(2026, 12, 9)) == datetime(
            2026, 12, 9, 12, 25, 0, 500000, tzinfo=IST
        )
        gt = st.supabase.table.return_value.select.return_value.gte.return_value
        gt.lt.assert_called_once_with("timestamp", "2026-12-09T18:30:00+00:00")

    def test_fetch_latest_signal_timestamp_applies_as_of_upper_bound_in_query(self):
        # Mixed rows (12:25 valid, 12:31 future): query applies <= 12:30 IST before ordering/limiting.
        db_rows = [
            {"timestamp": "2026-12-09T07:01:00+00:00"},  # 12:31 IST (future)
            {"timestamp": "2026-12-09T06:55:00+00:00"},  # 12:25 IST (valid active cooldown)
        ]
        st = object.__new__(Storage)
        st.supabase = MagicMock()
        captured = {}

        def _lte(col, bound):
            captured["op"] = ("lte", col, bound)
            filtered = [r for r in db_rows if r[col] <= bound]
            order_mock = MagicMock()
            order_mock.limit.return_value.execute.return_value = SimpleNamespace(
                data=sorted(filtered, key=lambda r: r[col], reverse=True)[:1]
            )
            return SimpleNamespace(order=MagicMock(return_value=order_mock))

        gt = st.supabase.table.return_value.select.return_value.gte.return_value
        gt.lte.side_effect = _lte
        ts = st.fetch_latest_signal_timestamp(date(2026, 12, 9), as_of=_ist(2026, 12, 9, 12, 30))
        assert captured["op"] == ("lte", "timestamp", "2026-12-09T07:00:00+00:00")
        gt.lt.assert_not_called()
        assert ts == _ist(2026, 12, 9, 12, 25)

        # Past next IST midnight falls back to exclusive end-of-day bound.
        st2 = self._make_storage([SimpleNamespace(data=[{"timestamp": "2026-12-09T06:55:00+00:00"}])])
        assert st2.fetch_latest_signal_timestamp(date(2026, 12, 9), as_of=_ist(2026, 12, 10, 0, 5)) == _ist(2026, 12, 9, 12, 25)
        gt2 = st2.supabase.table.return_value.select.return_value.gte.return_value
        gt2.lt.assert_called_once_with("timestamp", "2026-12-09T18:30:00+00:00")
        gt2.lte.assert_not_called()

    def test_fetch_recent_volume_history_paginates_newest_first_and_stops_on_short_page(self):
        # First page fills page_size=2 (10:29 + zero-vol row); second page is short (09:15) so loop stops without a 3rd query.
        page1 = [
            {
                "id": 2,
                "timestamp": "2027-01-01T05:00:02.12345Z",
                "candle_features": json.dumps({"volume": 300000, "candle_timestamp": "2027-01-01T10:29:00+05:30"}),
            },
            {"id": 1, "timestamp": "2027-01-01T05:01:02Z", "candle_features": {"volume": 0}},
        ]
        page2 = [{"id": 0, "timestamp": "2027-01-01T03:46:02.5+00", "candle_features": {"volume": 400000}}]
        st = self._make_storage([
            SimpleNamespace(data=page1),
            SimpleNamespace(data=page2),
        ])
        rows = st.fetch_recent_volume_history(baseline_days=10, current_date=date(2027, 1, 1), page_size=2)
        assert rows == [(_ist(2027, 1, 1, 9, 15), 400000.0), (_ist(2027, 1, 1, 10, 29), 300000.0)]
        assert st.supabase.table.return_value.select.return_value.gte.return_value.order.return_value.order.return_value.range.call_count == 2

    def test_fetch_recent_volume_history_stops_between_pages_and_before_retry_on_stop_event(self):
        import threading

        # 1) Full page 1 returns while stop_event is set -> page 2 must never be fetched.
        stop_ev = threading.Event()
        page_entered = threading.Event()
        release_page1 = threading.Event()
        calls = []
        page1 = [
            {"id": 2, "timestamp": "2027-01-01T05:00:02Z", "candle_features": {"volume": 300000}},
            {"id": 1, "timestamp": "2027-01-01T04:59:02Z", "candle_features": {"volume": 310000}},
        ]

        def _exec():
            calls.append(len(calls) + 1)
            page_entered.set()
            release_page1.wait(timeout=5.0)
            return SimpleNamespace(data=page1)

        st = object.__new__(Storage)
        st.supabase = MagicMock()
        st.supabase.table.return_value.select.return_value.gte.return_value.order.return_value.order.return_value.range.return_value.execute.side_effect = _exec

        result = {}
        worker = threading.Thread(
            target=lambda: result.setdefault(
                "rows",
                st.fetch_recent_volume_history(
                    baseline_days=10,
                    current_date=date(2027, 1, 1),
                    page_size=2,
                    stop_event=stop_ev,
                ),
            )
        )
        worker.start()
        assert page_entered.wait(timeout=2.0)
        stop_ev.set()
        release_page1.set()
        worker.join(timeout=2.0)
        assert not worker.is_alive()
        assert calls == [1]

        # 2) Transient error after stop_event is set -> execute_with_retry must not retry.
        retry_calls = []

        def _transient_fail():
            retry_calls.append(1)
            stop_ev.set()
            raise ConnectionError("network reset")

        stop_ev.clear()
        st2 = object.__new__(Storage)
        st2.supabase = MagicMock()
        st2.supabase.table.return_value.select.return_value.gte.return_value.order.return_value.order.return_value.range.return_value.execute.side_effect = _transient_fail
        rows = st2.fetch_recent_volume_history(
            baseline_days=10,
            current_date=date(2027, 1, 1),
            page_size=2,
            stop_event=stop_ev,
        )
        assert retry_calls == [1]
        assert rows == []

    def test_storage_uses_rlock_and_single_attempt_for_cooldown_lookup(self):
        st = self._make_storage([SimpleNamespace(data=[{"timestamp": "2026-12-09T06:55:00+00:00"}])])
        with patch("storage.execute_with_retry") as mock_retry:
            mock_retry.return_value = SimpleNamespace(data=[{"timestamp": "2026-12-09T06:55:00+00:00"}])
            st.fetch_latest_signal_timestamp(date(2026, 12, 9), as_of=_ist(2026, 12, 9, 12, 30))
            assert mock_retry.call_args.kwargs["max_attempts"] == 1
            assert mock_retry.call_args.kwargs["lock"] is st._client_lock()

            mock_retry.return_value = SimpleNamespace(data=[])
            st.fetch_recent_volume_history(baseline_days=10, current_date=date(2026, 12, 9))
            assert mock_retry.call_args.kwargs["lock"] is st._client_lock()

    def test_reports_fetch_closed_trades_uses_optional_client_lock(self):
        from reports import fetch_closed_trades

        entered = []

        class _TrackingLock:
            def __enter__(self):
                entered.append("enter")
                return self

            def __exit__(self, *_exc):
                entered.append("exit")

        sb = MagicMock()
        sb.table.return_value.select.return_value.gte.return_value.lte.return_value.eq.return_value.order.return_value.order.return_value.range.return_value.execute.return_value = SimpleNamespace(data=[])
        assert fetch_closed_trades(sb, "2026-12-01T00:00:00+00:00", "2026-12-02T00:00:00+00:00", client_lock=_TrackingLock()) == []
        assert entered == ["enter", "exit"]

    def _make_held_page_storage(self):
        import threading

        page_entered = threading.Event()
        release_page1 = threading.Event()
        page_calls = []
        captured_stop = {}
        full_page1 = [
            {"id": i, "timestamp": "2027-01-01T05:00:02Z", "candle_features": {"volume": 300000}}
            for i in range(1000)
        ]

        st = object.__new__(Storage)
        st.fetch_latest_signal_timestamp = MagicMock(return_value=None)
        st.supabase = MagicMock()

        def _exec():
            page_calls.append(1)
            page_entered.set()
            release_page1.wait(timeout=5.0)
            return SimpleNamespace(data=full_page1)

        st.supabase.table.return_value.select.return_value.gte.return_value.order.return_value.order.return_value.range.return_value.execute.side_effect = _exec
        orig_fetch = st.fetch_recent_volume_history

        def _wrapped_fetch(*args, **kwargs):
            captured_stop["event"] = kwargs.get("stop_event")
            return orig_fetch(*args, **kwargs)

        st.fetch_recent_volume_history = _wrapped_fetch
        return st, page_entered, release_page1, page_calls, captured_stop

    @pytest.mark.asyncio
    async def test_main_shutdown_sets_stop_event_drains_trades_before_waiting_and_prevents_second_page(self, monkeypatch):
        engine = AresEngine()
        st, page_entered, release_page1, page_calls, captured_stop = self._make_held_page_storage()
        flushed_while_page_held = False

        async def _flush():
            nonlocal flushed_while_page_held
            flushed_while_page_held = (not release_page1.is_set()) and captured_stop["event"].is_set()
            release_page1.set()
            return True

        positions = MagicMock(
            heal_stranded_option_exits=AsyncMock(return_value=[]),
            flush_pending_trade_updates=AsyncMock(side_effect=_flush),
        )
        outbox = MagicMock(close=AsyncMock())

        async def _init_outbox():
            await asyncio.to_thread(page_entered.wait, 2.0)
            return outbox

        self._patch_main_startup(monkeypatch, st, engine, positions=positions, outbox_coro=_init_outbox)
        await main.run()
        assert captured_stop["event"] is not None
        assert captured_stop["event"].is_set() is True
        assert flushed_while_page_held is True
        assert page_calls == [1]
        assert engine.thin_liquidity_tracker.baseline_day_count == 0

    @pytest.mark.asyncio
    async def test_main_cancel_during_outbox_init_sets_stop_event_and_prevents_second_page(self, monkeypatch):
        engine = AresEngine()
        st, page_entered, release_page1, page_calls, captured_stop = self._make_held_page_storage()
        outbox_entered = asyncio.Event()
        flushed_while_page_held = False

        async def _flush():
            nonlocal flushed_while_page_held
            flushed_while_page_held = (not release_page1.is_set()) and captured_stop["event"].is_set()
            release_page1.set()
            return True

        positions = MagicMock(
            heal_stranded_option_exits=AsyncMock(return_value=[]),
            flush_pending_trade_updates=AsyncMock(side_effect=_flush),
        )

        async def _blocking_outbox():
            await asyncio.to_thread(page_entered.wait, 2.0)
            outbox_entered.set()
            await asyncio.Event().wait()

        self._patch_main_startup(monkeypatch, st, engine, positions=positions, outbox_coro=_blocking_outbox)
        run_task = asyncio.create_task(main.run())
        await asyncio.wait_for(outbox_entered.wait(), timeout=2.0)

        run_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run_task

        assert captured_stop["event"] is not None
        assert captured_stop["event"].is_set() is True
        assert flushed_while_page_held is True
        assert page_calls == [1]
        assert engine.thin_liquidity_tracker.baseline_day_count == 0

    def _patch_main_startup(self, monkeypatch, storage, engine, *, positions=None, price=None, clock_times=None, outbox_coro=None):
        now_ts = _ist(2026, 12, 9, 12, 30)
        end_ts = _ist(2026, 12, 9, 15, 45)
        positions = positions or MagicMock(
            heal_stranded_option_exits=AsyncMock(return_value=[]),
            flush_pending_trade_updates=AsyncMock(return_value=True),
        )
        price = price or MagicMock(fetch_previous_day_context=AsyncMock(return_value=(24100.0, 23900.0, 24000.0)))
        collector = MagicMock()
        collector.check_table_exists.return_value = True
        feed = MagicMock()
        feed.start.return_value = False
        feed.is_active = False
        predictor = MagicMock()
        predictor.load_model.side_effect = ValueError("no model")
        quote_service = MagicMock(flush=AsyncMock())
        quote_service.reconcile_selected_contract.return_value = False
        outbox = MagicMock(close=AsyncMock())
        clock = MagicMock()
        clock.now.side_effect = clock_times or [end_ts]
        monkeypatch.setattr("quote_service.get_quote_service", lambda: quote_service)

        for name, instance in {
            "AresEngine": engine,
            "Storage": storage,
            "PositionManager": positions,
            "PriceFetcher": price,
            "OIFetcher": MagicMock(),
            "LevelFetcher": MagicMock(),
            "ExpansionPublisher": MagicMock(),
            "MarketContextPublisher": MagicMock(),
            "MarketOutlookPublisher": MagicMock(),
            "SignalDispatcher": MagicMock(),
            "OrderManager": MagicMock(),
            "MLCollector": collector,
            "TickFeed": feed,
            "SignalPredictor": predictor,
            "PredictionLogger": MagicMock(),
        }.items():
            monkeypatch.setattr(main, name, MagicMock(return_value=instance))
        session_times = iter([now_ts, end_ts])
        for name, value in {
            "datetime": clock,
            "_session_now": MagicMock(side_effect=lambda: next(session_times, end_ts)),
            "load_dhan_credentials_from_supabase": MagicMock(),
            "is_expiry_day_from_api": AsyncMock(return_value=False),
            "send_startup_alert": AsyncMock(),
            "initialize_oi_watch_outbox": outbox_coro or AsyncMock(return_value=outbox),
            "_retry_option_lifecycle_outbox": AsyncMock(),
            "_ensure_performance_reports_sent": AsyncMock(),
            "_run_in_session_report_scheduler": AsyncMock(),
            "print_banner": MagicMock(),
        }.items():
            monkeypatch.setattr(main, name, value)
        return feed, outbox

    @pytest.mark.asyncio
    async def test_main_startup_restores_cooldown_and_seeds_volume_baseline(self, monkeypatch):
        engine = AresEngine()
        storage = MagicMock()
        storage.fetch_latest_signal_timestamp.return_value = _ist(2026, 12, 9, 12, 25, 14)
        loop = asyncio.get_running_loop()
        fetched = asyncio.Event()

        def _fetch(*_args, **_kwargs):
            loop.call_soon_threadsafe(fetched.set)
            return [
                (_ist(2026, 12, 8, 9, 15), 600_000.0),
                (_ist(2026, 12, 9, 9, 15), 500_000.0),
            ]

        storage.fetch_recent_volume_history.side_effect = _fetch
        outbox = MagicMock(close=AsyncMock())

        async def _init_outbox():
            await asyncio.wait_for(fetched.wait(), timeout=2.0)
            await asyncio.sleep(0)
            return outbox

        self._patch_main_startup(monkeypatch, storage, engine, outbox_coro=_init_outbox)

        await main.run()
        call_args = storage.fetch_latest_signal_timestamp.call_args
        assert call_args.args == (date(2026, 12, 9),)
        assert call_args.kwargs["as_of"] == _ist(2026, 12, 9, 12, 30)
        assert call_args.kwargs["max_attempts"] == 1
        assert call_args.kwargs["stop_event"] is not None
        assert engine.last_signal_time == _ist(2026, 12, 9, 12, 25)
        assert engine.thin_liquidity_tracker.baseline_day_count == 1
        assert engine.thin_liquidity_tracker.current_bar_count == 1

    @pytest.mark.asyncio
    async def test_main_startup_monitors_exits_while_volume_history_pending_and_preserves_live_bars(self, monkeypatch):
        import threading

        engine = AresEngine()
        loop = asyncio.get_running_loop()
        fetch_started = asyncio.Event()
        release_history = threading.Event()
        exit_checked_while_pending = False

        def _slow_fetch(*_args, **_kwargs):
            loop.call_soon_threadsafe(fetch_started.set)
            release_history.wait(timeout=5.0)
            return [
                (_ist(2026, 12, 8, 9, 15), 500_000.0),
                (_ist(2026, 12, 8, 9, 15), 600_000.0),  # newer duplicate within DB batch wins
                (_ist(2026, 12, 9, 12, 25), 222_000.0),  # missing live minute -> filled
                (_ist(2026, 12, 9, 12, 30), 111_000.0),  # already observed live -> must NOT overwrite
            ]

        storage = MagicMock()
        storage.fetch_latest_signal_timestamp.return_value = _ist(2026, 12, 9, 12, 25)
        storage.fetch_recent_volume_history.side_effect = _slow_fetch

        live_ts = _ist(2026, 12, 9, 12, 30)
        end_ts = _ist(2026, 12, 9, 15, 45)
        positions = MagicMock(
            active_trades=[{"id": "open-1"}],
            heal_stranded_option_exits=AsyncMock(return_value=[]),
            flush_pending_trade_updates=AsyncMock(return_value=True),
            retry_pending_reference_registrations=AsyncMock(),
            reconcile_completed_candle_exits=AsyncMock(return_value=[]),
            update_atr_trailing=AsyncMock(return_value=[]),
        )
        price = MagicMock(
            fetch_previous_day_context=AsyncMock(return_value=(24100.0, 23900.0, 24000.0)),
            fetch_latest_candle=AsyncMock(return_value=None),
            fetch_latest_spot=AsyncMock(return_value=25300.0),
            watch_candles=[],
        )

        real_sleep = asyncio.sleep

        async def _update_trades(*_args, **_kwargs):
            nonlocal exit_checked_while_pending
            await asyncio.wait_for(fetch_started.wait(), timeout=2.0)
            # Proof: real REST exit monitoring runs while the history read is STILL blocked!
            exit_checked_while_pending = (not release_history.is_set()) and feed.start.called
            engine.thin_liquidity_tracker.observe(live_ts, 999_000.0)
            release_history.set()
            for _ in range(100):
                if engine.thin_liquidity_tracker.baseline_day_count == 1:
                    break
                await real_sleep(0.01)
            return [("open-1", "SL_HIT")]

        positions.update_trades = AsyncMock(side_effect=_update_trades)
        times = iter([live_ts, end_ts])
        feed, _outbox = self._patch_main_startup(
            monkeypatch,
            storage,
            engine,
            positions=positions,
            price=price,
        )
        main.datetime.now.side_effect = lambda *_a, **_kw: next(times, end_ts)
        main.OIFetcher.return_value = MagicMock(
            get_nearest_expiry=AsyncMock(return_value="2026-12-10"),
            fetch_chain=AsyncMock(return_value=(None, [])),
        )
        main.SignalDispatcher.return_value = MagicMock(
            on_spot=AsyncMock(),
            on_snapshot=AsyncMock(),
            dispatch=AsyncMock(),
        )
        monkeypatch.setattr(main.asyncio, "sleep", AsyncMock())

        await main.run()
        assert exit_checked_while_pending is True
        assert engine.thin_liquidity_tracker.baseline_day_count == 1
        assert engine.thin_liquidity_tracker.current_bar_count == 2
        probe_cfg = SimpleNamespace(
            thin_liquidity_baseline_days=10,
            thin_liquidity_min_baseline_days=1,
            thin_liquidity_min_session_bars=1,
            thin_liquidity_recent_window_bars=30,
            thin_liquidity_min_recent_bars=1,
            thin_liquidity_min_session_rel_vol=0.60,
            thin_liquidity_min_recent_rel_vol=0.70,
        )
        res = engine.thin_liquidity_tracker.evaluate(_ist(2026, 12, 9, 12, 30), config=probe_cfg)
        assert res.metrics["session_avg_vol"] == pytest.approx((222_000.0 + 999_000.0) / 2, abs=0.1)
        assert res.metrics["session_baseline_median"] == 600_000.0

    def test_seed_history_after_rollover_preserves_live_session_and_fills_prior_day(self):
        tracker = ThinLiquidityTracker(baseline_days=10)
        tracker.observe(_ist(2026, 12, 10, 9, 15), 750_000.0)
        tracker.seed_history([(_ist(2026, 12, 9, 12, 25), 222_000.0)], current_date=date(2026, 12, 9))
        probe_cfg = SimpleNamespace(
            thin_liquidity_baseline_days=10,
            thin_liquidity_min_baseline_days=1,
            thin_liquidity_min_session_bars=1,
            thin_liquidity_recent_window_bars=30,
            thin_liquidity_min_recent_bars=1,
            thin_liquidity_min_session_rel_vol=0.60,
            thin_liquidity_min_recent_rel_vol=0.70,
        )
        res = tracker.evaluate(_ist(2026, 12, 10, 12, 25), config=probe_cfg)
        assert tracker.current_bar_count == 1
        assert res.metrics["session_avg_vol"] == 750_000.0
        assert res.metrics["session_baseline_median"] == 222_000.0

    def test_seed_history_rolls_over_when_current_date_precedes_today(self):
        tracker = ThinLiquidityTracker(baseline_days=10)
        tracker.observe(_ist(2026, 12, 8, 9, 15), 600_000.0)
        merged = tracker.seed_history(
            [
                (_ist(2026, 12, 8, 9, 15), 100_000.0),  # Live observation takes precedence.
                (_ist(2026, 12, 8, 9, 16), 400_000.0),
                (_ist(2026, 12, 9, 9, 15), 250_000.0),
            ],
            current_date=date(2026, 12, 9),
        )
        assert merged == 2
        probe_cfg = SimpleNamespace(
            thin_liquidity_baseline_days=10,
            thin_liquidity_min_baseline_days=1,
            thin_liquidity_min_session_bars=1,
            thin_liquidity_recent_window_bars=30,
            thin_liquidity_min_recent_bars=1,
            thin_liquidity_min_session_rel_vol=0.60,
            thin_liquidity_min_recent_rel_vol=0.70,
        )
        res = tracker.evaluate(_ist(2026, 12, 9, 9, 16), config=probe_cfg)
        assert tracker.baseline_day_count == 1
        assert tracker.current_bar_count == 1
        assert res.metrics["session_avg_vol"] == 250_000.0
        assert res.metrics["session_baseline_median"] == 500_000.0

    @pytest.mark.asyncio
    async def test_main_startup_ignores_future_signal_timestamp_and_fails_open(self, monkeypatch, capsys):
        engine = AresEngine()
        storage = MagicMock()
        storage.fetch_latest_signal_timestamp.return_value = _ist(2026, 12, 9, 13, 0)
        loop = asyncio.get_running_loop()
        failed = asyncio.Event()

        def _fail(*_args, **_kwargs):
            loop.call_soon_threadsafe(failed.set)
            raise RuntimeError("db down")

        storage.fetch_recent_volume_history.side_effect = _fail
        outbox = MagicMock(close=AsyncMock())

        async def _init_outbox():
            await asyncio.wait_for(failed.wait(), timeout=2.0)
            await asyncio.sleep(0)
            return outbox

        self._patch_main_startup(monkeypatch, storage, engine, outbox_coro=_init_outbox)

        await main.run()
        out = capsys.readouterr().out
        assert engine.last_signal_time is None
        assert "ignored future signal timestamp" in out
        assert "Volume Baseline : unavailable" in out

    @pytest.mark.asyncio
    async def test_ml_collector_persists_candle_timestamp_and_thin_liquidity_result(self):
        from ml_signal.collector import MLCollector

        collector = object.__new__(MLCollector)
        collector.volume_history = []
        collector.iv_history = []
        collector._total_snapshots = 0
        collector._signals_recorded = 0
        collector.config = SimpleNamespace()
        captured = {}
        collector._insert = lambda rec: captured.update(rec)

        candle = _make_candle(_ist(2027, 1, 1, 11, 58, 12), volume=236773)
        atm = _make_atm(25286.7)
        await collector.snapshot(
            candle=candle,
            atm=atm,
            full_chain=[],
            levels=[],
            spot=25286.7,
            timestamp=_ist(2027, 1, 1, 11, 59, 1),  # poll time differs from candle start
            wait_for_completion=True,
            thin_liquidity_result={"allowed": False, "reason_code": "THIN_LIQUIDITY_BLOCKED"},
        )
        feats = json.loads(captured["candle_features"])
        meta = json.loads(captured["meta_features"])
        assert feats["candle_timestamp"] == "2027-01-01T11:58:00+05:30"
        assert meta["thin_liquidity_gate"] == {"allowed": False, "reason_code": "THIN_LIQUIDITY_BLOCKED"}

        captured.clear()
        await collector.snapshot(
            candle=candle,
            atm=atm,
            full_chain=[],
            levels=[],
            spot=25286.7,
            timestamp=_ist(2027, 1, 1, 11, 59, 1),
            wait_for_completion=True,
        )
        assert "thin_liquidity_gate" not in json.loads(captured["meta_features"])
