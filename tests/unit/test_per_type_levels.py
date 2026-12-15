"""
TASK-185 — per-setup-type SL / T1 / T2 override.

The engine applies a config-driven, per-setup-type level policy to every signal
before the R:R gate:
  * SL and T1 are REPLACED with fixed absolute distances from the trigger price.
  * T2 stays structural (whatever the detector found) as long as it lies beyond
    the new T1; otherwise it falls back to the per-type distance.

These tests pin that behavior and the shipped config defaults.
"""
from datetime import datetime

import pytest

from models import AresSignal, SetupType, Direction, ResistanceLevel
from config_profiles import TuningConfig, SetupLevels, _PER_TYPE_LEVELS_DEFAULT, _PER_TYPE_LEVELS_EXPIRY
from engine import apply_per_type_levels


def lvl(price):
    return ResistanceLevel(price=price, source="test", strength=2)


APPROVED = {
    "EXHAUSTION_REVERSAL": (18.0, 24.0, 45.0),
    "TREND_CONTINUATION": (18.0, 22.0, 55.0),
    "OI_WALL_REJECTION": (16.0, 25.0, 40.0),
    "FAILED_BREAKOUT": (16.0, 22.0, 55.0),
    "IV_GATED_BREAKOUT": (18.0, 30.0, 70.0),
}


def make_signal(setup_type, direction, entry, stop_loss, target_1, target_2):
    """Minimal AresSignal for policy tests (structural SL/T1/T2 supplied raw)."""
    return AresSignal(
        setup_type=setup_type,
        direction=direction,
        trigger_price=entry,
        stop_loss=stop_loss,
        target_1=target_1,
        target_2=target_2,
        confidence="HIGH",
        reasons=["test"],
        timestamp=datetime(2026, 7, 9, 10, 0, 0),
        strike_to_trade=25000,
        option_type="CE",
    )


@pytest.fixture
def settings():
    return TuningConfig()


# ── SL / T1 become fixed per-type distances, both directions ──────────────────

@pytest.mark.parametrize("setup_key", list(APPROVED))
def test_bullish_sl_t1_replaced_with_fixed_distance(settings, setup_key):
    sl_pts, t1_pts, _ = APPROVED[setup_key]
    entry = 25000.0
    sig = make_signal(
        SetupType(setup_key), Direction.BULLISH, entry,
        # deliberately absurd structural values that must be overwritten
        stop_loss=entry - 3.0, target_1=entry + 500.0, target_2=entry + 900.0,
    )
    apply_per_type_levels(sig, settings)
    assert sig.stop_loss == pytest.approx(entry - sl_pts)
    assert sig.target_1 == pytest.approx(entry + t1_pts)


@pytest.mark.parametrize("setup_key", list(APPROVED))
def test_bearish_sl_t1_replaced_with_fixed_distance(settings, setup_key):
    sl_pts, t1_pts, _ = APPROVED[setup_key]
    entry = 25000.0
    sig = make_signal(
        SetupType(setup_key), Direction.BEARISH, entry,
        stop_loss=entry + 3.0, target_1=entry - 500.0, target_2=entry - 900.0,
    )
    apply_per_type_levels(sig, settings)
    assert sig.stop_loss == pytest.approx(entry + sl_pts)
    assert sig.target_1 == pytest.approx(entry - t1_pts)


# ── T2: nearest structural level beyond T1, else per-type fallback ────────────

def test_bullish_t2_is_nearest_structural_level_beyond_t1(settings):
    entry = 25000.0  # EXHAUSTION new T1 = entry+24
    # levels: one below T1 (ignored), two beyond T1 -> pick the nearer (entry+60)
    levels = [lvl(entry + 10.0), lvl(entry + 60.0), lvl(entry + 160.0)]
    sig = make_signal(SetupType.EXHAUSTION_REVERSAL, Direction.BULLISH, entry,
                      stop_loss=entry - 3.0, target_1=entry + 10.0, target_2=entry + 5.0)
    apply_per_type_levels(sig, settings, levels)
    assert sig.target_2 == pytest.approx(entry + 60.0)


def test_bullish_t2_fallback_when_no_level_beyond_t1(settings):
    entry = 25000.0  # new T1 = entry+24; only a level below it -> per-type fallback 45
    levels = [lvl(entry + 15.0)]
    sig = make_signal(SetupType.EXHAUSTION_REVERSAL, Direction.BULLISH, entry,
                      stop_loss=entry - 3.0, target_1=entry + 10.0, target_2=entry + 5.0)
    apply_per_type_levels(sig, settings, levels)
    assert sig.target_2 == pytest.approx(entry + 45.0)


