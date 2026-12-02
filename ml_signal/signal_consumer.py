"""
Event-triggered signal consumer.

Polls the ares_signals table for new signals, runs prediction on the
market context at signal time, and enriches the signal with ML confidence.

Usage:
    python -m ml_signal.signal_consumer
"""

import asyncio
import logging
import os
from datetime import datetime
from typing import Optional, Set

from supabase import create_client, Client

from config import settings
from oi_watch_context import IST
from .config import MLConfig, DEFAULT_CONFIG
from .predictor import SignalPredictor
from .discord import send_prediction_alert

logger = logging.getLogger(__name__)



_PREDICTION_COLUMNS = {
    "timestamp",
    "probability",
    "confidence_tier",
    "model_version",
    "signal_id",
    "trade_id",
    "spot",
    "source",
    "feature_snapshot",
}


def _display_id_for_alert(signal: dict) -> str:
    """Return presentation identity without weakening canonical-key handling."""
    return str(signal.get("display_id") or signal.get("id", ""))


class SignalConsumer:

    def __init__(self, config: MLConfig = DEFAULT_CONFIG):
        self.config = config
        self.predictor = SignalPredictor(config)
        self._supabase: Optional[Client] = None
        self._processed_ids: Set[str] = set()

    def _init_supabase(self, url: str, key: str, service_role_key: Optional[str] = None):
        srv_key = service_role_key or os.getenv("SUPABASE_SERVICE_ROLE_KEY", "") or key
        self._supabase = create_client(url, srv_key)

    async def fetch_new_signals(self) -> list:
        if self._supabase is None:
            return []

        def _query():
            today = datetime.now(IST).strftime("%Y-%m-%d")
            response = (
                self._supabase.table("ares_signals")
                .select("*")
                .gte("timestamp", today)
                .order("created_at", desc=False)
                .execute()
            )
            return response.data if response.data else []

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, _query)

    async def log_prediction(self, prediction: dict) -> bool:
        """Persist prediction for standalone consumer mode.

        NOTE (ADR-153): Production ARES uses in-process PredictionLogger inside
        main.py as the sole authoritative writer for event_triggered predictions.
        Operators must not run signal_consumer concurrently with main.py to avoid
        duplicate rows.
        """
        if self._supabase is None:
            return False

        def _insert():
            try:
                payload = dict(prediction)
                if "features" in payload and "feature_snapshot" not in payload:
                    payload["feature_snapshot"] = payload.pop("features")
                payload = {
                    key: value
                    for key, value in payload.items()
                    if key in _PREDICTION_COLUMNS
                }
                self._supabase.table(self.config.supabase_table_predictions).insert(payload).execute()
                return True
            except Exception as e:
                logger.warning("Failed to log prediction: %s", e)
                return False

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, _insert)

    async def run(
        self,
        supabase_url: str,
        supabase_key: str,
        supabase_service_role_key: Optional[str] = None,
    ):
        """Run standalone signal consumer loop.

        OPERATOR WARNING (ADR-153):
        Production ARES uses in-process PredictionLogger inside main.py as the
        sole authoritative writer for event_triggered predictions. Operators must
        NOT run signal_consumer concurrently with main.py in production, as this
        will produce duplicate prediction records and double-count calibration samples.
        """
        self._init_supabase(supabase_url, supabase_key, service_role_key=supabase_service_role_key)
        self.predictor.load_model()

        print(f"[ML Consumer] Starting signal consumer (poll={self.config.signal_poll_interval_seconds}s)")

        while True:
            try:
                signals = await self.fetch_new_signals()

                for signal in signals:
                    if settings.signal_schema_mode == "bridge":
                        canonical_signal_id = str(
                            signal.get("signal_uuid") or signal.get("id", "")
                        )
                    else:
                        canonical_signal_id = str(signal.get("id", ""))
                    signal_display_id = _display_id_for_alert(signal)
                    if canonical_signal_id in self._processed_ids:
                        continue

                    features = signal.get("market_context", {})
                    spot = float(signal.get("spot_at_signal", signal.get("trigger_price", 0)))

                    candle = {
                        "open": features.get("open", spot),
                        "high": features.get("high", spot),
                        "low": features.get("low", spot),
                        "close": spot,
                        "volume": features.get("volume", 0),
                    }

                    signal_direction = signal.get("direction")
                    if hasattr(signal_direction, "value"):
                        signal_direction = signal_direction.value
                    signal_setup = signal.get("setup_type")
                    if hasattr(signal_setup, "value"):
                        signal_setup = signal_setup.value

                    result = self.predictor.predict_from_raw(
                        candle=candle,
                        volume_history=[],
                        iv_history=[],
                        atm_ce=None,
                        atm_pe=None,
                        total_ce_oi=None,
                        total_pe_oi=None,
                        all_ce_oi=None,
                        all_pe_oi=None,
                        levels=[],
                        timestamp=signal.get("timestamp", datetime.now(IST)),
                        spot=spot,
                        pdh=None,
                        pdl=None,
                        dte=None,
                        is_expiry=False,
                        direction=signal_direction,
                        setup_type=signal_setup,
                    )


                    result["source"] = "event_triggered"
                    result["signal_id"] = canonical_signal_id
                    result["spot"] = spot

                    if await self.log_prediction(result):
                        self._processed_ids.add(canonical_signal_id)

                    proba = result["probability"]
                    tier = result["confidence_tier"]

                    await send_prediction_alert(
                        self.config,
                        probability=proba,
                        confidence_tier=tier,
                        spot=spot,
                        source="event_triggered",
                        signal_id=signal_display_id,
                        signal_setup_type=signal.get("setup_type", ""),
                    )

                    print(f"[ML Consumer] Signal #{signal_display_id} ({signal.get('setup_type', '?')}) "
                          f"→ Prob(T1)={proba:.2%}")

            except Exception as e:
                print(f"[ML Consumer] Error: {e}")

            await asyncio.sleep(self.config.signal_poll_interval_seconds)


async def main():
    config = DEFAULT_CONFIG

    discord_url = os.getenv("DISCORD_WEBHOOK_URL", "")
    if discord_url:
        config.discord_webhook_url = discord_url
        print("[+] Discord alerts enabled for signal consumer.")
    else:
        print("[!] DISCORD_WEBHOOK_URL not set — alerts disabled.")

    consumer = SignalConsumer(config)
    await consumer.run(
        supabase_url=os.getenv("SUPABASE_URL", ""),
        supabase_key=os.getenv("SUPABASE_KEY", ""),
        supabase_service_role_key=os.getenv("SUPABASE_SERVICE_ROLE_KEY", ""),
    )


if __name__ == "__main__":
    asyncio.run(main())
