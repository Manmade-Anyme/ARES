import asyncio
from datetime import datetime
import math
from typing import Dict, List, Tuple, Any, Optional

from dhanhq import dhanhq

from fetchers import get_dhan_executor
from models import ATMStrikes, OptionRow
from config import settings
from oi_watch_context import IST


def _parse_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        number = float(val)
        return number if math.isfinite(number) else None
    except (ValueError, TypeError, OverflowError):
        return None


def _parse_int(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (ValueError, TypeError, OverflowError):
        return None


class OIFetcher:
    """
    OIFetcher fetches the NIFTY option chain from the Dhan API every cycle (e.g., 60 seconds).
    It tracks the previous cycle's Open Interest (OI) for each strike and side to compute
    the OI change percentage dynamically.
    
    The fetcher returns both the At-The-Money (ATM) context (for breakout/exhaustion rules)
    and the full option chain (for the OIWallDetector).
    """

    def __init__(self):
        """
        Initialize the Dhan API client using settings from config.
        Initialize the previous OI snapshot dictionary.
        """
        try:
            from dhanhq import DhanContext
            context = DhanContext(settings.dhan_client_id, settings.dhan_access_token)
            self.dhan = dhanhq(context)
        except ImportError:
            self.dhan = dhanhq(
                settings.dhan_client_id,
                settings.dhan_access_token
            )
        # Tracks previous cycle OI. Keys format: "<strike>_<type>" (e.g., "24000_CE")
        self._prev_oi_snapshot: Dict[str, int] = {}
        self._cached_expiry: str = None
        self._last_expiry_fetch_date = None

    async def get_nearest_expiry(self) -> str:
        """
        Fetch the nearest expiry date from the Dhan API.
        Caches the result for the current day to avoid redundant API calls.
        
        @returns {str} The nearest expiry date in YYYY-MM-DD format.
        @throws {ValueError} If the API response is malformed or empty.
        """
        now_date = datetime.now(IST).date()
        
        if self._cached_expiry and self._last_expiry_fetch_date == now_date:
            return self._cached_expiry
            
        loop = asyncio.get_running_loop()
        max_retries = 3
        response = None
        for attempt in range(max_retries):
            try:
                response = await loop.run_in_executor(
                    get_dhan_executor(),
                    lambda: self.dhan.expiry_list(
                        under_security_id=int(settings.security_id),
                        under_exchange_segment=settings.exchange_segment
                    )
                )
                if response and response.get("status") == "success":
                    break
                if attempt < max_retries - 1:
                    await asyncio.sleep(1.0 * (attempt + 1))
            except Exception:
                if attempt < max_retries - 1:
                    await asyncio.sleep(1.0 * (attempt + 1))
                    continue
                raise
        
        if not response or "data" not in response:
            error_msg = "Unknown API error"
            error_type = ""
            
            remarks = response.get("remarks")
            if isinstance(remarks, dict):
                error_msg = remarks.get("error_message") or remarks.get("errorMessage") or error_msg
                error_type = remarks.get("error_type") or remarks.get("errorType") or error_type
            elif isinstance(remarks, str) and remarks:
                error_msg = remarks
                
            if error_msg == "Unknown API error":
                data_field = response.get("data")
                if isinstance(data_field, dict):
                    error_msg = data_field.get("errorMessage") or data_field.get("error_message") or data_field.get("message") or data_field.get("error") or error_msg
                    error_type = data_field.get("errorType") or data_field.get("error_type") or error_type
                elif isinstance(data_field, str) and data_field:
                    error_msg = data_field
                    
            if error_msg == "Unknown API error":
                error_msg = f"Unknown API error. Raw response: {response}"
                
            if error_msg:
                raise ValueError(f"Dhan API Error ({error_type}): {error_msg}")
            raise ValueError(f"Failed to fetch expiry list: {response}")
            
        expirations = response.get("data", {}).get("data", [])
        if not expirations:
            raise ValueError("Empty expiry list returned from Dhan API.")
            
        # The API returns a sorted list, we pick the first one
        nearest = expirations[0]
        self._cached_expiry = nearest
        self._last_expiry_fetch_date = now_date
        return nearest

    async def fetch_chain(self, spot_price: float, expiry: str) -> Tuple[ATMStrikes, List[Dict[str, Any]]]:
        """
        Fetch the current option chain, calculate OI changes, and build the ATM strikes and full chain.
        
        Note: The dhan.option_chain API requires an expiry date. We pass it as a parameter here.
        
        @param {float} spot_price - The current underlying spot price of NIFTY.
        @param {str} expiry - The current expiry date string in YYYY-MM-DD format.
            
        @returns {Tuple[ATMStrikes, List[Dict[str, Any]]]} A tuple containing:
                - An ATMStrikes object for the current spot price.
                - The full option chain as a list of dictionaries.
                
        @throws {ValueError} If the ATM strike is not found or API fails.
        """
        loop = asyncio.get_running_loop()
        max_retries = 3
        response = None
        for attempt in range(max_retries):
            try:
                response = await loop.run_in_executor(
                    get_dhan_executor(),
                    lambda: self.dhan.option_chain(
                        under_security_id=int(settings.security_id),
                        under_exchange_segment=settings.exchange_segment,
                        expiry=expiry
                    )
                )
                if response and response.get("status") == "success":
                    break
                
                # Check for transient failure with empty remarks
                remarks = response.get("remarks") if response else None
                if isinstance(remarks, dict) and all(v is None for v in remarks.values()):
                    if attempt < max_retries - 1:
                        await asyncio.sleep(1.5 * (attempt + 1))
                        continue

                if attempt < max_retries - 1:
                    await asyncio.sleep(1.0 * (attempt + 1))
            except Exception:
                if attempt < max_retries - 1:
                    await asyncio.sleep(1.0 * (attempt + 1))
                    continue
                raise
        
        if not response or "data" not in response:
            raise ValueError("Invalid or empty option chain response from Dhan API")
            
        has_error_type = isinstance(response.get("data"), dict) and "errorType" in response.get("data")
        if response.get("status") == "failure" or has_error_type:
            error_msg = "Unknown API error"
            error_type = ""
            
            remarks = response.get("remarks")
            if isinstance(remarks, dict):
                error_msg = remarks.get("error_message") or remarks.get("errorMessage") or error_msg
                error_type = remarks.get("error_type") or remarks.get("errorType") or error_type
            elif isinstance(remarks, str) and remarks:
                error_msg = remarks
                
            if error_msg == "Unknown API error":
                data_field = response.get("data")
                if isinstance(data_field, dict):
                    error_msg = data_field.get("errorMessage") or data_field.get("error_message") or data_field.get("message") or data_field.get("error") or error_msg
                    error_type = data_field.get("errorType") or data_field.get("error_type") or error_type
                elif isinstance(data_field, str) and data_field:
                    error_msg = data_field
                    
            if error_msg == "Unknown API error":
                error_msg = f"Unknown API error. Raw response: {response}"
                
            raise ValueError(f"Dhan API Error ({error_type}): {error_msg}")
            
        # The Dhan API response format might put the chain inside "oc" or "data" -> "data" -> "oc"
        resp_data = response.get("data")
        if not resp_data or not isinstance(resp_data, dict):
            raise ValueError(f"Invalid option chain response: 'data' is not a dictionary. Raw data: {resp_data}")

        if "oc" in resp_data:
            chain_snapshot = resp_data
            oc = resp_data["oc"]
        elif "data" in resp_data and isinstance(resp_data["data"], dict) and "oc" in resp_data["data"]:
            chain_snapshot = resp_data["data"]
            oc = chain_snapshot["oc"]
        else:
            raise ValueError(f"Invalid option chain response structure: {resp_data.keys()}")
        
        # Prefer the underlying quote captured with the option chain. Older
        # provider responses omit it; retain the caller's spot reference then.
        snapshot_spot = _parse_float(chain_snapshot.get("last_price"))
        if snapshot_spot is None or snapshot_spot <= 0:
            snapshot_spot = spot_price

        # Calculate ATM strike using the configured strike interval
        atm_strike = round(spot_price / settings.strike_interval) * settings.strike_interval
        
        full_chain: List[Dict[str, Any]] = []
        atm_ce_row: OptionRow = None
        atm_pe_row: OptionRow = None
        atm_found = False
        
        # Process each strike in the option chain
        for strike_key, data in oc.items():
            try:
                strike_val = float(strike_key)
                strike = int(strike_val)
            except (ValueError, TypeError, OverflowError):
                continue
            if not isinstance(data, dict):
                continue
            ce_data = data.get("ce") if isinstance(data.get("ce"), dict) else {}
            pe_data = data.get("pe") if isinstance(data.get("pe"), dict) else {}
            
            # ---------------------------
            # CE Processing
            # ---------------------------
            ce_oi = _parse_int(ce_data.get("oi"))
            # Dhan API uses 'last_price' in the oc dictionary
            ce_ltp = _parse_float(ce_data.get("last_price"))
            ce_iv = _parse_float(ce_data.get("implied_volatility"))
            
            ce_greeks = ce_data.get("greeks") if isinstance(ce_data.get("greeks"), dict) else {}
            ce_gamma = _parse_float(ce_greeks.get("gamma"))
            ce_theta = _parse_float(ce_greeks.get("theta"))
            ce_delta = _parse_float(ce_greeks.get("delta"))
            ce_vega = _parse_float(ce_greeks.get("vega"))
            
            ce_key = f"{strike}_CE"
            if ce_oi is not None:
                ce_oi_prev = self._prev_oi_snapshot.get(ce_key)
                if ce_oi_prev is None:
                    # First observation or first post-gap cycle: baseline is unobserved
                    ce_oi_change_pct = None
                elif ce_oi_prev == 0:
                    ce_oi_change_pct = 0.0
                else:
                    ce_oi_change_pct = ((ce_oi - ce_oi_prev) / ce_oi_prev) * 100.0
                # Update snapshot for next cycle
                self._prev_oi_snapshot[ce_key] = ce_oi
            else:
                self._prev_oi_snapshot.pop(ce_key, None)
                ce_oi_prev = None
                ce_oi_change_pct = None
            
            # ---------------------------
            # PE Processing
            # ---------------------------
            pe_oi = _parse_int(pe_data.get("oi"))
            pe_ltp = _parse_float(pe_data.get("last_price"))
            pe_iv = _parse_float(pe_data.get("implied_volatility"))
            
            pe_greeks = pe_data.get("greeks") if isinstance(pe_data.get("greeks"), dict) else {}
            pe_gamma = _parse_float(pe_greeks.get("gamma"))
            pe_theta = _parse_float(pe_greeks.get("theta"))
            pe_delta = _parse_float(pe_greeks.get("delta"))
            pe_vega = _parse_float(pe_greeks.get("vega"))
            
            pe_key = f"{strike}_PE"
            if pe_oi is not None:
                pe_oi_prev = self._prev_oi_snapshot.get(pe_key)
                if pe_oi_prev is None:
                    # First observation or first post-gap cycle: baseline is unobserved
                    pe_oi_change_pct = None
                elif pe_oi_prev == 0:
                    pe_oi_change_pct = 0.0
                else:
                    pe_oi_change_pct = ((pe_oi - pe_oi_prev) / pe_oi_prev) * 100.0
                # Update snapshot for next cycle
                self._prev_oi_snapshot[pe_key] = pe_oi
            else:
                self._prev_oi_snapshot.pop(pe_key, None)
                pe_oi_prev = None
                pe_oi_change_pct = None
            
            # Append to full chain list
            full_chain.append({
                "strike": strike,
                "expiry_date": expiry,
                "underlying_spot": snapshot_spot,
                "ce_security_id": str(ce_data["security_id"]) if ce_data.get("security_id") is not None else None,
                "pe_security_id": str(pe_data["security_id"]) if pe_data.get("security_id") is not None else None,
                "ce_ask": _parse_float(ce_data.get("top_ask_price")),
                "ce_bid": _parse_float(ce_data.get("top_bid_price")),
                "pe_ask": _parse_float(pe_data.get("top_ask_price")),
                "pe_bid": _parse_float(pe_data.get("top_bid_price")),
                "ce_oi": ce_oi,
                "ce_oi_prev": ce_oi_prev,
                "ce_oi_change_pct": ce_oi_change_pct,
                "ce_ltp": ce_ltp,
                "ce_iv": ce_iv,
                "ce_delta": ce_delta,
                "ce_gamma": ce_gamma,
                "ce_theta": ce_theta,
                "ce_vega": ce_vega,
                "pe_oi": pe_oi,
                "pe_oi_prev": pe_oi_prev,
                "pe_oi_change_pct": pe_oi_change_pct,
                "pe_ltp": pe_ltp,
                "pe_iv": pe_iv,
                "pe_delta": pe_delta,
                "pe_gamma": pe_gamma,
                "pe_theta": pe_theta,
                "pe_vega": pe_vega,
            })
            
            # Build ATM rows if this is the target strike
            if strike == atm_strike:
                atm_found = True
                atm_ce_row = OptionRow(
                    strike=strike,
                    option_type="CE",
                    ltp=ce_ltp,
                    iv=ce_iv,
                    oi=ce_oi,
                    oi_prev=ce_oi_prev,
                    oi_change_pct=ce_oi_change_pct,
                    gamma=ce_gamma,
                    theta=ce_theta,
                    delta=ce_delta,
                    vega=ce_vega
                )
                atm_pe_row = OptionRow(
                    strike=strike,
                    option_type="PE",
                    ltp=pe_ltp,
                    iv=pe_iv,
                    oi=pe_oi,
                    oi_prev=pe_oi_prev,
                    oi_change_pct=pe_oi_change_pct,
                    gamma=pe_gamma,
                    theta=pe_theta,
                    delta=pe_delta,
                    vega=pe_vega
                )
                
        if not atm_found:
            raise ValueError(f"ATM strike {atm_strike} not found in the option chain response.")
            
        atm_strikes = ATMStrikes(
            spot_price=spot_price,
            ce=atm_ce_row,
            pe=atm_pe_row
        )
        
        return atm_strikes, full_chain
