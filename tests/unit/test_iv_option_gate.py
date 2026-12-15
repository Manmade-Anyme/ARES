"""TDD tests for TASK-20261215b: Unified Real-Time IV & Option Responsiveness Gate."""

from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from config import settings
from config_profiles import EXPIRY_CONFIG, NON_EXPIRY_CONFIG, TuningConfig
from detectors.oi_wall_entry import OIWallEntryFilter
from engine import AresEngine
from iv_option_gate import (
    ContractHistoryTracker,
    IVOptionGateResult,
    evaluate_iv_option_gate,
)
from ml_signal.collector import MLCollector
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

IST = ZoneInfo("Asia/Kolkata")
BASE_TS = datetime(2026, 12, 15, 10, 0, tzinfo=IST)
EXPIRY_STR = "2026-12-15"


def _chain_row(
    strike: int,
    spot: float,
    *,
    ce_ltp: float = 100.0,
    ce_iv: float = 16.0,
    ce_delta: float = 0.50,
    ce_vega: float = 4.0,
    pe_ltp: float = 100.0,
    pe_iv: float = 16.0,
    pe_delta: float = -0.50,
    pe_vega: float = 4.0,
    expiry: str = EXPIRY_STR,
) -> dict:
    return {
        "strike": strike,
        "expiry_date": expiry,
        "underlying_spot": spot,
        "ce_security_id": str(50000 + strike),
        "pe_security_id": str(60000 + strike),
        "ce_ltp": ce_ltp,
        "ce_bid": ce_ltp - 0.5,
        "ce_ask": ce_ltp + 0.5,
        "ce_iv": ce_iv,
        "ce_delta": ce_delta,
        "ce_gamma": 0.002,
        "ce_theta": -50.0,
        "ce_vega": ce_vega,
        "pe_ltp": pe_ltp,
        "pe_bid": pe_ltp - 0.5,
        "pe_ask": pe_ltp + 0.5,
        "pe_iv": pe_iv,
        "pe_delta": pe_delta,
        "pe_gamma": 0.002,
        "pe_theta": -50.0,
        "pe_vega": pe_vega,
    }


def _make_atm(
    spot: float,
    *,
    strike: int | None = None,
    ce_iv: float = 16.0,
    pe_iv: float = 16.0,
    ce_ltp: float = 100.0,
    pe_ltp: float = 100.0,
    ce_delta: float = 0.50,
    pe_delta: float = -0.50,
    ce_vega: float = 4.0,
    pe_vega: float = 4.0,
) -> ATMStrikes:
    k = strike if strike is not None else int(round(spot / 50.0) * 50)
    return ATMStrikes(
        spot_price=spot,
        ce=OptionRow(
            strike=k,
            option_type="CE",
            ltp=ce_ltp,
            iv=ce_iv,
            delta=ce_delta,
            gamma=0.002,
            theta=-50.0,
            vega=ce_vega,
        ),
        pe=OptionRow(
            strike=k,
            option_type="PE",
            ltp=pe_ltp,
            iv=pe_iv,
            delta=pe_delta,
            gamma=0.002,
            theta=-50.0,
            vega=pe_vega,
        ),
    )


def _make_signal(
    direction: Direction = Direction.BEARISH,
    setup_type: SetupType = SetupType.OI_WALL_REJECTION,
    spot: float = 25900.0,
    ts: datetime | None = None,
) -> AresSignal:
    t = ts or (BASE_TS + timedelta(minutes=20))
    sign = 1.0 if direction == Direction.BULLISH else -1.0
    return AresSignal(
        setup_type=setup_type,
        direction=direction,
        trigger_price=spot,
        stop_loss=spot - sign * 16.0,
        target_1=spot + sign * 25.0,
        target_2=spot + sign * 40.0,
        confidence="HIGH",
        reasons=["test"],
        timestamp=t,
        strike_to_trade=int(round(spot / 50.0) * 50),
        option_type="CE" if direction == Direction.BULLISH else "PE",
    )


def _feed_series(
    tracker: ContractHistoryTracker,
    steps: list[dict],
    *,
    start_ts: datetime = BASE_TS,
    strikes: tuple[int, ...] = (25850, 25900, 25950),
) -> tuple[list[dict], ATMStrikes, datetime]:
    """Feed 1-minute snapshots into tracker and return the final (chain, atm, ts)."""
    last_chain: list[dict] = []
    last_atm = _make_atm(25900.0)
    last_ts = start_ts
    for idx, step in enumerate(steps):
        ts = start_ts + timedelta(minutes=idx)
        spot = float(step.get("spot", 25900.0))
        chain = []
        for k in strikes:
            row_kw = dict(step.get("per_strike", {}).get(k, {}))
            for key in (
                "ce_ltp",
                "ce_iv",
                "ce_delta",
                "ce_vega",
                "pe_ltp",
                "pe_iv",
                "pe_delta",
                "pe_vega",
            ):
                if key not in row_kw and key in step:
                    row_kw[key] = step[key]
            chain.append(_chain_row(k, spot, **row_kw))
        atm_strike = int(round(spot / 50.0) * 50)
        atm_row = next((r for r in chain if r["strike"] == atm_strike), chain[0])
        atm = _make_atm(
            spot,
            strike=atm_row["strike"],
            ce_iv=atm_row["ce_iv"],
            pe_iv=atm_row["pe_iv"],
            ce_ltp=atm_row["ce_ltp"],
            pe_ltp=atm_row["pe_ltp"],
            ce_delta=atm_row["ce_delta"],
            pe_delta=atm_row["pe_delta"],
            ce_vega=atm_row["ce_vega"],
            pe_vega=atm_row["pe_vega"],
        )
        tracker.observe(ts, spot, chain, atm=atm)
        last_chain = chain
        last_atm = atm
        last_ts = ts
    return last_chain, last_atm, last_ts


