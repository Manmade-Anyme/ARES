"""TDD regressions for enabling fixed setups and unblocking detector continuity (TASK-20261203b)."""

from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from config import settings
from config_profiles import EXPIRY_CONFIG, NON_EXPIRY_CONFIG
from detectors.trend_expansion import TrendExpansionDetector
from engine import AresEngine
from execution.order_manager import OrderManager
from execution.signal_dispatch import SignalDispatcher
from iv_option_gate import IVOptionGateResult
from models import ATMStrikes, AresSignal, Direction, OHLCVCandle, OptionRow, ResistanceLevel, SetupType
from oi_watch_context import IST


def _candle(
    ts: datetime,
    *,
    close: float,
    vwap: float,
    open_: float | None = None,
    high: float | None = None,
    low: float | None = None,
    volume: int = 100_000,
) -> OHLCVCandle:
    o = close - 1.0 if open_ is None else open_
    return OHLCVCandle(
        timestamp=ts,
        open=o,
        high=max(o, close) + 2.0 if high is None else high,
        low=min(o, close) - 2.0 if low is None else low,
        close=close,
        volume=volume,
        vwap=vwap,
    )


def _atm(spot: float = 24100.0, iv: float = 13.0) -> ATMStrikes:
    return ATMStrikes(
        spot_price=spot,
        ce=OptionRow(strike=int(round(spot / 50.0) * 50), option_type="CE", ltp=120.0, iv=iv, oi=1_000_000, oi_prev=950_000),
        pe=OptionRow(strike=int(round(spot / 50.0) * 50), option_type="PE", ltp=115.0, iv=iv, oi=1_000_000, oi_prev=950_000),
    )


def _dummy_signal(setup_type: SetupType, ts: datetime, price: float = 24120.0) -> AresSignal:
    return AresSignal(
        setup_type=setup_type,
        direction=Direction.BULLISH,
        trigger_price=price,
        stop_loss=price - 16.0,
        target_1=price + 24.0,
        target_2=price + 55.0,
        confidence="HIGH",
        reasons=["higher-priority test signal"],
        timestamp=ts,
        strike_to_trade=24100,
        option_type="CE",
    )


def _disable_unrelated_detectors(engine: AresEngine) -> None:
    engine.oi_wall_detector.update = MagicMock(return_value=None)
    engine.breakout_detector.update = MagicMock(return_value=None)
    engine.trend_expansion_detector.update = MagicMock(return_value=None)
    engine.iv_breakout_detector.update = MagicMock(return_value=None)
    engine.exhaustion_detector.update = MagicMock(return_value=None)


def test_continuation_state_advances_during_cooldown_and_emits_after():
    """Engine cooldown must advance continuation regime without calling update() or leaking signals."""
    settings.apply_profile(NON_EXPIRY_CONFIG)
    engine = AresEngine()
    _disable_unrelated_detectors(engine)
    try:
        base_ts = datetime(2026, 12, 3, 10, 0, tzinfo=IST)
        # Put engine into active cooldown right through the pullback arming window.
        engine.last_signal_time = base_ts

        # Bar 0 seeds EMAs; first 10 aligned bars occur inside cooldown (< 10 min elapsed).
        seed = _candle(base_ts - timedelta(minutes=1), close=24101.5, vwap=24100.0)
        assert engine.tick(seed, [], _atm(24101.5), 0.0, []) is None

        for m in range(10):
            ts = base_ts + timedelta(minutes=m)
            px = 24102.0 + m * 0.5
            c = _candle(ts, close=px, vwap=24100.0)
            out = engine.tick(c, [], _atm(px), 0.0, [])
            assert out is None

        assert engine.continuation_detector.state is not None
        assert engine.continuation_detector.state.regime_candles == 10
        assert engine.continuation_detector.state.armed is False

        # Next 5 regime bars + EMA15 pullback + 1-bar EMA9 resumption clear outside cooldown.
        for m in range(10, 15):
            ts = base_ts + timedelta(minutes=m)
            px = 24102.0 + m * 0.5
            c = _candle(ts, close=px, vwap=24100.0)
            assert engine.tick(c, [], _atm(px), 0.0, []) is None

        assert engine.continuation_detector.state.armed is True

        ema15 = engine.continuation_detector._ema15
        pullback = _candle(base_ts + timedelta(minutes=15), close=ema15 + 0.5, vwap=24100.0, open_=ema15 + 2.0, low=ema15 - 1.0)
        assert engine.tick(pullback, [], _atm(pullback.close), 0.0, []) is None
        assert engine.continuation_detector.state.in_pullback is True

        ema9 = engine.continuation_detector._ema9
        confirm = _candle(base_ts + timedelta(minutes=16), close=ema9 + 6.0, vwap=24100.0, open_=ema15, volume=150_000)
        signal = engine.tick(confirm, [], _atm(confirm.close), 0.0, [])
        assert signal is not None
        assert signal.setup_type == SetupType.TREND_CONTINUATION
        assert signal.market_context["execution_eligible"] is True
    finally:
        settings.apply_profile(NON_EXPIRY_CONFIG)


