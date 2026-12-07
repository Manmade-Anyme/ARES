from dataclasses import replace
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest

from config import settings
from config_profiles import NON_EXPIRY_CONFIG
from detectors.trend_expansion import TrendExpansionDetector
from engine import AresEngine, apply_per_type_levels
from models import AresSignal, ATMStrikes, Direction, OHLCVCandle, ResistanceLevel, SetupType


def _session_candles(start_time=datetime(2026, 11, 5, 9, 15)):
    candles = []
    start_price = 24300.0
    for index in range(301):
        timestamp = start_time + timedelta(minutes=index)
        time_str = timestamp.strftime("%H:%M")
        if time_str < "09:35":
            close = start_price + index * 4.0
        elif time_str < "09:42":
            close = 24376.0
        elif time_str <= "10:15":
            close = 24382.0 + (index - 27) * 1.0
        elif time_str < "12:05":
            close = 24415.0 - (index - 60) * 0.5
        elif time_str < "12:25":
            close = 24360.0 + (index - 170) * 2.5
        elif time_str < "12:30":
            close = 24407.5
        else:
            close = 24413.0 + (index - 195) * 0.5
        candles.append(
            OHLCVCandle(
                timestamp=timestamp,
                open=close - 0.5,
                high=close + 1.0,
                low=close - 1.0,
                close=close,
                volume=1000,
                vwap=close - 40.0,
            )
        )
    return candles


def test_trend_expansion_detects_rolling_breakout_before_1030():
    settings.apply_profile(replace(
        NON_EXPIRY_CONFIG,
        trend_expansion_min_bbw_expansion=0.0,
    ))
    detector = TrendExpansionDetector()
    result = None

    for candle in _session_candles():
        result = detector.update(
            candle, pdc=24200.0, levels=[], iv_current=15.0, strike=24450.0
        )
        if result is not None:
            break

    assert result is not None
    assert result.setup_type == SetupType.TREND_EXPANSION_BREAKOUT
    assert result.direction == Direction.BULLISH
    assert result.use_detector_levels is True
    assert result.stop_loss < result.trigger_price < result.target_1 < result.target_2
    assert result.market_context["regime_score"] >= 2
    assert result.market_context["trend_expansion_setup"] == "ROLLING_BREAKOUT"
    assert result.timestamp.time() < datetime(2026, 11, 5, 10, 30).time()


@pytest.mark.asyncio
async def test_morning_trend_expansion_flows_through_ml_snapshot_and_alert(monkeypatch):
    import json

    import alerts
    from alerts import format_signal
    from main import _attach_ml_prediction_to_signal
    from ml_signal.collector import MLCollector
    from ml_signal.predictor import SignalPredictor
    from models import OptionRow, ResistanceLevel

    settings.apply_profile(replace(
        NON_EXPIRY_CONFIG,
        trend_expansion_min_bbw_expansion=0.0,
    ))
    detector = TrendExpansionDetector()
    signal = None
    candles = _session_candles()
    for candle in candles:
        signal = detector.update(
            candle, pdc=24200.0, levels=[], iv_current=15.0, strike=24450.0
        )
        if signal is not None:
            break

    assert signal is not None
    assert signal.setup_type == SetupType.TREND_EXPANSION_BREAKOUT
    assert signal.timestamp.time() < datetime(2026, 11, 5, 10, 30).time()

    predictor = SignalPredictor()
    predictor.load_model()
    atm_ce = OptionRow(
        strike=24450, option_type="CE", iv=15.0, oi=5_000_000,
        delta=0.52, gamma=0.002, theta=-12.0, vega=8.0,
    )
    atm_pe = OptionRow(
        strike=24450, option_type="PE", iv=15.0, oi=4_000_000,
        delta=-0.48, gamma=0.002, theta=-11.0, vega=7.5,
    )
    prediction = predictor.predict_from_raw(
        candle=MLCollector._candle_to_dict(candle),
        volume_history=[1_000_000, 1_200_000, candle.volume],
        iv_history=[14.8, 14.9, 15.0],
        atm_ce=MLCollector._option_row_to_dict(atm_ce),
        atm_pe=MLCollector._option_row_to_dict(atm_pe),
        total_ce_oi=20_000_000,
        total_pe_oi=18_000_000,
        all_ce_oi=[5_000_000],
        all_pe_oi=[4_000_000],
        levels=MLCollector._levels_to_prices([ResistanceLevel(price=24500, source="OI_WALL", strength=3)]),
        timestamp=signal.timestamp,
        spot=signal.trigger_price,
        pdh=24450.0,
        pdl=24300.0,
        dte=5,
        is_expiry=False,
        direction=signal.direction.value,
    )
    _attach_ml_prediction_to_signal(signal, prediction)

    rendered = format_signal(signal, signal.trigger_price)
    assert "TREND_EXPANSION_BREAKOUT (BULLISH)" in rendered
    assert f"ML Prediction: {int(prediction['probability'] * 100)}%" in rendered

    class DiscordResponse:
        def raise_for_status(self):
            pass

    class DiscordClient:
        payload = None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def post(self, _url, *, json):
            self.payload = json
            return DiscordResponse()

    discord_client = DiscordClient()
    monkeypatch.setattr(alerts.settings, "discord_webhook_url", "https://discord.test/webhook")
    monkeypatch.setattr(alerts.httpx, "AsyncClient", lambda: discord_client)
    assert await alerts.send_discord(signal, signal.trigger_price)
    embed = discord_client.payload["embeds"][0]
    assert "TREND_EXPANSION_BREAKOUT (BULLISH)" in embed["title"]
    embed_fields = {field["name"]: field["value"] for field in embed["fields"]}
    assert f"{int(prediction['probability'] * 100)}%" in embed_fields["🤖 ML Prediction"]
    assert "IV velocity confirmed" in embed_fields["📝 Reasons"]

    persisted = []
    monkeypatch.setattr("ml_signal.collector.create_client", lambda *_, **__: MagicMock())
    collector = MLCollector("https://dummy.supabase.co", "dummy_key")
    collector._upsert_signal_snapshot = lambda record: (
        persisted.append(record)
        or [{"signal_uuid": str(signal.id), "trade_id": None}]
    )
    await collector.snapshot(
        candle=candle,
        atm=ATMStrikes(spot_price=signal.trigger_price, ce=atm_ce, pe=atm_pe),
        full_chain=[],
        levels=[],
        spot=signal.trigger_price,
        signal=signal,
        pdh=24450.0,
        pdl=24300.0,
        is_expiry=False,
        dte=5,
        timestamp=signal.timestamp,
    )

    assert len(persisted) == 1
    assert persisted[0]["signal_setup_type"] == SetupType.TREND_EXPANSION_BREAKOUT.value
    detector_scores = json.loads(persisted[0]["detector_scores"])
    assert detector_scores[
        SetupType.TREND_EXPANSION_BREAKOUT.value.lower()
    ] == 1


