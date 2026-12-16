"""
Tests for TrendContinuationDetector (TASK-177, refactored TASK-20261216).

State machine: pure EMA9/15 regime persistence -> armed -> EMA15 pullback
(while EMA9/15 remain stacked) -> 1-bar confirmation close past EMA9 ->
scored signal (no PDH/PDL requirement, no 55-pt VWAP extension cap, no
opposing-level room-to-run hard block).
"""
import dataclasses
import unittest
from datetime import datetime, timedelta

from config import settings
from config_profiles import TuningConfig, NON_EXPIRY_CONFIG, EXPIRY_CONFIG
from models import OHLCVCandle, ResistanceLevel, SetupType, Direction
from detectors.continuation import TrendContinuationDetector
from ml_signal.calibration_policy import DEFAULT_DETECTOR_CALIBRATION_POLICY


def candle(close, vwap=24100.0, open_=None, high=None, low=None, volume=100000, minute=0):
    o = open_ if open_ is not None else close
    return OHLCVCandle(
        timestamp=datetime(2026, 7, 7, 9, 15) + timedelta(minutes=minute),
        open=o,
        high=high if high is not None else max(close, o) + 0.5,
        low=low if low is not None else min(close, o) - 0.5,
        close=close,
        volume=volume,
        vwap=vwap,
    )


class TestConfigFields(unittest.TestCase):
    def test_defaults_present(self):
        cfg = TuningConfig()
        self.assertTrue(cfg.continuation_enabled)
        self.assertEqual(cfg.continuation_regime_min_candles, 15)
        self.assertEqual(cfg.continuation_pullback_vwap_pts, 10.0)
        self.assertEqual(cfg.continuation_pullback_max_candles, 10)
        self.assertEqual(cfg.continuation_resume_volume_ratio, 1.2)
        self.assertEqual(cfg.continuation_min_score, 2)
        self.assertEqual(cfg.continuation_max_vwap_extension_pts, 55.0)
        self.assertEqual(NON_EXPIRY_CONFIG.continuation_max_vwap_extension_pts, 55.0)
        self.assertEqual(EXPIRY_CONFIG.continuation_max_vwap_extension_pts, 55.0)

    def test_expiry_enables_live_continuation(self):
        self.assertTrue(EXPIRY_CONFIG.continuation_enabled)


