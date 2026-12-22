"""Regression tests for OI Wall Rejection adaptive entry optimization."""
from datetime import datetime, timedelta

import pytest

from config import settings
from config_profiles import EXPIRY_CONFIG, NON_EXPIRY_CONFIG
from detectors.oi_wall_entry import (
    OIWallEntryFilter,
    evaluate_oi_wall_continuation,
    is_extended_oi_wall_entry,
)
from engine import AresEngine
from iv_option_gate import ContractHistoryTracker
from models import (
    ATMStrikes,
    Direction,
    OHLCVCandle,
    OIWallBias,
    OptionRow,
    ResistanceLevel,
    SetupType,
)


@pytest.fixture(autouse=True)
def restore_profile():
    prev = settings._tuning
    settings.apply_profile(NON_EXPIRY_CONFIG)
    yield
    settings.apply_profile(prev)


def _bias(strike=25450.0, side="CE", ts=None, persistence=3, oi=9_900_000, oi_chg=14.0):
    ts = ts or datetime(2026, 12, 22, 9, 30)
    return OIWallBias(
        wall_key=f"{side}:{int(strike)}",
        wall_strike=strike,
        wall_option_type=side,
        direction=Direction.BEARISH if side == "CE" else Direction.BULLISH,
        trade_option_type="PE" if side == "CE" else "CE",
        wall_oi=oi,
        wall_oi_change_pct=oi_chg,
        relative_percentile=90.0,
        first_seen=ts,
        last_seen=ts,
        persistence_snapshots=persistence,
        persistence_duration_seconds=60.0,
        state="PERSISTENT" if persistence >= 3 else "TRACKING",
        initial_interaction_timestamp=None,
        initial_interaction_price=None,
        favourable_excursion_pts=0.0,
        reasons=("OI wall test",),
    )


def _candle(ts, o, h, lo, c, vol=1000, vwap=0.0):
    return OHLCVCandle(timestamp=ts, open=o, high=h, low=lo, close=c, volume=vol, vwap=vwap)


def _chain_row(
    strike,
    *,
    spot,
    expiry="2026-12-29",
    ce_ltp=100.0,
    pe_ltp=60.0,
    ce_delta=0.50,
    pe_delta=-0.50,
    ce_iv=14.5,
    pe_iv=14.9,
    ce_oi=5_000_000,
    pe_oi=5_000_000,
    ce_oi_chg=10.0,
    pe_oi_chg=10.0,
    ce_sec=10001,
    pe_sec=10002,
):
    return {
        "strike": strike,
        "expiry_date": expiry,
        "underlying_spot": spot,
        "ce_ltp": ce_ltp,
        "pe_ltp": pe_ltp,
        "ce_delta": ce_delta,
        "pe_delta": pe_delta,
        "ce_gamma": 0.002,
        "pe_gamma": 0.002,
        "ce_theta": -12.0,
        "pe_theta": -12.0,
        "ce_vega": 8.0,
        "pe_vega": 8.0,
        "ce_iv": ce_iv,
        "pe_iv": pe_iv,
        "ce_oi": ce_oi,
        "pe_oi": pe_oi,
        "ce_oi_change_pct": ce_oi_chg,
        "pe_oi_change_pct": pe_oi_chg,
        "ce_security_id": ce_sec,
        "pe_security_id": pe_sec,
    }


def _atm(spot, strike=25450, ce_ltp=100.0, pe_ltp=60.0, ce_iv=14.5, pe_iv=14.9):
    return ATMStrikes(
        spot_price=spot,
        ce=OptionRow(strike=strike, option_type="CE", ltp=ce_ltp, iv=ce_iv, delta=0.50, gamma=0.002, theta=-12.0, vega=8.0, oi=5_000_000, oi_prev=4_500_000),
        pe=OptionRow(strike=strike, option_type="PE", ltp=pe_ltp, iv=pe_iv, delta=-0.50, gamma=0.002, theta=-12.0, vega=8.0, oi=5_000_000, oi_prev=4_500_000),
    )


def _arm_to_retest_ready(f, side, strike, t0):
    if side == "CE":
        c0 = _candle(t0, strike - 5, strike - 1, strike - 20, strike - 10)
        c1 = _candle(t0 + timedelta(minutes=1), strike - 10, strike - 8, strike - 25, strike - 20)
    else:
        c0 = _candle(t0, strike + 5, strike + 20, strike + 1, strike + 10)
        c1 = _candle(t0 + timedelta(minutes=1), strike + 10, strike + 25, strike + 8, strike + 20)
    f.update(_bias(strike, side, t0, persistence=2), c0, [])
    f.update(_bias(strike, side, t0 + timedelta(minutes=1), persistence=3), c1, [])
    assert f.state == "RETEST_READY"


