import pytest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from config import settings
from config_profiles import NON_EXPIRY_CONFIG
from engine import AresEngine
from models import ATMStrikes, OptionRow, OHLCVCandle, ResistanceLevel, Direction
from detectors.exhaustion import ExhaustionDetector
from execution.order_manager import OrderManager
from execution.signal_dispatch import SignalDispatcher
from ml_signal.calibration_policy import DEFAULT_DETECTOR_CALIBRATION_POLICY

@pytest.fixture
def sample_levels():
    return [
        ResistanceLevel(price=24000.0, source="PDL", strength=3),
        ResistanceLevel(price=24100.0, source="PDH", strength=3),
        ResistanceLevel(price=24200.0, source="OI_WALL", strength=2),
    ]

@pytest.fixture
def exhaustion_detector():
    return ExhaustionDetector(calibration_policy=DEFAULT_DETECTOR_CALIBRATION_POLICY)

# NOTE (TASK-185): the per-detector "dynamic target selection", the fixed
# target_1_pts/target_2_pts fallback, and the T1/T2 ordering-swap were removed
# from the detectors — SL/T1/T2 are now set centrally by
# engine.apply_per_type_levels and covered by tests/unit/test_per_type_levels.py.
# The old target/fallback/sorting-swap tests were deleted accordingly.

def test_exhaustion_confidence_high(exhaustion_detector, sample_levels):
    # Climax volume: 1000000 (avg 100000, mult 2.5, extreme 1.5 * 2.5 * 100000 = 375000) -> 1 point
    # Extreme doji body ratio: open=24100.0, close=24101.0 (body = 1.0), high=24195.0, low=24080.0 (range=115.0), body/range = 1/115 = 0.0087 <= 0.175 -> 1 point
    # Panic IV spike: iv_current=25.0, iv_prev=15.0 (diff 10.0 > threshold 3.0) -> 1 point
    # Near structural level: high 24195.0 within 10 pts of 24200.0 -> 1 point
    # Extension above VWAP (24100.0): 24195.0 - 24100.0 = 95.0 >= 30.0
    # Upper wick: (24195.0 - 24101.0) / 115.0 = 0.817 >= 0.30 -> BEARISH
    levels = [
        ResistanceLevel(price=24200.0, source="OI_WALL", strength=2)
    ]
    candle = OHLCVCandle(
        timestamp=datetime.now(),
        open=24100.0,
        high=24195.0,
        low=24080.0,
        close=24101.0,
        volume=1000000,
        vwap=24100.0,
    )
    for _ in range(20):
        exhaustion_detector.volume_history.append(100000)
        exhaustion_detector.close_history.append(24100.0)
    signal = exhaustion_detector.update(candle=candle, iv_current=25.0, iv_prev=15.0, levels=levels)
    assert signal is not None
    assert signal.direction == Direction.BEARISH
    assert signal.confidence == "MEDIUM"
    assert signal.market_context["execution_eligible"] is True
    assert signal.market_context["uncalibrated_high_suppressed"] is True
    assert any("[CONFIDENCE GATE]" in reason for reason in signal.reasons)

def test_exhaustion_confidence_medium(exhaustion_detector):
    # Score = 2 (extreme_doji + iv_panic) with valid BEARISH extension and upper rejection wick
    # Body ratio: open=24100.0, close=24102.0 (body=2.0), high=24130.0, low=24090.0 (range=40.0) -> 0.05 <= 0.175 (1 pt)
    # IV spike: 20.0 - 15.0 = 5.0 > 3.0 (1 pt)
    # Extension: 24130.0 - 24080.0 = 50.0 >= 30.0; upper_wick/range = 28/40 = 0.70 >= 0.30
    candle = OHLCVCandle(
        timestamp=datetime.now(),
        open=24100.0,
        high=24130.0,
        low=24090.0,
        close=24102.0,
        volume=300000,
        vwap=24080.0,
    )
    for _ in range(20):
        exhaustion_detector.volume_history.append(100000)
        exhaustion_detector.close_history.append(24080.0)
    signal = exhaustion_detector.update(candle=candle, iv_current=20.0, iv_prev=15.0, levels=[])
    assert signal is not None
    assert signal.direction == Direction.BEARISH
    assert signal.confidence == "MEDIUM"

