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
    _same_strike_pair_ivs,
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
        assert not hasattr(TuningConfig(), "iv_gate_sustained_15m_drop")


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
        """Non-0DTE deep session crush and 0DTE crush without 5m spot progress still veto."""
        # 1. Non-0DTE expiry still cannot be overridden by strong_response
        tracker = ContractHistoryTracker()
        steps = [{"spot": 25900.0, "ce_iv": 20.0, "pe_iv": 20.0, "pe_ltp": 90.0}]
        for _ in range(1, 13):
            steps.append({"spot": 25900.0, "ce_iv": 15.2, "pe_iv": 15.2, "pe_ltp": 60.0})
        steps.append({"spot": 25900.0, "ce_iv": 15.0, "pe_iv": 15.0, "pe_ltp": 60.0})
        steps.append({"spot": 25894.0, "ce_iv": 14.9, "pe_iv": 14.9, "pe_ltp": 63.0})
        steps.append({"spot": 25888.0, "ce_iv": 14.4, "pe_iv": 14.4, "pe_ltp": 66.0})  # d1=-0.50, capture=1.0
        start_ts = datetime(2026, 12, 15, 10, 0, tzinfo=IST)
        chain = []
        for idx, step in enumerate(steps):
            t_i = start_ts + timedelta(minutes=idx)
            row = _chain_row(
                25900, step["spot"], ce_iv=step["ce_iv"], pe_iv=step["pe_iv"],
                pe_ltp=step["pe_ltp"], expiry="2026-12-22",
            )
            tracker.observe(t_i, step["spot"], [row], atm=None)
            chain = [row]
        ts = start_ts + timedelta(minutes=len(steps) - 1)
        sig = _make_signal(Direction.BEARISH, spot=25888.0, ts=ts)
        res = evaluate_iv_option_gate(sig, chain, None, tracker, EXPIRY_CONFIG)
        assert res.allowed is False
        assert res.reason_code == "DEEP_SESSION_IV_CRUSH"

        # 2. 0DTE with < 5.0 pts 5m favorable spot progress still vetoes
        t_0dte = ContractHistoryTracker()
        s_weak_5m = [{"spot": 25900.0, "ce_iv": 20.0, "pe_iv": 20.0, "pe_ltp": 90.0}]
        for _ in range(1, 10):
            s_weak_5m.append({"spot": 25900.0, "ce_iv": 15.2, "pe_iv": 15.2, "pe_ltp": 60.0})
        s_weak_5m.append({"spot": 25890.0, "ce_iv": 15.2, "pe_iv": 15.2, "pe_ltp": 65.0})  # -5m: spot 25890
        s_weak_5m.append({"spot": 25894.0, "ce_iv": 15.1, "pe_iv": 15.1, "pe_ltp": 63.0})  # -4m
        s_weak_5m.append({"spot": 25900.0, "ce_iv": 15.0, "pe_iv": 15.0, "pe_ltp": 60.0})  # -3m: spot 25900
        s_weak_5m.append({"spot": 25896.0, "ce_iv": 14.95, "pe_iv": 14.95, "pe_ltp": 62.0})  # -2m
        s_weak_5m.append({"spot": 25894.0, "ce_iv": 14.9, "pe_iv": 14.9, "pe_ltp": 63.0})  # -1m
        s_weak_5m.append({"spot": 25888.0, "ce_iv": 14.4, "pe_iv": 14.4, "pe_ltp": 66.0})  # +12 vs 3m, +2 vs 5m (< 5)
        c2, a2, ts2 = _feed_series(t_0dte, s_weak_5m, start_ts=start_ts)
        res2 = evaluate_iv_option_gate(_make_signal(Direction.BEARISH, spot=25888.0, ts=ts2), c2, a2, t_0dte, EXPIRY_CONFIG)
        assert res2.allowed is False
        assert res2.reason_code == "DEEP_SESSION_IV_CRUSH"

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
        assert engine.latest_iv_gate_result["reason_code"] == "ACUTE_IV_CRUSH"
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
        assert res.reason_code == "ACUTE_IV_CRUSH"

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

        # Empty-expiry lookup resolves to nearest expiry deterministically
        dated_only = ContractHistoryTracker()
        dated_only.observe(BASE_TS, 25900.0, [_chain_row(25900, 25900.0)], atm=None)
        dated_only.observe(BASE_TS + timedelta(minutes=1), 25900.0, [_chain_row(25900, 25900.0)], atm=None)
        assert dated_only.sample_ago(("", 25900, "CE"), BASE_TS + timedelta(minutes=1), 1) is not None

    def test_iv_gate_veto_rolls_back_iv_breakout_and_trend_expansion_daily_locks(self):
        """Vetoed IV_GATED_BREAKOUT / TREND_EXPANSION_* must NOT burn daily detector locks."""
        engine = AresEngine()
        steps = []
        for i in range(16):
            iv = 17.0 - i * 0.08
            steps.append({"spot": 25900.0, "ce_iv": iv, "pe_iv": iv, "ce_ltp": 90.0, "pe_ltp": 90.0})
        _, _, ts = _feed_series(engine.iv_option_tracker, steps, start_ts=BASE_TS)

        tick_ts = ts + timedelta(minutes=1)
        crushed_chain = [_chain_row(25900, 25900.0, ce_iv=15.6, pe_iv=15.6, ce_ltp=88.0, pe_ltp=88.0)]
        crushed_atm = _make_atm(25900.0, ce_iv=15.6, pe_iv=15.6, ce_ltp=88.0, pe_ltp=88.0)

        engine.oi_wall_detector.update = MagicMock(return_value=None)
        engine.oi_wall_filter.update = MagicMock(
            return_value=OIWallEntryDecision(
                status="NO_WALL", wall_key=None, decision_id=None, bias=None,
                telemetry=_make_telemetry(None, "NO_WALL", "NO_WALL"),
                trigger_price=None, retest_timestamp=None, rejection_reason=None, reference_price=None,
            )
        )
        engine.breakout_detector.update = MagicMock(return_value=None)
        engine.continuation_detector.update = MagicMock(return_value=None)

        # 1. IV_GATED_BREAKOUT fired_today=True gets rolled back to False on IV-gate veto
        iv_sig = _make_signal(Direction.BULLISH, SetupType.IV_GATED_BREAKOUT, spot=25900.0, ts=tick_ts)

        def _fire_iv_bo(**_kwargs):
            engine.iv_breakout_detector.fired_today = True
            return iv_sig

        engine.iv_breakout_detector.update = MagicMock(side_effect=_fire_iv_bo)
        candle1 = OHLCVCandle(timestamp=tick_ts, open=25899.0, high=25902.0, low=25898.0, close=25900.0, volume=1000, vwap=25900.0)
        with patch.object(settings, "iv_option_gate_enabled", True), patch.object(settings, "iv_breakout_enabled", True):
            assert engine.tick(candle1, crushed_chain, crushed_atm, levels=[]) is None
        assert engine.iv_breakout_detector.fired_today is False

        # 2. TREND_EXPANSION_BREAKOUT _trades_today=1 gets rolled back to 0 on IV-gate veto
        tick_ts2 = tick_ts + timedelta(minutes=1)
        crushed_chain2 = [_chain_row(25900, 25900.0, ce_iv=15.4, pe_iv=15.4, ce_ltp=87.0, pe_ltp=87.0)]
        crushed_atm2 = _make_atm(25900.0, ce_iv=15.4, pe_iv=15.4, ce_ltp=87.0, pe_ltp=87.0)
        te_sig = _make_signal(Direction.BULLISH, SetupType.TREND_EXPANSION_BREAKOUT, spot=25900.0, ts=tick_ts2)

        def _fire_te(**_kwargs):
            engine.trend_expansion_detector._trades_today += 1
            return te_sig

        engine.iv_breakout_detector.update = MagicMock(return_value=None)
        engine.trend_expansion_detector.update = MagicMock(side_effect=_fire_te)
        candle2 = OHLCVCandle(timestamp=tick_ts2, open=25899.0, high=25902.0, low=25898.0, close=25900.0, volume=1000, vwap=25900.0)
        with patch.object(settings, "iv_option_gate_enabled", True), patch.object(settings, "trend_expansion_enabled", True):
            assert engine.tick(candle2, crushed_chain2, crushed_atm2, levels=[]) is None
        assert engine.trend_expansion_detector._trades_today == 0

    def test_same_strike_d1_avg_iv_immune_to_atm_strike_switch(self):
        """Crossing 25875 makes ATM switch 25900 -> 25850; same-strike CE+PE avg confirms real rebound."""
        tracker = ContractHistoryTracker()
        steps = [{"spot": 25885.0, "ce_iv": 20.0, "pe_iv": 20.0}]
        for i in range(1, 15):
            steps.append({
                "spot": 25880.0,
                "per_strike": {
                    25900: {"ce_iv": 16.0, "pe_iv": 16.0, "pe_ltp": 95.0},
                    25850: {"ce_iv": 13.0, "pe_iv": 13.0, "pe_ltp": 70.0},
                },
            })
        # On final tick, spot drops to 25873 (ATM flips 25900 -> 25850), so rolling ATM avg falls 16.0 -> 13.5,
        # YET on exact contract 25850 both CE (13.0 -> 13.4) and PE (13.0 -> 13.6) rose!
        steps.append({
            "spot": 25873.0,
            "per_strike": {
                25900: {"ce_iv": 16.0, "pe_iv": 16.0, "pe_ltp": 98.0},
                25850: {"ce_iv": 13.4, "pe_iv": 13.6, "pe_ltp": 74.0},
            },
        })
        chain, atm, ts = _feed_series(tracker, steps, strikes=(25850, 25900))
        sig = _make_signal(Direction.BEARISH, SetupType.OI_WALL_REJECTION, spot=25873.0, ts=ts)
        res = evaluate_iv_option_gate(sig, chain, atm, tracker, EXPIRY_CONFIG)
        assert res.allowed is True
        assert res.reason_code == "IV_SUDDEN_REBOUND_OVERRIDE"
        assert res.metrics["d1_avg_iv"] == pytest.approx(0.5)

    def test_rebound_override_summary_formats_floats_and_none_cleanly(self):
        """Summary strings must round floats cleanly and print N/A instead of None."""
        tracker = ContractHistoryTracker()
        steps = [{"spot": 25900.0, "ce_iv": 20.0, "pe_iv": 20.0, "ce_ltp": 110.0}]
        for _ in range(14):
            steps.append({"spot": 25900.0, "ce_iv": 15.0, "pe_iv": 15.0, "ce_ltp": 65.0})
        steps.append({"spot": 25902.0, "ce_iv": 15.35, "pe_iv": 15.35, "ce_ltp": 67.0})
        chain, atm, ts = _feed_series(tracker, steps)
        sig = _make_signal(Direction.BULLISH, spot=25902.0, ts=ts)
        res = evaluate_iv_option_gate(sig, chain, atm, tracker, EXPIRY_CONFIG)
        assert res.reason_code == "IV_SUDDEN_REBOUND_OVERRIDE"
        assert "0.349999" not in res.summary
        assert "None" not in res.summary
        assert "d1=+0.35" in res.summary

        # When 3m snapshot is absent (only 0m, 1m, 2m exist), d3 prints N/A cleanly
        t2 = ContractHistoryTracker()
        short_steps = [
            {"spot": 25900.0, "ce_iv": 20.0, "pe_iv": 20.0, "ce_ltp": 100.0},
            {"spot": 25900.0, "ce_iv": 15.0, "pe_iv": 15.0, "ce_ltp": 70.0},
            {"spot": 25902.0, "ce_iv": 15.40, "pe_iv": 15.40, "ce_ltp": 72.0},
        ]
        c2, a2, ts2 = _feed_series(t2, short_steps)
        res2 = evaluate_iv_option_gate(_make_signal(Direction.BULLISH, spot=25902.0, ts=ts2), c2, a2, t2, EXPIRY_CONFIG)
        assert res2.reason_code == "IV_SUDDEN_REBOUND_OVERRIDE"
        assert "d3=N/A" in res2.summary
        assert "None" not in res2.summary

    def test_multi_expiry_chain_uses_nearest_expiry_for_avg_iv_and_fallback_lookup(self):
        """Multi-expiry full_chain never blends monthly IV into session ATM avg or fallback lookup."""
        tracker = ContractHistoryTracker()
        far_exp = "2026-12-29"
        for i in range(2):
            ts = BASE_TS + timedelta(minutes=i)
            chain = [
                _chain_row(25900, 25900.0, ce_iv=14.0, pe_iv=14.0, expiry=EXPIRY_STR),
                _chain_row(25900, 25900.0, ce_iv=28.0, pe_iv=28.0, expiry=far_exp),
            ]
            tracker.observe(ts, 25900.0, chain, atm=None)
        assert tracker.latest_atm_avg_iv() == pytest.approx(14.0)
        snap = tracker.sample_ago(("", 25900, "CE"), BASE_TS + timedelta(minutes=1), 1)
        assert snap is not None
        assert snap.iv == pytest.approx(14.0)

    def test_engine_observes_iv_tracker_during_opening_filter_and_cooldown(self):
        """iv_option_tracker continues recording during pre-09:30 and cooldown early returns."""
        engine = AresEngine()
        early_ts = datetime(2026, 12, 15, 9, 20, tzinfo=IST)
        c_early = OHLCVCandle(timestamp=early_ts, open=25900.0, high=25905.0, low=25895.0, close=25900.0, volume=1000, vwap=25900.0)
        chain = [_chain_row(25900, 25900.0, ce_iv=18.0, pe_iv=18.0)]
        atm = _make_atm(25900.0, ce_iv=18.0, pe_iv=18.0)

        assert engine.tick(c_early, chain, atm, levels=[]) is None
        assert engine.iv_option_tracker.latest_snapshot((EXPIRY_STR, 25900, "CE")) is not None

        # During active cooldown
        cd_ts = BASE_TS + timedelta(minutes=1)
        engine.last_signal_time = BASE_TS
        c_cd = OHLCVCandle(timestamp=cd_ts, open=25900.0, high=25905.0, low=25895.0, close=25900.0, volume=1000, vwap=25900.0)
        chain_cd = [_chain_row(25900, 25900.0, ce_iv=17.5, pe_iv=17.5)]
        atm_cd = _make_atm(25900.0, ce_iv=17.5, pe_iv=17.5)
        assert engine.tick(c_cd, chain_cd, atm_cd, levels=[]) is None
        latest = engine.iv_option_tracker.latest_snapshot((EXPIRY_STR, 25900, "CE"))
        assert latest is not None and latest.iv == pytest.approx(17.5)

    def test_same_strike_pair_ignores_stale_opposite_side_snapshot_on_missing_quote(self):
        """Missing PE quote on flip tick must not recycle t-1m PE snapshot as current IV."""
        tracker = ContractHistoryTracker()
        steps = [{"spot": 25900.0, "ce_iv": 20.0, "pe_iv": 20.0}]
        for _ in range(15):
            steps.append({"spot": 25900.0, "ce_iv": 15.0, "pe_iv": 15.0, "ce_ltp": 80.0, "pe_ltp": 80.0})
        _, _, prev_ts = _feed_series(tracker, steps, strikes=(25900,))

        ts = prev_ts + timedelta(minutes=1)
        chain_missing_pe = [_chain_row(25900, 25900.0, ce_iv=15.4, ce_ltp=82.0, pe_iv=0.0, pe_ltp=0.0)]
        atm_falling = _make_atm(25900.0, strike=25950, ce_iv=14.6, pe_iv=14.6, ce_ltp=78.0, pe_ltp=78.0)
        tracker.observe(ts, 25900.0, chain_missing_pe, atm=atm_falling)

        ce_pair, pe_pair = _same_strike_pair_ivs(EXPIRY_STR, 25900, ts, chain_missing_pe, atm_falling, tracker)
        assert ce_pair == pytest.approx(15.4)
        assert pe_pair is None  # t-1m snapshot was NOT recycled as current tick

        sig = _make_signal(Direction.BULLISH, spot=25900.0, ts=ts)
        res = evaluate_iv_option_gate(sig, chain_missing_pe, atm_falling, tracker, EXPIRY_CONFIG)
        assert res.allowed is False
        assert res.reason_code == "FAKE_SINGLE_SIDE_IV_FLIP"
        assert res.metrics["d1_avg_iv"] < 0.0

        # Current-tick same-timestamp fallback via ATM observe() still resolves cleanly.
        t_atm = ContractHistoryTracker()
        ts_now = BASE_TS + timedelta(minutes=5)
        t_atm.observe(ts_now, 25900.0, [], atm=_make_atm(25900.0, ce_iv=15.2, pe_iv=15.8))
        assert _same_strike_pair_ivs("", 25900, ts_now, [], None, t_atm) == pytest.approx((15.2, 15.8))


