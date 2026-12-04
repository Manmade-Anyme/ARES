import pytest
from datetime import datetime
from unittest.mock import patch
from models import OHLCVCandle, SetupType, Direction, ResistanceLevel
from oi_watch_context import IST
from config import settings
from detectors.breakout import FailedBreakoutDetector
from ml_signal.calibration_policy import DEFAULT_DETECTOR_CALIBRATION_POLICY

@pytest.fixture
def sample_levels():
    return [
        ResistanceLevel(price=24000.0, source="PDL", strength=3),
        ResistanceLevel(price=24100.0, source="PDH", strength=3),
        ResistanceLevel(price=24200.0, source="OI_WALL", strength=2),
    ]

@pytest.fixture
def breakout_detector():
    return FailedBreakoutDetector(calibration_policy=DEFAULT_DETECTOR_CALIBRATION_POLICY)

def test_bearish_failed_breakout_dynamic_targets(breakout_detector, sample_levels):
    # Upward breakout cross above 24100
    candle1 = OHLCVCandle(
        timestamp=datetime.now(), open=24090.0, high=24120.0, low=24080.0, close=24110.0, volume=50000
    )
    breakout_detector.update(candle1, 100000.0, 5.0, 100, 100, 100, 100, sample_levels)
    assert breakout_detector.active is not None
    assert breakout_detector.active.level == 24100.0
    
    # Close back below 24100 (Failure)
    candle2 = OHLCVCandle(
        timestamp=datetime.now(), open=24110.0, high=24115.0, low=24080.0, close=24090.0, volume=40000
    )
    # IV crush, options writers hold
    signal = breakout_detector.update(candle2, 100000.0, 0.0, 150, 100, 100, 100, sample_levels)
    
    assert signal is not None
    assert signal.setup_type == SetupType.FAILED_BREAKOUT
    assert signal.direction == Direction.BEARISH
    # SL/T1/T2 are set centrally by engine.apply_per_type_levels (TASK-185).

def test_bullish_failed_breakout_dynamic_targets(breakout_detector, sample_levels):
    # Downward breakdown below 24100
    candle1 = OHLCVCandle(
        timestamp=datetime.now(), open=24110.0, high=24120.0, low=24090.0, close=24080.0, volume=50000
    )
    breakout_detector.update(candle1, 100000.0, 5.0, 100, 100, 100, 100, sample_levels)
    assert breakout_detector.active is not None
    assert breakout_detector.active.level == 24100.0
    
    # Close back above 24100 (Failure)
    candle2 = OHLCVCandle(
        timestamp=datetime.now(), open=24080.0, high=24120.0, low=24075.0, close=24115.0, volume=40000
    )
    # IV crush, options writers hold
    signal = breakout_detector.update(candle2, 100000.0, 0.0, 100, 100, 150, 100, sample_levels)
    
    assert signal is not None
    assert signal.setup_type == SetupType.FAILED_BREAKOUT
    assert signal.direction == Direction.BULLISH
    # SL/T1/T2 are set centrally by engine.apply_per_type_levels (TASK-185).

def test_failed_breakout_confidence_high(breakout_detector, sample_levels):
    # Upward breakout
    candle1 = OHLCVCandle(
        timestamp=datetime.now(), open=24090.0, high=24120.0, low=24080.0, close=24110.0, volume=50000
    )
    breakout_detector.update(candle1, 100000.0, 5.0, 100, 100, 100, 100, sample_levels)

    # Reversal candle: volume average is 100000 (breakout weak volume ratio is 0.75 -> 50000 volume is weak) -> 1 point
    # Close back below 24100 by >= 5 points (close = 24090.0, level = 24100.0 -> diff 10.0 >= 5.0) -> 1 point
    # Options writers CE OI increased from 100 to 110 (growth = 10% >= 10% threshold) -> 1 point
    # IV must not be falling for a failed-breakout signal.
    # (closed_back is the gate and writers_holding is unscored per TASK-174)
    # -> total score = 4 of 4
    candle2 = OHLCVCandle(
        timestamp=datetime.now(), open=24110.0, high=24115.0, low=24080.0, close=24090.0, volume=40000
    )
    signal = breakout_detector.update(candle2, 100000.0, 0.0, 110, 100, 100, 100, sample_levels)
    assert signal is not None
    assert signal.confidence == "MEDIUM"
    assert signal.market_context["uncalibrated_high_suppressed"] is True
    assert any("[CONFIDENCE GATE]" in reason for reason in signal.reasons)