def test_continuation_state_advances_during_higher_priority_preemption():
    """Higher-priority breakout signal must still advance continuation state via observe() without calling update()."""
    settings.apply_profile(NON_EXPIRY_CONFIG)
    engine = AresEngine()
    engine.oi_wall_detector.update = MagicMock(return_value=None)
    engine.trend_expansion_detector.update = MagicMock(return_value=None)
    engine.iv_breakout_detector.update = MagicMock(return_value=None)
    engine.exhaustion_detector.update = MagicMock(return_value=None)
    try:
        t0 = datetime(2026, 12, 3, 10, 0, tzinfo=IST)
        # Warm 1-bar EMA seed before preempting tick.
        engine.breakout_detector.update = MagicMock(return_value=None)
        assert engine.tick(_candle(t0 - timedelta(minutes=1), close=24138.0, vwap=24100.0), [], _atm(24138.0), 0.0, []) is None

        engine.breakout_detector.update = MagicMock(return_value=_dummy_signal(SetupType.FAILED_BREAKOUT, t0))
        with patch.object(engine.continuation_detector, "update", wraps=engine.continuation_detector.update) as upd_spy:
            out = engine.tick(_candle(t0, close=24140.0, vwap=24100.0), [], _atm(24140.0), 0.0, [])

        assert out is not None
        assert out.setup_type == SetupType.FAILED_BREAKOUT
        upd_spy.assert_not_called()
        assert engine.continuation_detector.state is not None
        assert engine.continuation_detector.state.direction == Direction.BULLISH
        assert engine.continuation_detector.state.regime_candles == 1
    finally:
        settings.apply_profile(NON_EXPIRY_CONFIG)


def test_continuation_observe_skips_when_disabled():
    settings.apply_profile(replace(NON_EXPIRY_CONFIG, continuation_enabled=False))
    engine = AresEngine()
    engine.oi_wall_detector.update = MagicMock(return_value=None)
    engine.breakout_detector.update = MagicMock(return_value=None)
    engine.trend_expansion_detector.update = MagicMock(return_value=None)
    engine.exhaustion_detector.update = MagicMock(return_value=None)
    try:
        t0 = datetime(2026, 12, 3, 10, 0, tzinfo=IST)
        engine.last_signal_time = t0
        engine.tick(_candle(t0 + timedelta(minutes=1), close=24140.0, vwap=24100.0), [], _atm(24140.0), 0.0, [], pdh=24200.0, pdl=24000.0)
        assert engine.continuation_detector.state is None
    finally:
        settings.apply_profile(NON_EXPIRY_CONFIG)