def test_exhaustion_not_enough_history(exhaustion_detector):
    # Queue is not warmed up (empty)
    candle = OHLCVCandle(
        timestamp=datetime.now(), open=24100.0, high=24110.0, low=24090.0, close=24095.0, volume=1000000, vwap=24050.0
    )
    signal = exhaustion_detector.update(candle=candle, iv_current=20.0, iv_prev=15.0, levels=[])
    assert signal is None

def test_exhaustion_zero_range_candle(exhaustion_detector):
    # Candle high == low (range is 0)
    candle = OHLCVCandle(
        timestamp=datetime.now(), open=24100.0, high=24100.0, low=24100.0, close=24100.0, volume=1000000, vwap=24050.0
    )
    for _ in range(20):
        exhaustion_detector.volume_history.append(100000)
        exhaustion_detector.close_history.append(24050.0)
    signal = exhaustion_detector.update(candle=candle, iv_current=20.0, iv_prev=15.0, levels=[])
    assert signal is None

def test_exhaustion_no_signal_conditions(exhaustion_detector):
    # Volume is weak (volume = 100000, which is equal to avg volume 100000, not climax)
    candle = OHLCVCandle(
        timestamp=datetime.now(), open=24100.0, high=24120.0, low=24080.0, close=24101.0, volume=100000, vwap=24050.0
    )
    for _ in range(20):
        exhaustion_detector.volume_history.append(100000)
        exhaustion_detector.close_history.append(24050.0)
    signal = exhaustion_detector.update(candle=candle, iv_current=20.0, iv_prev=15.0, levels=[])
    assert signal is None

def test_exhaustion_bullish_near_level(exhaustion_detector):
    # Bullish setup below VWAP (vwap=24080.0, low=24005.0 -> extension 75.0 >= 30.0)
    # Lower wick: (24049.0 - 24005.0) / (24090.0 - 24005.0) = 44.0 / 85.0 = 0.518 >= 0.30
    levels = [
        ResistanceLevel(price=24000.0, source="SUP_1", strength=2)
    ]
    candle = OHLCVCandle(
        timestamp=datetime.now(),
        open=24050.0,
        high=24090.0,
        low=24005.0,
        close=24049.0,
        volume=1000000,
        vwap=24080.0,
    )
    for _ in range(20):
        exhaustion_detector.volume_history.append(100000)
        exhaustion_detector.close_history.append(24080.0)

    signal = exhaustion_detector.update(candle=candle, iv_current=20.0, iv_prev=15.0, levels=levels)
    assert signal is not None
    assert signal.direction == Direction.BULLISH
    assert any("Exhaustion occurred at a significant key structural level" in r for r in signal.reasons)


def test_replay_trade_5645_top_climax_never_emits_bullish_and_blocks_low_score():
    # Trade #5645: 2026-11-25 11:18 IST top climax red doji (+153.2 pts above VWAP)
    # open=25937.6, high=25940.8, low=25934.35, close=25936.15, vwap=25787.6, vol~3.1x
    # Note: with 19 prior bars at 100000 and current bar at 340000, avg_vol ~ 112000 -> ~3.04x
    candle = OHLCVCandle(
        timestamp=datetime(2026, 11, 25, 11, 18),
        open=25937.6,
        high=25940.8,
        low=25934.35,
        close=25936.15,
        volume=340000,
        vwap=25787.6,
    )
    # 1) Score < 2 (no IV spike, no structural level, non-extreme volume -> score = 0) -> None
    detector_low = ExhaustionDetector(calibration_policy=DEFAULT_DETECTOR_CALIBRATION_POLICY)
    for _ in range(19):
        detector_low.volume_history.append(100000)
        detector_low.close_history.append(25900.0)
    assert detector_low.update(candle=candle, iv_current=15.0, iv_prev=15.0, levels=[]) is None

    # 2) Score >= 2 (IV spike + structural level at 25940) -> BEARISH, NEVER BULLISH
    detector_high = ExhaustionDetector(calibration_policy=DEFAULT_DETECTOR_CALIBRATION_POLICY)
    for _ in range(19):
        detector_high.volume_history.append(100000)
        detector_high.close_history.append(25900.0)
    signal = detector_high.update(
        candle=candle,
        iv_current=20.0,
        iv_prev=15.0,
        levels=[ResistanceLevel(price=25940.0, source="PDH", strength=3)],
    )
    assert signal is not None
    assert signal.direction == Direction.BEARISH
    assert signal.direction != Direction.BULLISH