def test_direct_detector_without_policy_retains_tentative_high(sample_levels):
    detector = FailedBreakoutDetector()
    detector.update(
        OHLCVCandle(timestamp=datetime.now(), open=24090.0, high=24120.0,
                    low=24080.0, close=24110.0, volume=50000),
        100000.0, 5.0, 100, 100, 100, 100, sample_levels,
    )
    signal = detector.update(
        OHLCVCandle(timestamp=datetime.now(), open=24110.0, high=24115.0,
                    low=24080.0, close=24090.0, volume=40000),
        100000.0, 0.0, 110, 100, 100, 100, sample_levels,
    )

    assert signal is not None
    assert signal.confidence == "HIGH"
    assert not signal.market_context.get("uncalibrated_high_suppressed", False)


def test_failed_breakout_weak_failure_rejected(breakout_detector, sample_levels):
    # closed_back is a hard gate, not a scored point (TASK-172 audit item 8);
    # the min score is 2 (TASK-184 restored the MEDIUM tier). A marginal
    # close-back with no scored conditions (score 0) still produces no signal.
    candle1 = OHLCVCandle(
        timestamp=datetime.now(), open=24090.0, high=24120.0, low=24080.0, close=24110.0, volume=50000
    )
    breakout_detector.update(candle1, 10000.0, 5.0, 100, 100, 100, 100, sample_levels)

    # Reversal candle:
    # Close back marginally below 24100 (close = 24099.0, diff 1.0 < 5.0) -> 0 points
    # Avg volume 10000 -> breakout volume (50000) not weak -> 0 points
    # IV change is 0.0 > -3.0 -> 0 points
    # Options writers CE OI change is 0% -> 0 points
    # Writers held -> unscored (TASK-174); total score = 0 < 2, closed_back not counted
    candle2 = OHLCVCandle(
        timestamp=datetime.now(), open=24110.0, high=24115.0, low=24080.0, close=24099.0, volume=40000
    )
    signal = breakout_detector.update(candle2, 10000.0, 0.0, 100, 100, 100, 100, sample_levels)
    assert signal is None

def test_no_breakout_event(breakout_detector, sample_levels):
    # Candle close does not cross any level (spot is 24050, level is 24100, close is 24060)
    candle = OHLCVCandle(
        timestamp=datetime.now(), open=24040.0, high=24070.0, low=24030.0, close=24060.0, volume=1000
    )
    result = breakout_detector.update(candle, 10000.0, 0.0, 100, 100, 100, 100, sample_levels)
    assert result is None
    assert breakout_detector.active is None

def test_breakout_confirmed_real_breakout(breakout_detector, sample_levels):
    # Breakout candle
    candle1 = OHLCVCandle(
        timestamp=datetime.now(), open=24090.0, high=24120.0, low=24080.0, close=24110.0, volume=50000
    )
    breakout_detector.update(candle1, 100000.0, 5.0, 100, 100, 100, 100, sample_levels)
    assert breakout_detector.active is not None

    # Update with candles remaining above 24100
    for i in range(settings.breakout_confirmation_candles + 1):
        candle = OHLCVCandle(
            timestamp=datetime.now(), open=24110.0, high=24130.0, low=24105.0, close=24115.0, volume=10000
        )
        result = breakout_detector.update(candle, 10000.0, 0.0, 100, 100, 100, 100, sample_levels)
        if i < settings.breakout_confirmation_candles:
            assert result is None
            assert breakout_detector.active is not None
        else:
            # Reached max confirmation candles without closing back -> reset state
            assert result is None
            assert breakout_detector.active is None

# NOTE (TASK-185): the breakout structural target-selection + fixed-points
# fallback tests were removed. SL/T1/T2 are now set centrally by
# engine.apply_per_type_levels (see tests/unit/test_per_type_levels.py).