def test_trend_expansion_requires_verified_prior_close_but_can_start_after_open():
    settings.apply_profile(NON_EXPIRY_CONFIG)
    detector = TrendExpansionDetector()

    for candle in _session_candles():
        result = detector.update(candle, pdc=None, levels=[])

    assert result is None

    late_start = datetime(2026, 11, 5, 9, 16)
    detector = TrendExpansionDetector()
    for candle in _session_candles(late_start)[:25]:
        detector.update(candle, pdc=24200.0, levels=[])

    assert detector._regime_evaluated is True


def test_regime_is_evaluated_on_each_live_candle_without_waiting_until_1030():
    settings.apply_profile(replace(
        NON_EXPIRY_CONFIG,
        trend_expansion_min_bbw_expansion=0.0,
    ))
    detector = TrendExpansionDetector()
    candles = _session_candles()

    detector.update(candles[0], pdc=24200.0)

    assert detector._regime_evaluated is True
    assert detector._regime_score >= 1


def test_missing_pdc_can_be_retried_on_a_later_candle():
    settings.apply_profile(replace(
        NON_EXPIRY_CONFIG,
        trend_expansion_min_bbw_expansion=0.0,
    ))
    detector = TrendExpansionDetector()
    candles = _session_candles()

    detector.update(candles[0], pdc=None)
    assert detector._regime_evaluated is False

    detector.update(
        candles[1],
        pdc=24200.0,
    )

    assert detector._regime_evaluated is True
    assert detector._regime_score >= 1


def test_missing_pdc_retry_failure_remains_fail_closed():
    """Verify that if PDC retry continues to fail (pdc stays None), regime is not evaluated and signals fail closed."""
    settings.apply_profile(replace(
        NON_EXPIRY_CONFIG,
        trend_expansion_min_bbw_expansion=0.0,
    ))
    detector = TrendExpansionDetector()
    candles = _session_candles()

    result = None
    for candle in candles:
        signal = detector.update(candle, pdc=None, levels=[])
        if signal is not None:
            result = signal
            break

    assert detector._regime_evaluated is False
    assert result is None


def test_dynamic_trend_expansion_levels_are_not_overwritten_by_profile():
    settings.apply_profile(NON_EXPIRY_CONFIG)
    signal = AresSignal(
        setup_type=SetupType.TREND_EXPANSION_BREAKOUT,
        direction=Direction.BULLISH,
        trigger_price=100.0,
        stop_loss=70.0,
        target_1=135.0,
        target_2=170.0,
        confidence="MEDIUM",
        reasons=[],
        timestamp=datetime(2026, 11, 5, 12, 31),
        strike_to_trade=100,
        option_type="CE",
        use_detector_levels=True,
    )

    apply_per_type_levels(signal, settings, levels=[])

    assert (signal.stop_loss, signal.target_1, signal.target_2) == (70.0, 135.0, 170.0)


def test_engine_wires_trend_expansion_before_continuation():
    settings.apply_profile(NON_EXPIRY_CONFIG)
    engine = AresEngine()
    signal = AresSignal(
        setup_type=SetupType.TREND_EXPANSION_RECLAIM,
        direction=Direction.BULLISH,
        trigger_price=100.0,
        stop_loss=70.0,
        target_1=130.0,
        target_2=160.0,
        confidence="MEDIUM",
        reasons=[],
        timestamp=datetime(2026, 11, 5, 11, 0),
        strike_to_trade=100,
        option_type="CE",
        use_detector_levels=True,
    )
    atm = MagicMock(spec=ATMStrikes)
    atm.ce = MagicMock()
    atm.ce.iv = 12.0
    atm.ce.oi = atm.ce.oi_prev = 100
    atm.pe = MagicMock()
    atm.pe.iv = 12.0
    atm.pe.oi = atm.pe.oi_prev = 100
    atm.spot_price = 100.0
    candle = OHLCVCandle(
        timestamp=datetime(2026, 11, 5, 11, 0),
        open=99.0,
        high=101.0,
        low=98.0,
        close=100.0,
        volume=1000,
        vwap=99.0,
    )

    engine.breakout_detector.update = MagicMock(return_value=None)
    engine.oi_wall_detector.update = MagicMock(return_value=None)
    engine.oi_wall_filter.update = MagicMock(return_value=MagicMock(status="NO_WALL"))
    engine.trend_expansion_detector.update = MagicMock(return_value=signal)
    engine.continuation_detector.update = MagicMock(return_value=None)
    engine.exhaustion_detector.update = MagicMock(return_value=None)

    result = engine.tick(candle, [], atm, 0.0, [], 110.0, 90.0, 95.0)

    assert result is signal
    engine.trend_expansion_detector.update.assert_called_once_with(
        candle=candle,
        pdc=95.0,
        pdl=90.0,
        levels=[],
        allow_signal=True,
        iv_current=12.0,
        strike=atm.ce.strike,
    )
    engine.continuation_detector.update.assert_not_called()
    assert engine.last_signal_time is not None