def test_replay_trade_9340_bottom_absorption_never_emits_bearish():
    # Trade #9340: 2026-11-27 09:28 IST bottom green doji (-43.9 pts below VWAP)
    # open=25809.4, high=25819.75, low=25804.5, close=25810.3, vwap=25848.4, vol~2.5x
    # upper_wick/range = 9.45/15.25 = 0.62, lower_wick/range = 4.90/15.25 = 0.321 >= 0.30
    candle = OHLCVCandle(
        timestamp=datetime(2026, 11, 27, 9, 28),
        open=25809.4,
        high=25819.75,
        low=25804.5,
        close=25810.3,
        volume=300000,
        vwap=25848.4,
    )
    # Score = 1 (extreme_doji only, vol=300k < 375k, no IV spike, no level) -> None
    detector_low = ExhaustionDetector(calibration_policy=DEFAULT_DETECTOR_CALIBRATION_POLICY)
    for _ in range(19):
        detector_low.volume_history.append(100000)
        detector_low.close_history.append(25840.0)
    assert detector_low.update(candle=candle, iv_current=15.0, iv_prev=15.0, levels=[]) is None

    # Score = 2 (extreme_doji + IV spike) -> BULLISH, NEVER BEARISH
    detector_high = ExhaustionDetector(calibration_policy=DEFAULT_DETECTOR_CALIBRATION_POLICY)
    for _ in range(19):
        detector_high.volume_history.append(100000)
        detector_high.close_history.append(25840.0)
    signal = detector_high.update(
        candle=candle,
        iv_current=20.0,
        iv_prev=15.0,
        levels=[],
    )
    assert signal is not None
    assert signal.direction == Direction.BULLISH
    assert signal.direction != Direction.BEARISH


def test_exhaustion_rejects_mid_range_and_wrong_side_wick(exhaustion_detector):
    for _ in range(20):
        exhaustion_detector.volume_history.append(100000)
        exhaustion_detector.close_history.append(25000.0)

    # 1) Mid-range doji: high only 15 pts above VWAP (< 30 pts) -> None
    mid_candle = OHLCVCandle(
        timestamp=datetime(2026, 11, 27, 11, 0),
        open=25000.0,
        high=25015.0,
        low=24995.0,
        close=25001.0,
        volume=1000000,
        vwap=25000.0,
    )
    assert exhaustion_detector.update(mid_candle, iv_current=20.0, iv_prev=15.0, levels=[]) is None

    # 2) Extended above VWAP (+60 pts), but rejection wick is on bottom, not top (upper_wick = 2/40 = 0.05 < 0.30) -> None
    wrong_wick_candle = OHLCVCandle(
        timestamp=datetime(2026, 11, 27, 11, 1),
        open=25057.0,
        high=25060.0,
        low=25020.0,
        close=25058.0,
        volume=1000000,
        vwap=25000.0,
    )
    assert exhaustion_detector.update(wrong_wick_candle, iv_current=20.0, iv_prev=15.0, levels=[]) is None


def test_exhaustion_rolling_close_fallback_and_session_reset(exhaustion_detector):
    # vwap=0.0 falls back to mean(close_history) == 25000.0
    base_ts = datetime(2026, 11, 27, 10, 0)
    for i in range(10):
        exhaustion_detector.update(
            OHLCVCandle(
                timestamp=base_ts + timedelta(minutes=i),
                open=25000.0,
                high=25005.0,
                low=24995.0,
                close=25000.0,
                volume=100000,
                vwap=0.0,
            ),
            iv_current=15.0,
            iv_prev=15.0,
            levels=[],
        )

    signal = exhaustion_detector.update(
        OHLCVCandle(
            timestamp=base_ts + timedelta(minutes=10),
            open=25030.0,
            high=25070.0,
            low=25025.0,
            close=25031.0,
            volume=1000000,
            vwap=0.0,
        ),
        iv_current=20.0,
        iv_prev=15.0,
        levels=[],
    )
    assert signal is not None
    assert signal.direction == Direction.BEARISH

    # Crossing to next session date resets history and enforces warmup again
    next_day = datetime(2026, 11, 28, 9, 16)
    next_day_signal = exhaustion_detector.update(
        OHLCVCandle(
            timestamp=next_day,
            open=25030.0,
            high=25070.0,
            low=25025.0,
            close=25031.0,
            volume=1000000,
            vwap=25000.0,
        ),
        iv_current=20.0,
        iv_prev=15.0,
        levels=[],
    )
    assert next_day_signal is None
    assert len(exhaustion_detector.volume_history) == 1
    assert len(exhaustion_detector.close_history) == 1