class TestConfigProfilesIVGate:
    def test_gate_defaults_and_expiry_tightening(self):
        assert TuningConfig().iv_option_gate_enabled is True
        assert NON_EXPIRY_CONFIG.iv_option_gate_enabled is True
        assert EXPIRY_CONFIG.iv_option_gate_enabled is True
        assert NON_EXPIRY_CONFIG.iv_gate_vega_bleed_15m_pts == -2.5
        assert EXPIRY_CONFIG.iv_gate_vega_bleed_15m_pts == -2.0
        assert NON_EXPIRY_CONFIG.iv_gate_flat_spot_bleed_pts == -3.5
        assert EXPIRY_CONFIG.iv_gate_flat_spot_bleed_pts == -2.5
        assert not hasattr(TuningConfig(), "iv_option_gate_shadow_only")


class TestPillar1IVVelocityAndFlips:
    def test_healthy_stable_iv_passes(self):
        tracker = ContractHistoryTracker()
        steps = [
            {"spot": 25900.0 + i * 0.5, "ce_iv": 15.0 + i * 0.02, "pe_iv": 15.0 + i * 0.02, "ce_ltp": 100.0 + i * 0.3, "pe_ltp": 100.0 - i * 0.2}
            for i in range(16)
        ]
        chain, atm, ts = _feed_series(tracker, steps)
        sig = _make_signal(Direction.BULLISH, spot=steps[-1]["spot"], ts=ts)
        res = evaluate_iv_option_gate(sig, chain, atm, tracker, NON_EXPIRY_CONFIG)
        assert isinstance(res, IVOptionGateResult)
        assert res.allowed is True
        assert res.reason_code == "IV_HEALTHY"
        assert res.to_dict()["allowed"] is True

    def test_strike_switch_skew_immunity_passes(self):
        """Spot crosses 25875 flipping ATM 25900 -> 25850, while 25850 PE IV is steady -> PASS."""
        tracker = ContractHistoryTracker()
        steps = []
        for i in range(16):
            spot = 25885.0 - i * 0.5 if i < 15 else 25873.0
            steps.append({
                "spot": spot,
                "per_strike": {
                    25900: {"pe_iv": 14.80, "ce_iv": 15.10, "pe_ltp": 110.0 + i * 0.2},
                    25850: {"pe_iv": 13.45, "ce_iv": 14.60, "pe_ltp": 88.0 + (4.0 if i == 15 else 0.0)},
                },
            })
        chain, atm, ts = _feed_series(tracker, steps)
        sig = _make_signal(Direction.BEARISH, SetupType.TREND_CONTINUATION, spot=25873.0, ts=ts)
        res = evaluate_iv_option_gate(sig, chain, atm, tracker, NON_EXPIRY_CONFIG)
        assert res.allowed is True
        assert res.strike == 25850
        assert res.option_type == "PE"

    def test_sustained_15m_iv_and_vega_bleed_vetoes(self):
        """15m IV drift <= -0.50 or vega*drift <= threshold with d1<0, d3<=0 -> VETO."""
        tracker = ContractHistoryTracker()
        steps = []
        for i in range(16):
            iv = 16.5 - i * 0.06  # -0.90 drop over 15m; d1=-0.06, d3=-0.18
            steps.append({
                "spot": 25900.0,
                "ce_iv": iv,
                "pe_iv": iv,
                "ce_ltp": 100.0 - i * 0.1,
                "ce_vega": 4.0,
            })
        chain, atm, ts = _feed_series(tracker, steps)
        sig = _make_signal(Direction.BULLISH, spot=25900.0, ts=ts)
        res = evaluate_iv_option_gate(sig, chain, atm, tracker, EXPIRY_CONFIG)
        assert res.allowed is False
        assert res.reason_code == "SUSTAINED_15M_BLEED"

    def test_expiry_vs_non_expiry_vega_bleed_threshold(self):
        """vega*tr15 = -2.20 passes NON_EXPIRY (-2.5) but vetoes EXPIRY (-2.0)."""
        tracker = ContractHistoryTracker()
        steps = []
        for i in range(16):
            iv = 16.0 - i * 0.032  # tr15 ~ -0.416 (< -0.50 raw, so only vega triggers)
            steps.append({"spot": 25900.0, "ce_iv": iv, "pe_iv": iv, "ce_vega": 5.3, "ce_ltp": 100.0})
        chain, atm, ts = _feed_series(tracker, steps)
        sig = _make_signal(Direction.BULLISH, spot=25900.0, ts=ts)
        res_non_exp = evaluate_iv_option_gate(sig, chain, atm, tracker, NON_EXPIRY_CONFIG)
        res_exp = evaluate_iv_option_gate(sig, chain, atm, tracker, EXPIRY_CONFIG)
        assert res_non_exp.allowed is True
        assert res_exp.allowed is False
        assert res_exp.reason_code == "SUSTAINED_15M_BLEED"

    def test_deep_session_drop_with_active_1m_drop_vetoes(self):
        """Reproduces 2026-12-15 11:45/11:55: session IV -27%, active 1m drop -0.90 -> VETO."""
        tracker = ContractHistoryTracker()
        steps = [{"spot": 25900.0, "ce_iv": 20.0, "pe_iv": 20.0, "pe_ltp": 75.0}]
        for i in range(1, 15):
            steps.append({"spot": 25900.0, "ce_iv": 15.0, "pe_iv": 14.8, "pe_ltp": 58.0})
        steps.append({"spot": 25897.0, "ce_iv": 14.9, "pe_iv": 14.6, "pe_ltp": 58.5})
        steps.append({"spot": 25896.0, "ce_iv": 14.4, "pe_iv": 13.7, "pe_ltp": 58.5})  # +4 pts spot (<6), active 1m drop -0.90
        chain, atm, ts = _feed_series(tracker, steps)
        sig = _make_signal(Direction.BEARISH, SetupType.OI_WALL_REJECTION, spot=25896.0, ts=ts)
        res = evaluate_iv_option_gate(sig, chain, atm, tracker, EXPIRY_CONFIG)
        assert res.allowed is False
        assert res.reason_code == "DEEP_SESSION_IV_CRUSH"

    def test_genuine_1m_iv_flip_overrides_falling_session(self):
        """Reproduces 2026-12-08 14:26: falling session (-30%), genuine 1m flip +0.60 with avg IV up -> PASS."""
        tracker = ContractHistoryTracker()
        steps = [{"spot": 25950.0, "ce_iv": 20.0, "pe_iv": 20.0, "ce_ltp": 110.0}]
        for i in range(1, 15):
            steps.append({"spot": 25950.0, "ce_iv": 13.5, "pe_iv": 13.5, "ce_ltp": 65.0})
        steps.append({"spot": 25952.0, "ce_iv": 13.3, "pe_iv": 13.3, "ce_ltp": 66.0})
        steps.append({"spot": 25960.0, "ce_iv": 14.0, "pe_iv": 13.6, "ce_ltp": 71.0})
        chain, atm, ts = _feed_series(tracker, steps)
        sig = _make_signal(Direction.BULLISH, spot=25960.0, ts=ts)
        res = evaluate_iv_option_gate(sig, chain, atm, tracker, EXPIRY_CONFIG)
        assert res.allowed is True
        assert res.reason_code == "IV_SUDDEN_REBOUND_OVERRIDE"

    def test_3m_iv_flip_overrides_1m_blip(self):
        """Reproduces 2026-12-08 13:09: d3 >= +0.25 overrides single 1m dip -> PASS."""
        tracker = ContractHistoryTracker()
        steps = [{"spot": 25950.0, "ce_iv": 20.0, "pe_iv": 20.0, "ce_ltp": 100.0}]
        for _ in range(12):
            steps.append({"spot": 25950.0, "ce_iv": 14.0, "pe_iv": 14.0, "ce_ltp": 65.0})
        steps.append({"spot": 25950.0, "ce_iv": 13.8, "pe_iv": 13.8, "ce_ltp": 64.0})  # -3m
        steps.append({"spot": 25954.0, "ce_iv": 14.9, "pe_iv": 14.3, "ce_ltp": 68.0})
        steps.append({"spot": 25956.0, "ce_iv": 15.2, "pe_iv": 14.5, "ce_ltp": 70.0})  # -1m
        steps.append({"spot": 25958.0, "ce_iv": 14.5, "pe_iv": 14.3, "ce_ltp": 71.0})  # d1=-0.70, d3=+0.70
        chain, atm, ts = _feed_series(tracker, steps)
        sig = _make_signal(Direction.BULLISH, spot=25958.0, ts=ts)
        res = evaluate_iv_option_gate(sig, chain, atm, tracker, EXPIRY_CONFIG)
        assert res.allowed is True
        assert res.reason_code == "IV_SUDDEN_REBOUND_OVERRIDE"

    def test_fake_single_side_skew_flip_vetoes(self):
        """Side IV flips up +0.35 while overall ATM avg IV STILL drops -> VETO FAKE_SINGLE_SIDE_IV_FLIP."""
        tracker = ContractHistoryTracker()
        steps = [{"spot": 25900.0, "ce_iv": 19.0, "pe_iv": 19.0, "ce_ltp": 90.0}]
        for _ in range(14):
            steps.append({"spot": 25900.0, "ce_iv": 15.0, "pe_iv": 15.0, "ce_ltp": 65.0})
        steps.append({"spot": 25902.0, "ce_iv": 15.35, "pe_iv": 14.20, "ce_ltp": 66.5})  # ce +0.35, avg 15.0 -> 14.775 (-0.225)
        chain, atm, ts = _feed_series(tracker, steps)
        sig = _make_signal(Direction.BULLISH, spot=25902.0, ts=ts)
        res = evaluate_iv_option_gate(sig, chain, atm, tracker, EXPIRY_CONFIG)
        assert res.allowed is False
        assert res.reason_code == "FAKE_SINGLE_SIDE_IV_FLIP"