def _qualify_extended(f, side, strike, t0, o, h, lo, c, *, contract_key=("2026-12-29", 25450, "PE"), opt_px=60.0):
    _arm_to_retest_ready(f, side, strike, t0)
    t_q = t0 + timedelta(minutes=2)
    qc = _candle(t_q, o, h, lo, c)
    decision = f.update(_bias(strike, side, t_q, persistence=4), qc, [])
    assert decision.status == "QUALIFIED"
    pending = f.enter_pending_pullback(
        decision,
        qc,
        contract_key=contract_key,
        option_premium=opt_px,
        reason="Test extended entry",
    )
    assert pending.status == "WAITING"
    assert pending.telemetry.filter_state == "PENDING_PULLBACK"
    assert f.state == "PENDING_PULLBACK"
    return t_q


def _build_momentum_candles(t0, closes):
    out = []
    for i, close in enumerate(closes):
        op = closes[i - 1] if i > 0 else close
        hi = max(op, close) + 1.0
        lo = min(op, close) - 1.0
        out.append(_candle(t0 + timedelta(minutes=i), op, hi, lo, close))
    return out


# ─── Extended entry detection ───────────────────────────────────────────────


@pytest.mark.parametrize(
    "wall_dist,body,expected_ext",
    [
        (15.95, 7.95, False),
        (16.0, 4.0, True),
        (18.5, 2.0, True),
        (10.0, 8.0, True),
        (11.85, 14.55, True),
        (17.0, 10.1, True),
    ],
)
def test_extended_entry_detection_boundaries(wall_dist, body, expected_ext):
    strike = 25450.0
    close = strike - wall_dist
    cand = _candle(datetime(2026, 12, 22, 9, 31), close + body, close + body + 0.5, close - 0.5, close)
    assert is_extended_oi_wall_entry(cand.close, strike, cand, settings) is expected_ext


# ─── Momentum exception (3-pillar continuation check) ───────────────────────


def _setup_tracker_and_chain(t0, *, opt_type="PE", strike=25450, expiry="2026-12-29", spot_then=25460.0, spot_now=25435.0, ltp_then=48.0, ltp_now=60.5, delta=-0.50, stale_minutes=3):
    tracker = ContractHistoryTracker()
    row_then = _chain_row(
        strike, spot=spot_then, expiry=expiry,
        pe_ltp=ltp_then if opt_type == "PE" else 50.0,
        ce_ltp=ltp_then if opt_type == "CE" else 50.0,
        pe_delta=delta if opt_type == "PE" else -0.50,
        ce_delta=delta if opt_type == "CE" else 0.50,
    )
    tracker.observe(t0 - timedelta(minutes=stale_minutes), spot_then, [row_then])
    row_now = _chain_row(
        strike, spot=spot_now, expiry=expiry,
        pe_ltp=ltp_now if opt_type == "PE" else 50.0,
        ce_ltp=ltp_now if opt_type == "CE" else 50.0,
        pe_delta=delta if opt_type == "PE" else -0.50,
        ce_delta=delta if opt_type == "CE" else 0.50,
    )
    tracker.observe(t0, spot_now, [row_now])
    return tracker, [row_now]


def test_continuation_all_three_pass_allows_immediate_entry():
    t0 = datetime(2026, 12, 22, 10, 10)
    candles = _build_momentum_candles(t0 - timedelta(minutes=5), [25468, 25462, 25456, 25450, 25444, 25432])
    tracker, chain = _setup_tracker_and_chain(t0, spot_then=25456.0, spot_now=25432.0, ltp_then=48.0, ltp_now=60.0)
    levels = [ResistanceLevel(price=25370.0, source="PDL", strength=3)]
    res = evaluate_oi_wall_continuation(
        direction=Direction.BEARISH,
        candidate_spot=25432.0,
        timestamp=t0,
        candles=candles,
        full_chain=chain,
        atm=_atm(25432.0, pe_ltp=60.0),
        tracker=tracker,
        levels=levels,
        config=settings,
    )
    assert res.allowed is True
    assert res.momentum_ok is True
    assert res.premium_ok is True
    assert res.room_ok is True


def test_continuation_strong_momentum_weak_premium_waits():
    t0 = datetime(2026, 12, 22, 10, 10)
    candles = _build_momentum_candles(t0 - timedelta(minutes=5), [25468, 25462, 25456, 25450, 25444, 25432])
    # Spot moved +24 pts favorably (expected ~12.0), option moved only +4.0 (0.33 capture ratio)
    tracker, chain = _setup_tracker_and_chain(t0, spot_then=25456.0, spot_now=25432.0, ltp_then=48.0, ltp_now=52.0)
    levels = [ResistanceLevel(price=25370.0, source="PDL", strength=3)]
    res = evaluate_oi_wall_continuation(
        direction=Direction.BEARISH,
        candidate_spot=25432.0,
        timestamp=t0,
        candles=candles,
        full_chain=chain,
        atm=_atm(25432.0, pe_ltp=52.0),
        tracker=tracker,
        levels=levels,
        config=settings,
    )
    assert res.allowed is False
    assert res.momentum_ok is True
    assert res.premium_ok is False
    assert res.room_ok is True