class TestTask20261221bHardenedFilters:
    def test_new_config_defaults_and_expiry_override(self):
        base = TuningConfig()
        assert base.iv_gate_min_expected_d_ltp == 2.0
        assert base.iv_gate_session_high_anchor_ist == "09:30"
        assert base.iv_gate_pullback_excess_bleed_pts == -2.0
        assert not hasattr(base, "iv_gate_late_expiry_override_ist")
        assert NON_EXPIRY_CONFIG.iv_gate_pullback_excess_bleed_pts == -2.0
        assert EXPIRY_CONFIG.iv_gate_pullback_excess_bleed_pts == -2.0
        assert not hasattr(base, "iv_option_gate_shadow_only")
        assert not hasattr(base, "iv_gate_sustained_15m_drop")

    def test_capture_ratio_floor_and_negative_spot_never_strong_response(self):
        # 1. delta_now == 0 -> no capture_ratio metrics, not strong_response
        tracker = ContractHistoryTracker()
        steps = [
            {"spot": 25900.0, "ce_iv": 16.0, "pe_iv": 16.0, "ce_ltp": 100.0, "ce_delta": 0.0},
            {"spot": 25904.0, "ce_iv": 16.0, "pe_iv": 16.0, "ce_ltp": 102.0, "ce_delta": 0.0},
            {"spot": 25908.0, "ce_iv": 16.0, "pe_iv": 16.0, "ce_ltp": 104.0, "ce_delta": 0.0},
            {"spot": 25912.0, "ce_iv": 16.0, "pe_iv": 16.0, "ce_ltp": 106.0, "ce_delta": 0.0},
        ]
        chain, atm, ts = _feed_series(tracker, steps)
        res_zero_delta = evaluate_iv_option_gate(_make_signal(Direction.BULLISH, spot=25912.0, ts=ts), chain, atm, tracker, NON_EXPIRY_CONFIG)
        assert res_zero_delta.metrics["strong_option_response"] is False
        assert "resp_3m" not in res_zero_delta.metrics

        # 2. signed_d_spot < 6.0 -> capture_ratio is None
        t_small = ContractHistoryTracker()
        small_steps = [
            {"spot": 25900.0, "ce_iv": 16.0, "pe_iv": 16.0, "ce_ltp": 100.0, "ce_delta": 0.50},
            {"spot": 25901.0, "ce_iv": 16.0, "pe_iv": 16.0, "ce_ltp": 101.0, "ce_delta": 0.50},
            {"spot": 25902.0, "ce_iv": 16.0, "pe_iv": 16.0, "ce_ltp": 102.0, "ce_delta": 0.50},
            {"spot": 25905.0, "ce_iv": 16.0, "pe_iv": 16.0, "ce_ltp": 104.0, "ce_delta": 0.50},
        ]
        c_small, a_small, ts_small = _feed_series(t_small, small_steps)
        res_small = evaluate_iv_option_gate(_make_signal(Direction.BULLISH, spot=25905.0, ts=ts_small), c_small, a_small, t_small, NON_EXPIRY_CONFIG)
        assert res_small.metrics["resp_3m"]["capture_ratio"] is None
        assert res_small.metrics["strong_option_response"] is False

        # 3. signed_d_spot >= 6.0 but expected_d_ltp < 2.0 (low delta) -> capture_ratio is None
        #    while OPTION_BLEEDING_ON_FAVORABLE_SPOT still fires if actual_d_ltp <= 0.0
        t_floor = ContractHistoryTracker()
        floor_steps = [
            {"spot": 25900.0, "ce_iv": 16.0, "pe_iv": 16.0, "ce_ltp": 100.0, "ce_delta": 0.25},
            {"spot": 25902.0, "ce_iv": 16.0, "pe_iv": 16.0, "ce_ltp": 100.0, "ce_delta": 0.25},
            {"spot": 25904.0, "ce_iv": 16.0, "pe_iv": 16.0, "ce_ltp": 99.5, "ce_delta": 0.25},
            {"spot": 25907.0, "ce_iv": 16.0, "pe_iv": 16.0, "ce_ltp": 99.5, "ce_delta": 0.25},
        ]
        # Force ATM fallback so delta=0.25 bypasses _select_contract's 0.45 delta_min.
        c_floor, a_floor, ts_floor = _feed_series(t_floor, floor_steps)
        sig_floor = _make_signal(Direction.BULLISH, spot=25907.0, ts=ts_floor)
        res_floor = evaluate_iv_option_gate(sig_floor, [], a_floor, t_floor, NON_EXPIRY_CONFIG)
        assert res_floor.metrics["resp_3m"]["expected_d_ltp"] < 2.0
        assert res_floor.metrics["resp_3m"]["capture_ratio"] is None
        assert res_floor.allowed is False
        assert res_floor.reason_code == "OPTION_BLEEDING_ON_FAVORABLE_SPOT"

        # 4. Negative signed_d_spot never triggers strong_response even if option rose
        t_neg = ContractHistoryTracker()
        neg_steps = [
            {"spot": 25910.0, "ce_iv": 16.0, "pe_iv": 16.0, "ce_ltp": 100.0, "ce_delta": 0.50},
            {"spot": 25906.0, "ce_iv": 16.0, "pe_iv": 16.0, "ce_ltp": 101.0, "ce_delta": 0.50},
            {"spot": 25903.0, "ce_iv": 16.0, "pe_iv": 16.0, "ce_ltp": 102.0, "ce_delta": 0.50},
            {"spot": 25900.0, "ce_iv": 16.0, "pe_iv": 16.0, "ce_ltp": 105.0, "ce_delta": 0.50},
        ]
        c_neg, a_neg, ts_neg = _feed_series(t_neg, neg_steps)
        res_neg = evaluate_iv_option_gate(_make_signal(Direction.BULLISH, spot=25900.0, ts=ts_neg), c_neg, a_neg, t_neg, NON_EXPIRY_CONFIG)
        assert res_neg.metrics["resp_3m"]["signed_d_spot"] == -10.0
        assert res_neg.metrics["resp_3m"]["capture_ratio"] is None
        assert res_neg.metrics["strong_option_response"] is False

    def test_midpoint_delta_and_theta_decay_reduce_expected_d_ltp(self):
        tracker = ContractHistoryTracker()
        t0 = BASE_TS
        for i, (spot, delta, ltp) in enumerate([
            (25900.0, 0.40, 100.0),
            (25904.0, 0.44, 101.8),
            (25908.0, 0.48, 103.6),
            (25910.0, 0.60, 104.5),
        ]):
            ts = t0 + timedelta(minutes=i)
            row = _chain_row(25900, spot, ce_ltp=ltp, ce_iv=16.0, ce_delta=delta, pe_iv=16.0)
            row["ce_theta"] = -480.0  # 480 / 86400 * 180s = 1.0 pt theta decay over 3m
            tracker.observe(ts, spot, [row], atm=None)
        final_ts = t0 + timedelta(minutes=3)
        final_row = _chain_row(25900, 25910.0, ce_ltp=104.5, ce_iv=16.0, ce_delta=0.60, pe_iv=16.0)
        final_row["ce_theta"] = -480.0
        res = evaluate_iv_option_gate(_make_signal(Direction.BULLISH, spot=25910.0, ts=final_ts), [final_row], None, tracker, NON_EXPIRY_CONFIG)
        # avg_delta = 0.5*(0.40+0.60) = 0.50; expected = 0.50*10 - 1.0 = 4.0; actual = 4.5; excess = +0.5
        assert res.metrics["resp_3m"]["expected_d_ltp"] == pytest.approx(4.0, abs=0.01)
        assert res.metrics["resp_3m"]["excess_d_ltp"] == pytest.approx(0.5, abs=0.01)
        assert res.metrics["resp_3m"]["capture_ratio"] == pytest.approx(1.125, abs=0.001)

    def test_bid_ask_midpoint_smooths_bounce_and_wide_or_crossed_falls_back(self):
        from iv_option_gate import _effective_option_price
        assert _effective_option_price(99.0, bid=99.0, ask=101.0) == pytest.approx(100.0)
        assert _effective_option_price(101.0, bid=99.0, ask=101.0) == pytest.approx(100.0)
        # Wide spread (> max(5.0, 0.15*ltp)) falls back to ltp
        assert _effective_option_price(100.0, bid=90.0, ask=110.0) == pytest.approx(100.0)
        # Crossed book (bid > ask) falls back to ltp
        assert _effective_option_price(100.0, bid=102.0, ask=99.0) == pytest.approx(100.0)
        # Single-tick ask->bid LTP bounce smoothed by midpoint avoids false bleeding veto
        tracker = ContractHistoryTracker()
        r0 = _chain_row(25900, 25900.0, ce_ltp=101.0, ce_iv=16.0, pe_iv=16.0)
        r0["ce_bid"], r0["ce_ask"] = 99.0, 101.0  # mid=100.0
        tracker.observe(BASE_TS, 25900.0, [r0], atm=None)
        r3 = _chain_row(25900, 25908.0, ce_ltp=100.8, ce_iv=16.0, pe_iv=16.0)
        r3["ce_bid"], r3["ce_ask"] = 100.8, 106.8  # wide=6.0? wait 0.15*100.8=15.12 -> mid=103.8
        tracker.observe(BASE_TS + timedelta(minutes=3), 25908.0, [r3], atm=None)
        res = evaluate_iv_option_gate(_make_signal(Direction.BULLISH, spot=25908.0, ts=BASE_TS + timedelta(minutes=3)), [r3], None, tracker, NON_EXPIRY_CONFIG)
        assert res.allowed is True
        assert res.metrics["resp_3m"]["actual_d_ltp"] == pytest.approx(3.8, abs=0.01)

    def test_elapsed_time_normalization_in_iv_option_gate(self):
        # 35s gap with -0.30 IV drop => normalized d1_iv = -0.30 / (35/60) = -0.5143 (<= -0.45 ACUTE_IV_CRUSH!)
        t_fast = ContractHistoryTracker()
        t_fast.observe(BASE_TS, 25900.0, [_chain_row(25900, 25900.0, ce_iv=16.0, pe_iv=16.0, ce_ltp=100.0)], atm=None)
        ts_fast = BASE_TS + timedelta(seconds=35)
        r_fast = _chain_row(25900, 25900.0, ce_iv=15.7, pe_iv=15.7, ce_ltp=99.0)
        t_fast.observe(ts_fast, 25900.0, [r_fast], atm=None)
        res_fast = evaluate_iv_option_gate(_make_signal(Direction.BULLISH, spot=25900.0, ts=ts_fast), [r_fast], None, t_fast, NON_EXPIRY_CONFIG)
        assert res_fast.metrics["d1_iv"] == pytest.approx(-0.30 / (35.0 / 60.0), abs=0.001)
        assert res_fast.allowed is False
        assert res_fast.reason_code == "ACUTE_IV_CRUSH"

        # 85s gap with same -0.30 IV drop => normalized d1_iv = -0.30 / (85/60) = -0.2118 (healthy, no acute crush)
        t_slow = ContractHistoryTracker()
        t_slow.observe(BASE_TS, 25900.0, [_chain_row(25900, 25900.0, ce_iv=16.0, pe_iv=16.0, ce_ltp=100.0)], atm=None)
        ts_slow = BASE_TS + timedelta(seconds=85)
        r_slow = _chain_row(25900, 25900.0, ce_iv=15.7, pe_iv=15.7, ce_ltp=99.0)
        t_slow.observe(ts_slow, 25900.0, [r_slow], atm=None)
        res_slow = evaluate_iv_option_gate(_make_signal(Direction.BULLISH, spot=25900.0, ts=ts_slow), [r_slow], None, t_slow, NON_EXPIRY_CONFIG)
        assert res_slow.metrics["d1_iv"] == pytest.approx(-0.30 / (85.0 / 60.0), abs=0.001)
        assert res_slow.allowed is True

    def test_post_0930_session_high_anchor_ignores_opening_spike(self):
        tracker = ContractHistoryTracker()
        # Opening spike at 09:18 (22.0) drops to 16.0 by 09:35
        tracker.observe(datetime(2026, 12, 15, 9, 18, tzinfo=IST), 25900.0, [_chain_row(25900, 25900.0, ce_iv=22.0, pe_iv=22.0)])
        tracker.observe(datetime(2026, 12, 15, 9, 35, tzinfo=IST), 25900.0, [_chain_row(25900, 25900.0, ce_iv=16.0, pe_iv=16.0)])
        # Pre-09:30 falls back to overall session high
        assert tracker.session_drop_pct(16.0, timestamp=datetime(2026, 12, 15, 9, 25, tzinfo=IST)) == pytest.approx((16.0 - 22.0) / 22.0 * 100.0)
        # Backwards-compat 1-arg call still uses overall session high
        assert tracker.session_drop_pct(16.0) == pytest.approx((16.0 - 22.0) / 22.0 * 100.0)
        # Post-09:30 ignores 09:18 spike (anchor high is 16.0)
        assert tracker.session_drop_pct(15.5, timestamp=datetime(2026, 12, 15, 13, 0, tzinfo=IST)) == pytest.approx((15.5 - 16.0) / 16.0 * 100.0)
        # Still catches post-09:30 -20% intraday crush (16.0 -> 12.8)
        assert tracker.session_drop_pct(12.8, timestamp=datetime(2026, 12, 15, 13, 0, tzinfo=IST)) == pytest.approx(-20.0)

    def test_sustained_3m_flip_blocks_peaked_and_dumping_contract(self):
        """d3 >= +0.25 with d1 = -0.60 and falling option price must NOT count as iv_rebounding."""
        tracker = ContractHistoryTracker()
        steps = [{"spot": 25950.0, "ce_iv": 20.0, "pe_iv": 20.0, "ce_ltp": 100.0}]
        for _ in range(12):
            steps.append({"spot": 25950.0, "ce_iv": 14.0, "pe_iv": 14.0, "ce_ltp": 65.0})
        steps.append({"spot": 25950.0, "ce_iv": 13.8, "pe_iv": 13.8, "ce_ltp": 64.0})  # -3m
        steps.append({"spot": 25952.0, "ce_iv": 14.8, "pe_iv": 14.2, "ce_ltp": 67.0})
        steps.append({"spot": 25952.0, "ce_iv": 15.1, "pe_iv": 14.4, "ce_ltp": 69.0})  # -1m
        steps.append({"spot": 25952.0, "ce_iv": 14.5, "pe_iv": 14.2, "ce_ltp": 67.0})  # d1=-0.60, d3=+0.70, d1_price=-2.0
        chain, atm, ts = _feed_series(tracker, steps)
        res = evaluate_iv_option_gate(_make_signal(Direction.BULLISH, spot=25952.0, ts=ts), chain, atm, tracker, EXPIRY_CONFIG)
        assert res.allowed is False
        assert res.metrics["iv_rebounding"] is False
        assert res.reason_code in ("DEEP_SESSION_IV_CRUSH", "ACUTE_IV_CRUSH")

    def test_acute_iv_crush_both_rules_and_strong_response_override(self):
        # Rule 1: d3 <= -0.30 and d1 <= -0.15
        t1 = ContractHistoryTracker()
        s1 = [
            {"spot": 25900.0, "ce_iv": 16.0, "pe_iv": 16.0, "ce_ltp": 100.0},
            {"spot": 25900.0, "ce_iv": 15.9, "pe_iv": 15.9, "ce_ltp": 99.5},
            {"spot": 25900.0, "ce_iv": 15.8, "pe_iv": 15.8, "ce_ltp": 99.0},
            {"spot": 25900.0, "ce_iv": 15.6, "pe_iv": 15.6, "ce_ltp": 98.0},  # d3=-0.40, d1=-0.20
        ]
        c1, a1, ts1 = _feed_series(t1, s1)
        r1 = evaluate_iv_option_gate(_make_signal(Direction.BULLISH, spot=25900.0, ts=ts1), c1, a1, t1, NON_EXPIRY_CONFIG)
        assert r1.allowed is False
        assert r1.reason_code == "ACUTE_IV_CRUSH"

        # Rule 2: d1 <= -0.45 overridden by strong_response (not deep_session_crush, not fake_skew_bar)
        t2 = ContractHistoryTracker()
        s2 = [
            {"spot": 25900.0, "ce_iv": 16.0, "pe_iv": 16.0, "ce_ltp": 100.0},
            {"spot": 25904.0, "ce_iv": 16.0, "pe_iv": 16.0, "ce_ltp": 102.0},
            {"spot": 25908.0, "ce_iv": 16.0, "pe_iv": 16.0, "ce_ltp": 104.0},
            {"spot": 25912.0, "ce_iv": 15.5, "pe_iv": 15.5, "ce_ltp": 106.0},  # d1=-0.50, capture=1.0, ltp=+6.0
        ]
        c2, a2, ts2 = _feed_series(t2, s2)
        r2 = evaluate_iv_option_gate(_make_signal(Direction.BULLISH, spot=25912.0, ts=ts2), c2, a2, t2, NON_EXPIRY_CONFIG)
        assert r2.allowed is True
        assert r2.reason_code == "OPTION_RESPONSIVE_OVERRIDE"

    def test_low_delta_capture_catches_sharp_1m_iv_dump(self):
        """signed_d_spot >= 6.0, excess_d_ltp <= -1.0, d1_iv <= -0.25 -> OPTION_LOW_DELTA_CAPTURE."""
        tracker = ContractHistoryTracker()
        steps = [
            {"spot": 25900.0, "ce_iv": 16.0, "pe_iv": 16.0, "ce_ltp": 100.0},
            {"spot": 25903.0, "ce_iv": 16.0, "pe_iv": 16.0, "ce_ltp": 101.5},
            {"spot": 25906.0, "ce_iv": 16.0, "pe_iv": 16.0, "ce_ltp": 103.0},
            {"spot": 25910.0, "ce_iv": 15.7, "pe_iv": 15.7, "ce_ltp": 103.5},  # exp=5.0-theta(~0.1), actual=3.5, excess~-1.4, d1=-0.30
        ]
        chain, atm, ts = _feed_series(tracker, steps)
        res = evaluate_iv_option_gate(_make_signal(Direction.BULLISH, spot=25910.0, ts=ts), chain, atm, tracker, NON_EXPIRY_CONFIG)
        assert res.allowed is False
        assert res.reason_code == "OPTION_LOW_DELTA_CAPTURE"

    def test_excess_bleed_on_pullback_vetoes(self):
        """signed_d_spot_5m <= -6.0 with excess_d_ltp <= threshold, d5 <= -0.25, tr15 <= -0.15 -> VETO."""
        tracker = ContractHistoryTracker()
        steps = []
        for i in range(11):
            steps.append({"spot": 25900.0, "ce_iv": 16.5 - i * 0.02, "pe_iv": 16.5 - i * 0.02, "pe_ltp": 100.0})
        # 5m pullback against PE (+10 spot) with extra vega bleed beyond delta
        for j in range(1, 6):
            steps.append({
                "spot": 25900.0 + j * 2.0,
                "ce_iv": 16.28 - j * 0.08,
                "pe_iv": 16.28 - j * 0.08,
                "pe_ltp": 100.0 - j * 1.5,  # -7.5 actual vs ~-5.1 expected => excess ~ -2.4
            })
        chain, atm, ts = _feed_series(tracker, steps)
        res = evaluate_iv_option_gate(_make_signal(Direction.BEARISH, spot=steps[-1]["spot"], ts=ts), chain, atm, tracker, EXPIRY_CONFIG)
        assert res.allowed is False
        assert res.reason_code == "OPTION_EXCESS_BLEED_ON_PULLBACK"

    def test_late_0dte_afternoon_responsive_override_on_deep_session_crush(self):
        """On 0DTE >= 13:00 IST, deep_session_crush allows OPTION_RESPONSIVE_OVERRIDE when option pays & d1_price >= 0."""
        late_start = datetime(2026, 12, 15, 13, 0, tzinfo=IST)
        tracker = ContractHistoryTracker()
        steps = [{"spot": 25900.0, "ce_iv": 20.0, "pe_iv": 20.0, "pe_ltp": 90.0}]
        for _ in range(12):
            steps.append({"spot": 25900.0, "ce_iv": 15.2, "pe_iv": 15.2, "pe_ltp": 60.0})
        steps.append({"spot": 25900.0, "ce_iv": 15.0, "pe_iv": 15.0, "pe_ltp": 60.0})
        steps.append({"spot": 25894.0, "ce_iv": 14.9, "pe_iv": 14.9, "pe_ltp": 63.0})
        steps.append({"spot": 25888.0, "ce_iv": 14.4, "pe_iv": 14.4, "pe_ltp": 66.0})  # d1=-0.60, d1_price=+3.0, strong_response=True
        chain, atm, ts = _feed_series(tracker, steps, start_ts=late_start)
        sig = _make_signal(Direction.BEARISH, spot=25888.0, ts=ts)
        res = evaluate_iv_option_gate(sig, chain, atm, tracker, EXPIRY_CONFIG)
        assert res.allowed is True
        assert res.reason_code == "OPTION_RESPONSIVE_OVERRIDE"

        # Same scenario on non-0DTE expiry still vetoes DEEP_SESSION_IV_CRUSH
        t_other = ContractHistoryTracker()
        other_chain = []
        for idx, step in enumerate(steps):
            t_i = late_start + timedelta(minutes=idx)
            row = _chain_row(25900, step["spot"], ce_iv=step["ce_iv"], pe_iv=step["pe_iv"], pe_ltp=step["pe_ltp"], expiry="2026-12-22")
            t_other.observe(t_i, step["spot"], [row], atm=None)
            other_chain = [row]
        res_other = evaluate_iv_option_gate(sig, other_chain, None, t_other, EXPIRY_CONFIG)
        assert res_other.allowed is False
        assert res_other.reason_code == "DEEP_SESSION_IV_CRUSH"

    def test_two_pass_reeval_clears_low_delta_capture_on_valid_3m_rebound(self):
        """prelim_crush=True triggers OPTION_LOW_DELTA_CAPTURE on pass 1, then sustained_3m_flip clears it on pass 2."""
        tracker = ContractHistoryTracker()
        steps = [{"spot": 25900.0, "ce_iv": 20.0, "pe_iv": 20.0, "ce_ltp": 90.0}]
        for _ in range(12):
            steps.append({"spot": 25900.0, "ce_iv": 15.0, "pe_iv": 15.0, "ce_ltp": 60.0})
        # -3m: spot=25900, iv=14.7, ltp=60.0
        steps.append({"spot": 25900.0, "ce_iv": 14.7, "pe_iv": 14.7, "ce_ltp": 60.0})
        # -2m
        steps.append({"spot": 25905.0, "ce_iv": 15.2, "pe_iv": 15.0, "ce_ltp": 61.0})
        # -1m: iv=15.4, ltp=61.4
        steps.append({"spot": 25908.0, "ce_iv": 15.4, "pe_iv": 15.1, "ce_ltp": 61.4})
        # now: spot=25910 (+10 vs 3m, exp~+4.9, actual=+1.5 -> capture~0.31 < 0.40),
        #      iv=15.0 (d3=+0.30 >= 0.25, d1=-0.40 <= -0.35), ltp=61.5 (d1_price=+0.10 >= 0.0)
        steps.append({"spot": 25910.0, "ce_iv": 15.0, "pe_iv": 15.0, "ce_ltp": 61.5})
        chain, atm, ts = _feed_series(tracker, steps)
        res = evaluate_iv_option_gate(_make_signal(Direction.BULLISH, spot=25910.0, ts=ts), chain, atm, tracker, EXPIRY_CONFIG)
        assert res.allowed is True
        assert res.reason_code == "IV_SUDDEN_REBOUND_OVERRIDE"
        assert res.metrics["iv_rebounding"] is True
        assert res.metrics["resp_3m"]["capture_ratio"] < 0.40

    def test_high_capture_big_move_not_vetoed_by_sharp_1m_iv_dump(self):
        """+30 spot (exp +15, actual +12.5 -> capture 0.83 >= 0.75, excess -2.5) with d1_iv=-0.30 passes."""
        tracker = ContractHistoryTracker()
        steps = [
            {"spot": 25900.0, "ce_iv": 16.0, "pe_iv": 16.0, "ce_ltp": 100.0},
            {"spot": 25910.0, "ce_iv": 16.0, "pe_iv": 16.0, "ce_ltp": 104.0},
            {"spot": 25920.0, "ce_iv": 16.0, "pe_iv": 16.0, "ce_ltp": 108.5},
            {"spot": 25930.0, "ce_iv": 15.7, "pe_iv": 15.7, "ce_ltp": 112.5},  # d1=-0.30, d1_price=+4.0, capture~0.84
        ]
        chain, atm, ts = _feed_series(tracker, steps)
        res = evaluate_iv_option_gate(_make_signal(Direction.BULLISH, spot=25930.0, ts=ts), chain, atm, tracker, NON_EXPIRY_CONFIG)
        assert res.allowed is True
        assert res.reason_code == "OPTION_RESPONSIVE_OVERRIDE"
        assert res.metrics["resp_3m"]["excess_d_ltp"] <= -1.0
        assert res.metrics["strong_option_response"] is True

    def test_detached_orderbook_quote_falls_back_to_ltp(self):
        from iv_option_gate import _effective_option_price
        assert _effective_option_price(100.0, bid=20.0, ask=22.0) == pytest.approx(100.0)

    def test_atm_avg_iv_retains_post_0930_peak_beyond_450_polls(self):
        tracker = ContractHistoryTracker()
        peak_ts = datetime(2026, 12, 15, 9, 35, tzinfo=IST)
        tracker.observe(peak_ts, 25900.0, [_chain_row(25900, 25900.0, ce_iv=20.0, pe_iv=20.0)])
        # Feed 460 sub-minute post-09:30 observations (lower IV)
        for i in range(1, 461):
            ts = peak_ts + timedelta(seconds=30 * i)
            tracker.observe(ts, 25900.0, [_chain_row(25900, 25900.0, ce_iv=16.0, pe_iv=16.0)])
        check_ts = datetime(2026, 12, 15, 15, 15, tzinfo=IST)
        assert tracker.session_drop_pct(16.0, timestamp=check_ts) == pytest.approx(-20.0)

    def test_fallback_d1_avg_iv_normalizes_by_elapsed_seconds(self):
        tracker = ContractHistoryTracker()
        t0 = BASE_TS
        tracker.observe(t0, 25900.0, [_chain_row(25900, 25900.0, ce_iv=16.0, pe_iv=16.0, ce_ltp=100.0)], atm=None)
        ts = t0 + timedelta(seconds=35)
        # Missing PE quote forces fallback to atm_avg_iv_sample_ago(ts, 1)
        row = _chain_row(25900, 25900.0, ce_iv=16.35, pe_iv=0.0, ce_ltp=102.0, pe_ltp=0.0)
        atm = _make_atm(25900.0, strike=25950, ce_iv=16.35, pe_iv=16.35, ce_ltp=102.0, pe_ltp=100.0)
        tracker.observe(ts, 25900.0, [row], atm=atm)
        res = evaluate_iv_option_gate(_make_signal(Direction.BULLISH, spot=25900.0, ts=ts), [row], atm, tracker, NON_EXPIRY_CONFIG)
        assert res.metrics["d1_avg_iv"] == pytest.approx(0.35 / (35.0 / 60.0), abs=0.001)

    def test_malformed_expiry_string_fails_open_to_deep_session_crush(self):
        late_start = datetime(2026, 12, 15, 13, 0, tzinfo=IST)
        tracker = ContractHistoryTracker()
        steps = [{"spot": 25900.0, "ce_iv": 20.0, "pe_iv": 20.0, "pe_ltp": 90.0}]
        for _ in range(12):
            steps.append({"spot": 25900.0, "ce_iv": 15.2, "pe_iv": 15.2, "pe_ltp": 60.0})
        steps.append({"spot": 25900.0, "ce_iv": 15.0, "pe_iv": 15.0, "pe_ltp": 60.0})
        steps.append({"spot": 25894.0, "ce_iv": 14.9, "pe_iv": 14.9, "pe_ltp": 63.0})
        steps.append({"spot": 25888.0, "ce_iv": 14.4, "pe_iv": 14.4, "pe_ltp": 66.0})
        for idx, step in enumerate(steps):
            t_i = late_start + timedelta(minutes=idx)
            row = _chain_row(25900, step["spot"], ce_iv=step["ce_iv"], pe_iv=step["pe_iv"], pe_ltp=step["pe_ltp"], expiry="INVALID-DATE")
            tracker.observe(t_i, step["spot"], [row], atm=None)
        final_ts = late_start + timedelta(minutes=len(steps) - 1)
        # Use ATM fallback where expiry resolves via row? No, pass invalid expiry row via tracker & monkeypatch _resolve_target_contract
        # so malformed expiry reaches date.fromisoformat(expiry) inside evaluate_iv_option_gate.
        sig = _make_signal(Direction.BEARISH, spot=25888.0, ts=final_ts)
        with patch(
            "iv_option_gate._resolve_target_contract",
            return_value=("INVALID-DATE", 25900, "PE", 14.4, 66.0, -0.50, 4.0, 25888.0, -50.0),
        ):
            res = evaluate_iv_option_gate(sig, [], None, tracker, EXPIRY_CONFIG)
        assert res.allowed is False
        assert res.reason_code == "DEEP_SESSION_IV_CRUSH"