def test_opening_candle_gap_does_not_disable_the_rest_of_the_session():
    settings.apply_profile(replace(
        NON_EXPIRY_CONFIG,
        trend_expansion_min_bbw_expansion=0.0,
    ))
    detector = TrendExpansionDetector()
    candles = _session_candles()

    # Drop one early candle to model a temporary feed gap.
    candles_with_gap = [c for c in candles if c.timestamp.strftime("%H:%M") != "09:16"]

    result = None
    for candle in candles_with_gap:
        signal = detector.update(
            candle, pdc=24200.0, levels=[], iv_current=15.0, strike=24450.0
        )
        if signal is not None:
            result = signal
            break

    assert detector._regime_evaluated is True
    assert result is not None


def test_regime_evaluation_does_not_depend_on_1030_timestamp():
    settings.apply_profile(replace(
        NON_EXPIRY_CONFIG,
        trend_expansion_min_bbw_expansion=0.0,
    ))
    jittered_detector = TrendExpansionDetector()
    jittered_candles = [
        replace(c, timestamp=c.timestamp + timedelta(seconds=15))
        if c.timestamp.strftime("%H:%M") == "09:15"
        else c
        for c in _session_candles()[:1]
    ]
    jittered_detector.update(
        jittered_candles[0],
        pdc=24200.0,
        levels=[],
        iv_current=15.0,
        strike=24450.0,
    )

    assert jittered_detector._regime_evaluated is True
    assert jittered_detector._regime_score >= 1


def test_regime_range_expansion_uses_the_rolling_window_including_current_candle():
    settings.apply_profile(replace(
        NON_EXPIRY_CONFIG,
        trend_expansion_pdc_extension_pts=10000.0,
        trend_expansion_range_expansion_pts=100.0,
        trend_expansion_vwap_dispersion_pts=10000.0,
        trend_expansion_directional_displacement_pts=10000.0,
    ))
    detector = TrendExpansionDetector()
    detector._candles = [
        OHLCVCandle(datetime(2026, 11, 5, 14, 45), 24300, 24301, 24299, 24300, 1000),
        OHLCVCandle(datetime(2026, 11, 5, 14, 46), 24300, 24301, 24299, 24300, 1000),
        OHLCVCandle(datetime(2026, 11, 5, 14, 47), 24300, 24450, 24299, 24300, 1000),
        OHLCVCandle(datetime(2026, 11, 5, 14, 48), 24300, 24301, 24299, 24300, 1000),
    ]
    detector._cumulative_volume = 4000.0
    detector._cumulative_tp_volume = 24300.0 * 4000.0
    detector._cumulative_tp2_volume = 24300.0 ** 2 * 4000.0

    detector._evaluate_regime(pdc=24300.0)

    assert detector._regime_factors["range_expansion"] is True


def test_reclaim_uses_recent_impulse_at_any_time_of_day():
    settings.apply_profile(NON_EXPIRY_CONFIG)
    detector = TrendExpansionDetector()
    detector._regime_factors = {"directional_displacement": True}
    detector._candles = [
        OHLCVCandle(
            datetime(2026, 11, 5, 14, 0) + timedelta(minutes=i),
            100, 180, 90, 170, 1000,
        )
        for i in range(25)
    ]
    current = OHLCVCandle(datetime(2026, 11, 5, 14, 30), 100, 101, 97, 100, 1000, vwap=100)

    detector._check_reclaim(current, levels=[], allow_signal=False)

    assert detector._dipped_below_vwap is True


def test_rolling_breakout_is_eligible_during_morning():
    settings.apply_profile(replace(
        NON_EXPIRY_CONFIG,
        trend_expansion_min_bbw_expansion=0.0,
    ))
    candles = _session_candles()

    breakout_detector = TrendExpansionDetector()
    signal = None
    for candle in candles:
        signal = breakout_detector.update(
            candle, pdc=24200.0, iv_current=15.0, strike=24450.0
        )
        if signal is not None:
            break
    assert signal is not None
    assert signal.timestamp.time() < datetime(2026, 11, 5, 10, 30).time()


def test_rolling_breakout_is_eligible_late_in_the_session():
    settings.apply_profile(replace(
        NON_EXPIRY_CONFIG,
        trend_expansion_min_regime_score=1,
        trend_expansion_min_bbw_expansion=0.0,
        trend_expansion_iv_filter_enabled=False,
    ))
    detector = TrendExpansionDetector()
    date = datetime(2026, 11, 5)
    for minute in range(25):
        close = 24380.0 + minute * 2.5 if minute < 20 else 24428.0
        detector.update(
            OHLCVCandle(
                date.replace(hour=14, minute=30) + timedelta(minutes=minute),
                close - 1, close + 2, close - 2, close, 1000,
            ),
            pdc=24200.0,
        )

    signal = detector.update(
        OHLCVCandle(date.replace(hour=14, minute=55), 24428, 24436, 24427, 24434, 1500),
        pdc=24200.0,
    )

    assert signal is not None
    assert signal.timestamp.time() == datetime(2026, 11, 5, 14, 55).time()