class TestContinuationStateMachine(unittest.TestCase):

    def setUp(self):
        settings.apply_profile(NON_EXPIRY_CONFIG)
        self.det = TrendContinuationDetector(calibration_policy=DEFAULT_DETECTOR_CALIBRATION_POLICY)

    def tearDown(self):
        settings.apply_profile(NON_EXPIRY_CONFIG)

    def _run_regime(self, n_aligned, close=24110.0, vwap=24100.0, start=0, seed=True, step=0.5):
        """Seed EMAs if requested, then feed n_aligned rising/falling bars."""
        minute = start
        if seed:
            self.det.update(candle(close - step, vwap, minute=minute), avg_volume=100000, levels=[])
            minute += 1
        sig = None
        for i in range(n_aligned):
            sig = self.det.update(
                candle(close + i * step, vwap, minute=minute + i),
                avg_volume=100000,
                levels=[],
            )
        return sig

    def test_works_without_pdh_pdl(self):
        """EMA9/15 continuation does not require pdh/pdl."""
        n = settings.continuation_regime_min_candles
        self._run_regime(n)
        self.assertIsNotNone(self.det.state)
        self.assertTrue(self.det.state.armed)

    def test_arms_after_min_regime_candles(self):
        n = settings.continuation_regime_min_candles
        self._run_regime(n - 1)
        self.assertIsNotNone(self.det.state)
        self.assertFalse(self.det.state.armed)
        self._run_regime(1, close=24110.0 + (n - 1) * 0.5, start=n, seed=False)
        self.assertTrue(self.det.state.armed)

    def test_opposite_regime_resets_before_arming(self):
        self._run_regime(5)
        self.assertEqual(self.det.state.regime_candles, 5)
        # Drop sharply enough that EMA9 crosses below EMA15 and close < EMA15.
        self.det.update(candle(24060.0, 24100.0, minute=6), avg_volume=100000, levels=[])
        self.assertEqual(self.det.state.direction, Direction.BEARISH)
        self.assertEqual(self.det.state.regime_candles, 1)

    def test_full_bullish_continuation_emits_on_single_resumption_candle(self):
        n = settings.continuation_regime_min_candles
        self._run_regime(n)
        self.assertTrue(self.det.state.armed)

        # Pullback touches EMA15 while EMAs remain stacked.
        pb_low = self.det._ema15 - 1.0
        pullback = candle(self.det._ema15 + 1.0, 24100.0, open_=self.det._ema9 + 1.0,
                          high=self.det._ema9 + 2.0, low=pb_low, minute=n + 1)
        result = self.det.update(pullback, avg_volume=100000, levels=[])
        self.assertIsNone(result)
        self.assertTrue(self.det.state.in_pullback)
        self.assertEqual(self.det.state.pullback_extreme, pb_low)

        # Single bullish candle closing back above EMA9 confirms immediately.
        resume_close = self.det._ema9 + 6.0
        levels = [ResistanceLevel(price=resume_close + 5.0, source="OI_WALL", strength=2)]
        resume = candle(resume_close, 24100.0, open_=self.det._ema15, volume=150000, minute=n + 2)
        signal = self.det.update(resume, avg_volume=100000, levels=levels)

        self.assertIsNotNone(signal)
        self.assertEqual(signal.setup_type, SetupType.TREND_CONTINUATION)
        self.assertEqual(signal.direction, Direction.BULLISH)
        self.assertEqual(signal.option_type, "CE")
        self.assertEqual(signal.trigger_price, resume_close)
        self.assertEqual(signal.stop_loss, 0.0)
        self.assertEqual(signal.market_context.get("recommended_exit_policy"), "BOOK_FULL_AT_T1_SINGLE_LOT")
        self.assertIsNone(self.det.state)

    def test_resumption_requires_close_past_ema9(self):
        """A green candle that stays below EMA9 must not trigger resumption yet."""
        n = settings.continuation_regime_min_candles
        self._run_regime(n)
        pullback = candle(self.det._ema15 + 0.5, 24100.0, open_=self.det._ema9 + 1.0,
                          low=self.det._ema15 - 1.0, minute=n + 1)
        self.det.update(pullback, avg_volume=100000, levels=[])
        self.assertTrue(self.det.state.in_pullback)

        # Green bar, but close still below EMA9 -> stays in pullback.
        weak_bounce = candle(self.det._ema9 - 0.5, 24100.0, open_=self.det._ema15, minute=n + 2)
        self.assertIsNone(self.det.update(weak_bounce, avg_volume=100000, levels=[]))
        self.assertIsNotNone(self.det.state)
        self.assertTrue(self.det.state.in_pullback)

        # Next bar closes decisively above EMA9 -> fires.
        confirm = candle(self.det._ema9 + 5.0, 24100.0, open_=self.det._ema9 - 0.5,
                         volume=150000, minute=n + 3)
        self.assertIsNotNone(self.det.update(confirm, avg_volume=100000, levels=[]))

    def test_full_bearish_continuation_emits_on_single_resumption_candle(self):
        n = settings.continuation_regime_min_candles
        self._run_regime(n, close=24045.0, vwap=24050.0, step=-0.5)
        self.assertTrue(self.det.state.armed)
        self.assertEqual(self.det.state.direction, Direction.BEARISH)

        pb_high = self.det._ema15 + 1.0
        pullback = candle(self.det._ema15 - 0.5, 24050.0, open_=self.det._ema9 - 1.0,
                          high=pb_high, low=self.det._ema9 - 2.0, minute=n + 1)
        result = self.det.update(pullback, avg_volume=100000, levels=[])
        self.assertIsNone(result)
        self.assertEqual(self.det.state.pullback_extreme, pb_high)

        resume_close = self.det._ema9 - 6.0
        levels = [ResistanceLevel(price=resume_close - 5.0, source="oi_wall_pe", strength=2)]
        resume = candle(resume_close, 24050.0, open_=self.det._ema15, volume=150000, minute=n + 2)
        signal = self.det.update(resume, avg_volume=100000, levels=levels)

        self.assertIsNotNone(signal)
        self.assertEqual(signal.direction, Direction.BEARISH)
        self.assertEqual(signal.option_type, "PE")
        self.assertEqual(signal.stop_loss, 0.0)
        self.assertEqual(signal.market_context.get("recommended_exit_policy"), "BOOK_FULL_AT_T1_SINGLE_LOT")

    def test_pullback_timeout_resets_state(self):
        n = settings.continuation_regime_min_candles
        self._run_regime(n)
        pullback = candle(self.det._ema15 + 0.2, 24100.0, open_=self.det._ema9 + 1.0,
                          low=self.det._ema15 - 1.0, minute=n + 1)
        self.det.update(pullback, avg_volume=100000, levels=[])
        self.assertTrue(self.det.state.in_pullback)

        # Keep closing red/doji near EMA15 (above EMA9 cross threshold) until timeout.
        for i in range(settings.continuation_pullback_max_candles + 1):
            hold_px = self.det._ema15 + 0.1
            flat = candle(hold_px, 24100.0, open_=hold_px + 0.2, minute=n + 2 + i)
            result = self.det.update(flat, avg_volume=100000, levels=[])
            self.assertIsNone(result)
            if self.det.state is None:
                break
        self.assertIsNone(self.det.state)

    def test_ema_cross_aborts_armed_candidate(self):
        """Crossing EMA9 below EMA15 (bullish) or above EMA15 (bearish) aborts the regime."""
        n = settings.continuation_regime_min_candles
        self._run_regime(n)
        self.assertTrue(self.det.state.armed)

        # Sharp drop forces _ema9 < _ema15 -> armed candidate aborted.
        breach = candle(24050.0, 24100.0, minute=n + 1)
        result = self.det.update(breach, avg_volume=100000, levels=[])
        self.assertIsNone(result)
        self.assertLess(self.det._ema9, self.det._ema15)
        self.assertIsNone(self.det.state)

    def test_vwap_dip_without_ema_cross_does_not_abort(self):
        """Dipping below VWAP while EMA9 > EMA15 stays intact must not abort."""
        n = settings.continuation_regime_min_candles
        self._run_regime(n, close=24110.0, vwap=24125.0)
        self.assertTrue(self.det.state.armed)
        pullback = candle(self.det._ema15 + 0.5, 24125.0, open_=self.det._ema9 + 1.0,
                          low=self.det._ema15 - 1.0, minute=n + 1)
        result = self.det.update(pullback, avg_volume=100000, levels=[])
        self.assertIsNone(result)
        self.assertIsNotNone(self.det.state)
        self.assertTrue(self.det.state.in_pullback)

    def test_low_score_resumption_suppressed(self):
        settings.apply_profile(dataclasses.replace(NON_EXPIRY_CONFIG, continuation_min_score=4))
        n = settings.continuation_regime_min_candles
        # Trade below VWAP with weak resumption volume -> score = 2 < 4.
        self._run_regime(n, close=24090.0, vwap=24150.0)
        pullback = candle(self.det._ema15 + 0.5, 24150.0, open_=self.det._ema9 + 1.0,
                          low=self.det._ema15 - 1.0, minute=n + 1)
        self.det.update(pullback, avg_volume=100000, levels=[])

        resume = candle(self.det._ema9 + 5.0, 24150.0, open_=self.det._ema15, volume=50000, minute=n + 2)
        signal = self.det.update(resume, avg_volume=100000, levels=[])
        self.assertIsNone(signal)
        self.assertIsNone(self.det.state)

    def test_confidence_high_suppressed_by_calibration_policy(self):
        n = settings.continuation_regime_min_candles
        self._run_regime(n, close=24110.0, vwap=24100.0)
        pullback = candle(self.det._ema15 + 0.5, 24100.0, open_=self.det._ema9 + 1.0,
                          low=self.det._ema15 - 1.0, minute=n + 1)
        self.det.update(pullback, avg_volume=100000, levels=[])

        resume = candle(self.det._ema9 + 6.0, 24100.0, open_=self.det._ema15, volume=200000, minute=n + 2)
        signal = self.det.update(resume, avg_volume=100000, levels=[])
        self.assertIsNotNone(signal)
        self.assertEqual(signal.confidence, "MEDIUM")
        self.assertTrue(signal.market_context["uncalibrated_high_suppressed"])
        self.assertTrue(any("[CONFIDENCE GATE]" in reason for reason in signal.reasons))

    def test_no_room_to_run_block_on_opposing_oi_wall(self):
        """Opposing OI walls within 20 pts must NOT block continuation entries."""
        n = settings.continuation_regime_min_candles
        self._run_regime(n, close=24110.0, vwap=24100.0)
        pullback = candle(self.det._ema15 + 0.5, 24100.0, open_=self.det._ema9 + 1.0,
                          low=self.det._ema15 - 1.0, minute=n + 1)
        self.det.update(pullback, avg_volume=100000, levels=[])

        resume_close = self.det._ema9 + 6.0
        wall = [ResistanceLevel(price=resume_close + 5.0, source="oi_wall_ce", strength=2)]
        resume = candle(resume_close, 24100.0, open_=self.det._ema15, volume=150000, minute=n + 2)
        signal = self.det.update(resume, avg_volume=100000, levels=wall)
        self.assertIsNotNone(signal)

    def test_no_vwap_extension_cap_blocks_strong_trend(self):
        """Entries > 55 pts away from VWAP still fire (no 55-pt cap)."""
        n = settings.continuation_regime_min_candles
        self._run_regime(n, close=24180.0, vwap=24100.0)
        pullback = candle(self.det._ema15 + 0.5, 24100.0, open_=self.det._ema9 + 1.0,
                          low=self.det._ema15 - 1.0, minute=n + 1)
        self.det.update(pullback, avg_volume=100000, levels=[])

        resume = candle(self.det._ema9 + 6.0, 24100.0, open_=self.det._ema15, volume=150000, minute=n + 2)
        signal = self.det.update(resume, avg_volume=100000, levels=[])
        self.assertIsNotNone(signal)
        self.assertGreater(abs(signal.trigger_price - 24100.0), 55.0)

    def test_allows_counter_vwap_afternoon_recovery(self):
        """Bullish EMA9/15 continuation fires even when price is still below stale VWAP."""
        n = settings.continuation_regime_min_candles
        self._run_regime(n, close=24020.0, vwap=24120.0)
        pullback = candle(self.det._ema15 + 0.5, 24120.0, open_=self.det._ema9 + 1.0,
                          low=self.det._ema15 - 1.0, minute=n + 1)
        self.det.update(pullback, avg_volume=100000, levels=[])

        resume = candle(self.det._ema9 + 6.0, 24120.0, open_=self.det._ema15, volume=150000, minute=n + 2)
        signal = self.det.update(resume, avg_volume=100000, levels=[])
        self.assertIsNotNone(signal)
        self.assertEqual(signal.direction, Direction.BULLISH)

    def test_shallow_ema9_scratch_does_not_arm_pullback(self):
        """Dipping to EMA9 without touching EMA15 must not arm pullback."""
        n = settings.continuation_regime_min_candles
        self._run_regime(n, close=24140.0, vwap=24100.0)
        mid = (self.det._ema9 + self.det._ema15) / 2.0
        scratch = candle(self.det._ema9 + 0.5, 24100.0, open_=24148.0, high=24149.0, low=mid, minute=n + 1)
        self.det.update(scratch, avg_volume=100000, levels=[])
        self.assertFalse(self.det.state.in_pullback)

    def test_unstacked_emas_do_not_arm_pullback_on_ema15_touch(self):
        """Even if candle touches EMA15, unstacked EMAs do not arm."""
        n = settings.continuation_regime_min_candles
        self._run_regime(n, close=24140.0, vwap=24100.0)
        self.det._ema9 = self.det._ema15 - 1.0
        touch = candle(self.det._ema15 + 1.0, 24100.0, open_=24142.0, low=self.det._ema15 - 0.5, minute=n + 1)
        self.det.update(touch, avg_volume=100000, levels=[])
        self.assertIsNone(self.det.state)

    def test_session_date_change_resets_emas_and_state(self):
        """New session date resets _ema9, _ema15, and state."""
        n = settings.continuation_regime_min_candles
        self._run_regime(n, close=24140.0, vwap=24100.0)
        self.assertIsNotNone(self.det._ema9)
        next_day = datetime(2026, 9, 6, 9, 15)
        c_next = OHLCVCandle(timestamp=next_day, open=24200.0, high=24205.0, low=24198.0, close=24202.0, volume=1000, vwap=24190.0)
        self.det.update(c_next, avg_volume=100000, levels=[])
        self.assertEqual(self.det._ema9, 24202.0)
        self.assertEqual(self.det._ema15, 24202.0)
        self.assertIsNone(self.det.state)
        c_next_2 = OHLCVCandle(timestamp=next_day + timedelta(minutes=1), open=24202.0, high=24208.0, low=24201.0, close=24206.0, volume=1000, vwap=24190.0)
        self.det.update(c_next_2, avg_volume=100000, levels=[])
        self.assertEqual(self.det.state.regime_candles, 1)