@pytest.mark.asyncio
async def test_exhaustion_execution_eligible_false_skipped_by_dispatcher(exhaustion_detector):
    for _ in range(20):
        exhaustion_detector.volume_history.append(100000)
        exhaustion_detector.close_history.append(25000.0)

    candle = OHLCVCandle(
        timestamp=datetime(2026, 11, 27, 11, 5),
        open=25030.0,
        high=25070.0,
        low=25025.0,
        close=25031.0,
        volume=1000000,
        vwap=25000.0,
    )
    enabled_signal = exhaustion_detector.update(candle, iv_current=20.0, iv_prev=15.0, levels=[])
    assert enabled_signal is not None
    assert enabled_signal.market_context["execution_eligible"] is True

    try:
        settings.apply_profile(replace(NON_EXPIRY_CONFIG, exhaustion_execution_eligible=False))
        signal = exhaustion_detector.update(candle, iv_current=20.0, iv_prev=15.0, levels=[])
        assert signal is not None
        assert signal.market_context["execution_eligible"] is False

        dispatcher = SignalDispatcher(OrderManager(), SimpleNamespace(active_trades=[]))
        dispatched = await dispatcher.dispatch(signal, spot=signal.trigger_price, full_chain=[])
        assert dispatched is False
        assert signal.trade_binding_status == "NON_EXECUTABLE_SETUP"
    finally:
        settings.apply_profile(NON_EXPIRY_CONFIG)


def test_engine_honors_exhaustion_execution_eligible():
    ist = timezone(timedelta(hours=5, minutes=30))
    ts = datetime(2026, 12, 1, 11, 0, tzinfo=ist)
    engine = AresEngine()
    for _ in range(20):
        engine.exhaustion_detector.volume_history.append(100000)
        engine.exhaustion_detector.close_history.append(25000.0)

    candle = OHLCVCandle(
        timestamp=ts,
        open=25030.0,
        high=25070.0,
        low=25025.0,
        close=25031.0,
        volume=1000000,
        vwap=25000.0,
    )
    atm = ATMStrikes(
        spot_price=25031.0,
        ce=OptionRow(strike=25050, option_type="CE", ltp=120.0, iv=20.0, oi=1000000),
        pe=OptionRow(strike=25050, option_type="PE", ltp=115.0, iv=20.0, oi=1000000),
    )
    engine.iv_buffer.append(15.0)

    try:
        # 1) Even if EXHAUSTION_REVERSAL is added to executable_setup_types,
        #    exhaustion_execution_eligible=False keeps it non-executable.
        settings.apply_profile(
            replace(
                NON_EXPIRY_CONFIG,
                executable_setup_types=("OI_WALL_REJECTION", "TREND_CONTINUATION", "EXHAUSTION_REVERSAL"),
                exhaustion_execution_eligible=False,
            )
        )
        with patch.object(engine.oi_wall_detector, "update", return_value=None), \
             patch.object(engine.breakout_detector, "update", return_value=None), \
             patch.object(engine.trend_expansion_detector, "update", return_value=None), \
             patch.object(engine.continuation_detector, "update", return_value=None), \
             patch.object(engine.iv_breakout_detector, "update", return_value=None):
            out_disabled = engine.tick(candle, [], atm, 0.0, [])
        assert out_disabled is not None
        assert out_disabled.market_context["execution_eligible"] is False

        # 2) Flipping exhaustion_execution_eligible=True enables it without
        #    needing a duplicate edit to executable_setup_types.
        engine.last_signal_time = None
        settings.apply_profile(
            replace(NON_EXPIRY_CONFIG, exhaustion_execution_eligible=True)
        )
        with patch.object(engine.oi_wall_detector, "update", return_value=None), \
             patch.object(engine.breakout_detector, "update", return_value=None), \
             patch.object(engine.trend_expansion_detector, "update", return_value=None), \
             patch.object(engine.continuation_detector, "update", return_value=None), \
             patch.object(engine.iv_breakout_detector, "update", return_value=None):
            out_enabled = engine.tick(candle, [], atm, 0.0, [])
        assert out_enabled is not None
        assert out_enabled.market_context["execution_eligible"] is True
    finally:
        settings.apply_profile(NON_EXPIRY_CONFIG)