def test_continuation_strong_premium_insufficient_room_waits():
    t0 = datetime(2026, 12, 22, 10, 10)
    candles = _build_momentum_candles(t0 - timedelta(minutes=5), [25468, 25462, 25456, 25450, 25444, 25432])
    tracker, chain = _setup_tracker_and_chain(t0, spot_then=25456.0, spot_now=25432.0, ltp_then=48.0, ltp_now=60.0)
    # Opposing support only 32 pts away (< 40.0 target_2_fallback_pts)
    levels = [ResistanceLevel(price=25400.0, source="ROUND", strength=2)]
    res = evaluate_oi_wall_continuation(
        direction=Direction.BEARISH,
        candidate_spot=25432.0,
        timestamp=t0,
        candles=candles,
        full_chain=chain,
        atm=_atm(25432.0, pe_ltp=60.0),
        tracker=tracker,
        levels=levels,
        config=settings,
    )
    assert res.allowed is False
    assert res.momentum_ok is True
    assert res.premium_ok is True
    assert res.room_ok is False


def test_continuation_missing_or_stale_data_fails_closed():
    t0 = datetime(2026, 12, 22, 10, 10)
    candles = _build_momentum_candles(t0 - timedelta(minutes=5), [25468, 25462, 25456, 25450, 25444, 25432])
    # Stale snapshot (15 minutes old, outside 3m/5m tolerance)
    tracker, chain = _setup_tracker_and_chain(t0, spot_then=25456.0, spot_now=25432.0, ltp_then=48.0, ltp_now=60.0, stale_minutes=15)
    levels = [ResistanceLevel(price=25370.0, source="PDL", strength=3)]
    res = evaluate_oi_wall_continuation(
        direction=Direction.BEARISH,
        candidate_spot=25432.0,
        timestamp=t0,
        candles=candles,
        full_chain=chain,
        atm=_atm(25432.0, pe_ltp=60.0),
        tracker=tracker,
        levels=levels,
        config=settings,
    )
    assert res.allowed is False
    assert res.premium_ok is False

    # Missing structural levels and empty chain also fail closed
    res_no_data = evaluate_oi_wall_continuation(
        direction=Direction.BEARISH,
        candidate_spot=25432.0,
        timestamp=t0,
        candles=[],
        full_chain=[],
        atm=None,
        tracker=ContractHistoryTracker(),
        levels=[],
        config=settings,
    )
    assert res_no_data.allowed is False
    assert res_no_data.momentum_ok is False
    assert res_no_data.premium_ok is False
    assert res_no_data.room_ok is False


def test_continuation_contract_mismatch_and_zero_delta_fail_closed():
    t0 = datetime(2026, 12, 22, 10, 10)
    candles = _build_momentum_candles(t0 - timedelta(minutes=5), [25468, 25462, 25456, 25450, 25444, 25432])
    levels = [ResistanceLevel(price=25370.0, source="PDL", strength=3)]

    # Prior snapshot recorded on 25500 PE, current resolves to 25450 PE -> must NOT cross-compare!
    tracker = ContractHistoryTracker()
    tracker.observe(t0 - timedelta(minutes=3), 25456.0, [_chain_row(25500, spot=25456.0, expiry="2026-12-29", pe_ltp=48.0, pe_delta=-0.50)])
    chain_now = [_chain_row(25450, spot=25432.0, expiry="2026-12-29", pe_ltp=60.0, pe_delta=-0.50)]
    tracker.observe(t0, 25432.0, chain_now)
    res_mismatch = evaluate_oi_wall_continuation(
        direction=Direction.BEARISH,
        candidate_spot=25432.0,
        timestamp=t0,
        candles=candles,
        full_chain=chain_now,
        atm=_atm(25432.0, pe_ltp=60.0),
        tracker=tracker,
        levels=levels,
        config=settings,
    )
    assert res_mismatch.allowed is False
    assert res_mismatch.premium_ok is False

    # Zero/tiny spot move (zero denominator / negligible expected move)
    tracker2, chain2 = _setup_tracker_and_chain(t0, spot_then=25433.0, spot_now=25432.0, ltp_then=59.0, ltp_now=60.0)
    res_zero = evaluate_oi_wall_continuation(
        direction=Direction.BEARISH,
        candidate_spot=25432.0,
        timestamp=t0,
        candles=candles,
        full_chain=chain2,
        atm=_atm(25432.0, pe_ltp=60.0),
        tracker=tracker2,
        levels=levels,
        config=settings,
    )
    assert res_zero.allowed is False
    assert res_zero.premium_ok is False

    # Invalid zero delta
    tracker3, chain3 = _setup_tracker_and_chain(t0, spot_then=25456.0, spot_now=25432.0, ltp_then=48.0, ltp_now=60.0, delta=0.0)
    res_bad_delta = evaluate_oi_wall_continuation(
        direction=Direction.BEARISH,
        candidate_spot=25432.0,
        timestamp=t0,
        candles=candles,
        full_chain=chain3,
        atm=_atm(25432.0, pe_ltp=60.0),
        tracker=tracker3,
        levels=levels,
        config=settings,
    )
    assert res_bad_delta.allowed is False
    assert res_bad_delta.premium_ok is False