def test_internal_vwap_used_when_candle_vwap_is_zero():
    """Verify detector computes and uses its own VWAP when candle.vwap is default 0.0."""
    settings.apply_profile(replace(
        NON_EXPIRY_CONFIG,
        trend_expansion_min_bbw_expansion=0.0,
    ))
    detector = TrendExpansionDetector()

    # Pass candles with default vwap=0.0
    zero_vwap_candles = [
        replace(c, vwap=0.0) for c in _session_candles()
    ]

    result = None
    for candle in zero_vwap_candles:
        result = detector.update(
            candle, pdc=24200.0, levels=[], iv_current=15.0, strike=24450.0
        )
        if result is not None:
            break

    assert result is not None
    assert result.setup_type == SetupType.TREND_EXPANSION_BREAKOUT


def test_midday_gap_does_not_block_rolling_breakout():
    """Verify an isolated 1-minute data drop does not disable later detection."""
    settings.apply_profile(replace(
        NON_EXPIRY_CONFIG,
        trend_expansion_min_bbw_expansion=0.0,
    ))
    detector = TrendExpansionDetector()
    candles = _session_candles()

    # Introduce a 2-minute gap at 11:45 (drop 11:45 candle)
    candles_with_midday_drop = [
        c for c in candles if c.timestamp.strftime("%H:%M") != "11:45"
    ]

    result = None
    for candle in candles_with_midday_drop:
        allow_signal = candle.timestamp.strftime("%H:%M") >= "12:30"
        result = detector.update(
            candle, pdc=24200.0, levels=[], allow_signal=allow_signal,
            iv_current=15.0, strike=24450.0,
        )
        if result is not None:
            break

    assert result is not None
    assert result.setup_type == SetupType.TREND_EXPANSION_BREAKOUT


def test_suppressed_reclaim_resets_state_without_candle_vwap():
    """Verify internal VWAP qualifies a suppressed reclaim and its sweep state resets."""
    start_time = datetime(2026, 11, 5, 9, 15)
    detector = TrendExpansionDetector()
    detector._session_date = start_time.date()
    detector._regime_evaluated = True
    detector._regime_score = 3
    detector._trades_today = 0
    detector._ema9 = 24400.0
    detector._ema20 = 24390.0

    # Add morning candles to establish impulse: 24300 to 24420
    for i in range(61):
        detector._candles.append(
            OHLCVCandle(
                timestamp=start_time + timedelta(minutes=i),
                open=24300.0, high=24420.0, low=24300.0, close=24400.0, volume=1000, vwap=24350.0
            )
        )
    detector._cumulative_volume = 100000.0
    detector._cumulative_tp_volume = 24350.0 * 100000.0

    # Candle dipping below VWAP (sweep low = 24340, close = 24345 < vwap 24350)
    dip_candle = OHLCVCandle(
        timestamp=datetime(2026, 11, 5, 10, 35),
        open=24352.0, high=24352.0, low=24340.0, close=24345.0, volume=1000, vwap=0.0
    )
    detector.update(dip_candle, pdc=24200.0, allow_signal=False)
    assert detector._dipped_below_vwap is True
    assert detector._sweep_low == 24340.0

    # Reclaim candle that meets all criteria, but allow_signal is False (e.g. cooldown active)
    reclaim_candle = OHLCVCandle(
        timestamp=datetime(2026, 11, 5, 10, 45),
        open=24346.0, high=24390.0, low=24346.0, close=24385.0, volume=1000, vwap=0.0
    )
    sig = detector.update(reclaim_candle, pdc=24200.0, allow_signal=False)
    assert sig is None
    # State MUST be reset so it cannot leak and trigger late
    assert detector._dipped_below_vwap is False
    assert detector._sweep_low == float("inf")


def test_trend_expansion_breakout_suppressed_by_vol_crush():
    """Verify breakout is suppressed when IV velocity detects institutional vol crush."""
    settings.apply_profile(replace(
        NON_EXPIRY_CONFIG,
        trend_expansion_min_bbw_expansion=0.0,
        trend_expansion_iv_filter_enabled=True,
    ))
    detector = TrendExpansionDetector()
    candles = _session_candles()

    # Build valid history without consuming the daily signal allowance.
    result = None
    for candle in candles:
        time_str = candle.timestamp.strftime("%H:%M")
        if time_str < "12:30":
            detector.update(
                candle, pdc=24200.0, levels=[], allow_signal=False,
                iv_current=15.0, strike=24450.0,
            )
        elif time_str == "12:30":
            # IV dumps from 15.0 to 14.0 on the candidate candle.
            result = detector.update(candle, pdc=24200.0, levels=[], iv_current=14.0, strike=24450.0)
            break

    # Because IV dumped from 15.0 to 14.0 (d1 = -1.0 <= -0.30), VOL_CRUSH_BULL_TRAP suppresses the signal
    assert result is None


def test_trend_expansion_breakout_fails_closed_without_fresh_iv_history():
    settings.apply_profile(replace(
        NON_EXPIRY_CONFIG,
        trend_expansion_min_bbw_expansion=0.0,
        trend_expansion_iv_filter_enabled=True,
    ))
    detector = TrendExpansionDetector()
    result = None

    for candle in _session_candles():
        if candle.timestamp.strftime("%H:%M") == "12:30":
            result = detector.update(
                candle, pdc=24200.0, iv_current=15.0, strike=24450.0
            )
            break
        detector.update(candle, pdc=24200.0, allow_signal=False)

    assert result is None


@pytest.mark.parametrize("iv_current", [None, 0.0, float("nan"), float("inf")])
def test_trend_expansion_breakout_fails_closed_without_valid_iv(iv_current):
    settings.apply_profile(replace(
        NON_EXPIRY_CONFIG,
        trend_expansion_min_bbw_expansion=0.0,
        trend_expansion_iv_filter_enabled=True,
    ))
    detector = TrendExpansionDetector()
    result = None

    for candle in _session_candles():
        if candle.timestamp.strftime("%H:%M") == "12:30":
            result = detector.update(
                candle, pdc=24200.0, levels=[], iv_current=iv_current
            )
            break
        detector.update(
            candle, pdc=24200.0, levels=[], allow_signal=False,
            iv_current=15.0, strike=24450.0,
        )

    assert result is None