def test_failed_breakout_with_missing_iv_change_pct(breakout_detector, sample_levels):
    # Upward breakout cross above 24100
    candle1 = OHLCVCandle(
        timestamp=datetime.now(), open=24090.0, high=24120.0, low=24080.0, close=24110.0, volume=50000
    )
    breakout_detector.update(candle1, 100000.0, 5.0, 100, 100, 100, 100, sample_levels)
    assert breakout_detector.active is not None

    # Reversal candle with iv_change_pct=None (e.g. missing IV from Dhan payload)
    # Missing IV is not a falling-IV veto.
    candle2 = OHLCVCandle(
        timestamp=datetime.now(), open=24110.0, high=24115.0, low=24080.0, close=24090.0, volume=40000
    )
    # Volume is weak (1 pt), deep close >= 5 pts (1 pt), writers active >= 10% (1 pt) -> score = 3
    # iv_falling is False because iv_change_pct is None.
    signal = breakout_detector.update(candle2, 100000.0, None, 150, 100, 100, 100, sample_levels)
    assert signal is not None
    assert signal.setup_type == SetupType.FAILED_BREAKOUT
    assert signal.direction == Direction.BEARISH
    assert not any("IV crush" in r for r in signal.reasons)


def test_failed_breakout_is_suppressed_for_any_iv_drop(breakout_detector, sample_levels):
    breakout_detector.update(
        OHLCVCandle(
            timestamp=datetime.now(),
            open=24090.0,
            high=24120.0,
            low=24080.0,
            close=24110.0,
            volume=50000,
        ),
        10000.0,
        5.0,
        100,
        100,
        100,
        100,
        sample_levels,
    )
    assert breakout_detector.active is not None

    signal = breakout_detector.update(
        OHLCVCandle(
            timestamp=datetime.now(),
            open=24110.0,
            high=24115.0,
            low=24080.0,
            close=24090.0,
            volume=40000,
        ),
        10000.0,
        -0.01,
        150,
        100,
        100,
        100,
        sample_levels,
    )

    assert signal is None
    assert breakout_detector.active is None


def test_trade_4504_micro_straddle_does_not_arm(breakout_detector):
    levels = [ResistanceLevel(price=25850.0, source="OI_WALL", strength=3)]
    candle = OHLCVCandle(
        timestamp=datetime(2026, 11, 27, 9, 38, tzinfo=IST),
        open=25850.15,
        high=25852.0,
        low=25847.5,
        close=25848.15,
        volume=50000,
    )
    signal = breakout_detector.update(candle, 100000.0, 0.0, 100, 100, 100, 100, levels)
    assert signal is None
    assert breakout_detector.active is None


def test_trade_4504_wrong_color_red_reversal_rejected(breakout_detector):
    levels = [ResistanceLevel(price=25850.0, source="OI_WALL", strength=3)]
    candle1 = OHLCVCandle(
        timestamp=datetime(2026, 11, 27, 9, 50, tzinfo=IST),
        open=25852.0,
        high=25853.0,
        low=25843.0,
        close=25845.0,
        volume=50000,
    )
    breakout_detector.update(candle1, 100000.0, 0.0, 100, 100, 100, 100, levels)
    assert breakout_detector.active is not None

    candle2 = OHLCVCandle(
        timestamp=datetime(2026, 11, 27, 9, 51, tzinfo=IST),
        open=25877.3,
        high=25880.0,
        low=25865.0,
        close=25866.7,
        volume=40000,
        vwap=25860.0,
    )
    signal = breakout_detector.update(candle2, 100000.0, 0.0, 100, 100, 120, 100, levels)
    assert signal is None
    assert breakout_detector.active is None


def test_trade_7673_green_doji_wrong_color_bearish_rejected(breakout_detector):
    levels = [ResistanceLevel(price=25505.0, source="PDH", strength=3)]
    candle1 = OHLCVCandle(
        timestamp=datetime(2026, 11, 20, 10, 16, tzinfo=IST),
        open=25502.0,
        high=25510.0,
        low=25501.0,
        close=25509.0,
        volume=50000,
    )
    breakout_detector.update(candle1, 100000.0, 0.0, 100, 100, 100, 100, levels)
    assert breakout_detector.active is not None

    candle2 = OHLCVCandle(
        timestamp=datetime(2026, 11, 20, 10, 17, tzinfo=IST),
        open=25503.45,
        high=25508.0,
        low=25491.0,
        close=25504.30,
        volume=40000,
        vwap=25469.70,
    )
    signal = breakout_detector.update(candle2, 100000.0, 0.0, 120, 100, 100, 100, levels)
    assert signal is None
    assert breakout_detector.active is None