# ─── Pullback lifecycle ─────────────────────────────────────────────────────


def test_valid_bearish_pullback_exact_50pct_boundary_and_cheaper_premium():
    f = OIWallEntryFilter()
    t0 = datetime(2026, 12, 22, 9, 28)
    # Wall 25450, original candidate 25438.15 -> dist 11.85 -> pb_level = 25444.075
    t_q = _qualify_extended(
        f, "CE", 25450.0, t0, 25452.70, 25453.25, 25437.30, 25438.15,
        contract_key=("2026-12-29", 25450, "PE"), opt_px=60.0,
    )
    assert f.pending_pullback is not None
    assert abs(f.pending_pullback.pullback_level - 25444.075) < 1e-6

    t1 = t_q + timedelta(minutes=1)
    # High touches exact 50% level (25444.075), bearish close improved (25442.0 > 25438.15), cheaper premium (56.5 < 60.0)
    d1 = f.update(
        _bias(25450.0, "CE", t1, persistence=5),
        _candle(t1, 25443.8, 25444.075, 25441.5, 25442.0),
        [],
        contract_key=("2026-12-29", 25450, "PE"),
        option_premium=56.5,
    )
    assert d1.status == "QUALIFIED"
    assert d1.trigger_price == 25442.0
    assert d1.retest_timestamp == t1
    assert f.pending_pullback is None


def test_valid_bullish_pullback():
    f = OIWallEntryFilter()
    t0 = datetime(2026, 12, 22, 9, 28)
    # PE wall 25400, candidate 25418.0 -> dist 18.0 -> pb_level = 25409.0
    t_q = _qualify_extended(
        f, "PE", 25400.0, t0, 25406.0, 25419.0, 25405.0, 25418.0,
        contract_key=("2026-12-29", 25400, "CE"), opt_px=70.0,
    )
    t1 = t_q + timedelta(minutes=1)
    d1 = f.update(
        _bias(25400.0, "PE", t1, persistence=5),
        _candle(t1, 25410.0, 25414.0, 25408.5, 25413.0),
        [],
        contract_key=("2026-12-29", 25400, "CE"),
        option_premium=64.0,
    )
    assert d1.status == "QUALIFIED"
    assert d1.trigger_price == 25413.0
    assert d1.retest_timestamp == t1


def test_pullback_rejects_insufficient_retrace_missing_rejection_and_higher_premium():
    f = OIWallEntryFilter()
    t0 = datetime(2026, 12, 22, 9, 28)
    t_q = _qualify_extended(
        f, "CE", 25450.0, t0, 25452.70, 25453.25, 25437.30, 25438.15,
        contract_key=("2026-12-29", 25450, "PE"), opt_px=60.0,
    )
    # Bar 1: insufficient retracement (high 25443.0 < 25444.075)
    t1 = t_q + timedelta(minutes=1)
    d1 = f.update(_bias(25450.0, "CE", t1, 5), _candle(t1, 25442.0, 25443.0, 25439.0, 25440.0), [], contract_key=("2026-12-29", 25450, "PE"), option_premium=55.0)
    assert d1.status == "WAITING"

    # Bar 2: cheaper premium + retraced, but bullish close (no rejection)
    t2 = t_q + timedelta(minutes=2)
    d2 = f.update(_bias(25450.0, "CE", t2, 6), _candle(t2, 25440.0, 25446.0, 25439.5, 25445.0), [], contract_key=("2026-12-29", 25450, "PE"), option_premium=54.0)
    assert d2.status == "WAITING"

    # Bar 3: retraced + bearish rejection, but premium NOT cheaper (60.5 >= 60.0) -> expires!
    t3 = t_q + timedelta(minutes=3)
    d3 = f.update(_bias(25450.0, "CE", t3, 7), _candle(t3, 25446.0, 25447.0, 25441.0, 25442.0), [], contract_key=("2026-12-29", 25450, "PE"), option_premium=60.5)
    assert d3.status == "EXPIRED"
    assert f.state == "EXPIRED"
    assert f.pending_pullback is None