def _setup_reclaim_detector(
    impulse_candles: list[OHLCVCandle],
    *,
    vwap: float,
    ema9: float,
    ema20: float,
    directional_displacement: bool = True,
) -> TrendExpansionDetector:
    detector = TrendExpansionDetector()
    detector._session_date = impulse_candles[0].timestamp.date()
    detector._candles = list(impulse_candles)
    detector._regime_evaluated = True
    detector._regime_score = 3
    detector._regime_factors = {
        "prior_close_extension": True,
        "range_expansion": True,
        "vwap_dispersion": False,
        "directional_displacement": directional_displacement,
    }
    detector._ema9 = ema9
    detector._ema20 = ema20
    detector._cumulative_volume = 100_000.0
    detector._cumulative_tp_volume = vwap * 100_000.0
    detector._cumulative_tp2_volume = (vwap ** 2 + 100.0) * 100_000.0
    return detector


def test_reclaim_rejects_non_chronological_opening_spike_selloff_6030():
    """Replay #6030: opening spike high before selloff low must not qualify as upward impulse."""
    settings.apply_profile(NON_EXPIRY_CONFIG)
    start_time = datetime(2026, 11, 27, 9, 15)
    # Bar 0 opens at 25830, spikes to 25909.15, then sells off to 25804.0 at bar 22 before bouncing to 25834.
    candles = []
    for i in range(25):
        ts = start_time + timedelta(minutes=i)
        if i == 0:
            candles.append(OHLCVCandle(ts, 25830.0, 25909.15, 25825.0, 25895.0, 1000, vwap=25860.0))
        elif i < 22:
            px = 25895.0 - i * 4.0
            candles.append(OHLCVCandle(ts, px + 2.0, px + 4.0, px - 2.0, px, 1000, vwap=25860.0))
        elif i == 22:
            candles.append(OHLCVCandle(ts, 25812.0, 25814.0, 25804.0, 25808.0, 1000, vwap=25850.0))
        else:
            px = 25810.0 + (i - 22) * 12.0
            candles.append(OHLCVCandle(ts, px - 5.0, px + 2.0, px - 6.0, px, 1000, vwap=25850.0))

    detector = _setup_reclaim_detector(
        candles, vwap=25850.0, ema9=25855.0, ema20=25850.0, directional_displacement=True
    )
    detector._dipped_below_vwap = True
    detector._sweep_low = 25845.0

    bounce = OHLCVCandle(
        datetime(2026, 11, 27, 9, 46),
        open=25848.0, high=25868.0, low=25846.0, close=25865.0, volume=1000, vwap=25850.0,
    )
    sig = detector._check_reclaim(bounce, levels=[], allow_signal=True)

    assert sig is None
    assert detector._dipped_below_vwap is False
    assert detector._sweep_low == float("inf")


def test_reclaim_rejects_red_breakdown_candle_1360_and_caps_t1_on_green_reclaim():
    """Replay #1360: red breakdown close above VWAP is rejected; valid green reclaim caps T1 and marks non-executable."""
    settings.apply_profile(NON_EXPIRY_CONFIG)
    start_time = datetime(2026, 12, 1, 9, 15)
    # Chronological impulse: low 25940 at bar 0 -> high 26080 at bar 20 -> pullback to 26020 at bar 24.
    candles = []
    for i in range(25):
        ts = start_time + timedelta(minutes=i)
        if i <= 20:
            low = 25940.0 + i * 6.0
            high = 25950.0 + i * 6.5
            candles.append(OHLCVCandle(ts, low + 2.0, high, low, high - 2.0, 1000, vwap=25998.5))
        else:
            px = 26070.0 - (i - 20) * 12.5
            candles.append(OHLCVCandle(ts, px + 3.0, px + 5.0, px - 3.0, px, 1000, vwap=25998.5))

    detector = _setup_reclaim_detector(
        candles, vwap=25998.5, ema9=26015.0, ema20=26005.0, directional_displacement=True
    )
    # Dip candle sets sweep below VWAP (retrace = 26080 - 25990 = 90 / 140 = 64.3%, within 35%-68%)
    dip = OHLCVCandle(
        datetime(2026, 12, 1, 9, 47),
        open=26005.0, high=26006.0, low=25990.0, close=25995.0, volume=1000, vwap=25998.5,
    )
    assert detector._check_reclaim(dip, levels=[], allow_signal=True) is None
    assert detector._dipped_below_vwap is True

    # #1360 red breakdown candle: close 26009.4 > vwap 25998.5, but open 26021.1 > close 26009.4
    red_breakdown = OHLCVCandle(
        datetime(2026, 12, 1, 9, 48),
        open=26021.1, high=26021.1, low=25997.15, close=26009.4, volume=1000, vwap=25998.5,
    )
    assert detector._check_reclaim(red_breakdown, levels=[], allow_signal=True) is None

    # Green upper-wick rejection candle closing in lower half ((26002-25998)/(26020-25998) = 0.18 < 0.5)
    shooting_star = OHLCVCandle(
        datetime(2026, 12, 1, 9, 49),
        open=26000.0, high=26020.0, low=25998.0, close=26002.0, volume=1000, vwap=25998.5,
    )
    assert detector._check_reclaim(shooting_star, levels=[], allow_signal=True) is None

    # Valid green bullish reclaim candle closing in upper half of range
    green_reclaim = OHLCVCandle(
        datetime(2026, 12, 1, 9, 50),
        open=26000.0, high=26015.0, low=25998.0, close=26012.0, volume=1000, vwap=25998.5,
    )
    sig = detector._check_reclaim(green_reclaim, levels=[], allow_signal=True)
    assert sig is not None
    assert sig.setup_type == SetupType.TREND_EXPANSION_RECLAIM
    assert sig.target_1 == pytest.approx(26012.0 + settings.trend_expansion_reclaim_max_t1_pts)
    assert sig.market_context["execution_eligible"] is True
    assert sig.market_context.get("signal_mode") != "MANUAL_SIGNAL_REFERENCE"