def test_bullish_t2_fallback_when_no_levels_at_all(settings):
    entry = 25000.0
    sig = make_signal(SetupType.EXHAUSTION_REVERSAL, Direction.BULLISH, entry,
                      stop_loss=entry - 3.0, target_1=entry + 10.0, target_2=entry + 5.0)
    apply_per_type_levels(sig, settings, levels=None)
    assert sig.target_2 == pytest.approx(entry + 45.0)


def test_bearish_t2_is_nearest_structural_level_beyond_t1(settings):
    entry = 25000.0  # new T1 = entry-24; nearer level below T1 is entry-60
    levels = [lvl(entry - 10.0), lvl(entry - 60.0), lvl(entry - 160.0)]
    sig = make_signal(SetupType.EXHAUSTION_REVERSAL, Direction.BEARISH, entry,
                      stop_loss=entry + 3.0, target_1=entry - 10.0, target_2=entry - 5.0)
    apply_per_type_levels(sig, settings, levels)
    assert sig.target_2 == pytest.approx(entry - 60.0)


def test_bearish_t2_fallback_when_no_level_beyond_t1(settings):
    entry = 25000.0
    levels = [lvl(entry - 15.0)]
    sig = make_signal(SetupType.EXHAUSTION_REVERSAL, Direction.BEARISH, entry,
                      stop_loss=entry + 3.0, target_1=entry - 10.0, target_2=entry - 5.0)
    apply_per_type_levels(sig, settings, levels)
    assert sig.target_2 == pytest.approx(entry - 45.0)


# ── R:R gate: every default config passes (nothing suppressed) ────────────────

@pytest.mark.parametrize("setup_key", list(APPROVED))
def test_default_configs_pass_rr_gate(settings, setup_key):
    entry = 25000.0
    sig = make_signal(
        SetupType(setup_key), Direction.BULLISH, entry,
        stop_loss=entry - 3.0, target_1=entry + 500.0, target_2=entry + 900.0,
    )
    apply_per_type_levels(sig, settings)
    risk = abs(sig.trigger_price - sig.stop_loss)
    reward = abs(sig.target_1 - sig.trigger_price)
    assert risk > 0
    assert reward / risk >= settings.min_rr_ratio


# ── Safety: unknown / missing setup key leaves structural levels intact ───────

def test_unknown_setup_type_leaves_levels_untouched():
    settings = TuningConfig()
    settings.per_type_levels = {}  # nothing configured
    entry = 25000.0
    sig = make_signal(
        SetupType.OI_WALL_REJECTION, Direction.BULLISH, entry,
        stop_loss=entry - 48.0, target_1=entry + 33.0, target_2=entry + 66.0,
    )
    apply_per_type_levels(sig, settings)
    assert sig.stop_loss == pytest.approx(entry - 48.0)
    assert sig.target_1 == pytest.approx(entry + 33.0)
    assert sig.target_2 == pytest.approx(entry + 66.0)


# ── Config: both shipped profiles expose the approved table ───────────────────

def test_default_table_matches_approved_values():
    for key, (sl, t1, t2) in APPROVED.items():
        lv = _PER_TYPE_LEVELS_DEFAULT[key]
        assert (lv.stop_pts, lv.target_1_pts, lv.target_2_fallback_pts) == (sl, t1, t2)


def test_both_profiles_carry_all_setup_types():
    from config_profiles import NON_EXPIRY_CONFIG, EXPIRY_CONFIG
    assert set(NON_EXPIRY_CONFIG.per_type_levels) == set(APPROVED)
    for key, (sl, t1, t2) in APPROVED.items():
        lv = NON_EXPIRY_CONFIG.per_type_levels[key]
        assert isinstance(lv, SetupLevels)
        assert (lv.stop_pts, lv.target_1_pts, lv.target_2_fallback_pts) == (sl, t1, t2)

    assert set(EXPIRY_CONFIG.per_type_levels) == set(APPROVED)
    for key, (_sl, t1, t2) in APPROVED.items():
        lv = EXPIRY_CONFIG.per_type_levels[key]
        assert isinstance(lv, SetupLevels)
        assert lv == _PER_TYPE_LEVELS_EXPIRY[key]
        assert (lv.stop_pts, lv.target_1_pts, lv.target_2_fallback_pts) == (14.0, t1, t2)