def test_pullback_valid_on_third_candle_and_duplicate_candle_does_not_advance_timer():
    f = OIWallEntryFilter()
    t0 = datetime(2026, 12, 22, 9, 28)
    t_q = _qualify_extended(
        f, "CE", 25450.0, t0, 25452.70, 25453.25, 25437.30, 25438.15,
        contract_key=("2026-12-29", 25450, "PE"), opt_px=60.0,
    )
    t1 = t_q + timedelta(minutes=1)
    c1 = _candle(t1, 25439.0, 25441.0, 25437.0, 25438.0)
    assert f.update(_bias(25450.0, "CE", t1, 5), c1, [], contract_key=("2026-12-29", 25450, "PE"), option_premium=59.0).status == "WAITING"
    assert f.pending_pullback.candles_elapsed == 1
    # Replaying identical candle timestamp must NOT advance timer!
    assert f.update(_bias(25450.0, "CE", t1, 5), c1, [], contract_key=("2026-12-29", 25450, "PE"), option_premium=59.0).status == "WAITING"
    assert f.pending_pullback.candles_elapsed == 1

    t2 = t_q + timedelta(minutes=2)
    assert f.update(_bias(25450.0, "CE", t2, 6), _candle(t2, 25439.0, 25441.0, 25437.0, 25438.0), [], contract_key=("2026-12-29", 25450, "PE"), option_premium=59.0).status == "WAITING"
    assert f.pending_pullback.candles_elapsed == 2

    # Valid pullback on 3rd candle succeeds
    t3 = t_q + timedelta(minutes=3)
    d3 = f.update(_bias(25450.0, "CE", t3, 7), _candle(t3, 25445.0, 25446.5, 25441.0, 25442.0), [], contract_key=("2026-12-29", 25450, "PE"), option_premium=55.5)
    assert d3.status == "QUALIFIED"
    assert d3.trigger_price == 25442.0


def test_pullback_expiry_cannot_be_revived_by_fourth_candle():
    f = OIWallEntryFilter()
    t0 = datetime(2026, 12, 22, 9, 28)
    t_q = _qualify_extended(f, "CE", 25450.0, t0, 25452.70, 25453.25, 25437.30, 25438.15)
    for m in (1, 2, 3):
        tm = t_q + timedelta(minutes=m)
        d = f.update(_bias(25450.0, "CE", tm, 4 + m), _candle(tm, 25438.0, 25440.0, 25435.0, 25437.0), [], contract_key=("2026-12-29", 25450, "PE"), option_premium=61.0)
    assert d.status == "EXPIRED"

    # 4th candle with perfect pullback CANNOT revive expired candidate
    t4 = t_q + timedelta(minutes=4)
    d4 = f.update(_bias(25450.0, "CE", t4, 8), _candle(t4, 25447.0, 25449.0, 25441.0, 25442.0), [], contract_key=("2026-12-29", 25450, "PE"), option_premium=50.0)
    assert d4.status == "EXPIRED"
    assert f.state == "EXPIRED"


@pytest.mark.parametrize("event", ["breach", "wall_roll", "contract_change", "session_reset", "wall_vanish"])
def test_pullback_invalidations(event):
    f = OIWallEntryFilter()
    t0 = datetime(2026, 12, 22, 9, 28)
    t_q = _qualify_extended(f, "CE", 25450.0, t0, 25452.70, 25453.25, 25437.30, 25438.15)
    f.acknowledge_watchlist("CE:25450")
    t1 = t_q + timedelta(minutes=1)
    if event == "breach":
        d = f.update(_bias(25450.0, "CE", t1, 5), _candle(t1, 25445.0, 25460.0, 25444.0, 25458.05), [], contract_key=("2026-12-29", 25450, "PE"), option_premium=50.0)
        assert d.status == "EXPIRED"
    elif event == "wall_roll":
        # Even a favorable same-direction roll (CE 25450 -> CE 25400) must invalidate old pending pullback!
        f.update(_bias(25400.0, "CE", t1, 1), _candle(t1, 25398.0, 25399.0, 25390.0, 25395.0), [], contract_key=("2026-12-29", 25450, "PE"), option_premium=50.0)
        assert f.latest_expired_decision is not None
        assert f.latest_expired_decision.wall_key == "CE:25450"
    elif event == "contract_change":
        d = f.update(_bias(25450.0, "CE", t1, 5), _candle(t1, 25446.0, 25448.0, 25441.0, 25442.0), [], contract_key=("2026-12-29", 25400, "PE"), option_premium=40.0)
        assert d.status == "EXPIRED"
        assert "contract changed" in (d.rejection_reason or "").lower()
    elif event == "wall_vanish":
        d = f.update(None, _candle(t1, 25445.0, 25446.0, 25440.0, 25442.0), [])
        assert d.status == "EXPIRED"
    elif event == "session_reset":
        f.reset_session(_candle(t1 + timedelta(days=1), 25445.0, 25446.0, 25440.0, 25442.0))
        assert f.state == "NO_WALL"
    assert f.pending_pullback is None