def test_reclaim_resets_stale_sweep_when_regime_or_impulse_invalidates():
    """Active sweep must reset when directional_displacement drops or regime falls below minimum."""
    settings.apply_profile(NON_EXPIRY_CONFIG)
    start_time = datetime(2026, 12, 1, 9, 15)
    candles = [
        OHLCVCandle(
            start_time + timedelta(minutes=i),
            25940.0 + i * 5.0,
            25950.0 + i * 5.0,
            25935.0 + i * 5.0,
            25948.0 + i * 5.0,
            1000,
            vwap=25995.0,
        )
        for i in range(25)
    ]
    detector = _setup_reclaim_detector(
        candles, vwap=25995.0, ema9=26010.0, ema20=26000.0, directional_displacement=True
    )

    dip = OHLCVCandle(
        datetime(2026, 12, 1, 9, 40),
        open=25998.0, high=26000.0, low=25985.0, close=25990.0, volume=1000, vwap=25995.0,
    )
    assert detector._check_reclaim(dip, levels=[], allow_signal=True) is None
    assert detector._dipped_below_vwap is True
    assert detector._sweep_bars == 1

    # Lose directional_displacement -> stale sweep resets immediately
    detector._regime_factors["directional_displacement"] = False
    next_bar = OHLCVCandle(
        datetime(2026, 12, 1, 9, 41),
        open=25992.0, high=25994.0, low=25988.0, close=25991.0, volume=1000, vwap=25995.0,
    )
    assert detector._check_reclaim(next_bar, levels=[], allow_signal=True) is None
    assert detector._dipped_below_vwap is False
    assert detector._sweep_low == float("inf")
    assert detector._sweep_bars == 0

    # Also verify update() resets sweep when regime score drops below min_regime_score
    detector._dipped_below_vwap = True
    detector._sweep_low = 25985.0
    detector._sweep_bars = 2
    assert detector.update(
        OHLCVCandle(datetime(2026, 12, 1, 9, 42), 25991.0, 25995.0, 25989.0, 25993.0, 1000),
        pdc=None,
    ) is None
    assert detector._dipped_below_vwap is False
    assert detector._sweep_low == float("inf")
    assert detector._sweep_bars == 0


def test_reclaim_rejects_when_directional_displacement_is_false():
    """Morning gap + range expansion without directional displacement must not trigger reclaim."""
    settings.apply_profile(NON_EXPIRY_CONFIG)
    start_time = datetime(2026, 11, 27, 9, 15)
    # Morning gap above pdc=25800 with range >= 85 pts (25905..25995), but net displacement < 45 pts.
    candles = []
    for i in range(25):
        ts = start_time + timedelta(minutes=i)
        if i <= 2:
            candles.append(OHLCVCandle(ts, 25950.0, 25955.0, 25905.0, 25930.0, 1000, vwap=25948.0))
        elif i <= 20:
            px = 25930.0 + (i - 2) * 3.5
            candles.append(OHLCVCandle(ts, px - 2.0, px + 2.0, px - 3.0, px, 1000, vwap=25948.0))
        else:
            px = 25955.0 + (i - 21) * 1.0
            candles.append(OHLCVCandle(ts, px - 1.0, px + 2.0, px - 2.0, px, 1000, vwap=25948.0))

    detector = TrendExpansionDetector()
    for candle in candles:
        detector.update(candle, pdc=25800.0, allow_signal=False)

    assert detector._regime_score >= 2
    assert detector._regime_factors["directional_displacement"] is False

    dip = OHLCVCandle(
        datetime(2026, 11, 27, 9, 40),
        open=25952.0, high=25953.0, low=25942.0, close=25945.0, volume=1000, vwap=25948.0,
    )
    detector.update(dip, pdc=25800.0, allow_signal=True)

    reclaim = OHLCVCandle(
        datetime(2026, 11, 27, 9, 41),
        open=25945.0, high=25965.0, low=25944.0, close=25962.0, volume=1000, vwap=25948.0,
    )
    sig = detector.update(reclaim, pdc=25800.0, allow_signal=True)
    assert detector._regime_factors["directional_displacement"] is False
    assert sig is None


def test_reclaim_sweep_expires_after_max_pullback_bars():
    """Active sweep below VWAP must expire after trend_expansion_reclaim_max_pullback_bars."""
    settings.apply_profile(NON_EXPIRY_CONFIG)
    start_time = datetime(2026, 12, 1, 9, 15)
    candles = [
        OHLCVCandle(
            start_time + timedelta(minutes=i),
            25940.0 + i * 5.0,
            25950.0 + i * 5.0,
            25935.0 + i * 5.0,
            25948.0 + i * 5.0,
            1000,
            vwap=25995.0,
        )
        for i in range(25)
    ]
    detector = _setup_reclaim_detector(
        candles, vwap=25995.0, ema9=26010.0, ema20=26000.0, directional_displacement=True
    )

    dip = OHLCVCandle(
        datetime(2026, 12, 1, 9, 40),
        open=25998.0, high=26000.0, low=25985.0, close=25990.0, volume=1000, vwap=25995.0,
    )
    assert detector._check_reclaim(dip, levels=[], allow_signal=True) is None
    assert detector._dipped_below_vwap is True

    max_bars = settings.trend_expansion_reclaim_max_pullback_bars
    for offset in range(1, max_bars + 1):
        bar = OHLCVCandle(
            datetime(2026, 12, 1, 9, 40) + timedelta(minutes=offset),
            open=25992.0, high=25994.0, low=25988.0, close=25991.0, volume=1000, vwap=25995.0,
        )
        assert detector._check_reclaim(bar, levels=[], allow_signal=True) is None

    assert detector._dipped_below_vwap is False
    assert detector._sweep_low == float("inf")
    assert detector._sweep_bars == 0


