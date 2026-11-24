from pydantic_settings import BaseSettings, SettingsConfigDict
from config_profiles import TuningConfig, NON_EXPIRY_CONFIG, OI_WATCH_JEV_CONFIG


class Secrets(BaseSettings):
    """
    Credentials and API keys only.
    Loaded from .env file or environment variables (e.g., fly.io secrets).
    """
    security_id: str = "13"
    exchange_segment: str = "IDX_I"

    discord_webhook_url: str = ""
    discord_health_webhook_url: str | None = None

    # Telegram Bot API credentials (empty defaults keep headless/CI runs offline).
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    telegram_health_chat_id: str = ""
    # Master switch for Telegram alert broadcasting (env: TELEGRAM_ALERTS_ENABLED).
    telegram_alerts_enabled: bool = True

    supabase_url: str = ""
    supabase_key: str = ""
    supabase_service_role_key: str = ""
    signal_schema_mode: str = "bridge"

    # Option ATR trailing and reference accounting are active by default.
    option_atr_enabled: bool = True
    option_atr_parity_version: str = "option_atr_v1"
    option_atr_approved_version: str = "option_atr_v1"
    option_reference_accounting_enabled: bool = True

    model_config = SettingsConfigDict(
        env_file='.env', env_file_encoding='utf-8', extra='ignore'
    )


class Settings:
    """
    Unified access point for all ARES configuration.

    Combines three sources:
      - Secrets  → loaded from .env / environment variables
      - TuningConfig → loaded from config_profiles.py (expiry or non-expiry)
      - OI_WATCH_JEV_CONFIG → shared ready-watch settings in config_profiles.py

    All existing code can keep using `settings.xxx` unchanged.
    """

    def __init__(self):
        self._secrets = Secrets()
        self._tuning: TuningConfig = NON_EXPIRY_CONFIG  # default until apply_profile() is called
        self.dhan_client_id: str = ""
        self.dhan_access_token: str = ""

    def apply_profile(self, tuning: TuningConfig) -> None:
        """Swap the active tuning profile (called once at startup)."""
        self._tuning = tuning

    def __getattr__(self, name: str):
        # Called only when normal attribute lookup fails (i.e., not _secrets/_tuning).
        # Delegate to credentials, shared watch configuration, then day tuning.
        try:
            return getattr(self._secrets, name)
        except AttributeError:
            pass
        if hasattr(OI_WATCH_JEV_CONFIG, name):
            return getattr(OI_WATCH_JEV_CONFIG, name)
        try:
            return getattr(self._tuning, name)
        except AttributeError:
            raise AttributeError(f"Settings has no attribute '{name}'")


# Singleton — importable as `from config import settings`
settings = Settings()


# --- Startup banner facts -------------------------------------------------
# Defined here because the banner is rendered TWICE — once to the console by
# main.print_banner and once to Discord by alerts.send_startup_alert — and the
# two copies drifted: the Discord one advertised a 23:30 session and omitted
# Trend Continuation entirely. Only the formatting differs between them (ANSI
# vs a diff code block), so the facts live in one place.

# The live session gate is main.py's `time(9, 15)` / `time(15, 40)`. Keep this
# string in step with it.
SESSION_DISPLAY = "09:15 to 15:40 IST"


def detector_names() -> list:
    """The detectors the engine will actually run, given the active profile."""
    names = ["Failed Breakout", "OI Wall"]
    if settings.trend_expansion_enabled:
        names.append("Gated Trend Expansion")
    if settings.continuation_enabled:
        names.append("Trend Continuation")
    if getattr(settings, "iv_breakout_enabled", True):
        names.append("IV-Gated Breakout")
    names.append("Exhaustion")
    return names