# ─── End-to-end engine behavior + Signal #5825 regression ───────────────────


def test_engine_normal_entry_unchanged_and_no_extra_waiting():
    engine = AresEngine()
    t0 = datetime(2026, 12, 22, 9, 40)
    chain = [_chain_row(25450, spot=25442.0, pe_oi=9_000_000, pe_oi_chg=10.0, ce_oi=9_900_000, ce_oi_chg=14.0)]
    levels = [ResistanceLevel(price=25350.0, source="PDL", strength=3)]

    # Bar 1: interaction at CE:25450
    c0 = _candle(t0, 25446.0, 25449.0, 25430.0, 25440.0)
    assert engine.tick(c0, chain, _atm(25440.0), 0.0, levels) is None
    # Bar 2: excursion >= 20 pts
    c1 = _candle(t0 + timedelta(minutes=1), 25440.0, 25442.0, 25420.0, 25425.0)
    assert engine.tick(c1, chain, _atm(25425.0), 0.0, levels) is None
    # Bar 3: persistence=3 -> RETEST_READY
    c2 = _candle(t0 + timedelta(minutes=2), 25425.0, 25432.0, 25422.0, 25430.0)
    assert engine.tick(c2, chain, _atm(25430.0), 0.0, levels) is None
    # Bar 4: normal retest (dist = 10 < 16, body = 4 < 8) -> emits immediately!
    c3 = _candle(t0 + timedelta(minutes=3), 25444.0, 25448.0, 25438.0, 25440.0)
    sig = engine.tick(c3, chain, _atm(25440.0), 0.0, levels)
    assert sig is not None
    assert sig.setup_type == SetupType.OI_WALL_REJECTION
    assert sig.trigger_price == 25440.0
    assert engine.oi_wall_filter.state == "CONSUMED"


def test_engine_signal_5825_reproduction_waits_then_expires_on_breach():
    """Reproduces #5825 (2026-12-22 09:31 IST): 11.85 pt wall dist, 14.55 pt body -> extended -> waits -> wall breached at 09:34."""
    engine = AresEngine()
    settings.apply_profile(EXPIRY_CONFIG)
    t_base = datetime(2026, 12, 22, 9, 27)
    def chain_pe_low(spot, pe_ltp):
        return [
            _chain_row(
                25450,
                spot=spot,
                expiry="2026-12-22",
                pe_ltp=pe_ltp,
                pe_delta=-0.50,
                pe_iv=14.9,
                ce_oi=9_902_490,
                ce_oi_chg=14.05,
                pe_oi=1_000_000,
                pe_oi_chg=1.0,
            )
        ]
    # 25400 support is only 38.15 pts away from 25438.15 (< 40.0 target_2_fallback_pts)
    levels = [ResistanceLevel(price=25400.0, source="ROUND", strength=2)]

    # Warm up to RETEST_READY on CE:25450 without breaching or triggering early
    engine.tick(_candle(t_base, 25452.0, 25453.0, 25440.0, 25444.0), chain_pe_low(25444.0, 40.0), _atm(25444.0, pe_ltp=40.0), 0.0, levels)
    engine.tick(_candle(t_base + timedelta(minutes=1), 25444.0, 25446.0, 25430.0, 25436.0), chain_pe_low(25436.0, 45.5), _atm(25436.0, pe_ltp=45.5), 0.0, levels)
    engine.tick(_candle(t_base + timedelta(minutes=2), 25436.0, 25442.0, 25425.0, 25435.0), chain_pe_low(25435.0, 52.65), _atm(25435.0, pe_ltp=52.65), 0.0, levels)
    # 09:30 bar is bullish (close > open) so RETEST_READY stays armed until 09:31
    engine.tick(_candle(datetime(2026, 12, 22, 9, 30), 25446.0, 25451.0, 25445.0, 25449.40), chain_pe_low(25449.40, 52.65), _atm(25449.40, pe_ltp=52.65), 0.0, levels)

    # 09:31 confirmation candle: open=25452.70, close=25438.15 (body=14.55 >= 8, dist=11.85 < 16)
    c_931 = _candle(datetime(2026, 12, 22, 9, 31), 25452.70, 25453.25, 25437.30, 25438.15)
    sig_931 = engine.tick(c_931, chain_pe_low(25438.15, 60.00), _atm(25438.15, pe_ltp=60.00), 0.0, levels)
    assert sig_931 is None
    assert engine.oi_wall_filter.state == "PENDING_PULLBACK"
    assert engine.oi_wall_filter.pending_pullback is not None
    assert abs(engine.oi_wall_filter.pending_pullback.pullback_level - 25444.075) < 1e-6
    assert engine.last_signal_time is None  # cooldown NOT restarted

    # 09:32 bar: bullish candle (no rejection) -> still waiting
    c_932 = _candle(datetime(2026, 12, 22, 9, 32), 25438.15, 25445.0, 25438.0, 25440.70)
    assert engine.tick(c_932, chain_pe_low(25440.70, 58.95), _atm(25440.70, pe_ltp=58.95), 0.0, levels) is None
    assert engine.oi_wall_filter.state == "PENDING_PULLBACK"

    # 09:33 bar: drops further, no pullback -> still waiting
    c_933 = _candle(datetime(2026, 12, 22, 9, 33), 25440.70, 25441.0, 25429.0, 25430.35)
    assert engine.tick(c_933, chain_pe_low(25430.35, 62.50), _atm(25430.35, pe_ltp=62.50), 0.0, levels) is None
    assert engine.oi_wall_filter.state == "PENDING_PULLBACK"

    # 09:34 bar: spikes above 25450 wall (25458.05) -> invalidated/expired, no trade emitted!
    c_934 = _candle(datetime(2026, 12, 22, 9, 34), 25430.35, 25459.0, 25430.0, 25458.05)
    assert engine.tick(c_934, chain_pe_low(25458.05, 50.50), _atm(25458.05, pe_ltp=50.50), 0.0, levels) is None
    assert engine.oi_wall_filter.pending_pullback is None


