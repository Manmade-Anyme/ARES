from datetime import datetime

import pytest

import detectors.oi_wall as oi_wall
import detectors.oi_wall_entry as oi_wall_entry
from config import settings
from config_profiles import EXPIRY_CONFIG, NON_EXPIRY_CONFIG
from detectors.oi_wall import OIWallDetector
from models import OHLCVCandle


@pytest.fixture(params=[(NON_EXPIRY_CONFIG, True), (EXPIRY_CONFIG, False)], ids=["non_expiry", "expiry"])
def configured_profile(request):
    previous = settings._tuning
    settings.apply_profile(request.param[0])
    try:
        yield request.param[1]
    finally:
        settings.apply_profile(previous)


def test_candle_interaction_uses_profile_approach_distance(configured_profile):
    candle = OHLCVCandle(
        timestamp=datetime(2026, 11, 16, 10, 0),
        open=23950.0,
        high=24005.0,
        low=23920.0,
        close=23930.0,
        volume=1000,
    )

    assert OIWallDetector._check_candle_interaction(
        candle, strike=24000.0, wall_option_type="CE", interaction_dist=20.0
    ) is configured_profile


def test_oi_wall_settings_have_no_silent_fallback_helpers():
    assert not hasattr(settings, "oi_wall_approach_distance_pts")
    assert not any(name.startswith("_setting_") for name in vars(oi_wall))
    assert not any(name.startswith("_setting_") for name in vars(oi_wall_entry))


def test_oi_wall_profile_approach_distances_remain_configured():
    assert EXPIRY_CONFIG.oi_wall_approach_distance == 60.0
    assert NON_EXPIRY_CONFIG.oi_wall_approach_distance == 80.0