def test_trade_7673_bearish_counter_vwap_extension_rejected(breakout_detector):
    levels = [ResistanceLevel(price=25505.0, source="PDH", strength=3)]
    candle1 = OHLCVCandle(
        timestamp=datetime(2026, 11, 20, 10, 16, tzinfo=IST),
        open=25502.0,
        high=25510.0,
        low=25501.0,
        close=25509.0,
        volume=50000,
    )
    breakout_detector.update(candle1, 100000.0, 0.0, 100, 100, 100, 100, levels)
    assert breakout_detector.active is not None

    candle2 = OHLCVCandle(
        timestamp=datetime(2026, 11, 20, 10, 17, tzinfo=IST),
        open=25506.0,
        high=25507.0,
        low=25498.0,
        close=25500.0,
        volume=40000,
        vwap=25465.4,
    )
    signal = breakout_detector.update(candle2, 100000.0, 0.0, 120, 100, 100, 100, levels)
    assert signal is None
    assert breakout_detector.active is None


def test_trade_9516_bullish_counter_vwap_extension_rejected(breakout_detector):
    levels = [ResistanceLevel(price=25400.0, source="PDL", strength=3)]
    candle1 = OHLCVCandle(
        timestamp=datetime(2026, 11, 19, 9, 50, tzinfo=IST),
        open=25403.0,
        high=25404.0,
        low=25394.0,
        close=25396.0,
        volume=50000,
    )
    breakout_detector.update(candle1, 100000.0, 0.0, 100, 100, 100, 100, levels)
    assert breakout_detector.active is not None

    candle2 = OHLCVCandle(
        timestamp=datetime(2026, 11, 19, 9, 51, tzinfo=IST),
        open=25398.0,
        high=25408.0,
        low=25397.0,
        close=25406.0,
        volume=40000,
        vwap=25439.4,
    )
    signal = breakout_detector.update(candle2, 100000.0, 0.0, 100, 100, 120, 100, levels)
    assert signal is None
    assert breakout_detector.active is None


def test_trade_9516_opening_chop_before_0945_ist_rejected(breakout_detector):
    levels = [ResistanceLevel(price=25400.0, source="PDL", strength=3)]
    candle1 = OHLCVCandle(
        timestamp=datetime(2026, 11, 19, 9, 23, tzinfo=IST),
        open=25403.0,
        high=25404.0,
        low=25394.0,
        close=25396.0,
        volume=50000,
    )
    breakout_detector.update(candle1, 100000.0, 0.0, 100, 100, 100, 100, levels)
    assert breakout_detector.active is not None

    candle2 = OHLCVCandle(
        timestamp=datetime(2026, 11, 19, 9, 24, tzinfo=IST),
        open=25398.0,
        high=25408.0,
        low=25397.0,
        close=25406.0,
        volume=40000,
        vwap=25405.0,
    )
    signal = breakout_detector.update(candle2, 100000.0, 0.0, 100, 100, 120, 100, levels)
    assert signal is None
    assert breakout_detector.active is None


def test_failed_breakout_signal_execution_eligibility(breakout_detector, sample_levels):
    candle1 = OHLCVCandle(
        timestamp=datetime(2026, 11, 20, 10, 15, tzinfo=IST),
        open=24090.0,
        high=24120.0,
        low=24080.0,
        close=24110.0,
        volume=50000,
    )
    candle2 = OHLCVCandle(
        timestamp=datetime(2026, 11, 20, 10, 16, tzinfo=IST),
        open=24110.0,
        high=24115.0,
        low=24080.0,
        close=24090.0,
        volume=40000,
        vwap=24095.0,
    )

    breakout_detector.update(candle1, 100000.0, 5.0, 100, 100, 100, 100, sample_levels)
    signal = breakout_detector.update(candle2, 100000.0, 0.0, 150, 100, 100, 100, sample_levels)
    assert signal is not None
    assert signal.market_context["execution_eligible"] is True

    with patch.object(settings, "failed_breakout_execution_eligible", False):
        breakout_detector.update(candle1, 100000.0, 5.0, 100, 100, 100, 100, sample_levels)
        disabled_signal = breakout_detector.update(candle2, 100000.0, 0.0, 150, 100, 100, 100, sample_levels)
    assert disabled_signal is not None
    assert disabled_signal.market_context["execution_eligible"] is False


def test_parse_ist_time_valid_and_invalid():
    from datetime import time
    from oi_watch_context import parse_ist_time

    assert parse_ist_time("09:45") == time(9, 45)
    assert parse_ist_time(" 09:45 ") == time(9, 45)
    assert parse_ist_time("25:99") is None
    assert parse_ist_time("invalid") is None
    assert parse_ist_time(None) is None