class TestPillar2OptionResponsiveness:
    def test_dead_or_bleeding_option_on_favorable_spot_vetoes(self):
        """Spot moved +10 pts favorably, yet option LTP fell -> VETO even if d1_iv bounced."""
        tracker = ContractHistoryTracker()
        steps = [
            {"spot": 25900.0, "ce_iv": 16.0, "pe_iv": 16.0, "ce_ltp": 100.0},
            {"spot": 25902.0, "ce_iv": 16.0, "pe_iv": 16.0, "ce_ltp": 99.5},
            {"spot": 25904.0, "ce_iv": 16.0, "pe_iv": 16.0, "ce_ltp": 99.0},
            {"spot": 25907.0, "ce_iv": 15.9, "pe_iv": 15.9, "ce_ltp": 98.5},
            {"spot": 25910.0, "ce_iv": 16.3, "pe_iv": 16.2, "ce_ltp": 99.0},  # +10 spot, -1.0 LTP vs 3m ago!
        ]
        chain, atm, ts = _feed_series(tracker, steps)
        sig = _make_signal(Direction.BULLISH, spot=25910.0, ts=ts)
        res = evaluate_iv_option_gate(sig, chain, atm, tracker, NON_EXPIRY_CONFIG)
        assert res.allowed is False
        assert res.reason_code == "OPTION_BLEEDING_ON_FAVORABLE_SPOT"

    def test_low_delta_capture_with_falling_iv_vetoes(self):
        """Spot moved +10 pts (exp +5.0), option gained +1.2 (24% < 40%) while d3_iv < 0 -> VETO."""
        tracker = ContractHistoryTracker()
        steps = [
            {"spot": 25900.0, "ce_iv": 16.0, "pe_iv": 16.0, "ce_ltp": 100.0},
            {"spot": 25902.0, "ce_iv": 15.95, "pe_iv": 15.95, "ce_ltp": 100.4},
            {"spot": 25905.0, "ce_iv": 15.90, "pe_iv": 15.90, "ce_ltp": 100.8},
            {"spot": 25910.0, "ce_iv": 15.85, "pe_iv": 15.85, "ce_ltp": 101.2},  # d3_iv=-0.15, capture=1.2/5.0=0.24
        ]
        chain, atm, ts = _feed_series(tracker, steps)
        sig = _make_signal(Direction.BULLISH, spot=25910.0, ts=ts)
        res = evaluate_iv_option_gate(sig, chain, atm, tracker, NON_EXPIRY_CONFIG)
        assert res.allowed is False
        assert res.reason_code == "OPTION_LOW_DELTA_CAPTURE"

    def test_strong_option_response_overrides_sustained_15m_bleed(self):
        """Slow 15m bleed only, but option captured >= 75% of +12 spot move -> PASS."""
        tracker = ContractHistoryTracker()
        steps = []
        for i in range(16):
            iv = 16.5 - i * 0.05  # -0.75 over 15m
            spot = 25900.0 - (i - 10) * 2.4 if i >= 10 else 25900.0
            pe_ltp = 100.0 + (i - 10) * 1.1 if i >= 10 else 100.0
            steps.append({"spot": spot, "ce_iv": iv, "pe_iv": iv, "pe_ltp": pe_ltp, "pe_vega": 4.0})
        chain, atm, ts = _feed_series(tracker, steps)
        sig = _make_signal(Direction.BEARISH, spot=steps[-1]["spot"], ts=ts)
        res = evaluate_iv_option_gate(sig, chain, atm, tracker, NON_EXPIRY_CONFIG)
        assert res.allowed is True
        assert res.reason_code == "OPTION_RESPONSIVE_OVERRIDE"

    def test_strong_option_response_does_not_override_deep_session_crush(self):
        """Deep session crush (-25% + active 1m drop) cannot be overridden by OPTION_RESPONSIVE_OVERRIDE."""
        tracker = ContractHistoryTracker()
        steps = [{"spot": 25900.0, "ce_iv": 20.0, "pe_iv": 20.0, "pe_ltp": 90.0}]
        for i in range(1, 13):
            steps.append({"spot": 25900.0, "ce_iv": 15.2, "pe_iv": 15.2, "pe_ltp": 60.0})
        steps.append({"spot": 25900.0, "ce_iv": 15.0, "pe_iv": 15.0, "pe_ltp": 60.0})
        steps.append({"spot": 25894.0, "ce_iv": 14.9, "pe_iv": 14.9, "pe_ltp": 63.0})
        steps.append({"spot": 25888.0, "ce_iv": 14.4, "pe_iv": 14.4, "pe_ltp": 66.0})  # d1=-0.50, capture=1.0
        chain, atm, ts = _feed_series(tracker, steps)
        sig = _make_signal(Direction.BEARISH, spot=25888.0, ts=ts)
        res = evaluate_iv_option_gate(sig, chain, atm, tracker, EXPIRY_CONFIG)
        assert res.allowed is False
        assert res.reason_code == "DEEP_SESSION_IV_CRUSH"

    def test_flat_spot_pure_premium_bleed_vetoes(self):
        """Spot flat (< 6 pts over 5m), 5m IV fell -0.30, option bled -3.0 on EXPIRY -> VETO."""
        tracker = ContractHistoryTracker()
        steps = [
            {"spot": 25900.0, "ce_iv": 15.5, "pe_iv": 15.5, "ce_ltp": 80.0},
            {"spot": 25901.0, "ce_iv": 15.4, "pe_iv": 15.4, "ce_ltp": 79.2},
            {"spot": 25902.0, "ce_iv": 15.35, "pe_iv": 15.35, "ce_ltp": 78.5},
            {"spot": 25901.0, "ce_iv": 15.25, "pe_iv": 15.25, "ce_ltp": 77.8},
            {"spot": 25900.5, "ce_iv": 15.20, "pe_iv": 15.20, "ce_ltp": 77.4},
            {"spot": 25901.0, "ce_iv": 15.15, "pe_iv": 15.15, "ce_ltp": 77.0},  # -3.0 pts in 5m
        ]
        chain, atm, ts = _feed_series(tracker, steps)
        sig = _make_signal(Direction.BULLISH, spot=25901.0, ts=ts)
        res_exp = evaluate_iv_option_gate(sig, chain, atm, tracker, EXPIRY_CONFIG)
        res_non = evaluate_iv_option_gate(sig, chain, atm, tracker, NON_EXPIRY_CONFIG)
        assert res_exp.allowed is False
        assert res_exp.reason_code == "OPTION_BLEEDING_FLAT_SPOT"
        assert res_non.allowed is True  # -3.0 > -3.5 threshold and -3.75% > -6%