def test_exhaustion_history_advances_during_cooldown_and_priority_preemption():
    """ExhaustionDetector keeps rolling volume/close history continuous across cooldown & preemption."""
    settings.apply_profile(NON_EXPIRY_CONFIG)
    engine = AresEngine()
    _disable_unrelated_detectors(engine)
    engine.exhaustion_detector = __import__("detectors.exhaustion", fromlist=["ExhaustionDetector"]).ExhaustionDetector()
    try:
        base_ts = datetime(2026, 12, 3, 10, 0, tzinfo=IST)
        engine.last_signal_time = base_ts

        # 5 cooldown ticks still feed exhaustion history
        for m in range(5):
            c = _candle(base_ts + timedelta(minutes=m), close=24100.0 + m, vwap=24100.0, volume=100_000)
            assert engine.tick(c, [], _atm(24100.0 + m), 0.0, []) is None

        assert len(engine.exhaustion_detector.volume_history) == 5
        assert len(engine.exhaustion_detector.close_history) == 5

        # Higher-priority breakout tick after cooldown still feeds exhaustion history
        t_preempt = base_ts + timedelta(minutes=12)
        engine.breakout_detector.update = MagicMock(return_value=_dummy_signal(SetupType.FAILED_BREAKOUT, t_preempt))
        preempt_sig = engine.tick(_candle(t_preempt, close=24106.0, vwap=24100.0, volume=120_000), [], _atm(24106.0), 0.0, [])
        assert preempt_sig is not None
        assert len(engine.exhaustion_detector.volume_history) == 6
        assert len(engine.exhaustion_detector.close_history) == 6
    finally:
        settings.apply_profile(NON_EXPIRY_CONFIG)


def test_breakout_detector_advances_during_cooldown_without_emitting():
    """FailedBreakoutDetector tracks/expires pending breakouts across cooldown without emitting."""
    settings.apply_profile(NON_EXPIRY_CONFIG)
    engine = AresEngine()
    engine.oi_wall_detector.update = MagicMock(return_value=None)
    engine.trend_expansion_detector.update = MagicMock(return_value=None)
    engine.continuation_detector.update = MagicMock(return_value=None)
    engine.iv_breakout_detector.update = MagicMock(return_value=None)
    engine.exhaustion_detector.update = MagicMock(return_value=None)
    try:
        t0 = datetime(2026, 12, 3, 10, 0, tzinfo=IST)
        levels = [ResistanceLevel(price=24100.0, source="PDH", strength=3)]
        c1 = OHLCVCandle(t0, open=24095.0, high=24112.0, low=24092.0, close=24108.0, volume=100_000, vwap=24095.0)
        engine.tick(c1, [], _atm(24108.0), 0.0, levels)
        assert engine.breakout_detector.active is not None

        # Cooldown suppresses emission even when a high-score reversal bar resolves the active breakout
        engine.last_signal_time = t0
        c2 = OHLCVCandle(t0 + timedelta(minutes=1), open=24108.0, high=24110.0, low=24082.0, close=24085.0, volume=120_000, vwap=24095.0)
        atm_c2 = ATMStrikes(
            spot_price=24085.0,
            ce=OptionRow(strike=24100, option_type="CE", ltp=120.0, iv=13.0, oi=1_150_000, oi_prev=1_000_000),
            pe=OptionRow(strike=24100, option_type="PE", ltp=115.0, iv=13.0, oi=1_000_000, oi_prev=1_000_000),
        )
        assert engine.tick(c2, [], atm_c2, 0.0, levels) is None
        assert engine.breakout_detector.active is None
    finally:
        settings.apply_profile(NON_EXPIRY_CONFIG)