def test_engine_pullback_confirmed_emits_fresh_levels_and_timestamp():
    """After pullback wait, entry uses fresh spot price, fresh timestamp, fresh SL/T1/T2, and emits once."""
    engine = AresEngine()
    t0 = datetime(2026, 12, 22, 9, 40)
    def chain(spot, pe_ltp):
        return [
            _chain_row(
                25450,
                spot=spot,
                expiry="2026-12-29",
                pe_ltp=pe_ltp,
                pe_delta=-0.50,
                ce_oi=9_900_000,
                ce_oi_chg=14.0,
                pe_oi=1_000_000,
                pe_oi_chg=1.0,
            )
        ]
    levels = [ResistanceLevel(price=25400.0, source="ROUND", strength=2)]

    engine.tick(_candle(t0, 25446.0, 25449.0, 25435.0, 25440.0), chain(25440.0, 45.0), _atm(25440.0, pe_ltp=45.0), 0.0, levels)
    engine.tick(_candle(t0 + timedelta(minutes=1), 25440.0, 25441.0, 25420.0, 25425.0), chain(25425.0, 52.0), _atm(25425.0, pe_ltp=52.0), 0.0, levels)
    engine.tick(_candle(t0 + timedelta(minutes=2), 25425.0, 25432.0, 25422.0, 25430.0), chain(25430.0, 50.0), _atm(25430.0, pe_ltp=50.0), 0.0, levels)

    # Extended entry (dist = 18 >= 16, room = 32 < 40) -> enters PENDING_PULLBACK
    t_q = t0 + timedelta(minutes=3)
    c_q = _candle(t_q, 25436.0, 25440.0, 25430.0, 25432.0)
    assert engine.tick(c_q, chain(25432.0, 60.0), _atm(25432.0, pe_ltp=60.0), 0.0, levels) is None
    assert engine.oi_wall_filter.state == "PENDING_PULLBACK"

    # Pullback bar 1: retraces >= 25441.0, rejects bearish to 25440.0, cheaper premium 55.0 < 60.0
    t_pb = t_q + timedelta(minutes=1)
    c_pb = _candle(t_pb, 25444.0, 25445.0, 25439.0, 25440.0)
    sig = engine.tick(c_pb, chain(25440.0, 55.0), _atm(25440.0, pe_ltp=55.0), 0.0, levels)
    assert sig is not None
    assert sig.trigger_price == 25440.0
    assert sig.timestamp == t_pb
    assert sig.stop_loss == 25456.0   # fresh 16 pt SL from 25440.0 (NOT 25448.0 from 25432.0!)
    assert sig.target_1 == 25415.0    # fresh 25 pt T1 from 25440.0
    assert engine.oi_wall_filter.state == "CONSUMED"

    # No duplicate signal on next bar
    t_next = t_pb + timedelta(minutes=1)
    assert engine.tick(_candle(t_next, 25442.0, 25445.0, 25438.0, 25439.0), chain(25439.0, 56.0), _atm(25439.0, pe_ltp=56.0), 0.0, levels) is None