class TestTask20261229bFalseBlockFixes:
    def test_0dte_morning_deep_session_crush_overrides_with_5m_spot_confirmation(self):
        """0DTE morning (11:20 IST) DEEP_SESSION_IV_CRUSH passes when strong_response & 5m spot >= 5 pts."""
        morning_start = datetime(2026, 12, 15, 11, 5, tzinfo=IST)
        tracker = ContractHistoryTracker()
        steps = [{"spot": 25900.0, "ce_iv": 20.0, "pe_iv": 20.0, "pe_ltp": 90.0}]
        for _ in range(12):
            steps.append({"spot": 25900.0, "ce_iv": 15.2, "pe_iv": 15.2, "pe_ltp": 60.0})
        steps.append({"spot": 25900.0, "ce_iv": 15.0, "pe_iv": 15.0, "pe_ltp": 60.0})
        steps.append({"spot": 25894.0, "ce_iv": 14.9, "pe_iv": 14.9, "pe_ltp": 63.0})
        steps.append({"spot": 25888.0, "ce_iv": 14.4, "pe_iv": 14.4, "pe_ltp": 66.0})
        chain, atm, ts = _feed_series(tracker, steps, start_ts=morning_start)
        res = evaluate_iv_option_gate(_make_signal(Direction.BEARISH, spot=25888.0, ts=ts), chain, atm, tracker, EXPIRY_CONFIG)
        assert res.allowed is True
        assert res.reason_code == "OPTION_RESPONSIVE_OVERRIDE"

        # 0DTE afternoon with 5m favorable spot < 5.0 pts still vetoes DEEP_SESSION_IV_CRUSH (Dec 15 14:36 loser)
        aft_start = datetime(2026, 12, 15, 14, 21, tzinfo=IST)
        t_aft = ContractHistoryTracker()
        s_aft = [{"spot": 25900.0, "ce_iv": 20.0, "pe_iv": 20.0, "pe_ltp": 90.0}]
        for _ in range(9):
            s_aft.append({"spot": 25900.0, "ce_iv": 15.2, "pe_iv": 15.2, "pe_ltp": 60.0})
        s_aft.append({"spot": 25891.0, "ce_iv": 15.2, "pe_iv": 15.2, "pe_ltp": 64.5})  # -5m spot
        s_aft.append({"spot": 25895.0, "ce_iv": 15.1, "pe_iv": 15.1, "pe_ltp": 62.5})  # -4m
        s_aft.append({"spot": 25900.0, "ce_iv": 15.0, "pe_iv": 15.0, "pe_ltp": 60.0})  # -3m spot
        s_aft.append({"spot": 25896.0, "ce_iv": 14.95, "pe_iv": 14.95, "pe_ltp": 62.0})  # -2m
        s_aft.append({"spot": 25894.0, "ce_iv": 14.9, "pe_iv": 14.9, "pe_ltp": 63.0})  # -1m
        s_aft.append({"spot": 25888.0, "ce_iv": 14.4, "pe_iv": 14.4, "pe_ltp": 66.0})  # 5m spot = +3.0 < 5.0
        c_aft, a_aft, ts_aft = _feed_series(t_aft, s_aft, start_ts=aft_start)
        r_aft = evaluate_iv_option_gate(_make_signal(Direction.BEARISH, spot=25888.0, ts=ts_aft), c_aft, a_aft, t_aft, EXPIRY_CONFIG)
        assert r_aft.allowed is False
        assert r_aft.reason_code == "DEEP_SESSION_IV_CRUSH"

    def test_pullback_excess_bleed_skipped_when_1m_iv_rebounding(self):
        """Pullback excess bleed passes when d1_iv >= +0.20, still vetoes when d1_iv is flat/falling."""
        tracker = ContractHistoryTracker()
        steps = []
        for i in range(11):
            steps.append({"spot": 25900.0, "ce_iv": 16.5 - i * 0.02, "pe_iv": 16.5 - i * 0.02, "pe_ltp": 100.0})
        for j in range(1, 5):
            steps.append({
                "spot": 25900.0 + j * 2.0,
                "ce_iv": 16.28 - j * 0.14,
                "pe_iv": 16.28 - j * 0.14,
                "pe_ltp": 100.0 - j * 1.5,
            })
        # Signal bar rebounds +0.22 (still d5 ~ -0.34 <= -0.25, tr15 <= -0.15, excess < -2.0)
        steps.append({"spot": 25910.0, "ce_iv": 15.94, "pe_iv": 15.94, "pe_ltp": 92.5})
        chain, atm, ts = _feed_series(tracker, steps)
        res = evaluate_iv_option_gate(_make_signal(Direction.BEARISH, spot=25910.0, ts=ts), chain, atm, tracker, EXPIRY_CONFIG)
        assert res.allowed is True

        # Flat/falling d1_iv with excess <= -2.0 still vetoes
        t_loss = ContractHistoryTracker()
        s_loss = [dict(s) for s in steps]
        s_loss[-1] = {"spot": 25910.0, "ce_iv": 15.72, "pe_iv": 15.72, "pe_ltp": 92.5}  # d1=0.0
        c_loss, a_loss, ts_loss = _feed_series(t_loss, s_loss)
        r_loss = evaluate_iv_option_gate(_make_signal(Direction.BEARISH, spot=25910.0, ts=ts_loss), c_loss, a_loss, t_loss, EXPIRY_CONFIG)
        assert r_loss.allowed is False
        assert r_loss.reason_code == "OPTION_EXCESS_BLEED_ON_PULLBACK"

    def test_mild_acute_iv_crush_exempt_when_tr15_positive_and_5m_excess_nonnegative(self):
        """Mild ACUTE_IV_CRUSH passes when tr15_iv > 0 and resp_5m.excess_d_ltp >= 0; hard crash & falling tr15 still veto."""
        tracker = ContractHistoryTracker()
        steps = []
        # Rising 15m IV drift so tr15_iv > 0
        for i in range(11):
            steps.append({"spot": 25900.0, "ce_iv": 15.0 + i * 0.04, "pe_iv": 15.0 + i * 0.04, "pe_ltp": 60.0})
        steps.append({"spot": 25900.0, "ce_iv": 15.5, "pe_iv": 15.5, "pe_ltp": 60.0})  # -4m
        steps.append({"spot": 25900.0, "ce_iv": 15.9, "pe_iv": 15.9, "pe_ltp": 60.5})  # -3m
        steps.append({"spot": 25900.0, "ce_iv": 15.85, "pe_iv": 15.85, "pe_ltp": 60.5})
        steps.append({"spot": 25898.0, "ce_iv": 15.80, "pe_iv": 15.80, "pe_ltp": 61.5})
        steps.append({"spot": 25895.0, "ce_iv": 15.55, "pe_iv": 15.55, "pe_ltp": 63.5})  # d1=-0.25, d3=-0.35, 5m excess > 0
        chain, atm, ts = _feed_series(tracker, steps)
        res = evaluate_iv_option_gate(_make_signal(Direction.BEARISH, spot=25895.0, ts=ts), chain, atm, tracker, EXPIRY_CONFIG)
        assert res.allowed is True
        assert res.reason_code == "IV_HEALTHY"

        # Same mild crush with negative 5m excess still vetoes
        t_neg = ContractHistoryTracker()
        s_neg = [dict(s) for s in steps]
        s_neg[-1] = {"spot": 25895.0, "ce_iv": 15.55, "pe_iv": 15.55, "pe_ltp": 60.5}  # 5m excess < 0
        c_neg, a_neg, ts_neg = _feed_series(t_neg, s_neg)
        r_neg = evaluate_iv_option_gate(_make_signal(Direction.BEARISH, spot=25895.0, ts=ts_neg), c_neg, a_neg, t_neg, EXPIRY_CONFIG)
        assert r_neg.allowed is False
        assert r_neg.reason_code == "ACUTE_IV_CRUSH"

        # Hard 1m crash (d1 <= -0.45) still vetoes even with tr15 > 0 and 5m excess >= 0
        t_hard = ContractHistoryTracker()
        s_hard = [dict(s) for s in steps]
        s_hard[-1] = {"spot": 25895.0, "ce_iv": 15.30, "pe_iv": 15.30, "pe_ltp": 63.5}  # d1=-0.50
        c_hard, a_hard, ts_hard = _feed_series(t_hard, s_hard)
        r_hard = evaluate_iv_option_gate(_make_signal(Direction.BEARISH, spot=25895.0, ts=ts_hard), c_hard, a_hard, t_hard, EXPIRY_CONFIG)
        assert r_hard.allowed is False
        assert r_hard.reason_code == "ACUTE_IV_CRUSH"

    def test_strong_single_side_iv_surge_not_blocked_as_fake_flip(self):
        """d1_iv >= +0.50 passes as genuine rebound even if opposite side drags avg IV <= 0; weak flips still veto."""
        tracker = ContractHistoryTracker()
        steps = [{"spot": 25900.0, "ce_iv": 19.0, "pe_iv": 19.0, "pe_ltp": 90.0}]
        for _ in range(14):
            steps.append({"spot": 25900.0, "ce_iv": 15.0, "pe_iv": 15.0, "pe_ltp": 65.0})
        steps.append({"spot": 25898.0, "ce_iv": 13.0, "pe_iv": 15.85, "pe_ltp": 68.0})  # pe +0.85, avg 15.0 -> 14.425
        chain, atm, ts = _feed_series(tracker, steps)
        res = evaluate_iv_option_gate(_make_signal(Direction.BEARISH, spot=25898.0, ts=ts), chain, atm, tracker, EXPIRY_CONFIG)
        assert res.allowed is True
        assert res.reason_code == "IV_SUDDEN_REBOUND_OVERRIDE"

        # Weak flip (+0.12) still vetoes FAKE_SINGLE_SIDE_IV_FLIP
        t_weak = ContractHistoryTracker()
        s_weak = [dict(s) for s in steps]
        s_weak[-1] = {"spot": 25898.0, "ce_iv": 14.5, "pe_iv": 15.12, "pe_ltp": 65.5}
        c_weak, a_weak, ts_weak = _feed_series(t_weak, s_weak)
        r_weak = evaluate_iv_option_gate(_make_signal(Direction.BEARISH, spot=25898.0, ts=ts_weak), c_weak, a_weak, t_weak, EXPIRY_CONFIG)
        assert r_weak.allowed is False
        assert r_weak.reason_code == "FAKE_SINGLE_SIDE_IV_FLIP"

    def test_low_delta_capture_exempt_when_tr15_strongly_rising(self):
        """OPTION_LOW_DELTA_CAPTURE skipped when tr15_iv >= +0.50; still vetoes when tr15_iv <= 0."""
        tracker = ContractHistoryTracker()
        steps = []
        for i in range(12):
            steps.append({"spot": 25900.0, "ce_iv": 14.0 + i * 0.12, "pe_iv": 14.0 + i * 0.12, "ce_ltp": 100.0})
        steps.append({"spot": 25900.0, "ce_iv": 16.0, "pe_iv": 16.0, "ce_ltp": 100.0})  # -3m
        steps.append({"spot": 25902.0, "ce_iv": 15.9, "pe_iv": 15.9, "ce_ltp": 100.4})
        steps.append({"spot": 25905.0, "ce_iv": 15.8, "pe_iv": 15.8, "ce_ltp": 100.8})
        steps.append({"spot": 25910.0, "ce_iv": 15.7, "pe_iv": 15.7, "ce_ltp": 101.2})  # capture~24%, d3=-0.30, tr15 > +0.50
        chain, atm, ts = _feed_series(tracker, steps)
        res = evaluate_iv_option_gate(_make_signal(Direction.BULLISH, spot=25910.0, ts=ts), chain, atm, tracker, EXPIRY_CONFIG)
        assert res.allowed is True
        assert res.metrics["tr15_iv"] >= 0.50

        # Falling 15m IV still vetoes OPTION_LOW_DELTA_CAPTURE (Branch 1)
        t_fall = ContractHistoryTracker()
        s_fall = []
        for i in range(12):
            s_fall.append({"spot": 25900.0, "ce_iv": 17.5 - i * 0.12, "pe_iv": 17.5 - i * 0.12, "ce_ltp": 100.0})
        s_fall.extend(steps[-4:])
        c_fall, a_fall, ts_fall = _feed_series(t_fall, s_fall)
        r_fall = evaluate_iv_option_gate(_make_signal(Direction.BULLISH, spot=25910.0, ts=ts_fall), c_fall, a_fall, t_fall, EXPIRY_CONFIG)
        assert r_fall.allowed is False
        assert r_fall.reason_code == "OPTION_LOW_DELTA_CAPTURE"

        # Branch 2 (excess_d_ltp <= -1.0, d1_iv <= -0.25, capture >= 0.40) exempt when tr15_iv >= +0.50
        t_b2_rise = ContractHistoryTracker()
        s_b2_rise = [
            {"spot": 25900.0, "ce_iv": 14.0 + i * 0.12, "pe_iv": 14.0 + i * 0.12, "ce_ltp": 100.0}
            for i in range(12)
        ]
        s_b2_tail = [
            {"spot": 25900.0, "ce_iv": 15.95, "pe_iv": 15.95, "ce_ltp": 100.0},  # -3m (d3=-0.25 > -0.30 so mild ACUTE_IV_CRUSH does not mask Branch 2)
            {"spot": 25903.0, "ce_iv": 16.0, "pe_iv": 16.0, "ce_ltp": 101.5},
            {"spot": 25906.0, "ce_iv": 16.0, "pe_iv": 16.0, "ce_ltp": 103.0},
            {"spot": 25910.0, "ce_iv": 15.7, "pe_iv": 15.7, "ce_ltp": 103.5},  # exp~4.9, act=3.5 (cap~0.71 >= 0.40), excess~-1.4, d1=-0.30
        ]
        s_b2_rise.extend(s_b2_tail)
        c_b2_r, a_b2_r, ts_b2_r = _feed_series(t_b2_rise, s_b2_rise)
        r_b2_r = evaluate_iv_option_gate(_make_signal(Direction.BULLISH, spot=25910.0, ts=ts_b2_r), c_b2_r, a_b2_r, t_b2_rise, EXPIRY_CONFIG)
        assert r_b2_r.allowed is True
        assert r_b2_r.metrics["tr15_iv"] >= 0.50

        # Same Branch 2 scenario with falling 15m IV still vetoes OPTION_LOW_DELTA_CAPTURE
        t_b2_fall = ContractHistoryTracker()
        s_b2_fall = [
            {"spot": 25900.0, "ce_iv": 17.5 - i * 0.12, "pe_iv": 17.5 - i * 0.12, "ce_ltp": 100.0}
            for i in range(12)
        ]
        s_b2_fall.extend(s_b2_tail)
        c_b2_f, a_b2_f, ts_b2_f = _feed_series(t_b2_fall, s_b2_fall)
        r_b2_f = evaluate_iv_option_gate(_make_signal(Direction.BULLISH, spot=25910.0, ts=ts_b2_f), c_b2_f, a_b2_f, t_b2_fall, EXPIRY_CONFIG)
        assert r_b2_f.allowed is False
        assert r_b2_f.reason_code == "OPTION_LOW_DELTA_CAPTURE"