@pytest.mark.asyncio
async def test_trend_expansion_enabled_by_default_and_dispatchable():
    """TREND_EXPANSION signals are execution-eligible and not marked MANUAL_SIGNAL_REFERENCE when enabled."""
    settings.apply_profile(NON_EXPIRY_CONFIG)
    try:
        assert settings.trend_expansion_execution_eligible is True
        det = TrendExpansionDetector()
        base_candles = [
            _candle(
                datetime(2026, 12, 3, 9, 45) + timedelta(minutes=i),
                close=24008.0 + i * 6.0,
                vwap=24100.0,
                open_=24000.0 + i * 6.0,
                high=24010.0 + i * 6.0,
                low=23995.0 + i * 6.0,
            )
            for i in range(25)
        ]
        det._session_date = base_candles[0].timestamp.date()
        det._candles = list(base_candles)
        det._regime_evaluated = True
        det._regime_factors = {
            "prior_close_extension": True,
            "range_expansion": True,
            "vwap_dispersion": True,
            "directional_displacement": True,
        }
        det._regime_score = 4
        det._ema9 = 24115.0
        det._ema20 = 24100.0

        dip = _candle(datetime(2026, 12, 3, 10, 14), close=24096.0, vwap=24100.0, open_=24102.0, high=24104.0, low=24092.0)
        assert det._check_reclaim(dip, levels=[], allow_signal=True) is None

        reclaim = _candle(datetime(2026, 12, 3, 10, 15), close=24108.0, vwap=24100.0, open_=24095.0, high=24110.0, low=24093.0)
        sig = det._check_reclaim(reclaim, levels=[], allow_signal=True)
        assert sig is not None
        assert sig.market_context["execution_eligible"] is True
        assert sig.market_context.get("signal_mode") != "MANUAL_SIGNAL_REFERENCE"

        # Verify AresEngine keeps execution_eligible=True and SignalDispatcher doesn't reject NON_EXECUTABLE_SETUP
        engine = AresEngine()
        engine.oi_wall_detector.update = MagicMock(return_value=None)
        engine.breakout_detector.update = MagicMock(return_value=None)
        engine.trend_expansion_detector.update = MagicMock(return_value=sig)
        engine.continuation_detector.update = MagicMock(return_value=None)
        engine.iv_breakout_detector.update = MagicMock(return_value=None)
        engine.exhaustion_detector.update = MagicMock(return_value=None)
        engine_sig = engine.tick(reclaim, [], _atm(24112.0), 0.0, [], pdh=24200.0, pdl=23950.0, pdc=23980.0)
        assert engine_sig is not None
        assert engine_sig.market_context["execution_eligible"] is True

        # With eligibility enabled, dispatcher moves past the NON_EXECUTABLE_SETUP gate (hits missing bracket check next)
        engine_sig.bracket = None
        dispatcher = SignalDispatcher(OrderManager(), SimpleNamespace(active_trades=[]))
        await dispatcher.dispatch(engine_sig, spot=24112.0, full_chain=[])
        assert engine_sig.trade_binding_status == "ORDER_REJECTED"

        # Disabling trend_expansion_execution_eligible restores MANUAL_SIGNAL_REFERENCE gating
        settings.apply_profile(replace(NON_EXPIRY_CONFIG, trend_expansion_execution_eligible=False))
        det._dipped_below_vwap = True
        det._sweep_low = 24092.0
        det._sweep_bars = 1
        disabled_sig = det._check_reclaim(reclaim, levels=[], allow_signal=True)
        assert disabled_sig is not None
        assert disabled_sig.market_context["execution_eligible"] is False
        assert disabled_sig.market_context["signal_mode"] == "MANUAL_SIGNAL_REFERENCE"
        disabled_sig.bracket = SimpleNamespace(is_valid=True)
        dispatched = await dispatcher.dispatch(disabled_sig, spot=24112.0, full_chain=[])
        assert dispatched is False
        assert disabled_sig.trade_binding_status == "NON_EXECUTABLE_SETUP"
    finally:
        settings.apply_profile(NON_EXPIRY_CONFIG)