def test_engine_momentum_override_allows_immediate_extended_entry():
    """Extended entry emits immediately when momentum, responsiveness, and structural room all pass."""
    engine = AresEngine()
    t0 = datetime(2026, 12, 22, 10, 0)
    levels = [ResistanceLevel(price=25370.0, source="PDL", strength=3)]

    def chain(spot, pe_ltp):
        return [
            _chain_row(
                25450,
                spot=spot,
                expiry="2026-12-29",
                pe_ltp=pe_ltp,
                pe_delta=-0.50,
                ce_oi=9_900_000,
                ce_oi_chg=14.0,
                pe_oi=1_000_000,
                pe_oi_chg=1.0,
            )
        ]

    # Bar 5 retests inside the 20-pt cap (dist=19 >= 16, body=10 >= 8) with strong momentum,
    # responsive same-contract option premium, and clear room to 25370 (61 pts >= 40).
    seq = [
        (0, 25448.0, 25449.0, 25440.0, 25446.0, 46.0),  # interaction (dist < 80, high >= 25430)
        (1, 25446.0, 25447.0, 25438.0, 25444.0, 47.0),  # persistence=2
        (2, 25444.0, 25445.0, 25420.0, 25442.0, 48.0),  # excursion=30>=20, persistence=3 -> RETEST_READY
        (3, 25442.0, 25443.0, 25425.0, 25428.0, 55.0),  # close dist=22 > 20 -> stays RETEST_READY
        (4, 25436.0, 25437.0, 25427.0, 25429.0, 54.5),  # close dist=21 > 20 -> stays RETEST_READY
        (5, 25441.0, 25441.0, 25430.0, 25431.0, 60.0),  # extended retest: er5=0.71, m3=+11, cap=2.18, room=61
    ]
    last_sig = None
    for m, o, h, lo, c, ltp in seq:
        last_sig = engine.tick(_candle(t0 + timedelta(minutes=m), o, h, lo, c), chain(c, ltp), _atm(c, pe_ltp=ltp), 0.0, levels)
    assert last_sig is not None
    assert last_sig.setup_type == SetupType.OI_WALL_REJECTION
    assert last_sig.trigger_price == 25431.0
    assert engine.oi_wall_filter.state == "CONSUMED"


def test_pullback_vwap_guard_cannot_be_bypassed_and_expiry_does_not_loop():
    f = OIWallEntryFilter()
    t0 = datetime(2026, 12, 22, 9, 28)
    _arm_to_retest_ready(f, "CE", 25450.0, t0)
    t_q = t0 + timedelta(minutes=2)
    qc = _candle(t_q, 25452.70, 25453.25, 25437.30, 25438.15)
    dec = f.update(_bias(25450.0, "CE", t_q, persistence=4, oi_chg=0.5), qc, [])
    assert dec.status == "QUALIFIED"
    f.enter_pending_pullback(dec, qc, contract_key=("2026-12-29", 25450, "PE"), option_premium=60.0, reason="ext")

    # Bar 1: retraced + rejected + cheaper premium, BUT stale OI (< 1.0%) + VWAP ext > 45 pts -> blocked!
    t1 = t_q + timedelta(minutes=1)
    c1 = _candle(t1, 25445.0, 25446.0, 25441.0, 25442.0, vwap=25500.0)
    d1 = f.update(_bias(25450.0, "CE", t1, 5, oi_chg=0.5), c1, [], contract_key=("2026-12-29", 25450, "PE"), option_premium=55.0)
    assert d1.status == "WAITING"

    # Bars 2 & 3 expire
    for m in (2, 3):
        tm = t_q + timedelta(minutes=m)
        d = f.update(_bias(25450.0, "CE", tm, 4 + m, oi_chg=0.5), _candle(tm, 25440.0, 25441.0, 25437.0, 25438.0), [], contract_key=("2026-12-29", 25450, "PE"), option_premium=61.0)
    assert d.status == "EXPIRED"

    # Repeated ticks on same wall never recreate pending pullback loop
    for m in (4, 5):
        tm = t_q + timedelta(minutes=m)
        dx = f.update(_bias(25450.0, "CE", tm, 4 + m, oi_chg=0.5), _candle(tm, 25446.0, 25447.0, 25440.0, 25442.0), [], contract_key=("2026-12-29", 25450, "PE"), option_premium=50.0)
        assert dx.status == "EXPIRED"
        assert f.pending_pullback is None