# ── TASK-20261207b: Minimum T1→T2 structural clearance ─────────────────────────

def test_bullish_t2_skips_cramped_oi_wall_just_above_t1_signal_693(settings):
    """Replay live trade #0248 (signal 693): 25800 CE wall sat 1.3 pts above T1=25793.7 at 18/30/70."""
    entry = 25763.7  # IV_GATED_BREAKOUT: T1=25793.7, T2fb=25833.7, min_gap=20.0
    levels = [lvl(25800.0), lvl(25850.0)]
    sig = make_signal(SetupType.IV_GATED_BREAKOUT, Direction.BULLISH, entry,
                      stop_loss=0.0, target_1=0.0, target_2=0.0)
    apply_per_type_levels(sig, settings, levels)
    assert sig.target_1 == pytest.approx(25793.7)
    assert sig.target_2 == pytest.approx(25850.0)


def test_bullish_t2_falls_back_when_only_cramped_level_beyond_t1(settings):
    """When the only structural level beyond T1 is too close, fall back to T2fb."""
    entry = 25763.7  # IV_GATED_BREAKOUT: T1=25793.7, T2fb=25833.7
    levels = [lvl(25800.0)]
    sig = make_signal(SetupType.IV_GATED_BREAKOUT, Direction.BULLISH, entry,
                      stop_loss=0.0, target_1=0.0, target_2=0.0)
    apply_per_type_levels(sig, settings, levels)
    assert sig.target_2 == pytest.approx(entry + 70.0)


def test_bearish_t2_skips_cramped_oi_wall_just_below_t1_signal_692(settings):
    """Replay signal 692: OI_WALL_REJECTION BEARISH T1=25711.3, 25700 wall only 11.3 pts away (<15)."""
    entry = 25736.3  # OI_WALL_REJECTION: T1=25711.3, T2fb=25696.3, min_gap=15.0
    levels = [lvl(25700.0), lvl(25650.0)]
    sig = make_signal(SetupType.OI_WALL_REJECTION, Direction.BEARISH, entry,
                      stop_loss=0.0, target_1=0.0, target_2=0.0)
    apply_per_type_levels(sig, settings, levels)
    assert sig.target_1 == pytest.approx(25711.3)
    assert sig.target_2 == pytest.approx(25650.0)


def test_t2_clearance_exact_boundary_accepted_and_below_rejected(settings):
    """OI_WALL_REJECTION min_gap = min(20, 40-25) = 15.0; IV_GATED_BREAKOUT min_gap = 20.0."""
    # Exact boundary accepted (15.0 pts past T1 for OI_WALL_REJECTION); second level ensures
    # acceptance is distinguished from falling back to T2fb (which also equals 25807.45).
    entry_oi = 25767.45  # T1=25792.45
    sig_ok = make_signal(SetupType.OI_WALL_REJECTION, Direction.BULLISH, entry_oi, 0.0, 0.0, 0.0)
    apply_per_type_levels(sig_ok, settings, [lvl(25792.45 + 15.0), lvl(25850.0)])
    assert sig_ok.target_2 == pytest.approx(25807.45)

    # Just below boundary rejected -> falls back to T2fb (25807.45) or next level
    sig_skip = make_signal(SetupType.OI_WALL_REJECTION, Direction.BULLISH, entry_oi, 0.0, 0.0, 0.0)
    apply_per_type_levels(sig_skip, settings, [lvl(25792.45 + 14.95), lvl(25850.0)])
    assert sig_skip.target_2 == pytest.approx(25850.0)

    # IV_GATED_BREAKOUT exact boundary 20.0 pts past T1 accepted; 19.95 pts rejected
    entry_iv = 25763.7  # T1=25793.7 (30.0 pts)
    sig_iv = make_signal(SetupType.IV_GATED_BREAKOUT, Direction.BULLISH, entry_iv, 0.0, 0.0, 0.0)
    apply_per_type_levels(sig_iv, settings, [lvl(25793.7 + 20.0), lvl(25850.0)])
    assert sig_iv.target_2 == pytest.approx(25813.7)

    sig_iv_skip = make_signal(SetupType.IV_GATED_BREAKOUT, Direction.BULLISH, entry_iv, 0.0, 0.0, 0.0)
    apply_per_type_levels(sig_iv_skip, settings, [lvl(25793.7 + 19.95), lvl(25850.0)])
    assert sig_iv_skip.target_2 == pytest.approx(25850.0)