@pytest.mark.asyncio
async def test_exact_signal_entry_replaces_entry_zone_everywhere(capsys):
    """AresSignal, config profiles, Discord, Telegram, and CLI print exact trigger_price with no entry_zone."""
    from unittest.mock import AsyncMock
    import alerts
    import main
    import telegram_alerts

    assert "entry_zone" not in AresSignal.__dataclass_fields__
    assert not hasattr(NON_EXPIRY_CONFIG, "entry_zone_offset_pts")
    assert not hasattr(EXPIRY_CONFIG, "entry_zone_offset_pts")

    t0 = datetime(2026, 12, 3, 11, 40, tzinfo=IST)
    sig = _dummy_signal(SetupType.OI_WALL_REJECTION, t0, price=25586.20)
    assert not hasattr(sig, "entry_zone")

    main.format_signal_console(sig, spot=25586.20)
    cli_out = capsys.readouterr().out
    assert "Entry : " in cli_out
    assert "25586.20" in cli_out
    assert "25581.20" not in cli_out
    assert "25591.20" not in cli_out

    text_msg = alerts.format_signal(sig, spot=25586.20)
    assert "✅ Entry : **25586.20** (Spot Ref)" in text_msg

    tg_msg = telegram_alerts.format_telegram_signal(sig, spot=25586.20)
    assert "✅ <b>Entry:</b> <b>25586.20</b>" in tg_msg

    mock_client = AsyncMock()
    mock_response = MagicMock()
    mock_response.raise_for_status = MagicMock()
    mock_client.post.return_value = mock_response
    with patch("alerts.settings.discord_webhook_url", "http://discord.invalid"), \
         patch("httpx.AsyncClient") as client_cls:
        client_cls.return_value.__aenter__.return_value = mock_client
        sent = await alerts._send_discord_signal_raw(sig, spot=25586.20)
    assert sent is True
    fields = {
        f["name"]: f["value"]
        for f in mock_client.post.call_args.kwargs["json"]["embeds"][0]["fields"]
    }
    assert fields["✅ Entry"] == "**25586.20**"


def test_suppressed_continuation_confirm_preserves_armed_regime_in_cooldown():
    """Blocked 1-bar resume inside cooldown resets only pullback sub-state, keeping armed trend alive."""
    settings.apply_profile(NON_EXPIRY_CONFIG)
    engine = AresEngine()
    _disable_unrelated_detectors(engine)
    try:
        base_ts = datetime(2026, 12, 3, 10, 0, tzinfo=IST)
        assert engine.tick(_candle(base_ts - timedelta(minutes=1), close=24101.5, vwap=24100.0), [], _atm(24101.5), 0.0, []) is None
        for m in range(15):
            ts = base_ts + timedelta(minutes=m)
            px = 24102.0 + m * 0.5
            assert engine.tick(_candle(ts, close=px, vwap=24100.0), [], _atm(px), 0.0, []) is None
        assert engine.continuation_detector.state.armed is True

        # Start cooldown right as pullback + 1-bar resume completes while still in cooldown
        engine.last_signal_time = base_ts + timedelta(minutes=14)
        ema15 = engine.continuation_detector._ema15
        pullback = _candle(base_ts + timedelta(minutes=15), close=ema15 + 0.5, vwap=24100.0, open_=ema15 + 2.0, low=ema15 - 1.0)
        assert engine.tick(pullback, [], _atm(pullback.close), 0.0, []) is None
        ema9 = engine.continuation_detector._ema9
        resume_1 = _candle(base_ts + timedelta(minutes=16), close=ema9 + 6.0, vwap=24100.0, open_=ema15, volume=150_000)
        assert engine.tick(resume_1, [], _atm(resume_1.close), 0.0, []) is None

        state = engine.continuation_detector.state
        assert state is not None
        assert state.armed is True
        assert state.regime_candles == 16
        assert state.in_pullback is False
        assert state.pullback_candles == 0

        # Once cooldown clears (10m after 10:14 -> 10:24), next pullback fires immediately without re-arming 15 bars
        t_clear = base_ts + timedelta(minutes=24)
        ema15_2 = engine.continuation_detector._ema15
        pb2 = _candle(t_clear, close=ema15_2 + 0.5, vwap=24100.0, open_=ema15_2 + 2.0, low=ema15_2 - 1.0)
        assert engine.tick(pb2, [], _atm(pb2.close), 0.0, []) is None
        ema9_2 = engine.continuation_detector._ema9
        r2_1 = _candle(t_clear + timedelta(minutes=1), close=ema9_2 + 6.0, vwap=24100.0, open_=ema15_2, volume=150_000)
        sig = engine.tick(r2_1, [], _atm(r2_1.close), 0.0, [])
        assert sig is not None
        assert sig.setup_type == SetupType.TREND_CONTINUATION
    finally:
        settings.apply_profile(NON_EXPIRY_CONFIG)


