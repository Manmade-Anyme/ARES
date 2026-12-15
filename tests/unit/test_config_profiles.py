"""
Tests for config_profiles, config, and expiry_detector modules.
Ensures the auto-switching logic works correctly without breaking existing settings.
"""
import pytest
from unittest.mock import patch
from dataclasses import fields as dc_fields
from datetime import date
from config import Settings
from config_profiles import TuningConfig, EXPIRY_CONFIG, NON_EXPIRY_CONFIG
from detectors import expiry_detector


# ─── TuningConfig Dataclass Tests ────────────────────────────────────────────

class TestTuningConfig:
    """Tests that the TuningConfig dataclass and both profiles are well-formed."""

    def test_both_profiles_are_tuning_config_instances(self):
        assert isinstance(EXPIRY_CONFIG, TuningConfig)
        assert isinstance(NON_EXPIRY_CONFIG, TuningConfig)

    def test_profiles_have_different_values(self):
        """At least some values should differ between the two profiles."""
        differences = 0
        for f in dc_fields(TuningConfig):
            if getattr(EXPIRY_CONFIG, f.name) != getattr(NON_EXPIRY_CONFIG, f.name):
                differences += 1
        assert differences > 0, "Profiles should have at least some different values"

    def test_profiles_share_unchanged_fields(self):
        """Fields not tuned for expiry should be identical in both profiles."""
        assert EXPIRY_CONFIG.poll_interval_seconds == NON_EXPIRY_CONFIG.poll_interval_seconds
        assert EXPIRY_CONFIG.candle_buffer_size == NON_EXPIRY_CONFIG.candle_buffer_size
        assert EXPIRY_CONFIG.strike_interval == NON_EXPIRY_CONFIG.strike_interval
        assert not hasattr(EXPIRY_CONFIG, "entry_zone_offset_pts")
        assert EXPIRY_CONFIG.oi_wall_arm_min_oi_change_pct == NON_EXPIRY_CONFIG.oi_wall_arm_min_oi_change_pct == 1.0
        assert EXPIRY_CONFIG.oi_wall_proximity_window_pts == NON_EXPIRY_CONFIG.oi_wall_proximity_window_pts == 65.0

    def test_expiry_profile_values(self):
        """Expiry sensitivity values stay explicit and scoped to this profile."""
        assert EXPIRY_CONFIG.signal_cooldown_minutes == 10
        assert EXPIRY_CONFIG.breakout_confirmation_candles == 2
        assert EXPIRY_CONFIG.breakout_writers_active_min_pct == 5.0
        assert EXPIRY_CONFIG.breakout_weak_volume_ratio == 0.75
        assert EXPIRY_CONFIG.oi_wall_min_oi == 6_000_000
        assert EXPIRY_CONFIG.oi_wall_min_oi_change_pct == 5.0
        assert EXPIRY_CONFIG.oi_wall_arm_min_oi_change_pct == 1.0
        assert EXPIRY_CONFIG.oi_wall_proximity_window_pts == 65.0
        assert EXPIRY_CONFIG.oi_wall_approach_distance == 60.0
        assert EXPIRY_CONFIG.oi_wall_test_distance == 15.0
        assert EXPIRY_CONFIG.oi_wall_min_excursion_pts == 15.0
        assert EXPIRY_CONFIG.oi_wall_retest_distance_pts == 15.0
        assert EXPIRY_CONFIG.exhaustion_volume_multiplier == 2.5
        assert EXPIRY_CONFIG.exhaustion_body_ratio == 0.30
        assert EXPIRY_CONFIG.exhaustion_iv_spike_threshold == 3.5
        assert EXPIRY_CONFIG.continuation_enabled is True
        assert EXPIRY_CONFIG.trend_expansion_enabled is True
        assert EXPIRY_CONFIG.trend_expansion_min_regime_score == 2
        assert EXPIRY_CONFIG.trend_expansion_pdc_extension_pts == 70.0
        assert EXPIRY_CONFIG.trend_expansion_max_breakout_vwap_zscore == 1.45
        assert EXPIRY_CONFIG.trend_expansion_max_vwap_extension_pts == 65.0
        assert EXPIRY_CONFIG.trend_expansion_min_overhead_room_pts == 25.0
        assert EXPIRY_CONFIG.continuation_min_score == 2
        assert EXPIRY_CONFIG.continuation_resume_volume_ratio == 1.2
        assert EXPIRY_CONFIG.continuation_pullback_max_candles == 8
        assert EXPIRY_CONFIG.level_scan_range == 400.0
        assert EXPIRY_CONFIG.option_sl_noise_buffer_pts == 1.5
        assert EXPIRY_CONFIG.option_sl_stale_iv_buffer_pts == 0.0
        assert EXPIRY_CONFIG.option_sl_max_loss_pct == 0.20
        assert EXPIRY_CONFIG.risk_per_trade_pct == 2.5
        assert NON_EXPIRY_CONFIG.option_sl_noise_buffer_pts == 3.0
        assert NON_EXPIRY_CONFIG.option_sl_stale_iv_buffer_pts == 1.5
        assert NON_EXPIRY_CONFIG.option_sl_max_loss_pct is None
        assert NON_EXPIRY_CONFIG.risk_per_trade_pct == 4.0
        for setup_key in ("EXHAUSTION_REVERSAL", "TREND_CONTINUATION", "OI_WALL_REJECTION",
                          "FAILED_BREAKOUT", "IV_GATED_BREAKOUT"):
            assert EXPIRY_CONFIG.per_type_levels[setup_key].stop_pts == 14.0
        assert EXPIRY_CONFIG.exhaustion_min_extension_pts == 30.0
        assert EXPIRY_CONFIG.exhaustion_min_wick_ratio == 0.30
        assert EXPIRY_CONFIG.exhaustion_min_score == 2
        assert EXPIRY_CONFIG.exhaustion_execution_eligible is True
        assert EXPIRY_CONFIG.failed_breakout_execution_eligible is True
        assert EXPIRY_CONFIG.iv_breakout_enabled is True
        assert EXPIRY_CONFIG.iv_breakout_execution_eligible is True
        assert EXPIRY_CONFIG.trend_expansion_execution_eligible is True

    def test_non_expiry_profile_values(self):
        """Spot-check specific non-expiry profile values."""
        assert NON_EXPIRY_CONFIG.signal_cooldown_minutes == 10
        assert NON_EXPIRY_CONFIG.breakout_confirmation_candles == 3
        assert NON_EXPIRY_CONFIG.oi_wall_min_oi == 4_000_000
        assert NON_EXPIRY_CONFIG.oi_wall_min_oi_change_pct == 5.0
        assert NON_EXPIRY_CONFIG.oi_wall_arm_min_oi_change_pct == 1.0
        assert NON_EXPIRY_CONFIG.oi_wall_proximity_window_pts == 65.0
        assert NON_EXPIRY_CONFIG.breakout_writers_active_min_pct == 10.0
        assert NON_EXPIRY_CONFIG.exhaustion_volume_multiplier == 2.5
        assert NON_EXPIRY_CONFIG.continuation_min_score == 2
        assert NON_EXPIRY_CONFIG.trend_expansion_enabled is True
        assert NON_EXPIRY_CONFIG.trend_expansion_min_regime_score == 2
        assert NON_EXPIRY_CONFIG.trend_expansion_pdc_extension_pts == 70.0
        assert NON_EXPIRY_CONFIG.trend_expansion_max_breakout_vwap_zscore == 1.45
        assert NON_EXPIRY_CONFIG.trend_expansion_max_vwap_extension_pts == 65.0
        assert NON_EXPIRY_CONFIG.trend_expansion_min_overhead_room_pts == 25.0
        assert NON_EXPIRY_CONFIG.per_type_levels["EXHAUSTION_REVERSAL"].stop_pts == 18.0
        assert NON_EXPIRY_CONFIG.exhaustion_min_extension_pts == 30.0
        assert NON_EXPIRY_CONFIG.exhaustion_min_wick_ratio == 0.30
        assert NON_EXPIRY_CONFIG.exhaustion_min_score == 2
        assert NON_EXPIRY_CONFIG.exhaustion_execution_eligible is True
        assert NON_EXPIRY_CONFIG.failed_breakout_execution_eligible is True
        assert NON_EXPIRY_CONFIG.iv_breakout_enabled is True
        assert NON_EXPIRY_CONFIG.iv_breakout_execution_eligible is True
        assert NON_EXPIRY_CONFIG.trend_expansion_execution_eligible is True
        assert NON_EXPIRY_CONFIG.level_scan_range == 500.0

    def test_oi_wall_watchlist_alert_enabled_in_both_profiles(self):
        assert TuningConfig().oi_wall_enable_watchlist_alert is True
        assert NON_EXPIRY_CONFIG.oi_wall_enable_watchlist_alert is True
        assert EXPIRY_CONFIG.oi_wall_enable_watchlist_alert is True

    def test_oi_wall_hardening_defaults_in_all_profiles(self):
        for cfg in (TuningConfig(), NON_EXPIRY_CONFIG, EXPIRY_CONFIG):
            assert cfg.oi_wall_rearm_cooldown_minutes == 60
            assert cfg.oi_wall_max_favorable_vwap_extension_pts == 45.0
            assert cfg.oi_wall_stale_oi_change_floor_pct == 1.0

    def test_non_expiry_inherits_all_defaults(self):
        """NON_EXPIRY_CONFIG should be a clean default instance with zero overrides."""
        base = TuningConfig()
        diffs = [
            f.name for f in dc_fields(TuningConfig)
            if getattr(base, f.name) != getattr(NON_EXPIRY_CONFIG, f.name)
        ]
        assert diffs == [], f"NON_EXPIRY_CONFIG unexpectedly diverged from TuningConfig defaults: {diffs}"

    def test_expiry_only_diverges_on_tuned_parameters(self):
        """EXPIRY_CONFIG should only override its explicit expiry-tuned parameters."""
        expected_expiry_divergences = {
            "breakout_confirmation_candles",
            "breakout_writers_active_min_pct",
            "oi_wall_min_oi",
            "oi_wall_approach_distance",
            "oi_wall_test_distance",
            "oi_wall_min_excursion_pts",
            "oi_wall_retest_distance_pts",
            "exhaustion_body_ratio",
            "exhaustion_iv_spike_threshold",
            "level_scan_range",
            "continuation_regime_min_candles",
            "continuation_pullback_vwap_pts",
            "continuation_pullback_max_candles",
            "per_type_levels",
            "risk_per_trade_pct",
            "option_sl_noise_buffer_pts",
            "option_sl_stale_iv_buffer_pts",
            "option_sl_max_loss_pct",
        }
        base = TuningConfig()
        actual_divergences = {
            f.name for f in dc_fields(TuningConfig)
            if getattr(base, f.name) != getattr(EXPIRY_CONFIG, f.name)
        }
        assert actual_divergences == expected_expiry_divergences


