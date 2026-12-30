import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from config import settings
from models import OHLCVCandle, Direction, OIWallBias
from detectors.oi_wall_entry import OIWallEntryFilter


class TestOIWallEntryFilter(unittest.TestCase):
    def setUp(self):
        self.filter = OIWallEntryFilter()
        self.t0 = datetime(2026, 9, 5, 9, 30, 0)

    def _make_ce_bias(self, strike=24100.0, persistence=1, state="TRACKING"):
        return OIWallBias(
            wall_key=f"CE:{int(strike)}",
            wall_strike=strike,
            wall_option_type="CE",
            direction=Direction.BEARISH,
            trade_option_type="PE",
            wall_oi=5000000,
            wall_oi_change_pct=10.0,
            relative_percentile=90.0,
            first_seen=self.t0,
            last_seen=self.t0,
            persistence_snapshots=persistence,
            persistence_duration_seconds=0.0,
            state=state,
            initial_interaction_timestamp=None,
            initial_interaction_price=None,
            favourable_excursion_pts=0.0,
            reasons=("CE wall test",),
        )

    def _make_pe_bias(self, strike=24000.0, persistence=1, state="TRACKING"):
        return OIWallBias(
            wall_key=f"PE:{int(strike)}",
            wall_strike=strike,
            wall_option_type="PE",
            direction=Direction.BULLISH,
            trade_option_type="CE",
            wall_oi=5000000,
            wall_oi_change_pct=10.0,
            relative_percentile=90.0,
            first_seen=self.t0,
            last_seen=self.t0,
            persistence_snapshots=persistence,
            persistence_duration_seconds=0.0,
            state=state,
            initial_interaction_timestamp=None,
            initial_interaction_price=None,
            favourable_excursion_pts=0.0,
            reasons=("PE wall test",),
        )

    def test_no_wall_when_bias_is_none(self):
        candle = OHLCVCandle(timestamp=self.t0, open=24050.0, high=24060.0, low=24040.0, close=24055.0, volume=1000)
        decision = self.filter.update(bias=None, candle=candle, levels=[])
        self.assertEqual(decision.status, "NO_WALL")
        self.assertEqual(decision.telemetry.filter_state, "NO_WALL")
        self.assertIsNone(decision.wall_key)
        self.assertIsNone(decision.decision_id)
        self.assertIsNone(decision.bias)

    def test_tracking_and_persistent_without_interaction(self):
        # Candle far away from wall 24100 (high=24050 < 24100 - 20)
        candle = OHLCVCandle(timestamp=self.t0, open=24040.0, high=24050.0, low=24030.0, close=24045.0, volume=1000)
        bias1 = self._make_ce_bias(persistence=1)
        decision1 = self.filter.update(bias=bias1, candle=candle, levels=[])
        self.assertEqual(decision1.status, "WAITING")
        self.assertEqual(self.filter.state, "TRACKING")

        bias2 = self._make_ce_bias(persistence=2)
        decision2 = self.filter.update(bias=bias2, candle=candle, levels=[])
        self.assertEqual(decision2.status, "WAITING")
        self.assertEqual(self.filter.state, "TRACKING")

        bias3 = self._make_ce_bias(persistence=3)
        decision3 = self.filter.update(bias=bias3, candle=candle, levels=[])
        self.assertEqual(decision3.status, "WAITING")
        self.assertEqual(self.filter.state, "PERSISTENT")

    def test_ce_wall_full_lifecycle_to_qualified_and_consumed(self):
        # 1. Snapshot 1: Interaction occurs (high reaches 24085 >= 24100 - 20, defended close at 24075 <= 24100)
        candle1 = OHLCVCandle(timestamp=self.t0, open=24085.0, high=24085.0, low=24055.0, close=24075.0, volume=1000)
        bias1 = self._make_ce_bias(persistence=1)
        decision1 = self.filter.update(bias=bias1, candle=candle1, levels=[])
        self.assertEqual(decision1.status, "WAITING")
        self.assertEqual(self.filter.state, "INTERACTED")
        self.assertEqual(self.filter.initial_interaction_timestamp, self.t0)
        self.assertEqual(self.filter.initial_interaction_price, 24075.0)

        # 2. Snapshot 2: Persistence increments to 2, candle continues down
        t1 = self.t0 + timedelta(minutes=1)
        candle2 = OHLCVCandle(timestamp=t1, open=24070.0, high=24072.0, low=24050.0, close=24055.0, volume=1000)
        bias2 = self._make_ce_bias(persistence=2)
        self.filter.update(bias=bias2, candle=candle2, levels=[])
        self.assertEqual(self.filter.state, "INTERACTED")
        self.assertAlmostEqual(self.filter.favourable_excursion_pts, 25.0)  # 24075 - 24050 = 25.0 (interaction-anchored)

        # 3. Snapshot 3: Persistence reaches 3, excursion (50 >= 12) -> transitions to RETEST_READY and emits watchlist alert
        t2 = self.t0 + timedelta(minutes=2)
        candle3 = OHLCVCandle(timestamp=t2, open=24055.0, high=24060.0, low=24045.0, close=24050.0, volume=1000)
        bias3 = self._make_ce_bias(persistence=3)
        self.filter.update(bias=bias3, candle=candle3, levels=[])
        self.assertEqual(self.filter.state, "RETEST_READY")
        self.assertIsNotNone(self.filter.latest_watchlist_event)
        self.assertEqual(self.filter.latest_watchlist_event.wall_key, "CE:24100")
        self.filter.acknowledge_watchlist("CE:24100")

        # Snapshot 4: Still in RETEST_READY, watchlist alert must not repeat for same key
        t3 = self.t0 + timedelta(minutes=3)
        candle4 = OHLCVCandle(timestamp=t3, open=24050.0, high=24065.0, low=24048.0, close=24060.0, volume=1000)
        bias4 = self._make_ce_bias(persistence=4)
        self.filter.update(bias=bias4, candle=candle4, levels=[])
        self.assertEqual(self.filter.state, "RETEST_READY")
        self.assertIsNone(self.filter.latest_watchlist_event)

        # 4. Secondary re-test enters the band, closes below the wall, and rejects downward.
        t4 = self.t0 + timedelta(minutes=4)
        candle5 = OHLCVCandle(timestamp=t4, open=24090.0, high=24092.0, low=24062.0, close=24085.0, volume=1000)
        bias5 = self._make_ce_bias(persistence=5)
        decision5 = self.filter.update(bias=bias5, candle=candle5, levels=[])
        self.assertEqual(decision5.status, "QUALIFIED")
        self.assertEqual(self.filter.state, "QUALIFIED")
        self.assertIsNotNone(decision5.decision_id)
        self.assertEqual(decision5.trigger_price, 24085.0)

        # Acknowledge EMITTED -> transitions to CONSUMED
        ack_decision = self.filter.acknowledge(decision5, "EMITTED")
        self.assertEqual(ack_decision.status, "CONSUMED")
        self.assertEqual(self.filter.state, "CONSUMED")
        self.assertIn("CE:24100", self.filter.consumed_wall_keys)

        # Subsequent candle on same wall key remains CONSUMED
        t5 = self.t0 + timedelta(minutes=6)
        candle6 = OHLCVCandle(timestamp=t5, open=24075.0, high=24080.0, low=24060.0, close=24065.0, volume=1000)
        bias6 = self._make_ce_bias(persistence=6)
        decision6 = self.filter.update(bias=bias6, candle=candle6, levels=[])
        self.assertEqual(decision6.status, "CONSUMED")

    def test_watchlist_event_retries_until_delivery_is_acknowledged(self):
        interaction = OHLCVCandle(timestamp=self.t0, open=24085.0, high=24085.0, low=24055.0, close=24075.0, volume=1000)
        self.filter.update(bias=self._make_ce_bias(persistence=1), candle=interaction, levels=[])

        armed_at = self.t0 + timedelta(minutes=1)
        armed = OHLCVCandle(timestamp=armed_at, open=24070.0, high=24072.0, low=24050.0, close=24055.0, volume=1000)
        self.filter.update(bias=self._make_ce_bias(persistence=3), candle=armed, levels=[])
        self.assertEqual(self.filter.latest_watchlist_event.wall_key, "CE:24100")

        retry_at = self.t0 + timedelta(minutes=2)
        retry = OHLCVCandle(timestamp=retry_at, open=24055.0, high=24065.0, low=24048.0, close=24060.0, volume=1000)
        self.filter.update(bias=self._make_ce_bias(persistence=4), candle=retry, levels=[])
        self.assertEqual(self.filter.latest_watchlist_event.wall_key, "CE:24100")

        self.filter.acknowledge_watchlist("CE:24100")
        next_at = self.t0 + timedelta(minutes=3)
        next_candle = OHLCVCandle(timestamp=next_at, open=24060.0, high=24066.0, low=24050.0, close=24062.0, volume=1000)
        self.filter.update(bias=self._make_ce_bias(persistence=5), candle=next_candle, levels=[])
        self.assertIsNone(self.filter.latest_watchlist_event)

    def test_pe_wall_full_lifecycle_to_qualified(self):
        # Bullish PE wall 24000. Approach from above, bounce, re-test
        # 1. Interaction: low drops to 24015 <= 24000 + 20, defends close at 24025 >= 24000
        candle1 = OHLCVCandle(timestamp=self.t0, open=24015.0, high=24045.0, low=24015.0, close=24025.0, volume=1000)
        bias1 = self._make_pe_bias(persistence=1)
        self.filter.update(bias=bias1, candle=candle1, levels=[])
        self.assertEqual(self.filter.state, "INTERACTED")

        # 2. Excursion: high climbs to 24060 (60 pts above 24000 >= 12)
        t1 = self.t0 + timedelta(minutes=1)
        candle2 = OHLCVCandle(timestamp=t1, open=24025.0, high=24060.0, low=24022.0, close=24055.0, volume=1000)
        bias2 = self._make_pe_bias(persistence=2)
        self.filter.update(bias=bias2, candle=candle2, levels=[])
        self.assertEqual(self.filter.state, "INTERACTED")

        # 3. Snapshot 3: persistence reaches 3 -> RETEST_READY
        t2 = self.t0 + timedelta(minutes=2)
        candle3 = OHLCVCandle(timestamp=t2, open=24055.0, high=24065.0, low=24045.0, close=24050.0, volume=1000)
        bias3 = self._make_pe_bias(persistence=3)
        self.filter.update(bias=bias3, candle=candle3, levels=[])
        self.assertEqual(self.filter.state, "RETEST_READY")

        # 4. Secondary re-test enters the band, closes above the wall, and rejects upward.
        t3 = self.t0 + timedelta(minutes=3)
        candle4 = OHLCVCandle(timestamp=t3, open=24008.0, high=24022.0, low=24005.0, close=24015.0, volume=1000)
        bias4 = self._make_pe_bias(persistence=4)
        decision4 = self.filter.update(bias=bias4, candle=candle4, levels=[])
        self.assertEqual(decision4.status, "QUALIFIED")
        self.assertEqual(decision4.bias.direction, Direction.BULLISH)

    def test_arming_candle_does_not_qualify_as_retest(self):
        interaction = OHLCVCandle(timestamp=self.t0, open=24085.0, high=24085.0, low=24055.0, close=24075.0, volume=1000)
        self.filter.update(bias=self._make_ce_bias(persistence=1), candle=interaction, levels=[])

        arm_time = self.t0 + timedelta(minutes=1)
        arm_candle = OHLCVCandle(timestamp=arm_time, open=24075.0, high=24085.0, low=24070.0, close=24080.0, volume=1000)
        decision = self.filter.update(bias=self._make_ce_bias(persistence=3), candle=arm_candle, levels=[])

        self.assertEqual(decision.status, "WAITING")

    def test_retest_after_arming_candle_qualifies_after_follow_through(self):
        interaction = OHLCVCandle(timestamp=self.t0, open=24085.0, high=24085.0, low=24055.0, close=24075.0, volume=1000)
        self.filter.update(bias=self._make_ce_bias(persistence=1), candle=interaction, levels=[])

        arm_time = self.t0 + timedelta(minutes=1)
        arm_candle = OHLCVCandle(timestamp=arm_time, open=24075.0, high=24085.0, low=24055.0, close=24080.0, volume=1000)
        self.filter.update(bias=self._make_ce_bias(persistence=3), candle=arm_candle, levels=[])

        retest_time = self.t0 + timedelta(minutes=2)
        retest_candle = OHLCVCandle(timestamp=retest_time, open=24090.0, high=24092.0, low=24075.0, close=24085.0, volume=1000)
        decision = self.filter.update(bias=self._make_ce_bias(persistence=4), candle=retest_candle, levels=[])
        self.assertEqual(decision.status, "QUALIFIED")

    def test_vanished_active_wall_expires_before_no_wall(self):
        interaction = OHLCVCandle(timestamp=self.t0, open=24085.0, high=24085.0, low=24055.0, close=24075.0, volume=1000)
        self.filter.update(bias=self._make_ce_bias(persistence=1), candle=interaction, levels=[])

        vanished_time = self.t0 + timedelta(minutes=1)
        vanished_candle = OHLCVCandle(timestamp=vanished_time, open=24075.0, high=24078.0, low=24050.0, close=24060.0, volume=1000)
        decision = self.filter.update(bias=None, candle=vanished_candle, levels=[])

        self.assertEqual(decision.status, "EXPIRED")

    def test_retest_breach_invalidates_to_expired(self):
        # CE wall 24100. Reach RETEST_READY, but secondary re-test closes ABOVE 24100 (breach)
        candle1 = OHLCVCandle(timestamp=self.t0, open=24085.0, high=24085.0, low=24065.0, close=24075.0, volume=1000)
        self.filter.update(bias=self._make_ce_bias(persistence=1), candle=candle1, levels=[])

        t1 = self.t0 + timedelta(minutes=1)
        candle2 = OHLCVCandle(timestamp=t1, open=24075.0, high=24078.0, low=24050.0, close=24055.0, volume=1000)
        self.filter.update(bias=self._make_ce_bias(persistence=2), candle=candle2, levels=[])

        t2 = self.t0 + timedelta(minutes=2)
        candle3 = OHLCVCandle(timestamp=t2, open=24055.0, high=24060.0, low=24045.0, close=24050.0, volume=1000)
        self.filter.update(bias=self._make_ce_bias(persistence=3), candle=candle3, levels=[])
        self.assertEqual(self.filter.state, "RETEST_READY")

        # Secondary re-test closes at 24105 (> 24100) -> breach!
        t3 = self.t0 + timedelta(minutes=3)
        candle4 = OHLCVCandle(timestamp=t3, open=24080.0, high=24110.0, low=24075.0, close=24105.0, volume=1000)
        decision4 = self.filter.update(bias=self._make_ce_bias(persistence=4), candle=candle4, levels=[])
        self.assertEqual(decision4.status, "EXPIRED")
        self.assertEqual(self.filter.state, "EXPIRED")
        self.assertIn("breach", decision4.rejection_reason.lower())

    def test_acknowledgement_cooldown_returns_to_retest_ready(self):
        # Setup qualifies
        candle1 = OHLCVCandle(timestamp=self.t0, open=24085.0, high=24085.0, low=24065.0, close=24075.0, volume=1000)
        self.filter.update(bias=self._make_ce_bias(persistence=1), candle=candle1, levels=[])
        t1 = self.t0 + timedelta(minutes=1)
        candle2 = OHLCVCandle(timestamp=t1, open=24075.0, high=24078.0, low=24050.0, close=24055.0, volume=1000)
        self.filter.update(bias=self._make_ce_bias(persistence=2), candle=candle2, levels=[])
        t2 = self.t0 + timedelta(minutes=2)
        candle3 = OHLCVCandle(timestamp=t2, open=24055.0, high=24060.0, low=24045.0, close=24050.0, volume=1000)
        self.filter.update(bias=self._make_ce_bias(persistence=3), candle=candle3, levels=[])
        t3 = self.t0 + timedelta(minutes=3)
        candle4 = OHLCVCandle(timestamp=t3, open=24090.0, high=24092.0, low=24062.0, close=24085.0, volume=1000)
        qualified_decision = self.filter.update(bias=self._make_ce_bias(persistence=4), candle=candle4, levels=[])
        self.assertEqual(qualified_decision.status, "QUALIFIED")

        # Engine suppresses due to cooldown
        ack = self.filter.acknowledge(qualified_decision, "SUPPRESSED_BY_COOLDOWN")
        self.assertEqual(ack.status, "WAITING")
        self.assertEqual(self.filter.state, "RETEST_READY")
        self.assertIsNone(self.filter.retest_timestamp)

    def test_acknowledgement_rr_rejection_expires(self):
        # Setup qualifies
        candle1 = OHLCVCandle(timestamp=self.t0, open=24085.0, high=24085.0, low=24065.0, close=24075.0, volume=1000)
        self.filter.update(bias=self._make_ce_bias(persistence=1), candle=candle1, levels=[])
        t1 = self.t0 + timedelta(minutes=1)
        candle2 = OHLCVCandle(timestamp=t1, open=24075.0, high=24078.0, low=24050.0, close=24055.0, volume=1000)
        self.filter.update(bias=self._make_ce_bias(persistence=2), candle=candle2, levels=[])
        t2 = self.t0 + timedelta(minutes=2)
        candle3 = OHLCVCandle(timestamp=t2, open=24055.0, high=24060.0, low=24045.0, close=24050.0, volume=1000)
        self.filter.update(bias=self._make_ce_bias(persistence=3), candle=candle3, levels=[])
        t3 = self.t0 + timedelta(minutes=3)
        candle4 = OHLCVCandle(timestamp=t3, open=24090.0, high=24092.0, low=24062.0, close=24085.0, volume=1000)
        qualified_decision = self.filter.update(bias=self._make_ce_bias(persistence=4), candle=candle4, levels=[])
        self.assertEqual(qualified_decision.status, "QUALIFIED")
        # Engine rejects due to R:R
        ack = self.filter.acknowledge(qualified_decision, "REJECTED_BY_RR")
        self.assertEqual(ack.status, "EXPIRED")
        self.assertEqual(self.filter.state, "EXPIRED")

    def test_wall_identity_change_resets_filter_state(self):
        # Setup interaction on 24100 CE
        candle1 = OHLCVCandle(timestamp=self.t0, open=24085.0, high=24085.0, low=24065.0, close=24075.0, volume=1000)
        self.filter.update(bias=self._make_ce_bias(strike=24100.0, persistence=1), candle=candle1, levels=[])
        self.assertEqual(self.filter.state, "INTERACTED")

        # Shift to 24150 CE on transition candle:
        # Prior wall expiration is recorded on latest_expired_decision,
        # and replacement wall is evaluated on its first candle without dropping context.
        t1 = self.t0 + timedelta(minutes=1)
        candle2 = OHLCVCandle(timestamp=t1, open=24135.0, high=24135.0, low=24070.0, close=24125.0, volume=1000)
        decision2 = self.filter.update(bias=self._make_ce_bias(strike=24150.0, persistence=1), candle=candle2, levels=[])
        # Prior wall expired recorded
        self.assertIsNotNone(self.filter.latest_expired_decision)
        self.assertEqual(self.filter.latest_expired_decision.status, "EXPIRED")
        self.assertEqual(self.filter.latest_expired_decision.wall_key, "CE:24100")
        self.assertIn("replaced", self.filter.latest_expired_decision.rejection_reason.lower())

        # Replacement wall evaluated on snapshot 1 (high 24135 >= 24150 - 20 -> INTERACTED)
        self.assertEqual(decision2.status, "WAITING")
        self.assertEqual(decision2.wall_key, "CE:24150")
        self.assertEqual(self.filter.state, "INTERACTED")
        self.assertEqual(self.filter.initial_interaction_timestamp, t1)
        self.assertEqual(self.filter.current_wall_key, "CE:24150")

    def _arm_retest_ready(self, strike=25950.0, direction=Direction.BEARISH, oi_change_pct=10.0):
        t_init = self.t0
        wall_opt = "CE" if direction == Direction.BEARISH else "PE"
        trade_opt = "PE" if direction == Direction.BEARISH else "CE"
        bias = OIWallBias(
            wall_key=f"{wall_opt}:{int(strike)}",
            wall_strike=strike,
            wall_option_type=wall_opt,
            direction=direction,
            trade_option_type=trade_opt,
            wall_oi=5000000,
            wall_oi_change_pct=oi_change_pct,
            relative_percentile=90.0,
            first_seen=t_init,
            last_seen=t_init,
            persistence_snapshots=3,
            persistence_duration_seconds=0.0,
            state="RETEST_READY",
            initial_interaction_timestamp=t_init,
            initial_interaction_price=strike - 10.0 if direction == Direction.BEARISH else strike + 10.0,
            favourable_excursion_pts=25.0,
            reasons=("TASK-216 test",),
        )
        flt = OIWallEntryFilter()
        flt.current_wall_key = bias.wall_key
        flt.state = "RETEST_READY"
        flt.initial_interaction_timestamp = t_init
        flt.initial_interaction_price = bias.initial_interaction_price
        flt.favourable_excursion_pts = 25.0
        flt.retest_ready_timestamp = t_init + timedelta(minutes=2)
        return flt, bias

    def test_trade_6363_stale_counter_vwap_bearish_extension_rejected(self):
        # Trade #6363 replay: spot 25936.9 is 49.5 pts below VWAP 25986.4 on a stagnant 0.08% OI wall.
        # Use CE:25950 (within 20 pt retest_dist of 25936.9) so only the VWAP guard can reject it,
        # and also verify CE:26000 rejects.
        retest_ts = self.t0 + timedelta(minutes=5)
        for strike, high_px in ((25950.0, 25948.0), (26000.0, 25985.0)):
            flt, stale_bias = self._arm_retest_ready(strike=strike, direction=Direction.BEARISH, oi_change_pct=0.08)
            candle = OHLCVCandle(
                timestamp=retest_ts,
                open=25946.0,
                high=high_px,
                low=25935.0,
                close=25936.9,
                volume=1000,
                vwap=25986.4,
            )
            dec = flt.update(bias=stale_bias, candle=candle, levels=[])
            self.assertEqual(dec.status, "WAITING")
            self.assertIn("VWAP", dec.rejection_reason or "")

        # Same extended candle qualifies when OI growth meets floor (>= 1.0%)
        flt_fresh, fresh_bias = self._arm_retest_ready(strike=25950.0, direction=Direction.BEARISH, oi_change_pct=1.5)
        c_fresh = OHLCVCandle(
            timestamp=retest_ts,
            open=25946.0,
            high=25948.0,
            low=25935.0,
            close=25936.9,
            volume=1000,
            vwap=25986.4,
        )
        dec_fresh = flt_fresh.update(bias=fresh_bias, candle=c_fresh, levels=[])
        self.assertEqual(dec_fresh.status, "QUALIFIED")

        # Configurable oi_wall_stale_oi_change_floor_pct blocks 1.5% when floor raised to 2.0%
        flt_floor, floor_bias = self._arm_retest_ready(strike=25950.0, direction=Direction.BEARISH, oi_change_pct=1.5)
        with patch.object(settings, "oi_wall_stale_oi_change_floor_pct", 2.0):
            dec_floor = flt_floor.update(bias=floor_bias, candle=c_fresh, levels=[])
        self.assertEqual(dec_floor.status, "WAITING")
        self.assertIn("VWAP", dec_floor.rejection_reason or "")

        # wall_oi_change_pct=None is treated as 0.0 and rejected when extended past VWAP
        flt_none, none_bias = self._arm_retest_ready(strike=25950.0, direction=Direction.BEARISH, oi_change_pct=None)
        dec_none = flt_none.update(bias=none_bias, candle=c_fresh, levels=[])
        self.assertEqual(dec_none.status, "WAITING")
        self.assertIn("VWAP", dec_none.rejection_reason or "")

    def test_symmetric_stale_counter_vwap_bullish_extension_rejected(self):
        retest_ts = self.t0 + timedelta(minutes=5)
        # PE:26050 wall, close = 26060.0 is +50.0 pts above VWAP 26010.0 (> 45.0)
        flt, stale_bias = self._arm_retest_ready(strike=26050.0, direction=Direction.BULLISH, oi_change_pct=0.5)
        candle = OHLCVCandle(
            timestamp=retest_ts,
            open=26052.0,
            high=26062.0,
            low=26048.0,
            close=26060.0,
            volume=1000,
            vwap=26010.0,
        )
        dec = flt.update(bias=stale_bias, candle=candle, levels=[])
        self.assertEqual(dec.status, "WAITING")
        self.assertIn("VWAP", dec.rejection_reason or "")

        flt_fresh, fresh_bias = self._arm_retest_ready(strike=26050.0, direction=Direction.BULLISH, oi_change_pct=1.2)
        dec_fresh = flt_fresh.update(bias=fresh_bias, candle=candle, levels=[])
        self.assertEqual(dec_fresh.status, "QUALIFIED")

    def test_consumed_wall_rearms_after_61m_and_min_excursion(self):
        flt, bias = self._arm_retest_ready(strike=26000.0, direction=Direction.BEARISH, oi_change_pct=5.0)
        t_qual = self.t0 + timedelta(minutes=5)
        c_qual = OHLCVCandle(
            timestamp=t_qual, open=25992.0, high=25995.0, low=25982.0, close=25985.0, volume=1000
        )
        dec_qual = flt.update(bias=bias, candle=c_qual, levels=[])
        self.assertEqual(dec_qual.status, "QUALIFIED")
        flt.acknowledge(dec_qual, "EMITTED")
        self.assertIn("CE:26000", flt.consumed_wall_keys)

        # At +59m and 30 pts away (>= 20 pts excursion), still locked in CONSUMED
        c_59 = OHLCVCandle(
            timestamp=t_qual + timedelta(minutes=59),
            open=25972.0, high=25975.0, low=25968.0, close=25970.0, volume=1000,
        )
        dec_59 = flt.update(bias=bias, candle=c_59, levels=[])
        self.assertEqual(dec_59.status, "CONSUMED")
        self.assertIn("CE:26000", flt.consumed_wall_keys)

        # At +61m but only 15 pts away (< oi_wall_min_excursion_pts=20), still CONSUMED
        c_61_close = OHLCVCandle(
            timestamp=t_qual + timedelta(minutes=61),
            open=25988.0, high=25990.0, low=25982.0, close=25985.0, volume=1000,
        )
        dec_61_close = flt.update(bias=bias, candle=c_61_close, levels=[])
        self.assertEqual(dec_61_close.status, "CONSUMED")

        # When oi_wall_min_excursion_pts=30 (higher than retest_distance_pts=20), 25 pts away stays CONSUMED
        c_61_25pts = OHLCVCandle(
            timestamp=t_qual + timedelta(minutes=61),
            open=25978.0, high=25980.0, low=25972.0, close=25975.0, volume=1000,
        )
        with patch.object(settings, "oi_wall_min_excursion_pts", 30.0):
            dec_61_25pts = flt.update(bias=bias, candle=c_61_25pts, levels=[])
            self.assertEqual(dec_61_25pts.status, "CONSUMED")

        # At +61m and 20 pts away (>= default oi_wall_min_excursion_pts=20), wall re-arms
        c_61_far = OHLCVCandle(
            timestamp=t_qual + timedelta(minutes=61),
            open=25976.0, high=25981.0, low=25975.0, close=25980.0, volume=1000,
        )
        dec_rearm = flt.update(bias=bias, candle=c_61_far, levels=[])
        self.assertEqual(dec_rearm.status, "WAITING")
        self.assertNotIn("CE:26000", flt.consumed_wall_keys)
        self.assertIn(flt.state, ("TRACKING", "PERSISTENT"))
        self.assertIsNone(flt.initial_interaction_timestamp)

    def test_consumed_wall_permanent_lock_when_cooldown_zero(self):
        flt_lock, bias_lock = self._arm_retest_ready(strike=26000.0, direction=Direction.BEARISH, oi_change_pct=5.0)
        t_qual = self.t0 + timedelta(minutes=5)
        c_qual = OHLCVCandle(
            timestamp=t_qual, open=25992.0, high=25995.0, low=25982.0, close=25985.0, volume=1000
        )
        dec_lock_q = flt_lock.update(bias=bias_lock, candle=c_qual, levels=[])
        self.assertEqual(dec_lock_q.status, "QUALIFIED")
        flt_lock.acknowledge(dec_lock_q, "EMITTED")
        c_120 = OHLCVCandle(
            timestamp=t_qual + timedelta(minutes=120),
            open=25952.0, high=25955.0, low=25948.0, close=25950.0, volume=1000,
        )
        with patch.object(settings, "oi_wall_rearm_cooldown_minutes", 0):
            dec_locked = flt_lock.update(bias=bias_lock, candle=c_120, levels=[])
        self.assertEqual(dec_locked.status, "CONSUMED")
        self.assertIn("CE:26000", flt_lock.consumed_wall_keys)

    # --- TASK-20261208c: same-direction wall roll-over keeps RETEST_READY alive ---

    def _armed_with_latest_bias(self, strike, direction):
        flt, bias = self._arm_retest_ready(strike=strike, direction=direction)
        if direction == Direction.BULLISH:
            far = OHLCVCandle(timestamp=self.t0 + timedelta(minutes=3), open=strike + 32.0,
                              high=strike + 40.0, low=strike + 30.0, close=strike + 35.0, volume=1000)
        else:
            far = OHLCVCandle(timestamp=self.t0 + timedelta(minutes=3), open=strike - 32.0,
                              high=strike - 30.0, low=strike - 40.0, close=strike - 35.0, volume=1000)
        self.assertEqual(flt.update(bias=bias, candle=far, levels=[]).status, "WAITING")
        self.assertEqual(flt.state, "RETEST_READY")
        return flt

    def test_bullish_same_direction_roll_keeps_retest_ready_and_needs_pullback(self):
        flt = self._armed_with_latest_bias(25900.0, Direction.BULLISH)
        new_bias = self._make_pe_bias(strike=25950.0, persistence=5)
        roll = OHLCVCandle(timestamp=self.t0 + timedelta(minutes=4), open=25961.0,
                           high=25967.0, low=25960.0, close=25965.0, volume=1000)
        dec = flt.update(bias=new_bias, candle=roll, levels=[])
        self.assertEqual(dec.status, "WAITING")  # roll bar must not qualify itself
        self.assertEqual(flt.state, "RETEST_READY")
        self.assertEqual(flt.current_wall_key, "PE:25950")
        self.assertIsNone(flt.latest_expired_decision)
        self.assertEqual(flt.pending_watchlist_cancellations, ())

        pullback = OHLCVCandle(timestamp=self.t0 + timedelta(minutes=5), open=25961.0,
                               high=25967.0, low=25958.0, close=25965.0, volume=1000)
        dec2 = flt.update(bias=new_bias, candle=pullback, levels=[])
        self.assertEqual(dec2.status, "QUALIFIED")
        self.assertEqual(dec2.wall_key, "PE:25950")

    def test_bearish_same_direction_roll_keeps_retest_ready_and_needs_pullback(self):
        flt = self._armed_with_latest_bias(25900.0, Direction.BEARISH)
        new_bias = self._make_ce_bias(strike=25850.0, persistence=5)
        roll = OHLCVCandle(timestamp=self.t0 + timedelta(minutes=4), open=25836.0,
                           high=25840.0, low=25832.0, close=25834.0, volume=1000)
        dec = flt.update(bias=new_bias, candle=roll, levels=[])
        self.assertEqual(dec.status, "WAITING")
        self.assertEqual(flt.state, "RETEST_READY")
        self.assertIsNone(flt.latest_expired_decision)

        pullback = OHLCVCandle(timestamp=self.t0 + timedelta(minutes=5), open=25836.0,
                               high=25842.0, low=25832.0, close=25834.0, volume=1000)
        dec2 = flt.update(bias=new_bias, candle=pullback, levels=[])
        self.assertEqual(dec2.status, "QUALIFIED")
        self.assertEqual(dec2.wall_key, "CE:25850")

    def test_opposite_direction_wall_still_expires_and_resets(self):
        flt = self._armed_with_latest_bias(25900.0, Direction.BULLISH)
        flip = OHLCVCandle(timestamp=self.t0 + timedelta(minutes=4), open=25930.0,
                           high=25940.0, low=25928.0, close=25935.0, volume=1000)
        flt.update(bias=self._make_ce_bias(strike=26000.0, persistence=5), candle=flip, levels=[])
        self.assertIsNotNone(flt.latest_expired_decision)
        self.assertEqual(flt.latest_expired_decision.wall_key, "PE:25900")
        self.assertIn("replaced", flt.latest_expired_decision.rejection_reason.lower())
        self.assertEqual(flt.current_wall_key, "CE:26000")
        self.assertNotEqual(flt.state, "RETEST_READY")

    def test_adverse_same_direction_shift_still_expires(self):
        flt = self._armed_with_latest_bias(25950.0, Direction.BULLISH)
        c = OHLCVCandle(timestamp=self.t0 + timedelta(minutes=4), open=25985.0,
                        high=25990.0, low=25982.0, close=25988.0, volume=1000)
        flt.update(bias=self._make_pe_bias(strike=25900.0, persistence=5), candle=c, levels=[])
        self.assertIsNotNone(flt.latest_expired_decision)
        self.assertEqual(flt.latest_expired_decision.wall_key, "PE:25950")
        self.assertNotEqual(flt.state, "RETEST_READY")

    def test_roll_onto_consumed_wall_does_not_roll(self):
        flt = self._armed_with_latest_bias(25900.0, Direction.BULLISH)
        flt.consumed_wall_timestamps["PE:25950"] = self.t0
        c = OHLCVCandle(timestamp=self.t0 + timedelta(minutes=4), open=25961.0,
                        high=25967.0, low=25960.0, close=25965.0, volume=1000)
        dec = flt.update(bias=self._make_pe_bias(strike=25950.0, persistence=5), candle=c, levels=[])
        self.assertEqual(dec.status, "CONSUMED")
        self.assertIsNotNone(flt.latest_expired_decision)

    def test_roll_keeps_one_watch_episode_across_lifecycle(self):
        flt = self._armed_with_latest_bias(25900.0, Direction.BULLISH)
        flt.acknowledge_watchlist("PE:25900")
        self.assertIn("PE:25900", flt._watchlist_emitted_keys)
        new_bias = self._make_pe_bias(strike=25950.0, persistence=5)
        roll = OHLCVCandle(timestamp=self.t0 + timedelta(minutes=4), open=25961.0,
                           high=25967.0, low=25960.0, close=25965.0, volume=1000)
        flt.update(bias=new_bias, candle=roll, levels=[])
        self.assertIsNone(flt.latest_watchlist_event)  # no duplicate heads-up on the rolled wall
        self.assertIn("PE:25950", flt._watchlist_emitted_keys)

        # Breach after roll cancels the single episode and clears both keys.
        breach = OHLCVCandle(timestamp=self.t0 + timedelta(minutes=5), open=25955.0,
                             high=25956.0, low=25938.0, close=25940.0, volume=1000)
        flt.update(bias=new_bias, candle=breach, levels=[])
        self.assertEqual(len(flt.pending_watchlist_cancellations), 1)
        self.assertNotIn("PE:25900", flt._watchlist_emitted_keys)
        self.assertNotIn("PE:25950", flt._watchlist_emitted_keys)

    def test_roll_then_signal_alert_resolves_original_watch(self):
        flt = self._armed_with_latest_bias(25900.0, Direction.BULLISH)
        flt.acknowledge_watchlist("PE:25900")
        new_bias = self._make_pe_bias(strike=25950.0, persistence=5)
        roll = OHLCVCandle(timestamp=self.t0 + timedelta(minutes=4), open=25961.0,
                           high=25967.0, low=25960.0, close=25965.0, volume=1000)
        flt.update(bias=new_bias, candle=roll, levels=[])
        flt.acknowledge_signal_alert("PE:25950", True, roll, "signal sent")
        self.assertIsNone(flt._watch_observation)
        self.assertIsNone(flt._delivered_watch)
        self.assertNotIn("PE:25900", flt._watchlist_emitted_keys)

    def test_roll_outbox_consume_resolve_and_unmutes_prior_strike(self):
        flt = self._armed_with_latest_bias(25900.0, Direction.BULLISH)
        obs = flt.latest_watch_observation
        self.assertIsNotNone(obs)
        flt.acknowledge_watch_outbox(obs.event_id)

        new_bias = self._make_pe_bias(strike=25950.0, persistence=5)
        roll = OHLCVCandle(timestamp=self.t0 + timedelta(minutes=4), open=25961.0,
                           high=25967.0, low=25960.0, close=25965.0, volume=1000)
        self.assertEqual(flt.update(bias=new_bias, candle=roll, levels=[]).status, "WAITING")

        pullback = OHLCVCandle(timestamp=self.t0 + timedelta(minutes=5), open=25961.0,
                               high=25967.0, low=25958.0, close=25965.0, volume=1000)
        dec = flt.update(bias=new_bias, candle=pullback, levels=[])
        self.assertEqual(dec.status, "QUALIFIED")
        flt.acknowledge(dec, "EMITTED")
        flt.acknowledge_signal_alert("PE:25950", True, pullback, "signal sent")

        self.assertEqual([e.action for e in flt.pending_watch_lifecycle], ["CONSUME", "RESOLVE"])
        self.assertIsNone(flt._watch_observation)
        self.assertNotIn("PE:25900", flt._watchlist_emitted_keys)
        self.assertIn("PE:25950", flt._watchlist_emitted_keys)

    def test_roll_outbox_consume_cancel_unmutes_both_strikes(self):
        flt = self._armed_with_latest_bias(25900.0, Direction.BULLISH)
        obs = flt.latest_watch_observation
        self.assertIsNotNone(obs)
        flt.acknowledge_watch_outbox(obs.event_id)

        new_bias = self._make_pe_bias(strike=25950.0, persistence=5)
        roll = OHLCVCandle(timestamp=self.t0 + timedelta(minutes=4), open=25961.0,
                           high=25967.0, low=25960.0, close=25965.0, volume=1000)
        flt.update(bias=new_bias, candle=roll, levels=[])

        pullback = OHLCVCandle(timestamp=self.t0 + timedelta(minutes=5), open=25961.0,
                               high=25967.0, low=25958.0, close=25965.0, volume=1000)
        dec = flt.update(bias=new_bias, candle=pullback, levels=[])
        flt.acknowledge(dec, "EMITTED")
        flt.acknowledge_signal_alert("PE:25950", False, pullback, "delivery failed")

        self.assertEqual([e.action for e in flt.pending_watch_lifecycle], ["CONSUME", "CANCEL"])
        self.assertNotIn("PE:25900", flt._watchlist_emitted_keys)
        self.assertNotIn("PE:25950", flt._watchlist_emitted_keys)

    def test_roll_onto_breached_strike_expires_prior_wall(self):
        flt = self._armed_with_latest_bias(25900.0, Direction.BULLISH)
        new_bias = self._make_pe_bias(strike=25950.0, persistence=5)
        breached_roll = OHLCVCandle(timestamp=self.t0 + timedelta(minutes=4), open=25948.0,
                                    high=25952.0, low=25940.0, close=25945.0, volume=1000)
        dec = flt.update(bias=new_bias, candle=breached_roll, levels=[])
        self.assertEqual(dec.status, "EXPIRED")
        self.assertIsNotNone(flt.latest_expired_decision)
        self.assertEqual(flt.latest_expired_decision.wall_key, "PE:25900")

    def test_pe_wall_outer_edge_interaction_does_not_arm_retest_ready_on_small_wick(self):
        """Regression for 2026-12-30 10:45-10:46 PE:25350 (#0595)."""
        t0 = datetime(2026, 12, 30, 10, 45)
        c_interact = OHLCVCandle(
            timestamp=t0, open=25365.30, high=25371.10, low=25362.10, close=25368.20, volume=697886,
        )
        d0 = self.filter.update(bias=self._make_pe_bias(strike=25350.0, persistence=5), candle=c_interact, levels=[])
        self.assertEqual(d0.status, "WAITING")
        self.assertEqual(self.filter.state, "INTERACTED")
        self.assertAlmostEqual(self.filter.initial_interaction_price, 25368.20)

        # Next bar only ticks +3.30 pts above initial_interaction_price (25371.50 - 25368.20 = 3.30 < 20.0)
        c_next = OHLCVCandle(
            timestamp=t0 + timedelta(minutes=1), open=25368.20, high=25371.50, low=25360.05, close=25362.90, volume=659728,
        )
        d1 = self.filter.update(bias=self._make_pe_bias(strike=25350.0, persistence=6), candle=c_next, levels=[])
        self.assertEqual(d1.status, "WAITING")
        self.assertEqual(self.filter.state, "INTERACTED")
        self.assertAlmostEqual(self.filter.favourable_excursion_pts, 3.30)

    def test_excursion_anchor_falls_back_to_strike_when_interaction_price_missing(self):
        t0 = datetime(2026, 12, 30, 10, 45)
        self.filter.current_wall_key = "PE:25350"
        self.filter.state = "INTERACTED"
        self.filter.initial_interaction_timestamp = t0
        self.filter.initial_interaction_price = None
        c_next = OHLCVCandle(
            timestamp=t0 + timedelta(minutes=1), open=25360.0, high=25372.0, low=25355.0, close=25368.0, volume=1000,
        )
        self.filter.update(bias=self._make_pe_bias(strike=25350.0, persistence=3), candle=c_next, levels=[])
        self.assertAlmostEqual(self.filter.favourable_excursion_pts, 22.0)  # 25372.0 - 25350.0
        self.assertEqual(self.filter.state, "RETEST_READY")


if __name__ == "__main__":
    unittest.main()