def test_opening_warmup_uses_observe_and_preserves_continuation_regime_into_0930():
    """Expiry continuation completing before 09:30 uses observe() and keeps armed regime intact at 09:30."""
    settings.apply_profile(EXPIRY_CONFIG)
    engine = AresEngine()
    _disable_unrelated_detectors(engine)
    try:
        start = datetime(2026, 12, 8, 9, 15, tzinfo=IST)  # Tuesday expiry
        # 1 seed + 10 regime = 11 bars (09:15..09:25 < 09:30 IST), then pullback + 1-bar resume
        bars = [
            _candle(start + timedelta(minutes=m), close=24101.5 + m * 0.5, vwap=24100.0)
            for m in range(11)
        ]
        with patch.object(engine.continuation_detector, "update", wraps=engine.continuation_detector.update) as upd_spy:
            for c in bars:
                assert engine.tick(c, [], _atm(c.close), 0.0, []) is None
            assert engine.continuation_detector.state.armed is True
            ema15 = engine.continuation_detector._ema15
            pb_warm = _candle(start + timedelta(minutes=11), close=ema15 + 0.5, vwap=24100.0, open_=ema15 + 2.0, low=ema15 - 1.0)
            assert engine.tick(pb_warm, [], _atm(pb_warm.close), 0.0, []) is None
            ema9 = engine.continuation_detector._ema9
            r_warm = _candle(start + timedelta(minutes=12), close=ema9 + 6.0, vwap=24100.0, open_=ema15, volume=150_000)
            assert engine.tick(r_warm, [], _atm(r_warm.close), 0.0, []) is None
        upd_spy.assert_not_called()

        state = engine.continuation_detector.state
        assert state is not None
        assert state.armed is True
        assert state.in_pullback is False

        # First pullback at 09:30 fires immediately on 1-bar resume without spending another 10 bars
        t_open = datetime(2026, 12, 8, 9, 30, tzinfo=IST)
        ema15_open = engine.continuation_detector._ema15
        pb = _candle(t_open, close=ema15_open + 0.5, vwap=24100.0, open_=ema15_open + 2.0, low=ema15_open - 1.0)
        assert engine.tick(pb, [], _atm(pb.close), 0.0, []) is None
        ema9_open = engine.continuation_detector._ema9
        r1 = _candle(t_open + timedelta(minutes=1), close=ema9_open + 6.0, vwap=24100.0, open_=ema15_open, volume=150_000)
        sig = engine.tick(r1, [], _atm(r1.close), 0.0, [])
        assert sig is not None
        assert sig.setup_type == SetupType.TREND_CONTINUATION
    finally:
        settings.apply_profile(NON_EXPIRY_CONFIG)


def _drive_bull_continuation_resumption(engine: AresEngine) -> AresSignal | None:
    t0 = datetime(2026, 12, 3, 9, 15, tzinfo=IST)
    engine.tick(_candle(t0, close=24109.5, vwap=24100.0), [], _atm(24109.5), 0.0, [])
    for m in range(1, 16):
        px = 24110.0 + m * 0.5
        engine.tick(_candle(t0 + timedelta(minutes=m), close=px, vwap=24100.0), [], _atm(px), 0.0, [])
    ema15 = engine.continuation_detector._ema15
    pb = _candle(t0 + timedelta(minutes=16), close=ema15 + 0.5, vwap=24100.0, open_=ema15 + 2.0, low=ema15 - 1.0)
    assert engine.tick(pb, [], _atm(pb.close), 0.0, []) is None
    ema9 = engine.continuation_detector._ema9
    confirm = _candle(t0 + timedelta(minutes=17), close=ema9 + 6.0, vwap=24100.0, open_=ema15, volume=150_000)
    return engine.tick(confirm, [], _atm(confirm.close), 0.0, [])