class TestTrackerSafetyAndRollover:
    def test_fail_open_on_warmup_empty_chain_disabled_and_bad_values(self):
        tracker = ContractHistoryTracker()
        sig = _make_signal(Direction.BULLISH, spot=25900.0, ts=BASE_TS)
        # Disabled toggle
        disabled = TuningConfig(iv_option_gate_enabled=False)
        assert evaluate_iv_option_gate(sig, [], None, tracker, disabled).reason_code == "GATE_DISABLED"

        # Empty chain & None atm
        res_empty = evaluate_iv_option_gate(sig, [], None, tracker, NON_EXPIRY_CONFIG)
        assert res_empty.allowed is True
        assert res_empty.reason_code == "INSUFFICIENT_DATA"

        # Non-datetime timestamp
        sig_bad_ts = _make_signal(Direction.BULLISH, spot=25900.0, ts=BASE_TS)
        sig_bad_ts.timestamp = "2026-12-15T10:00:00"
        assert evaluate_iv_option_gate(sig_bad_ts, [], _make_atm(25900.0), tracker, NON_EXPIRY_CONFIG).reason_code == "INSUFFICIENT_DATA"

        # Cold start single bar (no prior history)
        chain = [_chain_row(25900, 25900.0)]
        atm = _make_atm(25900.0)
        tracker.observe(BASE_TS, 25900.0, chain, atm=atm)
        # Duplicate timestamp ignored cleanly
        tracker.observe(BASE_TS, 25900.0, chain, atm=atm)
        res_cold = evaluate_iv_option_gate(sig, chain, atm, tracker, NON_EXPIRY_CONFIG)
        assert res_cold.allowed is True
        assert res_cold.reason_code == "INSUFFICIENT_HISTORY"

        # Malformed chain rows + bools + NaNs must never raise
        tracker.observe(
            BASE_TS + timedelta(minutes=1),
            25900.0,
            [
                "not-a-dict",
                {"strike": True, "ce_ltp": 100.0, "ce_iv": 15.0},
                {"strike": 25900, "ce_ltp": float("nan"), "ce_iv": 15.0},
                {"strike": 26500, "ce_ltp": 10.0, "ce_iv": 15.0},  # outside 300-pt band
            ],
            atm=None,
        )

    def test_session_date_rollover_resets_session_high_and_history(self):
        tracker = ContractHistoryTracker()
        day1 = datetime(2026, 12, 14, 15, 0, tzinfo=IST)
        tracker.observe(day1, 25900.0, [_chain_row(25900, 25900.0, ce_iv=25.0, pe_iv=25.0)], _make_atm(25900.0, ce_iv=25.0, pe_iv=25.0))
        assert tracker.session_drop_pct(15.0) == pytest.approx(-40.0)

        day2 = datetime(2026, 12, 15, 9, 20, tzinfo=IST)
        tracker.observe(day2, 25900.0, [_chain_row(25900, 25900.0, ce_iv=15.0, pe_iv=15.0)], _make_atm(25900.0, ce_iv=15.0, pe_iv=15.0))
        assert tracker.session_drop_pct(15.0) == pytest.approx(0.0)
        assert tracker.sample_ago((EXPIRY_STR, 25900, "CE"), day2, 1) is None


