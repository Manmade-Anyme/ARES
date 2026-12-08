"""
Tests for TASK-177: TrendContinuationDetector.

State machine: regime persistence (same VWAP+PDH/PDL rule as engine Filter
E) -> armed -> pullback (toward VWAP or a structural level) -> resumption
candle -> scored signal. SL is the exact pullback extreme (TASK-175
no-buffer convention); targets reuse the shared structural target selection.
"""
import dataclasses
import unittest
from datetime import datetime, timedelta

from config import settings
from config_profiles import TuningConfig, NON_EXPIRY_CONFIG, EXPIRY_CONFIG
from models import OHLCVCandle, ResistanceLevel, SetupType, Direction
from detectors.continuation import TrendContinuationDetector
from ml_signal.calibration_policy import DEFAULT_DETECTOR_CALIBRATION_POLICY


def candle(close, vwap, open_=None, high=None, low=None, volume=100000, minute=0):
    return OHLCVCandle(
        timestamp=datetime(2026, 7, 7, 9, 15) + timedelta(minutes=minute),
        open=open_ if open_ is not None else close,
        high=high if high is not None else max(close, open_ if open_ is not None else close) + 0.5,
        low=low if low is not None else min(close, open_ if open_ is not None else close) - 0.5,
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
        """Continuation runs on expiry too, using the faster expiry-specific
        knobs (shorter regime/pullback windows, higher score bar) reserved
        since TASK-177."""
        self.assertTrue(EXPIRY_CONFIG.continuation_enabled)


class TestContinuationStateMachine(unittest.TestCase):

    def setUp(self):
        settings.apply_profile(NON_EXPIRY_CONFIG)
        self.det = TrendContinuationDetector(calibration_policy=DEFAULT_DETECTOR_CALIBRATION_POLICY)
        self.pdh, self.pdl = 24200.0, 24000.0

    def tearDown(self):
        settings.apply_profile(NON_EXPIRY_CONFIG)

    def _run_regime(self, n, close=24110.0, vwap=24100.0, start=0):
        """Feed n consecutive aligned (uptrend) candles with rising closes so EMA9 > EMA15."""
        sig = None
        for i in range(n):
            sig = self.det.update(
                candle(close + i * 0.5, vwap, minute=start + i), avg_volume=100000, levels=[],
                pdh=self.pdh, pdl=self.pdl,
            )
        return sig

    def test_noop_without_pdh_pdl(self):
        result = self.det.update(candle(24110.0, 24100.0), avg_volume=100000, levels=[])
        self.assertIsNone(result)
        self.assertIsNone(self.det.state)

    def test_arms_after_min_regime_candles(self):
        self._run_regime(settings.continuation_regime_min_candles - 1)
        self.assertFalse(self.det.state.armed)
        self._run_regime(1, start=settings.continuation_regime_min_candles - 1)
        self.assertTrue(self.det.state.armed)

    def test_opposite_regime_resets_before_arming(self):
        self._run_regime(5)
        self.assertEqual(self.det.state.regime_candles, 5)
        # Hard downtrend candle: close < vwap and close < pdh
        self.det.update(candle(23990.0, 24050.0, minute=5), avg_volume=100000, levels=[],
                         pdh=self.pdh, pdl=self.pdl)
        self.assertEqual(self.det.state.direction, Direction.BEARISH)
        self.assertEqual(self.det.state.regime_candles, 1)

    def test_full_bullish_continuation_emits_signal(self):
        n = settings.continuation_regime_min_candles
        self._run_regime(n)
        self.assertTrue(self.det.state.armed)

        # Pullback candle: close within pullback band of VWAP, low sets the extreme
        pullback = candle(24098.0, 24100.0, open_=24105.0, high=24106.0, low=24096.0, minute=n)
        result = self.det.update(pullback, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)
        self.assertIsNone(result)
        self.assertTrue(self.det.state.in_pullback)
        self.assertEqual(self.det.state.pullback_extreme, 24096.0)

        # First resumption candle only arms the confirmation gate (TASK-179:
        # a single up-close inside an ongoing pullback isn't proof the
        # decline has actually stalled) -- no signal yet.
        first = candle(24110.0, 24100.0, open_=24098.0, volume=150000, minute=n + 1)
        result = self.det.update(first, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)
        self.assertIsNone(result)
        self.assertTrue(self.det.state.resume_pending)

        # Second consecutive resumption candle confirms -> signal fires here.
        levels = [ResistanceLevel(price=24300.0, source="OI_WALL", strength=2)]
        resume = candle(24115.0, 24100.0, open_=24108.0, volume=150000, minute=n + 2)
        signal = self.det.update(resume, avg_volume=100000, levels=levels, pdh=self.pdh, pdl=self.pdl)

        self.assertIsNotNone(signal)
        self.assertEqual(signal.setup_type, SetupType.TREND_CONTINUATION)
        self.assertEqual(signal.direction, Direction.BULLISH)
        self.assertEqual(signal.option_type, "CE")
        self.assertEqual(signal.trigger_price, 24115.0)  # entry is the 2nd confirming candle's close
        self.assertEqual(signal.stop_loss, 0.0)  # SL set by engine per type (TASK-185)
        self.assertEqual(signal.market_context.get("recommended_exit_policy"), "BOOK_FULL_AT_T1_SINGLE_LOT")
        self.assertIsNone(self.det.state)  # reset after resolving

    def test_single_resumption_candle_does_not_fire(self):
        """Regression guard for the exact failure this gate fixes: a lone
        up-close candle inside a still-declining pullback (2026-07-06 13:57
        NIFTY case) must not resolve into a signal on its own."""
        n = settings.continuation_regime_min_candles
        self._run_regime(n)
        pullback = candle(24098.0, 24100.0, open_=24105.0, low=24096.0, minute=n)
        self.det.update(pullback, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)

        resume = candle(24115.0, 24100.0, open_=24098.0, volume=150000, minute=n + 1)
        signal = self.det.update(resume, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)
        self.assertIsNone(signal)
        self.assertIsNotNone(self.det.state)
        self.assertTrue(self.det.state.in_pullback)

    def test_failed_second_candle_resets_pending_not_state(self):
        """A confirming candle followed by a non-confirming one doesn't
        blow up the whole candidate -- it just clears the pending flag and
        keeps tracking the pullback, so a later genuine 2-candle confirm
        can still fire."""
        n = settings.continuation_regime_min_candles
        self._run_regime(n)
        pullback = candle(24098.0, 24100.0, open_=24105.0, low=24096.0, minute=n)
        self.det.update(pullback, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)

        first = candle(24110.0, 24100.0, open_=24098.0, volume=150000, minute=n + 1)
        self.det.update(first, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)
        self.assertTrue(self.det.state.resume_pending)

        # Fails to confirm: closes back down, below its own open.
        fails = candle(24097.0, 24100.0, open_=24109.0, low=24096.5, minute=n + 2)
        result = self.det.update(fails, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)
        self.assertIsNone(result)
        self.assertFalse(self.det.state.resume_pending)
        self.assertTrue(self.det.state.in_pullback)

        first_again = candle(24112.0, 24100.0, open_=24099.0, volume=150000, minute=n + 3)
        self.det.update(first_again, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)
        self.assertTrue(self.det.state.resume_pending)
        confirm = candle(24118.0, 24100.0, open_=24113.0, volume=150000, minute=n + 4)
        signal = self.det.update(confirm, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)
        self.assertIsNotNone(signal)

    def test_full_bearish_continuation_emits_signal(self):
        pdh, pdl = 24200.0, 23900.0
        n = settings.continuation_regime_min_candles
        for i in range(n):
            self.det.update(candle(24045.0 - i * 0.5, 24050.0, minute=i), avg_volume=100000, levels=[],
                            pdh=pdh, pdl=pdl)
        self.assertTrue(self.det.state.armed)
        self.assertEqual(self.det.state.direction, Direction.BEARISH)

        pullback = candle(24055.0, 24050.0, open_=24045.0, high=24060.0, low=24044.0, minute=n)
        result = self.det.update(pullback, avg_volume=100000, levels=[], pdh=pdh, pdl=pdl)
        self.assertIsNone(result)
        self.assertEqual(self.det.state.pullback_extreme, 24060.0)

        first = candle(24040.0, 24050.0, open_=24048.0, volume=150000, minute=n + 1)
        result = self.det.update(first, avg_volume=100000, levels=[], pdh=pdh, pdl=pdl)
        self.assertIsNone(result)
        self.assertTrue(self.det.state.resume_pending)

        levels = [ResistanceLevel(price=23800.0, source="PDL", strength=2)]
        resume = candle(24030.0, 24050.0, open_=24038.0, volume=150000, minute=n + 2)
        signal = self.det.update(resume, avg_volume=100000, levels=levels, pdh=pdh, pdl=pdl)

        self.assertIsNotNone(signal)
        self.assertEqual(signal.direction, Direction.BEARISH)
        self.assertEqual(signal.option_type, "PE")
        self.assertEqual(signal.stop_loss, 0.0)  # SL set by engine per type (TASK-185)
        self.assertEqual(signal.market_context.get("recommended_exit_policy"), "BOOK_FULL_AT_T1_SINGLE_LOT")

    def test_pullback_timeout_resets_state(self):
        n = settings.continuation_regime_min_candles
        self._run_regime(n)
        pullback = candle(24098.0, 24100.0, open_=24105.0, low=24096.0, minute=n)
        self.det.update(pullback, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)
        self.assertTrue(self.det.state.in_pullback)

        # Feed flat (tied-to-vwap, non-resuming) candles past the pullback
        # window. Close pinned exactly to vwap so neither the uptrend nor
        # downtrend regime rule fires (avoids exercising the hard-break path).
        for i in range(settings.continuation_pullback_max_candles + 1):
            flat = candle(24100.0, 24100.0, open_=24100.0, minute=n + 1 + i)
            result = self.det.update(flat, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)
            self.assertIsNone(result)
        self.assertIsNone(self.det.state)

    def test_hard_break_during_pullback_aborts(self):
        """A genuine breach of the prior day's low (not just a vwap dip)
        ends the candidate outright — the looser pullback tolerance only
        covers noise around VWAP, not a structural failure."""
        n = settings.continuation_regime_min_candles
        self._run_regime(n)
        pullback = candle(24098.0, 24100.0, open_=24105.0, low=24096.0, minute=n)
        self.det.update(pullback, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)
        self.assertTrue(self.det.state.in_pullback)

        # close (23980) < pdl (24000) -> structural breach of the BULLISH regime
        breach = candle(23980.0, 24050.0, minute=n + 1)
        result = self.det.update(breach, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)
        self.assertIsNone(result)
        self.assertIsNone(self.det.state)

    def test_vwap_dip_during_pullback_does_not_abort(self):
        """The looser armed-phase rule: dipping below VWAP (but not
        breaching PDL) is the pullback itself, not a regime break."""
        n = settings.continuation_regime_min_candles
        self._run_regime(n)
        pullback = candle(24098.0, 24100.0, open_=24105.0, low=24096.0, minute=n)
        self.det.update(pullback, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)
        self.assertTrue(self.det.state.in_pullback)

        # Still below vwap, still well above pdl (24000) -> tolerated, not a break
        deeper = candle(24095.0, 24100.0, open_=24097.0, low=24093.0, minute=n + 1)
        result = self.det.update(deeper, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)
        self.assertIsNone(result)
        self.assertIsNotNone(self.det.state)
        self.assertTrue(self.det.state.in_pullback)
        self.assertEqual(self.det.state.pullback_extreme, 24093.0)

    def test_low_score_resumption_suppressed(self):
        # dataclasses.replace + apply_profile, not direct attribute
        # assignment: Settings only overrides __getattr__, so a bare
        # `settings.x = y` creates a permanent shadow attribute on the
        # singleton that survives later apply_profile() calls in other tests.
        settings.apply_profile(dataclasses.replace(NON_EXPIRY_CONFIG, continuation_min_score=4))
        n = settings.continuation_regime_min_candles
        self._run_regime(n)
        pullback = candle(24098.0, 24100.0, open_=24105.0, low=24096.0, minute=n)
        self.det.update(pullback, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)

        first = candle(24110.0, 24100.0, open_=24098.0, volume=50000, minute=n + 1)
        self.det.update(first, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)

        # Weak volume fails "resume volume"; non-strong regime fails "strong regime" -> score 1 < 4
        # (room_to_run is now a hard gate, so pass levels=[] to isolate score suppression).
        resume = candle(24115.0, 24100.0, open_=24108.0, volume=50000, minute=n + 2)
        signal = self.det.update(resume, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)
        self.assertIsNone(signal)
        self.assertIsNone(self.det.state)  # still resets after resolving

    def test_confidence_high_when_all_conditions_met(self):
        n = settings.continuation_regime_min_candles
        # Persist the regime to 2x the arming minimum *before* pulling back,
        # so "strong regime" is satisfied without the pullback window (which
        # is capped much shorter) having to carry that weight.
        self._run_regime(2 * n)
        self.assertGreaterEqual(self.det.state.regime_candles, 2 * n)

        pullback = candle(24098.0, 24100.0, open_=24105.0, low=24096.0, minute=2 * n)
        self.det.update(pullback, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)

        first = candle(24110.0, 24100.0, open_=24098.0, volume=200000, minute=2 * n + 1)
        self.det.update(first, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)

        levels = [ResistanceLevel(price=24500.0, source="OI_WALL", strength=2)]
        resume = candle(24115.0, 24100.0, open_=24108.0, volume=200000, minute=2 * n + 2)
        signal = self.det.update(resume, avg_volume=100000, levels=levels, pdh=self.pdh, pdl=self.pdl)
        self.assertIsNotNone(signal)
        self.assertEqual(signal.confidence, "MEDIUM")
        self.assertTrue(signal.market_context["uncalibrated_high_suppressed"])
        self.assertTrue(any("[CONFIDENCE GATE]" in reason for reason in signal.reasons))

    def test_opposing_level_within_min_distance_hard_rejects_bullish(self):
        """TASK-217: opposing level < structural_target_min_distance_pts must hard-reject
        even when strong_regime + resume_volume + shallow_pullback would pass min_score."""
        n = settings.continuation_regime_min_candles
        self._run_regime(2 * n)

        pullback = candle(24098.0, 24100.0, open_=24105.0, low=24096.0, minute=2 * n)
        self.det.update(pullback, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)

        first = candle(24110.0, 24100.0, open_=24098.0, volume=200000, minute=2 * n + 1)
        self.det.update(first, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)

        # Opposing OI wall only 5 pts overhead (< 20.0 pts)
        levels = [ResistanceLevel(price=24120.0, source="OI_WALL", strength=2)]
        resume = candle(24115.0, 24100.0, open_=24108.0, volume=200000, minute=2 * n + 2)
        signal = self.det.update(resume, avg_volume=100000, levels=levels, pdh=self.pdh, pdl=self.pdl)
        self.assertIsNone(signal)
        self.assertIsNone(self.det.state)

    def test_opposing_level_within_min_distance_hard_rejects_bearish(self):
        """TASK-217: bearish continuation must hard-reject when opposing support is < 20 pts below."""
        pdh, pdl = 24200.0, 23900.0
        n = settings.continuation_regime_min_candles
        for i in range(2 * n):
            self.det.update(candle(24045.0 - i * 0.5, 24050.0, minute=i), avg_volume=100000, levels=[],
                            pdh=pdh, pdl=pdl)

        pullback = candle(24055.0, 24050.0, open_=24045.0, high=24060.0, low=24044.0, minute=2 * n)
        self.det.update(pullback, avg_volume=100000, levels=[], pdh=pdh, pdl=pdl)

        first = candle(24040.0, 24050.0, open_=24048.0, volume=200000, minute=2 * n + 1)
        self.det.update(first, avg_volume=100000, levels=[], pdh=pdh, pdl=pdl)

        levels = [ResistanceLevel(price=24015.0, source="OI_WALL", strength=2)]
        resume = candle(24030.0, 24050.0, open_=24038.0, volume=200000, minute=2 * n + 2)
        signal = self.det.update(resume, avg_volume=100000, levels=levels, pdh=pdh, pdl=pdl)
        self.assertIsNone(signal)
        self.assertIsNone(self.det.state)

    def test_opposing_level_at_min_distance_boundary_allowed(self):
        n = settings.continuation_regime_min_candles
        self._run_regime(n)

        pullback = candle(24098.0, 24100.0, open_=24105.0, low=24096.0, minute=n)
        self.det.update(pullback, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)

        first = candle(24110.0, 24100.0, open_=24098.0, volume=150000, minute=n + 1)
        self.det.update(first, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)

        levels = [ResistanceLevel(price=24115.0 + settings.structural_target_min_distance_pts, source="OI_WALL", strength=2)]
        resume = candle(24115.0, 24100.0, open_=24108.0, volume=150000, minute=n + 2)
        signal = self.det.update(resume, avg_volume=100000, levels=levels, pdh=self.pdh, pdl=self.pdl)
        self.assertIsNotNone(signal)
        self.assertEqual(signal.market_context.get("recommended_exit_policy"), "BOOK_FULL_AT_T1_SINGLE_LOT")

    def test_vwap_extension_above_max_hard_rejects_bullish(self):
        """TASK-217: block entries extended > continuation_max_vwap_extension_pts from VWAP."""
        n = settings.continuation_regime_min_candles
        self._run_regime(n, close=24180.0, vwap=24100.0)

        near_lvl = [ResistanceLevel(price=24178.0, source="SUPPORT", strength=1)]
        pullback = candle(24175.0, 24100.0, open_=24180.0, low=24173.0, minute=n)
        self.det.update(pullback, avg_volume=100000, levels=near_lvl, pdh=self.pdh, pdl=self.pdl)
        self.assertTrue(self.det.state.in_pullback)

        first = candle(24177.0, 24100.0, open_=24174.0, volume=150000, minute=n + 1)
        self.det.update(first, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)

        resume = candle(24180.0, 24100.0, open_=24176.0, volume=150000, minute=n + 2)
        signal = self.det.update(resume, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)
        self.assertIsNone(signal)
        self.assertIsNone(self.det.state)

    def test_vwap_extension_above_max_hard_rejects_bearish(self):
        """TASK-217: symmetric bearish VWAP extension > continuation_max_vwap_extension_pts guard."""
        pdh, pdl = 24200.0, 23900.0
        n = settings.continuation_regime_min_candles
        for i in range(n):
            self.det.update(candle(23960.0, 24050.0, minute=i), avg_volume=100000, levels=[],
                            pdh=pdh, pdl=pdl)

        near_lvl = [ResistanceLevel(price=23965.0, source="RESISTANCE", strength=1)]
        pullback = candle(23966.0, 24050.0, open_=23960.0, high=23970.0, low=23964.0, minute=n)
        self.det.update(pullback, avg_volume=100000, levels=near_lvl, pdh=pdh, pdl=pdl)
        self.assertTrue(self.det.state.in_pullback)

        first = candle(23962.0, 24050.0, open_=23966.0, volume=150000, minute=n + 1)
        self.det.update(first, avg_volume=100000, levels=[], pdh=pdh, pdl=pdl)

        resume = candle(23960.0, 24050.0, open_=23963.0, volume=150000, minute=n + 2)
        signal = self.det.update(resume, avg_volume=100000, levels=[], pdh=pdh, pdl=pdl)
        self.assertIsNone(signal)
        self.assertIsNone(self.det.state)

    def test_vwap_extension_at_boundary_allowed(self):
        n = settings.continuation_regime_min_candles
        self._run_regime(n, close=24150.0, vwap=24100.0)

        near_lvl = [ResistanceLevel(price=24150.0, source="SUPPORT", strength=1)]
        pullback = candle(24152.0, 24100.0, open_=24156.0, low=24148.0, minute=n)
        self.det.update(pullback, avg_volume=100000, levels=near_lvl, pdh=self.pdh, pdl=self.pdl)

        first = candle(24153.0, 24100.0, open_=24149.0, volume=150000, minute=n + 1)
        self.det.update(first, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)

        # Exactly 55.0 pts above VWAP (<= continuation_max_vwap_extension_pts)
        resume = candle(24155.0, 24100.0, open_=24152.0, volume=150000, minute=n + 2)
        signal = self.det.update(resume, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)
        self.assertIsNotNone(signal)

    def test_vwap_extension_skipped_when_vwap_non_positive(self):
        n = settings.continuation_regime_min_candles
        self._run_regime(n, close=24150.0, vwap=0.0)

        near_lvl = [ResistanceLevel(price=24150.0, source="SUPPORT", strength=1)]
        pullback = candle(24150.0, 0.0, open_=24154.0, low=24148.0, minute=n)
        self.det.update(pullback, avg_volume=100000, levels=near_lvl, pdh=self.pdh, pdl=self.pdl)

        first = candle(24152.0, 0.0, open_=24149.0, volume=150000, minute=n + 1)
        self.det.update(first, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)

        resume = candle(24155.0, 0.0, open_=24151.0, volume=150000, minute=n + 2)
        signal = self.det.update(resume, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)
        self.assertIsNotNone(signal)

    def test_oi_wall_levels_do_not_arm_pullback_away_from_vwap(self):
        """TASK-20261202b: standing OI wall levels within pullback band must not
        arm in_pullback when price is far from VWAP, nor preempt a later VWAP pullback."""
        n = settings.continuation_regime_min_candles
        for source in ("oi_wall_ce", "oi_wall_pe", "OI_WALL", "OI_WALL_CE", "OI_WALL_PE"):
            with self.subTest(direction="BULLISH", source=source):
                det = TrendContinuationDetector(calibration_policy=DEFAULT_DETECTOR_CALIBRATION_POLICY)
                for i in range(n):
                    det.update(candle(24150.0, 24100.0, minute=i), avg_volume=100000, levels=[],
                               pdh=self.pdh, pdl=self.pdl)
                self.assertTrue(det.state.armed)

                # 48 pts above VWAP (> 10 pt band) but only 2 pts from OI wall
                wall = [ResistanceLevel(price=24150.0, source=source, strength=2)]
                result = det.update(candle(24148.0, 24100.0, minute=n), avg_volume=100000, levels=wall,
                                    pdh=self.pdh, pdl=self.pdl)
                self.assertIsNone(result)
                self.assertIsNotNone(det.state)
                self.assertFalse(det.state.in_pullback)
                self.assertEqual(det.state.pullback_candles, 0)

        for source in ("oi_wall_pe", "oi_wall_ce"):
            with self.subTest(direction="BEARISH", source=source):
                pdh, pdl = 24200.0, 23900.0
                det = TrendContinuationDetector(calibration_policy=DEFAULT_DETECTOR_CALIBRATION_POLICY)
                for i in range(n):
                    det.update(candle(24000.0, 24050.0, minute=i), avg_volume=100000, levels=[],
                               pdh=pdh, pdl=pdl)
                self.assertTrue(det.state.armed)

                wall = [ResistanceLevel(price=24000.0, source=source, strength=2)]
                result = det.update(candle(24002.0, 24050.0, minute=n), avg_volume=100000, levels=wall,
                                    pdh=pdh, pdl=pdl)
                self.assertIsNone(result)
                self.assertIsNotNone(det.state)
                self.assertFalse(det.state.in_pullback)
                self.assertEqual(det.state.pullback_candles, 0)

        # Brushing a standing OI wall above EMA15 must not hijack a later EMA15 pullback
        self._run_regime(n, close=24150.0, vwap=24100.0)
        wall = [ResistanceLevel(price=24162.0, source="oi_wall_ce", strength=2)]
        self.det.update(candle(24160.0, 24100.0, minute=n), avg_volume=100000, levels=wall,
                        pdh=self.pdh, pdl=self.pdl)
        self.assertFalse(self.det.state.in_pullback)

        pullback = candle(24098.0, 24100.0, open_=24105.0, low=24096.0, minute=n + 1)
        self.det.update(pullback, avg_volume=100000, levels=wall, pdh=self.pdh, pdl=self.pdl)
        self.assertTrue(self.det.state.in_pullback)

        first = candle(24110.0, 24100.0, open_=24098.0, volume=150000, minute=n + 2)
        self.det.update(first, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)
        resume = candle(24115.0, 24100.0, open_=24108.0, volume=150000, minute=n + 3)
        signal = self.det.update(resume, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)
        self.assertIsNotNone(signal)

    def test_static_structural_levels_still_arm_pullback_away_from_vwap(self):
        """Static structural levels (PDH/PDL/SUPPORT/RESISTANCE) still arm in_pullback."""
        n = settings.continuation_regime_min_candles
        cases = [
            ("prev_day_high", 24200.0, 24196.0, 24100.0, 24200.0, 24000.0),
            ("prev_day_low", 24000.0, 24004.0, 24100.0, 24200.0, 24000.0),
            ("SUPPORT", 24150.0, 24148.0, 24100.0, 24200.0, 24000.0),
            ("RESISTANCE", 23965.0, 23966.0, 24050.0, 24200.0, 23900.0),
        ]
        for source, lvl_price, probe_close, vwap, pdh, pdl in cases:
            with self.subTest(source=source):
                det = TrendContinuationDetector(calibration_policy=DEFAULT_DETECTOR_CALIBRATION_POLICY)
                for i in range(n):
                    det.update(candle(probe_close, vwap, minute=i), avg_volume=100000, levels=[],
                               pdh=pdh, pdl=pdl)
                self.assertTrue(det.state.armed)
                self.assertGreater(abs(probe_close - vwap), settings.continuation_pullback_vwap_pts)

                lvl = [ResistanceLevel(price=lvl_price, source=source, strength=3)]
                det.update(candle(probe_close, vwap, minute=n), avg_volume=100000, levels=lvl,
                           pdh=pdh, pdl=pdl)
                self.assertTrue(det.state.in_pullback)

    def test_opposing_oi_wall_levels_still_enforce_room_to_run_gate(self):
        """Opposing oi_wall_ce / oi_wall_pe still enforce room_to_run (< 20pt) in _build_signal."""
        n = settings.continuation_regime_min_candles
        # Bullish blocked by close overhead oi_wall_ce after real VWAP pullback
        self._run_regime(2 * n, close=24150.0, vwap=24100.0)
        self.det.update(candle(24098.0, 24100.0, open_=24105.0, low=24096.0, minute=2 * n),
                        avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)
        self.assertTrue(self.det.state.in_pullback)
        self.det.update(candle(24110.0, 24100.0, open_=24098.0, volume=200000, minute=2 * n + 1),
                        avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)
        ce_wall = [ResistanceLevel(price=24125.0, source="oi_wall_ce", strength=2)]
        bull_sig = self.det.update(
            candle(24115.0, 24100.0, open_=24108.0, volume=200000, minute=2 * n + 2),
            avg_volume=100000, levels=ce_wall, pdh=self.pdh, pdl=self.pdl,
        )
        self.assertIsNone(bull_sig)
        self.assertIsNone(self.det.state)

        # Bearish blocked by close underlying oi_wall_pe after real VWAP pullback
        pdh, pdl = 24200.0, 23900.0
        bear_det = TrendContinuationDetector(calibration_policy=DEFAULT_DETECTOR_CALIBRATION_POLICY)
        for i in range(2 * n):
            bear_det.update(candle(24045.0 - i * 0.5, 24050.0, minute=i), avg_volume=100000, levels=[],
                            pdh=pdh, pdl=pdl)
        bear_det.update(candle(24052.0, 24050.0, open_=24045.0, high=24058.0, low=24044.0, minute=2 * n),
                        avg_volume=100000, levels=[], pdh=pdh, pdl=pdl)
        self.assertTrue(bear_det.state.in_pullback)
        bear_det.update(candle(24040.0, 24050.0, open_=24048.0, volume=200000, minute=2 * n + 1),
                        avg_volume=100000, levels=[], pdh=pdh, pdl=pdl)
        pe_wall = [ResistanceLevel(price=24015.0, source="oi_wall_pe", strength=2)]
        bear_sig = bear_det.update(
            candle(24030.0, 24050.0, open_=24038.0, volume=200000, minute=2 * n + 2),
            avg_volume=100000, levels=pe_wall, pdh=pdh, pdl=pdl,
        )
        self.assertIsNone(bear_sig)
        self.assertIsNone(bear_det.state)

    def test_bullish_ema15_pullback_arms_and_fires_far_above_vwap(self):
        """9/15 EMA stacked + 15 EMA touch arms pullback even +40 pts above VWAP."""
        n = settings.continuation_regime_min_candles
        self._run_regime(n, close=24140.0, vwap=24100.0)
        self.assertTrue(self.det.state.armed)
        self.assertGreater(self.det._ema9, self.det._ema15)

        # Pullback touches EMA15 while remaining > 35 pts above VWAP
        pb = candle(24143.0, 24100.0, open_=24146.0, high=24147.0, low=self.det._ema15 - 1.0, minute=n)
        self.det.update(pb, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)
        self.assertTrue(self.det.state.in_pullback)

        r1 = candle(24148.0, 24100.0, open_=24143.0, volume=150000, minute=n + 1)
        self.assertIsNone(self.det.update(r1, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl))
        r2 = candle(24152.0, 24100.0, open_=24148.0, volume=150000, minute=n + 2)
        sig = self.det.update(r2, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)
        self.assertIsNotNone(sig)
        self.assertEqual(sig.direction, Direction.BULLISH)

    def test_bearish_ema15_pullback_arms_and_fires_far_below_vwap(self):
        """Bearish 9/15 EMA stacked + 15 EMA touch arms pullback far below VWAP."""
        pdh, pdl = 24200.0, 23900.0
        n = settings.continuation_regime_min_candles
        for i in range(n):
            self.det.update(candle(24010.0 - i * 0.5, 24040.0, minute=i), avg_volume=100000, levels=[], pdh=pdh, pdl=pdl)
        self.assertTrue(self.det.state.armed)
        self.assertLess(self.det._ema9, self.det._ema15)

        pb = candle(24006.0, 24040.0, open_=24002.0, high=self.det._ema15 + 1.0, low=24001.0, minute=n)
        self.det.update(pb, avg_volume=100000, levels=[], pdh=pdh, pdl=pdl)
        self.assertTrue(self.det.state.in_pullback)

        r1 = candle(24000.0, 24040.0, open_=24006.0, volume=150000, minute=n + 1)
        self.assertIsNone(self.det.update(r1, avg_volume=100000, levels=[], pdh=pdh, pdl=pdl))
        r2 = candle(23996.0, 24040.0, open_=24000.0, volume=150000, minute=n + 2)
        sig = self.det.update(r2, avg_volume=100000, levels=[], pdh=pdh, pdl=pdl)
        self.assertIsNotNone(sig)
        self.assertEqual(sig.direction, Direction.BEARISH)

    def test_shallow_ema9_scratch_does_not_arm_pullback(self):
        """Dipping to EMA9 without touching EMA15 must not arm pullback."""
        n = settings.continuation_regime_min_candles
        self._run_regime(n, close=24140.0, vwap=24100.0)
        mid = (self.det._ema9 + self.det._ema15) / 2.0
        scratch = candle(self.det._ema9 + 0.5, 24100.0, open_=24148.0, high=24149.0, low=mid, minute=n)
        self.det.update(scratch, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)
        self.assertFalse(self.det.state.in_pullback)

    def test_unstacked_emas_do_not_arm_pullback_on_ema15_touch(self):
        """Even if candle touches EMA15, unstacked EMAs (ema9 <= ema15 in uptrend) do not arm."""
        n = settings.continuation_regime_min_candles
        self._run_regime(n, close=24140.0, vwap=24100.0)
        self.det._ema9 = self.det._ema15 - 1.0  # force unstacked
        touch = candle(self.det._ema15 + 1.0, 24100.0, open_=24142.0, low=self.det._ema15 - 0.5, minute=n)
        self.det.update(touch, avg_volume=100000, levels=[], pdh=self.pdh, pdl=self.pdl)
        self.assertFalse(self.det.state.in_pullback)

    def test_session_date_change_resets_emas_and_state(self):
        """New session date resets _ema9, _ema15, and state."""
        n = settings.continuation_regime_min_candles
        self._run_regime(n, close=24140.0, vwap=24100.0)
        self.assertIsNotNone(self.det._ema9)
        next_day = datetime(2026, 9, 6, 9, 15)
        c_next = OHLCVCandle(timestamp=next_day, open=24200.0, high=24205.0, low=24198.0, close=24202.0, volume=1000, vwap=24190.0)
        self.det.update(c_next, avg_volume=100000, levels=[], pdh=24250.0, pdl=24100.0)
        self.assertEqual(self.det._ema9, 24202.0)
        self.assertEqual(self.det._ema15, 24202.0)
        self.assertEqual(self.det.state.regime_candles, 1)