@pytest.mark.asyncio
async def test_dispatcher_rejects_manual_signal_reference_without_execution_eligible():
    """SignalDispatcher must reject MANUAL_SIGNAL_REFERENCE even if execution_eligible is unset."""
    from types import SimpleNamespace
    from execution.order_manager import OrderManager
    from execution.signal_dispatch import SignalDispatcher

    signal = AresSignal(
        setup_type=SetupType.TREND_EXPANSION_RECLAIM,
        direction=Direction.BULLISH,
        trigger_price=26012.0,
        stop_loss=25987.0,
        target_1=26047.0,
        target_2=26082.0,
        confidence="MEDIUM",
        reasons=["test"],
        timestamp=datetime(2026, 12, 1, 9, 49),
        strike_to_trade=26000,
        option_type="CE",
        use_detector_levels=True,
        market_context={"signal_mode": "MANUAL_SIGNAL_REFERENCE"},
    )
    signal.bracket = SimpleNamespace(is_valid=True)
    dispatcher = SignalDispatcher(OrderManager(), SimpleNamespace(active_trades=[]))

    dispatched = await dispatcher.dispatch(signal, spot=26012.0, full_chain=[])

    assert dispatched is False
    assert signal.trade_binding_status == "NON_EXECUTABLE_SETUP"


def _setup_breakout_detector(
    base_candles: list[OHLCVCandle],
    *,
    vwap: float,
    vwap_std: float,
    ema20: float,
    directional_displacement: bool = True,
    strike: float = 25250.0,
) -> TrendExpansionDetector:
    detector = TrendExpansionDetector()
    detector._session_date = base_candles[0].timestamp.date()
    detector._candles = list(base_candles)
    detector._regime_evaluated = True
    detector._regime_factors = {
        "prior_close_extension": True,
        "range_expansion": True,
        "vwap_dispersion": True,
        "directional_displacement": directional_displacement,
    }
    detector._regime_score = sum(detector._regime_factors.values())
    detector._ema9 = ema20 + 10.0
    detector._ema20 = ema20
    detector._bbw_history = [1.0] * 20
    detector._cumulative_volume = 100_000.0
    detector._cumulative_tp_volume = vwap * 100_000.0
    detector._cumulative_tp2_volume = (vwap ** 2 + vwap_std ** 2) * 100_000.0
    last_ts = base_candles[-1].timestamp
    for offset, iv_val in ((3, 14.8), (2, 14.9), (1, 15.0), (0, 15.1)):
        detector._iv_history.append((last_ts - timedelta(minutes=offset), iv_val, strike))
    return detector


def _rising_breakout_base(
    start_time: datetime = datetime(2026, 11, 19, 10, 28),
    start_price: float = 25200.0,
    end_price: float = 25260.0,
) -> list[OHLCVCandle]:
    candles = []
    step = (end_price - start_price) / 24.0
    for i in range(25):
        ts = start_time + timedelta(minutes=i)
        px = start_price + i * step
        candles.append(
            OHLCVCandle(
                ts,
                open=px - 1.0,
                high=px + 2.0,
                low=max(px - 2.0, 25245.0 if i >= 5 else px - 2.0),
                close=px,
                volume=1000,
                vwap=25225.0,
            )
        )
    return candles


def test_breakout_rejects_overextended_climax_2177():
    """Replay #2177 and verify each anti-chase & directional-regime breakout gate."""
    settings.apply_profile(NON_EXPIRY_CONFIG)

    # 1. Exact #2177 replay: +91.9 pts above VWAP, vwap_zscore=1.65, directional_displacement=False
    base_2177 = _rising_breakout_base(start_price=25290.0, end_price=25305.0)
    detector_2177 = _setup_breakout_detector(
        base_2177,
        vwap=25228.7,
        vwap_std=91.9 / 1.65,
        ema20=25295.0,
        directional_displacement=False,
        strike=25350.0,
    )
    candle_2177 = OHLCVCandle(
        datetime(2026, 11, 19, 10, 53),
        open=25302.0,
        high=25322.0,
        low=25301.0,
        close=25320.6,
        volume=2000,
        vwap=25228.7,
    )
    detector_2177._candles.append(candle_2177)
    assert (
        detector_2177._check_breakout(
            candle_2177, levels=[], iv_current=15.3, strike=25350.0
        )
        is None
    )

    # Baseline valid breakout candidate (confirming helper passes all other gates)
    base = _rising_breakout_base()
    candidate = OHLCVCandle(
        datetime(2026, 11, 19, 10, 53),
        open=25260.0,
        high=25272.0,
        low=25259.0,
        close=25270.0,
        volume=1500,
        vwap=25225.0,
    )
    baseline = _setup_breakout_detector(
        base, vwap=25225.0, vwap_std=40.0, ema20=25250.0, directional_displacement=True
    )
    baseline._candles.append(candidate)
    assert (
        baseline._check_breakout(candidate, levels=[], iv_current=15.3, strike=25250.0)
        is not None
    )

    # 2. directional_displacement=False alone rejects breakout
    no_disp = _setup_breakout_detector(
        base, vwap=25225.0, vwap_std=40.0, ema20=25250.0, directional_displacement=False
    )
    no_disp._candles.append(candidate)
    assert no_disp._check_breakout(candidate, levels=[], iv_current=15.3, strike=25250.0) is None

    # 3. Downward base window (base[-1].close < base[0].open) rejects breakout
    down_base = list(base)
    down_base[0] = replace(down_base[0], open=25265.0)
    down_det = _setup_breakout_detector(
        down_base, vwap=25225.0, vwap_std=40.0, ema20=25250.0, directional_displacement=True
    )
    down_det._candles.append(candidate)
    assert down_det._check_breakout(candidate, levels=[], iv_current=15.3, strike=25250.0) is None

    # 4. Red/flat breakout candle (candle.close <= candle.open) rejects breakout
    red_candle = replace(candidate, open=25272.0, close=25270.0)
    red_det = _setup_breakout_detector(
        base, vwap=25225.0, vwap_std=40.0, ema20=25250.0, directional_displacement=True
    )
    red_det._candles.append(red_candle)
    assert red_det._check_breakout(red_candle, levels=[], iv_current=15.3, strike=25250.0) is None

    # 5. vwap_zscore > 1.45 (with extension 45.0 <= 65.0) rejects breakout
    high_z = _setup_breakout_detector(
        base, vwap=25225.0, vwap_std=25.0, ema20=25250.0, directional_displacement=True
    )
    high_z._candles.append(candidate)
    assert high_z._check_breakout(candidate, levels=[], iv_current=15.3, strike=25250.0) is None

    # 6. VWAP extension > 65.0 pts (with vwap_zscore = 70 / 60 = 1.17 <= 1.45) rejects breakout
    overextended = _setup_breakout_detector(
        base, vwap=25200.0, vwap_std=60.0, ema20=25250.0, directional_displacement=True
    )
    overextended._candles.append(candidate)
    assert overextended._check_breakout(candidate, levels=[], iv_current=15.3, strike=25250.0) is None


