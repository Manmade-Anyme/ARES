import asyncio
import json
from collections import deque
from datetime import datetime
from typing import Optional, List, Dict, Any
from uuid import uuid4

from supabase import ClientOptions, create_client, Client

from config import settings
from models import SetupType
from oi_watch_context import IST
from storage import _configure_http1_client, to_utc_iso
from .config import MLConfig, DEFAULT_CONFIG, CURRENT_FEATURE_VERSION
from .features import (
    compute_candle_features,
    compute_volume_features,
    compute_iv_features,
    compute_oi_features,
    compute_greek_features,
    compute_structure_features,
    compute_meta_features,
)


class MLCollector:
    def __init__(
        self,
        supabase_url: str,
        supabase_key: str,
        config: MLConfig = DEFAULT_CONFIG,
    ):
        self.supabase: Client = _configure_http1_client(
            create_client(
                supabase_url,
                supabase_key,
                options=ClientOptions(postgrest_client_timeout=10),
            )
        )
        self.config = config

        self.volume_history: deque = deque(maxlen=20)
        self.iv_history: deque = deque(maxlen=20)

        self._total_snapshots = 0
        self._signals_recorded = 0

    @staticmethod
    def _candle_to_dict(candle) -> Dict[str, float]:
        return {
            "open": float(getattr(candle, "open", 0)),
            "high": float(getattr(candle, "high", 0)),
            "low": float(getattr(candle, "low", 0)),
            "close": float(getattr(candle, "close", 0)),
            "volume": int(getattr(candle, "volume", 0)),
            "vwap": float(getattr(candle, "vwap", 0)),
        }

    @staticmethod
    def _option_row_to_dict(option) -> Dict[str, Any]:
        if option is None:
            return {}
        def _get_float(name):
            val = getattr(option, name, None)
            return float(val) if val is not None else None
        def _get_int(name):
            val = getattr(option, name, None)
            return int(val) if val is not None else None
        return {
            "iv": _get_float("iv"),
            "oi": _get_int("oi"),
            "oi_change_pct": _get_float("oi_change_pct"),
            "gamma": _get_float("gamma"),
            "theta": _get_float("theta"),
            "vega": _get_float("vega"),
            "delta": _get_float("delta"),  # CE: [0,1]; PE: [-1,0]
        }

    def _compute_totals_from_chain(
        self, full_chain: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        total_ce_oi = 0
        total_pe_oi = 0
        all_ce_oi: List[int] = []
        all_pe_oi: List[int] = []
        ce_complete = bool(full_chain)
        pe_complete = bool(full_chain)

        # OIFetcher.fetch_chain emits FLAT rows ("ce_oi"/"pe_oi"), not nested
        # {"ce": {"oi": ...}} — reading the nested shape silently zeroed every total
        # and pinned pcr_oi to its 1.0 divide-guard. See tests/unit/test_ml_feature_fidelity.py.
        for strike_data in full_chain:
            if not isinstance(strike_data, dict):
                ce_complete = False
                pe_complete = False
                continue

            ce_oi = strike_data.get("ce_oi")
            if ce_oi is None:
                ce_complete = False
            else:
                ce_oi = int(ce_oi)
                total_ce_oi += ce_oi
                all_ce_oi.append(ce_oi)

            pe_oi = strike_data.get("pe_oi")
            if pe_oi is None:
                pe_complete = False
            else:
                pe_oi = int(pe_oi)
                total_pe_oi += pe_oi
                all_pe_oi.append(pe_oi)

        return {
            "total_ce_oi": total_ce_oi if ce_complete else None,
            "total_pe_oi": total_pe_oi if pe_complete else None,
            "all_ce_oi": all_ce_oi if ce_complete else None,
            "all_pe_oi": all_pe_oi if pe_complete else None,
        }

    @staticmethod
    def _levels_to_prices(levels) -> List[float]:
        prices = []
        for lvl in levels:
            if hasattr(lvl, "price"):
                prices.append(float(lvl.price))
            elif isinstance(lvl, (int, float)):
                prices.append(float(lvl))
            elif isinstance(lvl, dict):
                prices.append(float(lvl.get("price", 0)))
        return prices

    async def snapshot(
        self,
        candle,
        atm,
        full_chain: List[Dict[str, Any]],
        levels,
        spot: float,
        signal=None,
        pdh: Optional[float] = None,
        pdl: Optional[float] = None,
        is_expiry: bool = False,
        dte: Optional[int] = None,
        timestamp: Optional[datetime] = None,
        oi_wall_context: Optional[Dict[str, Any]] = None,
        trade_id: Optional[str] = None,
        trade_binding_status: Optional[str] = None,
        wait_for_completion: bool = False,
        iv_gate_result: Optional[Dict[str, Any]] = None,
        thin_liquidity_result: Optional[Dict[str, Any]] = None,
    ):
        trade_id = trade_id or None
        candle_dict = self._candle_to_dict(candle)
        atm_ce_dict = self._option_row_to_dict(atm.ce)
        atm_pe_dict = self._option_row_to_dict(atm.pe)

        oi_totals = self._compute_totals_from_chain(full_chain)
        level_prices = self._levels_to_prices(levels)
        ts = timestamp or (candle.timestamp if hasattr(candle, "timestamp") else datetime.now(IST))
        if isinstance(ts, str):
            if ts.endswith("Z") or ts.endswith("z"):
                ts = ts[:-1] + "+00:00"
            ts = datetime.fromisoformat(ts)

        candle_feats = compute_candle_features(candle_dict)
        # Persist the completed candle's IST start minute so thin-liquidity
        # startup seeding matches live evaluation (dataset._numeric_only ignores strings).
        from thin_liquidity_gate import format_candle_start_ist
        candle_ts_raw = (
            candle.get("timestamp") if isinstance(candle, dict) else getattr(candle, "timestamp", None)
        )
        candle_ts_iso = format_candle_start_ist(candle_ts_raw)
        if candle_ts_iso is not None:
            candle_feats["candle_timestamp"] = candle_ts_iso

        vol_feats = compute_volume_features(
            candle_dict["volume"], list(self.volume_history)
        )

        iv_feats = compute_iv_features(
            current_iv=atm_ce_dict.get("iv"),
            iv_ce=atm_ce_dict.get("iv"),
            iv_pe=atm_pe_dict.get("iv"),
            iv_history=list(self.iv_history),
        )

        # Append AFTER the compute calls: both histories must hold only PRIOR bars.
        # Appending first made iv_change_1 a self-vs-self diff (structurally 0.0
        # forever), capped iv_percentile at 95.0, duplicated the last volume in
        # vol_slope_5 and biased vol_ratio toward 1.0.
        self.volume_history.append(candle_dict.get("volume", 0))
        if atm_ce_dict.get("iv") is not None:
            self.iv_history.append(atm_ce_dict["iv"])

        oi_feats = compute_oi_features(
            atm_ce_oi=atm_ce_dict.get("oi"),
            atm_pe_oi=atm_pe_dict.get("oi"),
            total_ce_oi=oi_totals.get("total_ce_oi"),
            total_pe_oi=oi_totals.get("total_pe_oi"),
            ce_oi_change_pct=atm_ce_dict.get("oi_change_pct"),
            pe_oi_change_pct=atm_pe_dict.get("oi_change_pct"),
            all_ce_oi=oi_totals.get("all_ce_oi"),
            all_pe_oi=oi_totals.get("all_pe_oi"),
        )

        greek_feats = compute_greek_features(
            atm_ce_gamma=atm_ce_dict.get("gamma"),
            atm_pe_gamma=atm_pe_dict.get("gamma"),
            atm_ce_theta=atm_ce_dict.get("theta"),
            atm_pe_theta=atm_pe_dict.get("theta"),
            atm_ce_vega=atm_ce_dict.get("vega"),
            atm_pe_vega=atm_pe_dict.get("vega"),
            atm_ce_delta=atm_ce_dict.get("delta"),  # forwarded from OptionRow.delta
            atm_pe_delta=atm_pe_dict.get("delta"),  # forwarded from OptionRow.delta
            spot=spot,
        )

        struct_feats = compute_structure_features(
            spot=spot,
            levels=level_prices,
            full_chain=full_chain,
            pdh=pdh,
            pdl=pdl,
        )

        meta_feats = compute_meta_features(
            timestamp=ts,
            dte=dte,
            is_expiry=is_expiry,
        )
        if iv_gate_result is not None:
            meta_feats["iv_option_gate"] = iv_gate_result
        if thin_liquidity_result is not None:
            meta_feats["thin_liquidity_gate"] = thin_liquidity_result

        signal_generated = signal is not None
        # Bridge mode retains the legacy bigint key only for reconciliation;
        # signal_uuid is canonical. Greenfield mode writes the same UUID to
        # signal_id after the cutover migration promotes that column.
        db_id = getattr(signal, "db_id", None) if signal_generated else None
        mode = settings.signal_schema_mode
        if mode not in {"bridge", "greenfield"}:
            raise ValueError(f"Unsupported signal schema mode: {mode}")
        signal_id = (
            str(db_id) if mode == "bridge" and db_id is not None
            else str(signal.id) if mode == "greenfield" and signal_generated
            else None
        )
        # Enum members must be stored by .value — str(SetupType.X) yields
        # "SetupType.X", which silently broke the detector_scores one-hot below
        # for every row ever collected. See tests/unit/test_ml_feature_fidelity.py.
        signal_setup = (
            getattr(getattr(signal, "setup_type", None), "value", None)
            if signal_generated
            else None
        )
        signal_direction = (
            getattr(getattr(signal, "direction", None), "value", None)
            if signal_generated
            else None
        )
        signal_confidence = (
            str(getattr(signal, "confidence", ""))
            if signal_generated
            else None
        )
        if signal_generated:
            context = getattr(signal, "market_context", None) or {}
            meta_feats["signal_tentative_confidence"] = str(
                context.get("tentative_confidence") or signal_confidence
            )

        # Keyed off SetupType itself so a newly added setup gets a column for free
        # instead of silently scoring as all-zeros (TREND_CONTINUATION had no key).
        detector_scores = {
            s.value.lower(): int(signal_generated and signal_setup == s.value)
            for s in SetupType
        }

        record = {
            # A client-generated identity makes a retry safe when PostgREST
            # commits the first request but the response is lost.
            "snapshot_uuid": str(uuid4()) if signal_generated else None,
            "timestamp": to_utc_iso(ts),
            "spot": spot,
            "feature_version": getattr(self.config, "feature_version", CURRENT_FEATURE_VERSION),
            "candle_features": json.dumps(candle_feats),
            "volume_features": json.dumps(vol_feats),
            "iv_features": json.dumps(iv_feats),
            "oi_features": json.dumps(oi_feats),
            "greek_features": json.dumps(greek_feats),
            "structure_features": json.dumps(struct_feats),
            "meta_features": json.dumps(meta_feats),
            "signal_generated": signal_generated,
            "signal_id": signal_id,
            "signal_display_id": signal.display_id if signal_generated else None,
            "trade_binding_status": (
                trade_binding_status
                or ("UNRESOLVED" if signal_generated else "NOT_APPLICABLE")
            ),
            "trade_id": trade_id or None,
            "signal_setup_type": signal_setup,
            "signal_direction": signal_direction,
            "signal_confidence": signal_confidence,
            "detector_scores": json.dumps(detector_scores),
            "raw_candle": json.dumps(candle_dict),
            "raw_atm_oi": json.dumps({"ce": atm_ce_dict, "pe": atm_pe_dict}),
            "oi_wall_context": oi_wall_context,
        }
        if mode == "bridge":
            record["signal_uuid"] = str(signal.id) if signal_generated else None

        self._total_snapshots += 1
        if signal_generated:
            self._signals_recorded += 1

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._insert(record)
            return

        requires_barrier = signal_generated
        if not requires_barrier:
            future = loop.run_in_executor(None, self._insert, record)
            if wait_for_completion:
                # The final ordinary snapshot must outlive neither its poll nor shutdown.
                await future
            else:
                future.add_done_callback(self._report_background_insert_failure)
            return

        for attempt in range(3):
            try:
                rows = await loop.run_in_executor(
                    None, self._upsert_signal_snapshot, record
                )
                if not rows:
                    raise RuntimeError("ML snapshot insert returned no persisted row")
                row = rows[0] if isinstance(rows, list) else rows
                canonical = row.get("signal_uuid" if mode == "bridge" else "signal_id")
                if str(canonical) != str(signal.id):
                    raise RuntimeError("ML snapshot insert returned a mismatched signal UUID")
                if str(row.get("trade_id")) != str(trade_id):
                    raise RuntimeError("ML snapshot insert returned a mismatched trade UUID")
                return
            except Exception as exc:
                if attempt == 2:
                    raise RuntimeError(
                        "Failed to persist signal-bound ML snapshot after 3 attempts"
                    ) from exc
                await asyncio.sleep(0.25 * (attempt + 1))

    @staticmethod
    def _report_background_insert_failure(future) -> None:
        try:
            future.result()
        except Exception as exc:
            print(f"MLCollector: background snapshot insert failed: {exc}")

    def check_table_exists(self) -> bool:
        try:
            self.supabase.table("ml_collection").select("id", count="exact").limit(1).execute()
            return True
        except Exception:
            return False

    def _insert(self, record: Dict[str, Any]):
        response = self.supabase.table("ml_collection").insert(record).execute()
        return getattr(response, "data", None)

    def _upsert_signal_snapshot(self, record: Dict[str, Any]):
        response = (
            self.supabase.table("ml_collection")
            .upsert(record, on_conflict="snapshot_uuid")
            .execute()
        )
        return getattr(response, "data", None)

    @property
    def stats(self) -> Dict[str, Any]:
        return {
            "total_snapshots": self._total_snapshots,
            "signals_recorded": self._signals_recorded,
            "volume_history_size": len(self.volume_history),
            "iv_history_size": len(self.iv_history),
        }