def _drive_next_bull_pullback(engine: AresEngine, start_ts: datetime, base_close: float, n_bars: int = 15) -> AresSignal | None:
    for m in range(n_bars):
        px = base_close + m * 0.5
        engine.tick(_candle(start_ts + timedelta(minutes=m), close=px, vwap=24100.0), [], _atm(px), 0.0, [])
    ema15 = engine.continuation_detector._ema15
    pb = _candle(start_ts + timedelta(minutes=n_bars), close=ema15 + 0.5, vwap=24100.0, open_=ema15 + 2.0, low=ema15 - 1.0)
    assert engine.tick(pb, [], _atm(pb.close), 0.0, []) is None
    ema9 = engine.continuation_detector._ema9
    confirm = _candle(start_ts + timedelta(minutes=n_bars + 1), close=ema9 + 6.0, vwap=24100.0, open_=ema15, volume=150_000)
    return engine.tick(confirm, [], _atm(confirm.close), 0.0, [])


def test_continuation_rr_rejection_does_not_block_next_valid_entry():
    """Engine R:R suppression must not block a subsequent valid pullback on the same EMA leg."""
    settings.apply_profile(replace(NON_EXPIRY_CONFIG, min_rr_ratio=99.0))
    engine = AresEngine()
    _disable_unrelated_detectors(engine)
    try:
        out = _drive_bull_continuation_resumption(engine)
        assert out is None
        assert engine.continuation_detector._ema9 > engine.continuation_detector._ema15

        settings.apply_profile(replace(NON_EXPIRY_CONFIG, min_rr_ratio=1.0))
        t_next = datetime(2026, 12, 3, 9, 33, tzinfo=IST)
        out2 = _drive_next_bull_pullback(engine, t_next, base_close=engine.continuation_detector._ema9 + 6.0)
        assert out2 is not None
        assert out2.setup_type == SetupType.TREND_CONTINUATION
        assert out2.direction == Direction.BULLISH
    finally:
        settings.apply_profile(NON_EXPIRY_CONFIG)


def test_continuation_iv_gate_rejection_does_not_block_next_valid_entry():
    """Engine IV-gate suppression must not permanently block future valid continuation entries."""
    settings.apply_profile(replace(NON_EXPIRY_CONFIG, iv_option_gate_enabled=True))
    engine = AresEngine()
    _disable_unrelated_detectors(engine)
    try:
        blocked = IVOptionGateResult(allowed=False, reason_code="TEST_IV_BLOCK", summary="blocked")
        with patch("engine.evaluate_iv_option_gate", return_value=blocked):
            out = _drive_bull_continuation_resumption(engine)
        assert out is None
        assert engine.continuation_detector._ema9 > engine.continuation_detector._ema15

        allowed = IVOptionGateResult(allowed=True, reason_code="PASS", summary="ok")
        t_next = datetime(2026, 12, 3, 9, 33, tzinfo=IST)
        with patch("engine.evaluate_iv_option_gate", return_value=allowed):
            out2 = _drive_next_bull_pullback(engine, t_next, base_close=engine.continuation_detector._ema9 + 6.0)
        assert out2 is not None
        assert out2.setup_type == SetupType.TREND_CONTINUATION
        assert out2.direction == Direction.BULLISH
    finally:
        settings.apply_profile(NON_EXPIRY_CONFIG)