def test_breakout_rejects_close_overhead_resistance_and_allows_clear_room():
    """Breakout within 25 pts below PDH/OI wall resistance is rejected; >= 25 pts passes."""
    settings.apply_profile(NON_EXPIRY_CONFIG)
    base = _rising_breakout_base()
    candidate = OHLCVCandle(
        datetime(2026, 11, 19, 10, 53),
        open=25260.0,
        high=25272.0,
        low=25259.0,
        close=25270.0,
        volume=1500,
        vwap=25225.0,
    )

    for source in ("PDH", "OI_WALL"):
        detector = _setup_breakout_detector(
            base, vwap=25225.0, vwap_std=40.0, ema20=25250.0, directional_displacement=True
        )
        detector._candles.append(candidate)
        close_resistance = [ResistanceLevel(price=25285.0, source=source, strength=3)]
        assert (
            detector._check_breakout(
                candidate, levels=close_resistance, iv_current=15.3, strike=25250.0
            )
            is None
        )

    # Resistance >= 25 pts overhead or below close does not block breakout
    clear_detector = _setup_breakout_detector(
        base, vwap=25225.0, vwap_std=40.0, ema20=25250.0, directional_displacement=True
    )
    clear_detector._candles.append(candidate)
    clear_levels = [
        ResistanceLevel(price=25260.0, source="PDH", strength=2),
        ResistanceLevel(price=25300.0, source="OI_WALL", strength=3),
    ]
    sig = clear_detector._check_breakout(
        candidate, levels=clear_levels, iv_current=15.3, strike=25250.0
    )
    assert sig is not None
    assert sig.setup_type == SetupType.TREND_EXPANSION_BREAKOUT


def test_trend_expansion_t2_skips_cramped_structural_level_near_t1():
    """Structural levels within structural_target_min_distance_pts past T1 must not collapse T2."""
    detector = TrendExpansionDetector()
    candle = OHLCVCandle(
        datetime(2026, 12, 7, 11, 1),
        open=25745.0,
        high=25765.0,
        low=25743.0,
        close=25763.7,
        volume=1000,
        vwap=25740.0,
    )
    # T1 = 25798.7; 25800.0 is only 1.3 pts above T1 (<20 pts) -> must skip to 25850.0
    sig = detector._build_signal(
        candle=candle,
        levels=[
            ResistanceLevel(price=25800.0, source="oi_wall_ce", strength=2),
            ResistanceLevel(price=25850.0, source="oi_wall_ce", strength=2),
        ],
        setup_type=SetupType.TREND_EXPANSION_BREAKOUT,
        setup_name="ROLLING_BREAKOUT",
        stop_loss=25733.7,
        target_1=25798.7,
        reasons=[],
    )
    assert sig.target_2 == pytest.approx(25850.0)

    # If only cramped level exists beyond T1, fall back to trend_expansion_target_2_fallback_pts
    sig_fb = detector._build_signal(
        candle=candle,
        levels=[ResistanceLevel(price=25800.0, source="oi_wall_ce", strength=2)],
        setup_type=SetupType.TREND_EXPANSION_BREAKOUT,
        setup_name="ROLLING_BREAKOUT",
        stop_loss=25733.7,
        target_1=25798.7,
        reasons=[],
    )
    assert sig_fb.target_2 == pytest.approx(25763.7 + 70.0)

    # Zero clearance config must still enforce strict target_2 > target_1
    prev_gap = settings.structural_target_min_distance_pts
    try:
        settings.structural_target_min_distance_pts = 0.0
        sig_zero = detector._build_signal(
            candle=candle,
            levels=[
                ResistanceLevel(price=25798.7, source="oi_wall_ce", strength=2),
                ResistanceLevel(price=25850.0, source="oi_wall_ce", strength=2),
            ],
            setup_type=SetupType.TREND_EXPANSION_BREAKOUT,
            setup_name="ROLLING_BREAKOUT",
            stop_loss=25733.7,
            target_1=25798.7,
            reasons=[],
        )
        assert sig_zero.target_2 == pytest.approx(25850.0)
    finally:
        settings.structural_target_min_distance_pts = prev_gap
