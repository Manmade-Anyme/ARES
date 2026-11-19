import unittest
from unittest.mock import patch
from models import OHLCVCandle, Direction
from datetime import datetime, timedelta
from detectors.oi_wall import OIWallDetector
from ml_signal.calibration_policy import DEFAULT_DETECTOR_CALIBRATION_POLICY

class TestOIWallDetector(unittest.TestCase):
    def setUp(self):
        self.detector = OIWallDetector(calibration_policy=DEFAULT_DETECTOR_CALIBRATION_POLICY)

    @patch('detectors.oi_wall.settings')
    def test_oi_wall_confidence_high(self, mock_settings):
        mock_settings.oi_wall_min_oi = 4000000
        mock_settings.oi_wall_min_oi_change_pct = 5.0
        mock_settings.oi_wall_approach_distance = 80.0
        mock_settings.oi_wall_test_distance = 20.0
        mock_settings.oi_wall_conviction_multiplier = 1.5
        mock_settings.oi_wall_wick_min_range_pts = 2.0
        mock_settings.structural_target_min_distance_pts = 20.0
        mock_settings.oi_wall_wick_rejection_ratio = 0.4
        mock_settings.strike_interval = 50
        mock_settings.entry_zone_offset_pts = 5.0

        candle = OHLCVCandle(
            timestamp=datetime.now(),
            open=24095.0,
            high=24105.0,
            low=24090.0,
            close=24092.0,
            volume=1000
        )
        wall = {
            "strike": 24100,
            "ce_oi": 6000000,
            "ce_oi_prev": 5900000,
            "ce_oi_change_pct": 2.0,
            "pe_oi": 1000000,
            "pe_oi_prev": 1000000,
            "pe_oi_change_pct": 0.0
        }

        signal = self.detector._build_signal(
            candle=candle,
            spot=24090.0,
            wall=wall,
            direction=Direction.BEARISH,
            option_type="PE",
            levels=[]
        )
        self.assertEqual(signal.confidence, "MEDIUM")
        self.assertIs(signal.market_context["uncalibrated_high_suppressed"], True)
        self.assertTrue(any("[CONFIDENCE GATE]" in reason for reason in signal.reasons))
        self.assertTrue(any("Large OI concentration" in r for r in signal.reasons))
        self.assertTrue(any("tested wall deeply" in r for r in signal.reasons))
        self.assertFalse(any("OI growth exceeds conviction threshold" in r for r in signal.reasons))

    @patch('detectors.oi_wall.settings')
    def test_oi_wall_confidence_medium(self, mock_settings):
        mock_settings.oi_wall_min_oi = 4000000
        mock_settings.oi_wall_min_oi_change_pct = 5.0
        mock_settings.oi_wall_approach_distance = 80.0
        mock_settings.oi_wall_test_distance = 20.0
        mock_settings.oi_wall_conviction_multiplier = 1.5
        mock_settings.oi_wall_wick_min_range_pts = 2.0
        mock_settings.structural_target_min_distance_pts = 20.0
        mock_settings.oi_wall_wick_rejection_ratio = 0.4
        mock_settings.strike_interval = 50
        mock_settings.entry_zone_offset_pts = 5.0

        candle = OHLCVCandle(
            timestamp=datetime.now(),
            open=24095.0,
            high=24099.0,  # Below strike 24100 -> pierced is False
            low=24094.0,
            close=24095.0,
            volume=1000
        )
        wall = {
            "strike": 24100,
            "ce_oi": 4100000,
            "ce_oi_prev": 4000000,
            "ce_oi_change_pct": 2.5,
            "pe_oi": 1000000,
            "pe_oi_prev": 1000000,
            "pe_oi_change_pct": 0.0
        }

        signal = self.detector._build_signal(
            candle=candle,
            spot=24090.0,
            wall=wall,
            direction=Direction.BEARISH,
            option_type="PE",
            levels=[]
        )
        self.assertEqual(signal.confidence, "MEDIUM")
        self.assertFalse(any("tested wall deeply" in r for r in signal.reasons))
        self.assertFalse(any("Large OI concentration" in r for r in signal.reasons))
        self.assertFalse(any("OI growth exceeds conviction threshold" in r for r in signal.reasons))

    @patch('detectors.oi_wall.settings')
    def test_oi_wall_update_ce_wall_detected(self, mock_settings):
        mock_settings.oi_wall_min_oi = 4000000
        mock_settings.oi_wall_min_oi_change_pct = 5.0
        mock_settings.oi_wall_persistence_snapshots = 3
        mock_settings.oi_wall_approach_distance = 80.0
        mock_settings.oi_wall_test_distance = 20.0

        candle = OHLCVCandle(
            timestamp=datetime.now(),
            open=24090.0,
            high=24095.0,
            low=24080.0,
            close=24085.0,
            volume=1000,
        )
        full_chain = [
            {
                "strike": 24100,
                "ce_oi": 5000000,
                "ce_oi_prev": 4500000,
                "ce_oi_change_pct": 11.1,
                "pe_oi": 100000,
                "pe_oi_prev": 100000,
                "pe_oi_change_pct": 0.0,
            },
            {
                "strike": 24150,
                "ce_oi": 6000000,
                "ce_oi_prev": 5000000,
                "ce_oi_change_pct": 20.0,
                "pe_oi": 100000,
                "pe_oi_prev": 100000,
                "pe_oi_change_pct": 0.0,
            },
        ]

        bias = self.detector.update(spot=24080.0, full_chain=full_chain, candle=candle, levels=[])
        self.assertIsNotNone(bias)
        self.assertEqual(bias.wall_strike, 24100.0)
        self.assertEqual(bias.wall_option_type, "CE")
        self.assertEqual(bias.direction, Direction.BEARISH)
        self.assertEqual(bias.trade_option_type, "PE")
        self.assertEqual(bias.wall_oi, 5000000)
        self.assertEqual(bias.persistence_snapshots, 1)
        self.assertEqual(bias.state, "TRACKING")

    @patch('detectors.oi_wall.settings')
    def test_oi_wall_update_pe_wall_detected(self, mock_settings):
        mock_settings.oi_wall_min_oi = 4000000
        mock_settings.oi_wall_min_oi_change_pct = 5.0
        mock_settings.oi_wall_persistence_snapshots = 3
        mock_settings.oi_wall_approach_distance = 80.0
        mock_settings.oi_wall_test_distance = 20.0

        candle = OHLCVCandle(
            timestamp=datetime.now(),
            open=24020.0,
            high=24025.0,
            low=24010.0,
            close=24015.0,
            volume=1000,
        )
        full_chain = [
            {
                "strike": 24000,
                "ce_oi": 100000,
                "ce_oi_prev": 100000,
                "ce_oi_change_pct": 0.0,
                "pe_oi": 5000000,
                "pe_oi_prev": 4500000,
                "pe_oi_change_pct": 11.1,
            }
        ]

        bias = self.detector.update(spot=24020.0, full_chain=full_chain, candle=candle, levels=[])
        self.assertIsNotNone(bias)
        self.assertEqual(bias.wall_strike, 24000.0)
        self.assertEqual(bias.wall_option_type, "PE")
        self.assertEqual(bias.direction, Direction.BULLISH)
        self.assertEqual(bias.trade_option_type, "CE")
        self.assertEqual(bias.wall_oi, 5000000)
        self.assertEqual(bias.persistence_snapshots, 1)
        self.assertEqual(bias.state, "TRACKING")

    @patch('detectors.oi_wall.settings')
    def test_oi_wall_update_persistence_increments_to_persistent(self, mock_settings):
        mock_settings.oi_wall_min_oi = 4000000
        mock_settings.oi_wall_min_oi_change_pct = 5.0
        mock_settings.oi_wall_persistence_snapshots = 3
        mock_settings.oi_wall_approach_distance = 80.0
        mock_settings.oi_wall_test_distance = 20.0

        full_chain = [
            {
                "strike": 24100,
                "ce_oi": 5000000,
                "ce_oi_prev": 4500000,
                "ce_oi_change_pct": 11.1,
                "pe_oi": 100000,
                "pe_oi_prev": 100000,
                "pe_oi_change_pct": 0.0,
            }
        ]
        candle1 = OHLCVCandle(timestamp=datetime.now(), open=24075.0, high=24080.0, low=24070.0, close=24075.0, volume=1000)
        candle2 = OHLCVCandle(timestamp=datetime.now(), open=24075.0, high=24082.0, low=24072.0, close=24078.0, volume=1000)
        candle3 = OHLCVCandle(timestamp=datetime.now(), open=24078.0, high=24085.0, low=24074.0, close=24080.0, volume=1000)

        bias1 = self.detector.update(spot=24075.0, full_chain=full_chain, candle=candle1, levels=[])
        self.assertEqual(bias1.persistence_snapshots, 1)
        self.assertEqual(bias1.state, "TRACKING")

        bias2 = self.detector.update(spot=24078.0, full_chain=full_chain, candle=candle2, levels=[])
        self.assertEqual(bias2.persistence_snapshots, 2)
        self.assertEqual(bias2.state, "TRACKING")

        bias3 = self.detector.update(spot=24080.0, full_chain=full_chain, candle=candle3, levels=[])
        self.assertEqual(bias3.persistence_snapshots, 3)
        self.assertEqual(bias3.state, "PERSISTENT")

    @patch('detectors.oi_wall.settings')
    def test_oi_wall_update_wall_identity_change_resets_persistence(self, mock_settings):
        mock_settings.oi_wall_min_oi = 4000000
        mock_settings.oi_wall_min_oi_change_pct = 5.0
        mock_settings.oi_wall_persistence_snapshots = 3
        mock_settings.oi_wall_approach_distance = 80.0
        mock_settings.oi_wall_test_distance = 20.0

        chain1 = [
            {"strike": 24100, "ce_oi": 5000000, "ce_oi_prev": 4500000, "ce_oi_change_pct": 11.1, "pe_oi": 100000, "pe_oi_prev": 100000, "pe_oi_change_pct": 0.0}
        ]
        chain2 = [
            {"strike": 24150, "ce_oi": 7000000, "ce_oi_prev": 6000000, "ce_oi_change_pct": 16.6, "pe_oi": 100000, "pe_oi_prev": 100000, "pe_oi_change_pct": 0.0}
        ]
        candle = OHLCVCandle(timestamp=datetime.now(), open=24075.0, high=24080.0, low=24070.0, close=24075.0, volume=1000)

        bias1 = self.detector.update(spot=24075.0, full_chain=chain1, candle=candle, levels=[])
        self.assertEqual(bias1.wall_strike, 24100.0)
        self.assertEqual(bias1.persistence_snapshots, 1)

        bias2 = self.detector.update(spot=24075.0, full_chain=chain1, candle=candle, levels=[])
        self.assertEqual(bias2.persistence_snapshots, 2)

        # Shift to 24150 wall
        bias3 = self.detector.update(spot=24075.0, full_chain=chain2, candle=candle, levels=[])
        self.assertEqual(bias3.wall_strike, 24150.0)
        self.assertEqual(bias3.persistence_snapshots, 1)
        self.assertEqual(bias3.state, "TRACKING")

    @patch('detectors.oi_wall.settings')
    def test_oi_wall_update_no_qualifying_wall_returns_none(self, mock_settings):
        mock_settings.oi_wall_min_oi = 4000000
        mock_settings.oi_wall_min_oi_change_pct = 5.0
        mock_settings.oi_wall_persistence_snapshots = 3
        mock_settings.oi_wall_approach_distance = 80.0
        mock_settings.oi_wall_test_distance = 20.0

        candle = OHLCVCandle(timestamp=datetime.now(), open=24075.0, high=24080.0, low=24070.0, close=24075.0, volume=1000)

        # Empty chain
        self.assertIsNone(self.detector.update(spot=24075.0, full_chain=[], candle=candle, levels=[]))
        self.assertEqual(
            self.detector.last_no_wall_reason,
            "OI chain unavailable; wall status unverified",
        )

        # Chain with OI below threshold
        chain_low_oi = [
            {"strike": 24100, "ce_oi": 2000000, "ce_oi_prev": 1900000, "ce_oi_change_pct": 10.0, "pe_oi": 100000, "pe_oi_prev": 100000, "pe_oi_change_pct": 0.0}
        ]
        self.assertIsNone(self.detector.update(spot=24075.0, full_chain=chain_low_oi, candle=candle, levels=[]))
        self.assertEqual(self.detector.last_no_wall_reason, "No qualifying wall in latest OI snapshot")

        # Chain whose wall is unwinding (untracked wall does not arm)
        chain_low_change = [
            {"strike": 24100, "ce_oi": 5000000, "ce_oi_prev": 5100000, "ce_oi_change_pct": -1.0, "pe_oi": 100000, "pe_oi_prev": 100000, "pe_oi_change_pct": 0.0}
        ]
        self.assertIsNone(self.detector.update(spot=24075.0, full_chain=chain_low_change, candle=candle, levels=[]))
        self.assertEqual(self.detector.last_no_wall_reason, "No qualifying wall in latest OI snapshot")

    @patch('detectors.oi_wall.settings')
    def test_new_wall_sub_ladder_growth_does_not_arm(self, mock_settings):
        """TASK-20261119: Flat or sub-ladder OI (< 1.0%) does not arm to prevent stale wall noise."""
        mock_settings.oi_wall_min_oi = 4000000
        mock_settings.oi_wall_min_oi_change_pct = 5.0
        mock_settings.oi_wall_arm_min_oi_change_pct = 1.0
        mock_settings.oi_wall_persistence_snapshots = 3
        mock_settings.oi_wall_approach_distance = 80.0
        mock_settings.oi_wall_test_distance = 20.0

        candle = OHLCVCandle(timestamp=datetime.now(), open=24075.0, high=24080.0, low=24070.0, close=24075.0, volume=1000)
        chain_flat = [
            {"strike": 24100, "ce_oi": 5000000, "ce_oi_prev": 5000000, "ce_oi_change_pct": 0.0, "pe_oi": 100000, "pe_oi_prev": 100000, "pe_oi_change_pct": 0.0}
        ]
        self.assertIsNone(self.detector.update(spot=24075.0, full_chain=chain_flat, candle=candle, levels=[]))

        chain_sub = [
            {"strike": 24100, "ce_oi": 5000000, "ce_oi_prev": 4980000, "ce_oi_change_pct": 0.4, "pe_oi": 100000, "pe_oi_prev": 100000, "pe_oi_change_pct": 0.0}
        ]
        self.assertIsNone(self.detector.update(spot=24075.0, full_chain=chain_sub, candle=candle, levels=[]))

    @patch('detectors.oi_wall.settings')
    def test_new_wall_arms_when_arm_threshold_set_to_zero(self, mock_settings):
        """When explicitly configured to 0.0%, flat OI arms as a fallback."""
        mock_settings.oi_wall_min_oi = 4000000
        mock_settings.oi_wall_min_oi_change_pct = 5.0
        mock_settings.oi_wall_arm_min_oi_change_pct = 0.0
        mock_settings.oi_wall_persistence_snapshots = 3
        mock_settings.oi_wall_approach_distance = 80.0
        mock_settings.oi_wall_test_distance = 20.0

        candle = OHLCVCandle(timestamp=datetime.now(), open=24075.0, high=24080.0, low=24070.0, close=24075.0, volume=1000)
        chain = [
            {"strike": 24100, "ce_oi": 5000000, "ce_oi_prev": 5000000, "ce_oi_change_pct": 0.0, "pe_oi": 100000, "pe_oi_prev": 100000, "pe_oi_change_pct": 0.0}
        ]
        bias = self.detector.update(spot=24075.0, full_chain=chain, candle=candle, levels=[])
        self.assertIsNotNone(bias)
        self.assertEqual(bias.wall_key, "CE:24100")

    @patch('detectors.oi_wall.settings')
    def test_new_wall_arms_with_mild_growth(self, mock_settings):
        """Active growth >= 1.0% arms without requiring 5.0%."""
        mock_settings.oi_wall_min_oi = 4000000
        mock_settings.oi_wall_min_oi_change_pct = 5.0
        mock_settings.oi_wall_arm_min_oi_change_pct = 1.0
        mock_settings.oi_wall_persistence_snapshots = 3
        mock_settings.oi_wall_approach_distance = 80.0
        mock_settings.oi_wall_test_distance = 20.0

        candle = OHLCVCandle(timestamp=datetime.now(), open=24075.0, high=24080.0, low=24070.0, close=24075.0, volume=1000)
        chain = [
            {"strike": 24100, "ce_oi": 5000000, "ce_oi_prev": 4900000, "ce_oi_change_pct": 2.0, "pe_oi": 100000, "pe_oi_prev": 100000, "pe_oi_change_pct": 0.0}
        ]

        bias = self.detector.update(spot=24075.0, full_chain=chain, candle=candle, levels=[])
        self.assertIsNotNone(bias)
        self.assertEqual(bias.wall_key, "CE:24100")

    @patch('detectors.oi_wall.settings')
    def test_widened_proximity_window_retains_active_wall(self, mock_settings):
        """TASK-20261119: Proximity window (65.0 pts) retains active tracked wall during favorable 50 pt excursion."""
        mock_settings.oi_wall_min_oi = 4000000
        mock_settings.oi_wall_min_oi_change_pct = 5.0
        mock_settings.oi_wall_arm_min_oi_change_pct = 1.0
        mock_settings.oi_wall_proximity_window_pts = 65.0
        mock_settings.oi_wall_persistence_snapshots = 3
        mock_settings.oi_wall_approach_distance = 80.0
        mock_settings.oi_wall_test_distance = 20.0

        # Step 1: Arm CE:24100 at spot 24085 (distance 16, interaction happens with red rejection candle)
        c0 = OHLCVCandle(timestamp=datetime.now(), open=24086.0, high=24088.0, low=24075.0, close=24084.0, volume=1000)
        chain_arm = [
            {"strike": 24100, "ce_oi": 5000000, "ce_oi_change_pct": 2.5, "pe_oi": 100000, "pe_oi_change_pct": 0.0}
        ]
        bias0 = self.detector.update(spot=24084.0, full_chain=chain_arm, candle=c0, levels=[])
        self.assertIsNotNone(bias0)
        self.assertEqual(bias0.wall_key, "CE:24100")
        self.assertTrue(self.detector.has_interacted)

        # Step 2: Spot excursions downwards to 24045 (distance 55 pts from 24100).
        # A PE wall at 24020 also qualifies (distance 25 pts from spot).
        # Under old 40 pt window, CE:24100 would be evicted (55 > 40).
        # Under new 65 pt window, CE:24100 is retained (55 <= 65).
        c1 = OHLCVCandle(timestamp=datetime.now() + timedelta(minutes=1), open=24050.0, high=24055.0, low=24040.0, close=24045.0, volume=1000)
        chain_both = [
            {"strike": 24100, "ce_oi": 5000000, "ce_oi_change_pct": 0.5, "pe_oi": 100000, "pe_oi_change_pct": 0.0},
            {"strike": 24020, "ce_oi": 100000, "ce_oi_change_pct": 0.0, "pe_oi": 4500000, "pe_oi_change_pct": 2.0},
        ]
        bias1 = self.detector.update(spot=24045.0, full_chain=chain_both, candle=c1, levels=[])
        self.assertIsNotNone(bias1)
        self.assertEqual(bias1.wall_key, "CE:24100", "Active wall must be retained when within widened 65 pt window")

    @patch('detectors.oi_wall.settings')
    def test_new_wall_below_floor_does_not_arm_even_with_high_growth(self, mock_settings):
        mock_settings.oi_wall_min_oi = 4000000
        mock_settings.oi_wall_min_oi_change_pct = 5.0
        mock_settings.oi_wall_persistence_snapshots = 3
        mock_settings.oi_wall_approach_distance = 80.0
        mock_settings.oi_wall_test_distance = 20.0

        candle = OHLCVCandle(timestamp=datetime.now(), open=24075.0, high=24080.0, low=24070.0, close=24075.0, volume=1000)
        chain = [
            {"strike": 24100, "ce_oi": 3900000, "ce_oi_prev": 3500000, "ce_oi_change_pct": 11.4, "pe_oi": 100000, "pe_oi_prev": 100000, "pe_oi_change_pct": 0.0}
        ]

        self.assertIsNone(self.detector.update(spot=24075.0, full_chain=chain, candle=candle, levels=[]))

    @patch('detectors.oi_wall.settings')
    def test_tracked_wall_survives_unwinding_above_floor(self, mock_settings):
        """Hysteresis keeps a live watch even when OI mildly unwinds; the floor still kills it."""
        mock_settings.oi_wall_min_oi = 4000000
        mock_settings.oi_wall_min_oi_change_pct = 5.0
        mock_settings.oi_wall_persistence_snapshots = 3
        mock_settings.oi_wall_approach_distance = 80.0
        mock_settings.oi_wall_test_distance = 20.0

        t0 = datetime(2026, 11, 16, 9, 33)
        hot = [{"strike": 24100, "ce_oi": 5000000, "ce_oi_change_pct": 8.0,
                "pe_oi": 100000, "pe_oi_change_pct": 0.0}]
        cooling = [{"strike": 24100, "ce_oi": 5400000, "ce_oi_change_pct": -2.0,
                    "pe_oi": 100000, "pe_oi_change_pct": 0.0}]
        c0 = OHLCVCandle(timestamp=t0, open=24070.0, high=24099.0, low=24060.0, close=24075.0, volume=1000)
        c1 = OHLCVCandle(timestamp=t0 + timedelta(minutes=1), open=24072.0, high=24098.0, low=24068.0, close=24074.0, volume=1000)

        self.assertIsNotNone(self.detector.update(spot=24075.0, full_chain=hot, candle=c0, levels=[]))
        bias = self.detector.update(spot=24075.0, full_chain=cooling, candle=c1, levels=[])

        self.assertIsNotNone(bias)
        self.assertEqual(bias.wall_key, "CE:24100")
        self.assertEqual(bias.persistence_snapshots, 2)

    @patch('detectors.oi_wall.settings')
    def test_tracked_wall_persists_when_growth_cools(self, mock_settings):
        mock_settings.oi_wall_min_oi = 4000000
        mock_settings.oi_wall_min_oi_change_pct = 5.0
        mock_settings.oi_wall_persistence_snapshots = 3
        mock_settings.oi_wall_approach_distance = 80.0
        mock_settings.oi_wall_test_distance = 20.0
        mock_settings.oi_wall_conviction_multiplier = 1.5

        t0 = datetime(2026, 11, 16, 9, 33)
        hot = [{"strike": 24100, "ce_oi": 5000000, "ce_oi_change_pct": 8.0,
                "pe_oi": 100000, "pe_oi_change_pct": 0.0}]
        cooled = [{"strike": 24100, "ce_oi": 5400000, "ce_oi_change_pct": 2.0,
                   "pe_oi": 100000, "pe_oi_change_pct": 0.0}]
        c0 = OHLCVCandle(timestamp=t0, open=24070.0, high=24099.0, low=24060.0, close=24075.0, volume=1000)
        c1 = OHLCVCandle(timestamp=t0 + timedelta(minutes=1), open=24072.0, high=24098.0, low=24068.0, close=24074.0, volume=1000)

        self.assertIsNotNone(self.detector.update(spot=24075.0, full_chain=hot, candle=c0, levels=[]))
        bias = self.detector.update(spot=24075.0, full_chain=cooled, candle=c1, levels=[])

        self.assertIsNotNone(bias)
        self.assertEqual(bias.wall_key, "CE:24100")
        self.assertEqual(bias.persistence_snapshots, 2)
        self.assertTrue(any("growth cooled" in r for r in bias.reasons))
        self.assertIsNone(self.detector.last_no_wall_reason)

    @patch('detectors.oi_wall.settings')
    def test_tracked_wall_below_oi_floor_reports_reason(self, mock_settings):
        mock_settings.oi_wall_min_oi = 4000000
        mock_settings.oi_wall_min_oi_change_pct = 5.0
        mock_settings.oi_wall_persistence_snapshots = 3
        mock_settings.oi_wall_approach_distance = 80.0
        mock_settings.oi_wall_test_distance = 20.0
        mock_settings.oi_wall_conviction_multiplier = 1.5

        t0 = datetime(2026, 11, 16, 9, 33)
        hot = [{"strike": 24100, "ce_oi": 5000000, "ce_oi_change_pct": 8.0,
                "pe_oi": 100000, "pe_oi_change_pct": 0.0}]
        collapsed = [{"strike": 24100, "ce_oi": 3900000, "ce_oi_change_pct": 1.0,
                      "pe_oi": 100000, "pe_oi_change_pct": 0.0}]
        c0 = OHLCVCandle(timestamp=t0, open=24070.0, high=24099.0, low=24060.0, close=24075.0, volume=1000)
        c1 = OHLCVCandle(timestamp=t0 + timedelta(minutes=1), open=24072.0, high=24098.0, low=24068.0, close=24074.0, volume=1000)

        self.assertIsNotNone(self.detector.update(spot=24075.0, full_chain=hot, candle=c0, levels=[]))
        self.assertIsNone(self.detector.update(spot=24075.0, full_chain=collapsed, candle=c1, levels=[]))
        self.assertEqual(
            self.detector.last_no_wall_reason,
            "OI at or below configured floor (39.0L <= 40.0L)",
        )

    @patch('detectors.oi_wall.settings')
    def test_tracked_wall_missing_from_chain_reports_reason(self, mock_settings):
        mock_settings.oi_wall_min_oi = 4000000
        mock_settings.oi_wall_min_oi_change_pct = 5.0
        mock_settings.oi_wall_persistence_snapshots = 3
        mock_settings.oi_wall_approach_distance = 80.0
        mock_settings.oi_wall_test_distance = 20.0
        mock_settings.oi_wall_conviction_multiplier = 1.5

        t0 = datetime(2026, 11, 16, 9, 33)
        chain = [{"strike": 24100, "ce_oi": 5000000, "ce_oi_change_pct": 8.0,
                  "pe_oi": 100000, "pe_oi_change_pct": 0.0}]
        c0 = OHLCVCandle(timestamp=t0, open=24070.0, high=24099.0, low=24060.0, close=24075.0, volume=1000)
        c1 = OHLCVCandle(timestamp=t0 + timedelta(minutes=1), open=24072.0, high=24098.0, low=24068.0, close=24074.0, volume=1000)

        self.assertIsNotNone(self.detector.update(spot=24075.0, full_chain=chain, candle=c0, levels=[]))
        missing = [{"strike": 24200, "ce_oi": 2000000, "ce_oi_change_pct": 9.0,
                    "pe_oi": 100000, "pe_oi_change_pct": 0.0}]
        self.assertIsNone(self.detector.update(spot=24075.0, full_chain=missing, candle=c1, levels=[]))
        self.assertEqual(
            self.detector.last_no_wall_reason,
            "Tracked wall CE:24100 absent from latest chain snapshot",
        )

    @patch('detectors.oi_wall.settings')
    def test_oi_wall_update_relative_percentile(self, mock_settings):
        mock_settings.oi_wall_min_oi = 4000000
        mock_settings.oi_wall_min_oi_change_pct = 5.0
        mock_settings.oi_wall_persistence_snapshots = 3
        mock_settings.oi_wall_approach_distance = 80.0
        mock_settings.oi_wall_test_distance = 20.0

        candle = OHLCVCandle(timestamp=datetime.now(), open=24075.0, high=24080.0, low=24070.0, close=24075.0, volume=1000)
        full_chain = [
            {"strike": 24100, "ce_oi": 5000000, "ce_oi_prev": 4500000, "ce_oi_change_pct": 11.1, "pe_oi": 100000, "pe_oi_prev": 100000, "pe_oi_change_pct": 0.0},
            {"strike": 24150, "ce_oi": 3000000, "ce_oi_prev": 3000000, "ce_oi_change_pct": 0.0, "pe_oi": 100000, "pe_oi_prev": 100000, "pe_oi_change_pct": 0.0},
            {"strike": 24200, "ce_oi": 2000000, "ce_oi_prev": 2000000, "ce_oi_change_pct": 0.0, "pe_oi": 100000, "pe_oi_prev": 100000, "pe_oi_change_pct": 0.0},
            {"strike": 24250, "ce_oi": 10000000, "ce_oi_prev": 9000000, "ce_oi_change_pct": 11.1, "pe_oi": 100000, "pe_oi_prev": 100000, "pe_oi_change_pct": 0.0},
        ]
        # Same-side non-zero strikes: 24100 (5M), 24150 (3M), 24200 (2M), 24250 (10M). Total 4.
        # Nearest qualifying is 24100 (5M). Strikes <= 5M: 24100, 24150, 24200 -> 3/4 = 75.0%
        bias = self.detector.update(spot=24075.0, full_chain=full_chain, candle=candle, levels=[])
        self.assertEqual(bias.relative_percentile, 75.0)


if __name__ == '__main__':
    unittest.main()
