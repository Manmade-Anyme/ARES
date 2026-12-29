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


def _feed_regime(det, n_aligned, close=24110.0, vwap=24100.0, start=0, seed=True, step=0.5):
    """Seed EMAs if requested, then feed n_aligned trending bars."""
    minute = start
    if seed:
        det.update(candle(close - step, vwap, minute=minute), avg_volume=100000, levels=[])
        minute += 1
    sig = None
    for i in range(n_aligned):
        sig = det.update(candle(close + i * step, vwap, minute=minute + i), avg_volume=100000, levels=[])
    return sig


class TestConfigFields(unittest.TestCase):
    def test_defaults_present(self):
        cfg = TuningConfig()
        self.assertTrue(cfg.continuation_enabled)
        self.assertEqual(cfg.continuation_regime_min_candles, 15)
        self.assertEqual(cfg.continuation_pullback_max_candles, 10)
        self.assertEqual(cfg.continuation_resume_volume_ratio, 1.2)
        self.assertEqual(cfg.continuation_min_score, 2)
        self.assertAlmostEqual(cfg.continuation_min_session_efficiency, 0.35)
        self.assertEqual(cfg.continuation_chop_er_window, 30)
        self.assertAlmostEqual(cfg.continuation_min_chop_er, 0.15)
        self.assertTrue(cfg.continuation_require_vwap_alignment)
        self.assertTrue(cfg.continuation_require_5m_ema_alignment)
        self.assertFalse(hasattr(cfg, "continuation_one_trade_per_leg"))
        self.assertFalse(hasattr(NON_EXPIRY_CONFIG, "continuation_one_trade_per_leg"))
        self.assertFalse(hasattr(EXPIRY_CONFIG, "continuation_one_trade_per_leg"))
        self.assertEqual(cfg.continuation_latest_entry_ist, "14:15")

    def test_expiry_enables_live_continuation(self):
        self.assertTrue(EXPIRY_CONFIG.continuation_enabled)


class TestContinuationStateMachine(unittest.TestCase):

    def setUp(self):
        settings.apply_profile(NON_EXPIRY_CONFIG)
        self.det = TrendContinuationDetector(calibration_policy=DEFAULT_DETECTOR_CALIBRATION_POLICY)

    def tearDown(self):
        settings.apply_profile(NON_EXPIRY_CONFIG)

    def _run_regime(self, n_aligned, close=24110.0, vwap=24100.0, start=0, seed=True, step=0.5):
        return _feed_regime(self.det, n_aligned, close=close, vwap=vwap, start=start, seed=seed, step=step)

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
        self.assertEqual(signal.market_context.get("entry_time_ist"), "09:32")
        self.assertNotIn("one_trade_per_leg", signal.market_context)
        self.assertTrue(signal.market_context.get("vwap_aligned"))
        self.assertIn("session_efficiency", signal.market_context)
        self.assertIn("chop_er", signal.market_context)
        self.assertIn("ema9_5m", signal.market_context)
        self.assertIn("ema15_5m", signal.market_context)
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
        self.assertTrue(self.det.state.in_pullback)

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
        # VWAP-aligned with weak resumption volume -> score = 3 < 4.
        self._run_regime(n, close=24110.0, vwap=24100.0)
        pullback = candle(self.det._ema15 + 0.5, 24100.0, open_=self.det._ema9 + 1.0,
                          low=self.det._ema15 - 1.0, minute=n + 1)
        self.det.update(pullback, avg_volume=100000, levels=[])

        resume = candle(self.det._ema9 + 5.0, 24100.0, open_=self.det._ema15, volume=50000, minute=n + 2)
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

    def test_hard_vwap_blocks_counter_vwap_and_allows_when_disabled(self):
        """Hard VWAP gate blocks counter-VWAP resumption while keeping candidate armed."""
        n = settings.continuation_regime_min_candles
        self._run_regime(n, close=24020.0, vwap=24120.0)
        pullback = candle(self.det._ema15 + 0.5, 24120.0, open_=self.det._ema9 + 1.0,
                          low=self.det._ema15 - 1.0, minute=n + 1)
        self.det.update(pullback, avg_volume=100000, levels=[])

        resume = candle(self.det._ema9 + 6.0, 24120.0, open_=self.det._ema15, volume=150000, minute=n + 2)
        blocked = self.det.update(resume, avg_volume=100000, levels=[])
        self.assertIsNone(blocked)
        self.assertIsNotNone(self.det.state)
        self.assertTrue(self.det.state.armed)
        self.assertFalse(self.det.state.in_pullback)

        # If VWAP requirement is disabled, a subsequent resumption on the same leg succeeds.
        settings.apply_profile(dataclasses.replace(NON_EXPIRY_CONFIG, continuation_require_vwap_alignment=False))
        pullback2 = candle(self.det._ema15 + 0.5, 24120.0, open_=self.det._ema9 + 1.0,
                           low=self.det._ema15 - 1.0, minute=n + 3)
        self.det.update(pullback2, avg_volume=100000, levels=[])
        resume2 = candle(self.det._ema9 + 6.0, 24120.0, open_=self.det._ema15, volume=150000, minute=n + 4)
        signal = self.det.update(resume2, avg_volume=100000, levels=[])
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