def test_continuation_cooldown_enforced_between_same_leg_entries():
    """Signal cooldown still suppresses a second continuation entry within signal_cooldown_minutes."""
    settings.apply_profile(replace(NON_EXPIRY_CONFIG, continuation_regime_min_candles=3, signal_cooldown_minutes=10))
    engine = AresEngine()
    _disable_unrelated_detectors(engine)
    try:
        t0 = datetime(2026, 12, 3, 9, 15, tzinfo=IST)
        engine.tick(_candle(t0, close=24109.5, vwap=24100.0), [], _atm(24109.5), 0.0, [])
        # Warm through 09:30 with clean uptrend so 5m EMA9 > EMA15 and opening filter clears.
        for m in range(1, 16):
            px = 24110.0 + m * 0.5
            engine.tick(_candle(t0 + timedelta(minutes=m), close=px, vwap=24100.0), [], _atm(px), 0.0, [])
        ema15 = engine.continuation_detector._ema15
        pb1 = _candle(t0 + timedelta(minutes=16), close=ema15 + 0.5, vwap=24100.0, open_=ema15 + 2.0, low=ema15 - 1.0)
        assert engine.tick(pb1, [], _atm(pb1.close), 0.0, []) is None
        ema9 = engine.continuation_detector._ema9
        sig1 = engine.tick(
            _candle(t0 + timedelta(minutes=17), close=ema9 + 6.0, vwap=24100.0, open_=ema15, volume=150_000),
            [], _atm(ema9 + 6.0), 0.0, [],
        )
        assert sig1 is not None
        assert sig1.setup_type == SetupType.TREND_CONTINUATION

        # Second valid setup completing 5 minutes later (09:37) is still inside the 10m cooldown.
        suppressed = _drive_next_bull_pullback(
            engine, t0 + timedelta(minutes=18), base_close=ema9 + 6.5, n_bars=3,
        )
        assert suppressed is None

        # A third valid setup completing after the 10m cooldown (>= 09:42) emits normally.
        sig2 = _drive_next_bull_pullback(
            engine, t0 + timedelta(minutes=23), base_close=engine.continuation_detector._ema9 + 2.0, n_bars=3,
        )
        assert sig2 is not None
        assert sig2.setup_type == SetupType.TREND_CONTINUATION
        assert sig2.direction == Direction.BULLISH
    finally:
        settings.apply_profile(NON_EXPIRY_CONFIG)


def test_other_detector_quota_release_unaffected():
    """IV_GATED_BREAKOUT and TREND_EXPANSION quota rollbacks remain intact after leg-lock removal."""
    engine = AresEngine()
    engine.iv_breakout_detector.fired_today = True
    engine._release_suppressed_detector_quota(
        _dummy_signal(SetupType.IV_GATED_BREAKOUT, datetime(2026, 12, 3, 10, 0, tzinfo=IST))
    )
    assert engine.iv_breakout_detector.fired_today is False

    engine.trend_expansion_detector._trades_today = 2
    engine._release_suppressed_detector_quota(
        _dummy_signal(SetupType.TREND_EXPANSION_BREAKOUT, datetime(2026, 12, 3, 10, 5, tzinfo=IST))
    )
    assert engine.trend_expansion_detector._trades_today == 1
    engine._release_suppressed_detector_quota(
        _dummy_signal(SetupType.TREND_EXPANSION_RECLAIM, datetime(2026, 12, 3, 10, 10, tzinfo=IST))
    )
    assert engine.trend_expansion_detector._trades_today == 0


@pytest.mark.asyncio
async def test_alert_and_console_formatters_survive_non_numeric_trigger_price(capsys):
    """Discord and console formatters render 'unavailable' instead of crashing on None/NaN trigger_price."""
    from unittest.mock import AsyncMock
    import alerts
    import main

    t0 = datetime(2026, 12, 3, 12, 0, tzinfo=IST)
    sig = _dummy_signal(SetupType.FAILED_BREAKOUT, t0, price=24120.0)
    sig.trigger_price = None  # Simulate malformed/partial payload

    main.format_signal_console(sig, spot=24120.0)
    assert "Entry : " in capsys.readouterr().out

    text_msg = alerts.format_signal(sig, spot=24120.0)
    assert "✅ Entry : **unavailable** (Spot Ref)" in text_msg

    mock_client = AsyncMock()
    mock_response = MagicMock()
    mock_response.raise_for_status = MagicMock()
    mock_client.post.return_value = mock_response
    with patch("alerts.settings.discord_webhook_url", "http://discord.invalid"), \
         patch("httpx.AsyncClient") as client_cls:
        client_cls.return_value.__aenter__.return_value = mock_client
        assert await alerts._send_discord_signal_raw(sig, spot=24120.0) is True
    fields = {
        f["name"]: f["value"]
        for f in mock_client.post.call_args.kwargs["json"]["embeds"][0]["fields"]
    }
    assert fields["✅ Entry"] == "**unavailable**"