def _make_bias(ts: datetime, spot: float = 25900.0) -> OIWallBias:
    return OIWallBias(
        wall_key="CE:25900",
        wall_strike=25900.0,
        wall_option_type="CE",
        direction=Direction.BEARISH,
        trade_option_type="PE",
        wall_oi=10_000_000,
        wall_oi_change_pct=5.0,
        relative_percentile=95.0,
        first_seen=ts - timedelta(minutes=3),
        last_seen=ts,
        persistence_snapshots=4,
        persistence_duration_seconds=180.0,
        state="RETEST_READY",
        initial_interaction_timestamp=ts - timedelta(minutes=2),
        initial_interaction_price=spot,
        favourable_excursion_pts=20.0,
        reasons=("test wall",),
    )


def _make_telemetry(
    bias: OIWallBias | None,
    entry_status: str,
    filter_state: str,
    rejection_reason: str | None = None,
) -> OIWallTelemetry:
    return OIWallTelemetry(
        bias=bias,
        entry_status=entry_status,
        filter_state=filter_state,
        rejection_reason=rejection_reason,
        initial_interaction_timestamp=bias.initial_interaction_timestamp if bias else None,
        initial_interaction_price=bias.initial_interaction_price if bias else None,
        favourable_excursion_pts=bias.favourable_excursion_pts if bias else None,
        retest_timestamp=None,
        reference_price=25900.0 if bias else None,
        vwap=25902.0 if bias else None,
        opening_range=None,
    )