class TestContinuationFiveGates(unittest.TestCase):

    def setUp(self):
        settings.apply_profile(NON_EXPIRY_CONFIG)
        self.det = TrendContinuationDetector(calibration_policy=DEFAULT_DETECTOR_CALIBRATION_POLICY)

    def tearDown(self):
        settings.apply_profile(NON_EXPIRY_CONFIG)

    def _run_regime(self, n_aligned, close=24110.0, vwap=24100.0, start=0, seed=True, step=0.5):
        return _feed_regime(self.det, n_aligned, close=close, vwap=vwap, start=start, seed=seed, step=step)

    def test_gate1_session_efficiency_blocks_then_allows_retry_on_same_leg(self):
        n = settings.continuation_regime_min_candles
        # Wide early session excursion lowers day_eff < 0.35 while 5m/ER/EMA9>15 remain clean.
        self.det.update(candle(24100.0, 24090.0, open_=24100.0, high=24260.0, low=24080.0, minute=0),
                        avg_volume=100000, levels=[])
        self._run_regime(n, close=24110.0, vwap=24090.0, start=1, seed=False, step=0.5)
        pullback = candle(self.det._ema15 + 0.5, 24090.0, open_=self.det._ema9 + 1.0,
                          low=self.det._ema15 - 1.0, minute=n + 1)
        self.det.update(pullback, avg_volume=100000, levels=[])

        resume_low_eff = candle(self.det._ema9 + 6.0, 24090.0, open_=self.det._ema15, volume=150000, minute=n + 2)
        self.assertIsNone(self.det.update(resume_low_eff, avg_volume=100000, levels=[]))
        # Decision A3: drops pullback only, keeps armed.
        self.assertIsNotNone(self.det.state)
        self.assertTrue(self.det.state.armed)
        self.assertFalse(self.det.state.in_pullback)

        # Climb toward 24200 so resumed close above 24180 pushes day_eff >= 0.35 (|24180 - 24100| / 180 = 0.44).
        m = n + 3
        for px in [24140.0, 24165.0, 24185.0, 24195.0, 24200.0]:
            self.det.update(candle(px, 24090.0, minute=m), avg_volume=100000, levels=[])
            m += 1
        pb2 = candle(self.det._ema15 + 0.5, 24090.0, open_=self.det._ema9 + 1.0,
                     low=self.det._ema15 - 1.0, minute=m)
        self.det.update(pb2, avg_volume=100000, levels=[])
        resume_ok = candle(max(self.det._ema9 + 6.0, 24180.0), 24090.0, open_=self.det._ema15, volume=150000, minute=m + 1)
        sig = self.det.update(resume_ok, avg_volume=100000, levels=[])
        self.assertIsNotNone(sig)
        self.assertGreaterEqual(sig.market_context["session_efficiency"], 0.35)

    def test_gate2_local_chop_er_blocks_sawtooth_and_allows_partial_morning_warmup(self):
        # First confirm partial-window morning warmup (< 30 bars) passes when clean (from 09:15..09:32).
        n = settings.continuation_regime_min_candles
        self._run_regime(n)
        pb = candle(self.det._ema15 + 0.5, 24100.0, open_=self.det._ema9 + 1.0,
                    low=self.det._ema15 - 1.0, minute=n + 1)
        self.det.update(pb, avg_volume=100000, levels=[])
        res = candle(self.det._ema9 + 6.0, 24100.0, open_=self.det._ema15, volume=150000, minute=n + 2)
        sig = self.det.update(res, avg_volume=100000, levels=[])
        self.assertIsNotNone(sig)
        self.assertGreaterEqual(sig.market_context["chop_er"], 0.15)

        # Fresh session with aggressive sawtooth chop over 30 bars -> high path, low net (< 0.15 ER).
        det2 = TrendContinuationDetector(calibration_policy=DEFAULT_DETECTOR_CALIBRATION_POLICY)
        day2 = datetime(2026, 7, 8, 9, 15)
        closes = [24100.0] + [24100.0 + (12.0 if i % 2 == 0 else -11.5) for i in range(1, 20)]
        for i, cpx in enumerate(closes):
            c = OHLCVCandle(
                timestamp=day2 + timedelta(minutes=i),
                open=cpx - 1.0, high=cpx + 2.0, low=cpx - 2.0, close=cpx,
                volume=100000, vwap=24080.0,
            )
            det2.update(c, avg_volume=100000, levels=[])
        # Build clean upward regime while sawtooth bars remain in ER30 window (keep ER30 < 0.15).
        m = len(closes)
        for j in range(n + 1):
            cpx = 24120.0 + j * 0.2
            det2.update(OHLCVCandle(
                timestamp=day2 + timedelta(minutes=m + j),
                open=cpx - 0.1, high=cpx + 0.5, low=cpx - 0.5, close=cpx,
                volume=100000, vwap=24080.0,
            ), avg_volume=100000, levels=[])
        m += n + 1
        pb2 = OHLCVCandle(
            timestamp=day2 + timedelta(minutes=m),
            open=det2._ema9 + 0.5, high=det2._ema9 + 1.0, low=det2._ema15 - 1.0,
            close=det2._ema15 + 0.5, volume=100000, vwap=24080.0,
        )
        det2.update(pb2, avg_volume=100000, levels=[])
        res2 = OHLCVCandle(
            timestamp=day2 + timedelta(minutes=m + 1),
            open=det2._ema15, high=det2._ema9 + 7.0, low=det2._ema15 - 0.5,
            close=det2._ema9 + 6.0, volume=150000, vwap=24080.0,
        )
        self.assertIsNotNone(det2.state)
        self.assertIsNone(det2.update(res2, avg_volume=100000, levels=[]))

    def test_gate4_5m_ema_alignment_blocks_counter_5m_and_handles_missing_bar_bucket_close(self):
        # Disable Gate 1 & 2 to isolate Gate 4 (5m EMA alignment).
        settings.apply_profile(dataclasses.replace(
            NON_EXPIRY_CONFIG,
            continuation_min_session_efficiency=0.0,
            continuation_min_chop_er=0.0,
        ))
        # 09:15..09:29 (3 completed 5m bars falling: 24250 -> 24198 -> 24140; skip :04 to test rollover close).
        for m, px in [(0, 24250.0), (5, 24200.0), (9, 24198.0), (14, 24140.0)]:
            self.det.update(candle(px, 24050.0, minute=m), avg_volume=100000, levels=[])
        self.assertLess(self.det._ema9_5m, self.det._ema15_5m)

        # Feed bullish 1m bars staying near 24145..24150 until 1m regime arms while 5m remains bearish.
        m = 15
        while not (self.det.state and self.det.state.direction == Direction.BULLISH and self.det.state.armed):
            px = 24146.0 + (m - 15) * 0.25
            self.det.update(candle(px, 24100.0, minute=m), avg_volume=100000, levels=[])
            m += 1
        self.assertLess(self.det._ema9_5m, self.det._ema15_5m)

        pb = candle(self.det._ema15 + 0.2, 24100.0, open_=self.det._ema9 + 0.3,
                    low=self.det._ema15 - 0.5, minute=m)
        self.det.update(pb, avg_volume=100000, levels=[])
        self.assertTrue(self.det.state.in_pullback)
        res = candle(self.det._ema9 + 2.0, 24100.0, open_=self.det._ema15, volume=150000, minute=m + 1)
        self.assertIsNone(self.det.update(res, avg_volume=100000, levels=[]))
        # Gate 4 dropped pullback while preserving armed bull candidate.
        self.assertTrue(self.det.state.armed)
        self.assertFalse(self.det.state.in_pullback)

    def test_multiple_bullish_entries_allowed_on_same_ema_leg(self):
        self.assertFalse(hasattr(self.det, "_leg_traded_bull"))
        self.assertFalse(hasattr(self.det, "_leg_traded_bear"))
        self.assertFalse(hasattr(self.det, "release_leg_lock"))

        n = settings.continuation_regime_min_candles
        self._run_regime(n)
        pb1 = candle(self.det._ema15 + 0.5, 24100.0, open_=self.det._ema9 + 1.0,
                     low=self.det._ema15 - 1.0, minute=n + 1)
        self.det.update(pb1, avg_volume=100000, levels=[])
        res1 = candle(self.det._ema9 + 6.0, 24100.0, open_=self.det._ema15, volume=150000, minute=n + 2)
        sig1 = self.det.update(res1, avg_volume=100000, levels=[])
        self.assertIsNotNone(sig1)
        self.assertEqual(sig1.direction, Direction.BULLISH)
        self.assertGreater(self.det._ema9, self.det._ema15)

        # Continue upward on the SAME unbroken bull EMA9/15 leg without crossing.
        m = n + 3
        for i in range(n):
            cpx = res1.close + 1.0 + i * 0.5
            self.assertIsNone(self.det.update(candle(cpx, 24100.0, minute=m + i), avg_volume=100000, levels=[]))
            self.assertGreater(self.det._ema9, self.det._ema15)
        m += n
        pb2 = candle(self.det._ema15 + 0.5, 24100.0, open_=self.det._ema9 + 1.0,
                     low=self.det._ema15 - 1.0, minute=m)
        self.assertIsNone(self.det.update(pb2, avg_volume=100000, levels=[]))
        res2 = candle(self.det._ema9 + 6.0, 24100.0, open_=self.det._ema15, volume=150000, minute=m + 1)
        sig2 = self.det.update(res2, avg_volume=100000, levels=[])
        self.assertIsNotNone(sig2)
        self.assertEqual(sig2.direction, Direction.BULLISH)
        self.assertGreater(self.det._ema9, self.det._ema15)

    def test_multiple_bearish_entries_allowed_on_same_ema_leg(self):
        n = settings.continuation_regime_min_candles
        self._run_regime(n, close=24100.0, vwap=24120.0, step=-0.5)
        pb1 = candle(self.det._ema15 - 0.5, 24120.0, open_=self.det._ema9 - 1.0,
                     high=self.det._ema15 + 1.0, low=self.det._ema9 - 2.0, minute=n + 1)
        self.assertIsNone(self.det.update(pb1, avg_volume=100000, levels=[]))
        res1 = candle(self.det._ema9 - 6.0, 24120.0, open_=self.det._ema15, volume=150000, minute=n + 2)
        sig1 = self.det.update(res1, avg_volume=100000, levels=[])
        self.assertIsNotNone(sig1)
        self.assertEqual(sig1.direction, Direction.BEARISH)
        self.assertLess(self.det._ema9, self.det._ema15)

        # Continue downward on the SAME unbroken bear EMA9/15 leg without crossing.
        m = n + 3
        for i in range(n):
            cpx = res1.close - 1.0 - i * 0.5
            self.assertIsNone(self.det.update(candle(cpx, 24120.0, minute=m + i), avg_volume=100000, levels=[]))
            self.assertLess(self.det._ema9, self.det._ema15)
        m += n
        pb2 = candle(self.det._ema15 - 0.5, 24120.0, open_=self.det._ema9 - 1.0,
                     high=self.det._ema15 + 1.0, low=self.det._ema9 - 2.0, minute=m)
        self.assertIsNone(self.det.update(pb2, avg_volume=100000, levels=[]))
        res2 = candle(self.det._ema9 - 6.0, 24120.0, open_=self.det._ema15, volume=150000, minute=m + 1)
        sig2 = self.det.update(res2, avg_volume=100000, levels=[])
        self.assertIsNotNone(sig2)
        self.assertEqual(sig2.direction, Direction.BEARISH)
        self.assertLess(self.det._ema9, self.det._ema15)

    def test_consecutive_resumption_and_no_fresh_pullback_cannot_duplicate(self):
        n = settings.continuation_regime_min_candles
        self._run_regime(n)
        pb1 = candle(self.det._ema15 + 0.5, 24100.0, open_=self.det._ema9 + 1.0,
                     low=self.det._ema15 - 1.0, minute=n + 1)
        self.det.update(pb1, avg_volume=100000, levels=[])
        res1 = candle(self.det._ema9 + 6.0, 24100.0, open_=self.det._ema15, volume=150000, minute=n + 2)
        sig1 = self.det.update(res1, avg_volume=100000, levels=[])
        self.assertIsNotNone(sig1)

        # Consecutive green resumption candles above EMA9 emit nothing.
        m = n + 3
        for j in range(3):
            dup = candle(self.det._ema9 + 6.0 + j, 24100.0, open_=self.det._ema9 + 1.0,
                         low=self.det._ema9 + 0.5, volume=150000, minute=m + j)
            self.assertIsNone(self.det.update(dup, avg_volume=100000, levels=[]))
        m += 3

        # Re-arming on trend bars without an EMA15 pullback (including shallow EMA9 scratch) cannot emit.
        self._run_regime(n, close=self.det._ema9 + 4.0, vwap=24100.0, start=m, seed=False, step=0.5)
        m += n
        self.assertTrue(self.det.state.armed)
        mid = (self.det._ema9 + self.det._ema15) / 2.0
        scratch = candle(self.det._ema9 + 1.0, 24100.0, open_=self.det._ema9 + 3.0,
                         high=self.det._ema9 + 3.5, low=mid, minute=m)
        self.assertIsNone(self.det.update(scratch, avg_volume=100000, levels=[]))
        self.assertFalse(self.det.state.in_pullback)
        push = candle(self.det._ema9 + 6.0, 24100.0, open_=self.det._ema9 + 1.0,
                      low=self.det._ema9 + 0.5, volume=150000, minute=m + 1)
        self.assertIsNone(self.det.update(push, avg_volume=100000, levels=[]))

        # Only after a fresh EMA15 touch + EMA9 resumption can a second signal fire.
        pb2 = candle(self.det._ema15 + 0.5, 24100.0, open_=self.det._ema9 + 1.0,
                     low=self.det._ema15 - 1.0, minute=m + 2)
        self.assertIsNone(self.det.update(pb2, avg_volume=100000, levels=[]))
        self.assertTrue(self.det.state.in_pullback)
        res2 = candle(self.det._ema9 + 6.0, 24100.0, open_=self.det._ema15, volume=150000, minute=m + 3)
        self.assertIsNotNone(self.det.update(res2, avg_volume=100000, levels=[]))

    def test_expiry_and_non_expiry_profiles_allow_repeated_valid_entries(self):
        for profile in (NON_EXPIRY_CONFIG, EXPIRY_CONFIG):
            with self.subTest(profile="EXPIRY" if profile is EXPIRY_CONFIG else "NON_EXPIRY"):
                settings.apply_profile(profile)
                det = TrendContinuationDetector(calibration_policy=DEFAULT_DETECTOR_CALIBRATION_POLICY)
                n = settings.continuation_regime_min_candles
                _feed_regime(det, n, close=24110.0, vwap=24100.0, start=0, seed=True, step=0.5)
                pb1 = candle(det._ema15 + 0.5, 24100.0, open_=det._ema9 + 1.0,
                             low=det._ema15 - 1.0, minute=n + 1)
                det.update(pb1, avg_volume=100000, levels=[])
                res1 = candle(det._ema9 + 6.0, 24100.0, open_=det._ema15, volume=150000, minute=n + 2)
                sig1 = det.update(res1, avg_volume=100000, levels=[])
                self.assertIsNotNone(sig1)

                m = n + 3
                _feed_regime(det, n, close=sig1.trigger_price + 1.0, vwap=24100.0, start=m, seed=False, step=0.5)
                m += n
                pb2 = candle(det._ema15 + 0.5, 24100.0, open_=det._ema9 + 1.0,
                             low=det._ema15 - 1.0, minute=m)
                det.update(pb2, avg_volume=100000, levels=[])
                res2 = candle(det._ema9 + 6.0, 24100.0, open_=det._ema15, volume=150000, minute=m + 1)
                sig2 = det.update(res2, avg_volume=100000, levels=[])
                self.assertIsNotNone(sig2)
                self.assertNotIn("one_trade_per_leg", sig2.market_context)

    def test_gate5_ist_cutoff_blocks_at_1415_and_allows_1414(self):
        n = settings.continuation_regime_min_candles
        # Start at 13:57 so resumption hits 14:14 IST (minute 299 from 09:15 = 14:14).
        start_min = 282
        self._run_regime(n, start=start_min)
        pb_min = start_min + 1 + n  # 14:13
        pb = candle(self.det._ema15 + 0.5, 24100.0, open_=self.det._ema9 + 1.0,
                    low=self.det._ema15 - 1.0, minute=pb_min)
        self.det.update(pb, avg_volume=100000, levels=[])
        res_1414 = candle(self.det._ema9 + 6.0, 24100.0, open_=self.det._ema15, volume=150000, minute=pb_min + 1)
        self.assertEqual(res_1414.timestamp.strftime("%H:%M"), "14:14")
        self.assertIsNotNone(self.det.update(res_1414, avg_volume=100000, levels=[]))

        # New session where resumption hits 14:15 IST -> blocked.
        det2 = TrendContinuationDetector(calibration_policy=DEFAULT_DETECTOR_CALIBRATION_POLICY)
        base = datetime(2026, 7, 8, 9, 15)
        det2.update(OHLCVCandle(timestamp=base + timedelta(minutes=283), open=24109.5, high=24110.0, low=24109.0, close=24109.5, volume=100000, vwap=24100.0), avg_volume=100000, levels=[])
        for i in range(n):
            cpx = 24110.0 + i * 0.5
            det2.update(OHLCVCandle(timestamp=base + timedelta(minutes=284 + i), open=cpx, high=cpx + 0.5, low=cpx - 0.5, close=cpx, volume=100000, vwap=24100.0), avg_volume=100000, levels=[])
        pb2 = OHLCVCandle(timestamp=base + timedelta(minutes=284 + n), open=det2._ema9 + 1.0, high=det2._ema9 + 2.0, low=det2._ema15 - 1.0, close=det2._ema15 + 0.5, volume=100000, vwap=24100.0)
        det2.update(pb2, avg_volume=100000, levels=[])
        res_1415 = OHLCVCandle(timestamp=base + timedelta(minutes=285 + n), open=det2._ema15, high=det2._ema9 + 7.0, low=det2._ema15 - 0.5, close=det2._ema9 + 6.0, volume=150000, vwap=24100.0)
        self.assertEqual(res_1415.timestamp.strftime("%H:%M"), "14:15")
        self.assertIsNone(det2.update(res_1415, avg_volume=100000, levels=[]))

    def test_observe_updates_5m_session_and_ema_without_emitting(self):
        n = settings.continuation_regime_min_candles
        self._run_regime(n)
        pb = candle(self.det._ema15 + 0.5, 24100.0, open_=self.det._ema9 + 1.0,
                    low=self.det._ema15 - 1.0, minute=n + 1)
        self.det.update(pb, avg_volume=100000, levels=[])
        res = candle(self.det._ema9 + 6.0, 24100.0, open_=self.det._ema15, volume=150000, minute=n + 2)
        self.assertIsNotNone(self.det.update(res, avg_volume=100000, levels=[]))

        # Suppressed bear bars via observe() flip 1m EMA9 < EMA15 and advance 5m EMAs without emitting.
        self.det.observe(candle(24040.0, 24100.0, minute=n + 3))
        self.det.observe(candle(24030.0, 24100.0, minute=n + 4))
        self.assertLess(self.det._ema9, self.det._ema15)
        self.assertIsNotNone(self.det._ema9_5m)

    def test_gate4_blocks_when_fewer_than_two_completed_5m_bars(self):
        settings.apply_profile(dataclasses.replace(
            NON_EXPIRY_CONFIG,
            continuation_regime_min_candles=3,
            continuation_min_session_efficiency=0.0,
            continuation_min_chop_er=0.0,
        ))
        # m=0..2 (09:15..09:17) -> 0 completed 5m bars (_ema9_5m is None).
        for m, px in [(0, 24100.0), (1, 24102.0), (2, 24104.0)]:
            self.det.update(candle(px, 24090.0, minute=m), avg_volume=100000, levels=[])
        # m=3 pullback (still 0 completed 5m bars), m=3..4 wait: put pb at m=2 after min=2?
        # Arm at m=3 (09:18): still before 09:19 first 5m close.
        self.det.update(candle(24106.0, 24090.0, minute=3), avg_volume=100000, levels=[])
        pb0 = candle(self.det._ema15 + 0.1, 24090.0, open_=self.det._ema9 + 0.2,
                     low=self.det._ema15 - 0.5, minute=4)  # 09:19 closes 1st 5m bar (ema9_5m == ema15_5m)
        self.det.update(pb0, avg_volume=100000, levels=[])
        self.assertEqual(self.det._ema9_5m, self.det._ema15_5m)
        res_1bar = candle(self.det._ema9 + 4.0, 24090.0, open_=self.det._ema15, volume=150000, minute=5)
        # Only 1 completed 5m bar -> _ema9_5m == _ema15_5m -> blocked, armed preserved.
        self.assertIsNone(self.det.update(res_1bar, avg_volume=100000, levels=[]))
        self.assertTrue(self.det.state.armed)
        self.assertFalse(self.det.state.in_pullback)

        # Non-datetime / pre-5m-close guard (_ema9_5m is None) explicitly blocks Gate 4.
        det_zero = TrendContinuationDetector(calibration_policy=DEFAULT_DETECTOR_CALIBRATION_POLICY)
        det_zero.update(candle(24100.0, 24090.0, minute=0), avg_volume=100000, levels=[])
        det_zero._session_open = 24090.0
        det_zero._session_high = 24120.0
        det_zero._session_low = 24090.0
        det_zero._recent_closes = [24090.0, 24105.0, 24115.0]
        self.assertIsNone(det_zero._ema9_5m)
        self.assertIsNone(
            det_zero._passes_entry_gates(
                candle(24115.0, 24090.0, minute=3),
                Direction.BULLISH,
                ts_ist=None,
                window=30,
            )
        )

        # Continue first detector past 2nd 5m close (m=9 = 09:24) above bar-1 close -> passes.
        for px, mm in [(24120.0, 6), (24125.0, 7), (24130.0, 8), (24135.0, 9)]:
            self.det.update(candle(px, 24090.0, minute=mm), avg_volume=100000, levels=[])
        self.assertGreater(self.det._ema9_5m, self.det._ema15_5m)
        pb2 = candle(self.det._ema15 + 0.1, 24090.0, open_=self.det._ema9 + 0.2,
                     low=self.det._ema15 - 0.5, minute=10)
        self.det.update(pb2, avg_volume=100000, levels=[])
        res_2bars = candle(self.det._ema9 + 4.0, 24090.0, open_=self.det._ema15, volume=150000, minute=11)
        self.assertIsNotNone(self.det.update(res_2bars, avg_volume=100000, levels=[]))

    def test_zero_range_flat_chop_buffer_cap_and_gate_toggles(self):
        # Zero session range and zero chop path return 0.0 safely and buffer caps at 120.
        self.assertEqual(self.det._session_efficiency(24100.0), 0.0)
        self.assertEqual(self.det._chop_efficiency_ratio(30), 0.0)
        flat = OHLCVCandle(
            timestamp=datetime(2026, 7, 7, 9, 15),
            open=24100.0, high=24100.0, low=24100.0, close=24100.0,
            volume=100000, vwap=24090.0,
        )
        self.det.update(flat, avg_volume=100000, levels=[])
        self.assertEqual(self.det._session_efficiency(24100.0), 0.0)
        for m in range(1, 130):
            self.det.update(candle(24100.0, 24090.0, minute=m), avg_volume=100000, levels=[])
        self.assertEqual(self.det._chop_efficiency_ratio(30), 0.0)
        self.assertEqual(len(self.det._recent_closes), 120)

        # Disabled 5m toggle emits repeatedly on same leg with no leg-lock telemetry.
        det2 = TrendContinuationDetector(calibration_policy=DEFAULT_DETECTOR_CALIBRATION_POLICY)
        settings.apply_profile(dataclasses.replace(
            NON_EXPIRY_CONFIG,
            continuation_regime_min_candles=3,
            continuation_min_session_efficiency=0.0,
            continuation_min_chop_er=0.0,
            continuation_require_5m_ema_alignment=False,
        ))
        _feed_regime(det2, 3, close=24110.0, vwap=24100.0, step=1.0)
        det2.update(candle(det2._ema15 + 0.1, 24100.0, open_=det2._ema9 + 0.2,
                           low=det2._ema15 - 0.5, minute=4), avg_volume=100000, levels=[])
        sig1 = det2.update(candle(det2._ema9 + 4.0, 24100.0, open_=det2._ema15,
                                  volume=150000, minute=5), avg_volume=100000, levels=[])
        self.assertIsNotNone(sig1)
        self.assertNotIn("one_trade_per_leg", sig1.market_context)

        _feed_regime(det2, 3, close=sig1.trigger_price + 1.0, vwap=24100.0, start=6, seed=False, step=1.0)
        det2.update(candle(det2._ema15 + 0.1, 24100.0, open_=det2._ema9 + 0.2,
                           low=det2._ema15 - 0.5, minute=9), avg_volume=100000, levels=[])
        sig2 = det2.update(candle(det2._ema9 + 4.0, 24100.0, open_=det2._ema15,
                                  volume=150000, minute=10), avg_volume=100000, levels=[])
        self.assertIsNotNone(sig2)
        self.assertNotIn("one_trade_per_leg", sig2.market_context)