# ─── Settings Facade Tests ──────────────────────────────────────────────────

class TestSettings:
    """Tests the unified Settings facade that combines Secrets + TuningConfig."""

    def test_settings_exposes_secrets(self):
        """settings.xxx should work for secret fields."""
        s = Settings()
        assert hasattr(s, "dhan_client_id")
        assert hasattr(s, "dhan_access_token")
        assert hasattr(s, "discord_webhook_url")

    def test_settings_exposes_tuning(self):
        """settings.xxx should work for tuning fields."""
        s = Settings()
        assert isinstance(s.signal_cooldown_minutes, int)
        assert isinstance(s.structural_target_min_distance_pts, float)
        assert isinstance(s.oi_wall_min_oi, int)

    def test_apply_profile_changes_tuning(self):
        """apply_profile should swap the tuning config."""
        s = Settings()

        s.apply_profile(EXPIRY_CONFIG)
        assert s.signal_cooldown_minutes == 10
        assert s.level_scan_range == 400.0
        assert s.oi_wall_min_oi == 6_000_000
        assert s.oi_wall_min_oi_change_pct == 5.0
        assert s.continuation_min_score == 2

        s.apply_profile(NON_EXPIRY_CONFIG)
        assert s.signal_cooldown_minutes == 10
        assert s.level_scan_range == 500.0
        assert s.oi_wall_min_oi == 4_000_000

    def test_apply_profile_preserves_secrets(self):
        """Swapping the tuning profile must NOT affect secrets."""
        s = Settings()
        original_client_id = s.dhan_client_id
        original_webhook = s.discord_webhook_url

        s.apply_profile(EXPIRY_CONFIG)

        assert s.dhan_client_id == original_client_id
        assert s.discord_webhook_url == original_webhook

    def test_unknown_attribute_raises(self):
        """Accessing a non-existent attribute should raise AttributeError."""
        s = Settings()
        with pytest.raises(AttributeError):
            _ = s.totally_fake_attribute