class TestEngineAndCollectorIntegration:
    def test_engine_blocks_signal_without_cooldown_and_cancels_oi_watch(self):
        engine = AresEngine()
        steps = []
        for i in range(16):
            iv = 17.0 - i * 0.08
            steps.append({"spot": 25900.0, "ce_iv": iv, "pe_iv": iv, "pe_ltp": 90.0, "ce_ltp": 90.0})
        chain, atm, ts = _feed_series(engine.iv_option_tracker, steps, start_ts=BASE_TS)
        tick_ts = ts + timedelta(minutes=1)
        crushed_chain = [_chain_row(25900, 25900.0, pe_iv=15.6, ce_iv=15.6, pe_ltp=88.0)]
        crushed_atm = _make_atm(25900.0, ce_iv=15.6, pe_iv=15.6, ce_ltp=88.0, pe_ltp=88.0)

        bias = _make_bias(tick_ts)
        decision = OIWallEntryDecision(
            status="QUALIFIED",
            wall_key="CE:25900",
            decision_id="dec-1",
            bias=bias,
            telemetry=_make_telemetry(bias, "QUALIFIED", "QUALIFIED"),
            trigger_price=25900.0,
            retest_timestamp=tick_ts,
            rejection_reason=None,
            reference_price=25900.0,
        )
        cand_signal = _make_signal(Direction.BEARISH, SetupType.OI_WALL_REJECTION, spot=25900.0, ts=tick_ts)
        engine.oi_wall_detector.update = MagicMock(return_value=bias)
        engine.oi_wall_filter.update = MagicMock(return_value=decision)
        engine.oi_wall_filter.acknowledge = MagicMock(
            return_value=OIWallEntryDecision(
                status="EXPIRED",
                wall_key="CE:25900",
                decision_id=None,
                bias=bias,
                telemetry=_make_telemetry(bias, "EXPIRED", "EXPIRED", "Rejected by IV & option responsiveness gate"),
                trigger_price=None,
                retest_timestamp=None,
                rejection_reason="Rejected by IV & option responsiveness gate",
                reference_price=25900.0,
            )
        )
        engine.oi_wall_detector.build_signal = MagicMock(return_value=cand_signal)
        engine.oi_wall_detector.release_terminal_wall = MagicMock()

        candle = OHLCVCandle(timestamp=tick_ts, open=25905.0, high=25906.0, low=25898.0, close=25900.0, volume=1000, vwap=25902.0)
        with patch.object(settings, "iv_option_gate_enabled", True):
            emitted = engine.tick(candle, crushed_chain, crushed_atm, levels=[])

        assert emitted is None
        assert engine.last_signal_time is None  # Cooldown NOT consumed
        assert engine.latest_iv_gate_result is not None
        assert engine.latest_iv_gate_result["allowed"] is False
        assert engine.latest_iv_gate_result["reason_code"] == "SUSTAINED_15M_BLEED"
        engine.oi_wall_filter.acknowledge.assert_called_once_with(decision, "REJECTED_BY_IV_GATE")
        engine.oi_wall_detector.release_terminal_wall.assert_called_once_with("CE:25900")

        # Subsequent non-signal tick resets latest_iv_gate_result to None
        engine.oi_wall_detector.update = MagicMock(return_value=None)
        engine.oi_wall_filter.update = MagicMock(
            return_value=OIWallEntryDecision(
                status="NO_WALL",
                wall_key=None,
                decision_id=None,
                bias=None,
                telemetry=_make_telemetry(None, "NO_WALL", "NO_WALL"),
                trigger_price=None,
                retest_timestamp=None,
                rejection_reason=None,
                reference_price=None,
            )
        )
        engine.breakout_detector.update = MagicMock(return_value=None)
        engine.continuation_detector.update = MagicMock(return_value=None)
        engine.iv_breakout_detector.update = MagicMock(return_value=None)
        engine.exhaustion_detector.update = MagicMock(return_value=None)
        next_candle = OHLCVCandle(timestamp=tick_ts + timedelta(minutes=1), open=25900.0, high=25901.0, low=25899.0, close=25900.0, volume=1000, vwap=25900.0)
        assert engine.tick(next_candle, crushed_chain, crushed_atm, levels=[]) is None
        assert engine.latest_iv_gate_result is None

    def test_engine_attaches_gate_result_and_reason_on_override_pass(self):
        engine = AresEngine()
        steps = [{"spot": 25900.0, "ce_iv": 20.0, "pe_iv": 20.0, "ce_ltp": 110.0}]
        for _ in range(15):
            steps.append({"spot": 25900.0, "ce_iv": 13.5, "pe_iv": 13.5, "ce_ltp": 65.0})
        chain, atm, ts = _feed_series(engine.iv_option_tracker, steps, start_ts=BASE_TS)

        tick_ts = ts + timedelta(minutes=1)
        rebound_chain = [_chain_row(25900, 25905.0, ce_iv=14.1, pe_iv=13.9, ce_ltp=69.0)]
        rebound_atm = _make_atm(25905.0, ce_iv=14.1, pe_iv=13.9, ce_ltp=69.0, pe_ltp=62.0)

        cand = _make_signal(Direction.BULLISH, SetupType.TREND_CONTINUATION, spot=25905.0, ts=tick_ts)
        engine.oi_wall_detector.update = MagicMock(return_value=None)
        engine.oi_wall_filter.update = MagicMock(
            return_value=OIWallEntryDecision(
                status="NO_WALL", wall_key=None, decision_id=None, bias=None,
                telemetry=_make_telemetry(None, "NO_WALL", "NO_WALL"),
                trigger_price=None, retest_timestamp=None, rejection_reason=None, reference_price=None,
            )
        )
        engine.breakout_detector.update = MagicMock(return_value=None)
        engine.continuation_detector.update = MagicMock(return_value=cand)

        candle = OHLCVCandle(timestamp=tick_ts, open=25900.0, high=25906.0, low=25899.0, close=25905.0, volume=1000, vwap=25901.0)
        with patch.object(settings, "iv_option_gate_enabled", True):
            emitted = engine.tick(candle, rebound_chain, rebound_atm, levels=[])

        assert emitted is cand
        assert emitted.market_context["iv_option_gate"]["allowed"] is True
        assert emitted.market_context["iv_option_gate"]["reason_code"] == "IV_SUDDEN_REBOUND_OVERRIDE"
        assert any("IV_SUDDEN_REBOUND_OVERRIDE" in r for r in emitted.reasons)

    def test_oi_wall_entry_filter_cancels_delivered_watch_on_iv_gate_reject(self):
        entry_filter = OIWallEntryFilter()
        t0 = BASE_TS
        b1 = _make_bias(t0, spot=25885.0)
        b1 = OIWallBias(**{**b1.__dict__, "persistence_snapshots": 2, "state": "TRACKING"})
        c1 = OHLCVCandle(timestamp=t0, open=25885.0, high=25885.0, low=25865.0, close=25875.0, volume=1000, vwap=25885.0)
        entry_filter.update(b1, c1, [])
        b2 = OIWallBias(**{**b1.__dict__, "last_seen": t0 + timedelta(minutes=1), "persistence_snapshots": 3})
        c2 = OHLCVCandle(timestamp=t0 + timedelta(minutes=1), open=25870.0, high=25872.0, low=25850.0, close=25855.0, volume=1000, vwap=25885.0)
        entry_filter.update(b2, c2, [])
        assert entry_filter.latest_watchlist_event is not None
        entry_filter.acknowledge_watchlist("CE:25900")
        b3 = OIWallBias(**{**b1.__dict__, "last_seen": t0 + timedelta(minutes=2), "persistence_snapshots": 4})
        c3 = OHLCVCandle(timestamp=t0 + timedelta(minutes=2), open=25885.0, high=25888.0, low=25878.0, close=25882.0, volume=1000, vwap=25885.0)
        qualified = entry_filter.update(b3, c3, [])
        assert qualified.status == "QUALIFIED"

        ack = entry_filter.acknowledge(qualified, "REJECTED_BY_IV_GATE")
        assert ack.status == "EXPIRED"
        assert entry_filter.state == "EXPIRED"
        assert "IV & option responsiveness gate" in ack.rejection_reason
        assert len(entry_filter.pending_watchlist_cancellations) == 1

    @pytest.mark.asyncio
    async def test_ml_collector_records_iv_gate_result_only_when_provided(self):
        inserted = []
        with patch("ml_signal.collector.create_client", return_value=MagicMock()), patch(
            "ml_signal.collector._configure_http1_client", side_effect=lambda c: c
        ):
            collector = MLCollector(supabase_url="https://example.supabase.co", supabase_key="test-key")
        collector._insert = lambda rec: inserted.append(rec)
        candle = OHLCVCandle(timestamp=BASE_TS, open=25900.0, high=25905.0, low=25895.0, close=25902.0, volume=1000, vwap=25900.0)
        atm = _make_atm(25902.0)

        await collector.snapshot(
            candle=candle, atm=atm, full_chain=[], levels=[], spot=25902.0, timestamp=BASE_TS, wait_for_completion=True,
        )
        await collector.snapshot(
            candle=candle,
            atm=atm,
            full_chain=[],
            levels=[],
            spot=25902.0,
            timestamp=BASE_TS + timedelta(minutes=1),
            wait_for_completion=True,
            iv_gate_result={"allowed": False, "reason_code": "SUSTAINED_15M_BLEED"},
        )
        import json
        meta0 = json.loads(inserted[0]["meta_features"])
        meta1 = json.loads(inserted[1]["meta_features"])
        assert "iv_option_gate" not in meta0
        assert meta1["iv_option_gate"] == {"allowed": False, "reason_code": "SUSTAINED_15M_BLEED"}

    def test_atm_fallback_and_negative_vega_and_buffer_resolution(self):
        """Covers ATM-only fallback (no full_chain), bad numerics, and expiry fallback lookup."""
        tracker = ContractHistoryTracker()
        for i in range(6):
            ts = BASE_TS + timedelta(minutes=i)
            atm = _make_atm(
                25900.0,
                ce_iv=16.0 - i * 0.25,
                pe_iv=16.0 - i * 0.25,
                ce_ltp=100.0 - i * 0.5,
                ce_vega=-1.0,  # invalid negative vega sanitized to None
            )
            tracker.observe(ts, 25900.0, [], atm=atm)

        sig = _make_signal(Direction.BULLISH, spot=25900.0, ts=BASE_TS + timedelta(minutes=5))
        res = evaluate_iv_option_gate(sig, [], atm, tracker, NON_EXPIRY_CONFIG)
        assert res.allowed is False
        assert res.reason_code == "SUSTAINED_15M_BLEED"

        # Cross-expiry fallback lookup + invalid numeric values
        assert tracker.sample_ago((EXPIRY_STR, 25900, "CE"), BASE_TS + timedelta(minutes=5), 1) is not None
        tracker.observe(
            BASE_TS + timedelta(minutes=6),
            25900.0,
            [_chain_row(25900, 25900.0, ce_vega="bad", ce_delta="bad")],
            atm=None,
        )
        tracker.observe(
            BASE_TS + timedelta(minutes=7),
            25900.0,
            [_chain_row(25900, 25900.0, ce_vega=4.0, ce_delta=0.5)],
            atm=None,
        )
        assert tracker.sample_ago(("", 25900, "CE"), BASE_TS + timedelta(minutes=6), 1) is not None
        assert tracker.sample_ago((EXPIRY_STR, 25900, "CE"), BASE_TS + timedelta(minutes=7), 1) is not None
        assert tracker.sample_ago(("", 29999, "CE"), BASE_TS + timedelta(minutes=7), 1) is None

        # Empty-expiry lookup resolves when only dated expiry buffer exists
        dated_only = ContractHistoryTracker()
        dated_only.observe(BASE_TS, 25900.0, [_chain_row(25900, 25900.0)], atm=None)
        dated_only.observe(BASE_TS + timedelta(minutes=1), 25900.0, [_chain_row(25900, 25900.0)], atm=None)
        assert dated_only.sample_ago(("", 25900, "CE"), BASE_TS + timedelta(minutes=1), 1) is not None