# ─── Expiry Detector Tests ──────────────────────────────────────────────────

class TestExpiryDetector:
    """Tests for expiry day detection logic."""

    def test_simple_tuesday_is_expiry(self):
        with patch.object(expiry_detector, "_today_ist", return_value=date(2026, 6, 16)):
            assert expiry_detector.is_expiry_day_simple() is True

    def test_simple_monday_is_not_expiry(self):
        with patch.object(expiry_detector, "_today_ist", return_value=date(2026, 6, 15)):
            assert expiry_detector.is_expiry_day_simple() is False

    def test_simple_wednesday_is_not_expiry(self):
        with patch.object(expiry_detector, "_today_ist", return_value=date(2026, 6, 17)):
            assert expiry_detector.is_expiry_day_simple() is False

    def test_simple_friday_is_not_expiry(self):
        with patch.object(expiry_detector, "_today_ist", return_value=date(2026, 6, 19)):
            assert expiry_detector.is_expiry_day_simple() is False

    def test_simple_thursday_is_not_expiry(self):
        with patch.object(expiry_detector, "_today_ist", return_value=date(2026, 6, 18)):
            assert expiry_detector.is_expiry_day_simple() is False

    @pytest.mark.asyncio
    async def test_api_fallback_on_tuesday(self):
        """When API fails on Tuesday, fallback returns True."""
        with patch.object(expiry_detector, "_today_ist", return_value=date(2026, 6, 16)), \
             patch("dhanhq.dhanhq") as mock_dhanhq:
            mock_dhanhq.side_effect = Exception("API offline")
            result = await expiry_detector.is_expiry_day_from_api()
            assert result is True

    @pytest.mark.asyncio
    async def test_api_fallback_on_wednesday(self):
        """When API fails on Wednesday, fallback returns False."""
        with patch.object(expiry_detector, "_today_ist", return_value=date(2026, 6, 17)), \
             patch("dhanhq.dhanhq") as mock_dhanhq:
            mock_dhanhq.side_effect = Exception("API offline")
            result = await expiry_detector.is_expiry_day_from_api()
            assert result is False
