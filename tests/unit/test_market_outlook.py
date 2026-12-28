"""Unit tests for independent 15-minute NIFTY Jev Market Outlook (TASK-108)."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace
import threading
import time as time_mod

import pytest

from market_outlook import (
    Outlook,
    build_features,
    classify_endpoint,
    forecast,
)
from oi_watch_context import IST


def _chain(spot: float, expiry: str = "2026-12-31", *, ce_iv: float = 13.0, pe_iv: float = 13.2,
           ce_oi: int = 5_000_000, pe_oi: int = 6_000_000, crossed: bool = False):
    atm = round(spot / 50.0) * 50.0
    rows = []
    for strike in (atm - 100, atm - 50, atm, atm + 50, atm + 100):
        rows.append({
            "expiry_date": expiry,
            "strike": strike,
            "ce_bid": 110.0 if crossed else 100.0,
            "ce_ask": 100.0 if crossed else 101.0,
            "ce_ltp": 100.5,
            "ce_iv": ce_iv,
            "ce_oi": ce_oi,
            "ce_delta": 0.5,
            "ce_gamma": 0.002,
            "ce_theta": -12.0,
            "ce_vega": 8.0,
            "pe_bid": 99.0,
            "pe_ask": 100.0,
            "pe_ltp": 99.5,
            "pe_iv": pe_iv,
            "pe_oi": pe_oi,
            "pe_delta": -0.5,
            "pe_gamma": 0.002,
            "pe_theta": -11.5,
            "pe_vega": 8.0,
        })
    return rows


def _samples(start: datetime, count: int = 16, step: float = 2.0, expiry: str = "2026-12-31"):
    out = []
    for i in range(count):
        ts = start + timedelta(minutes=i)
        spot = 25500.0 + i * step
        out.append({
            "observed_at": ts,
            "spot_at": ts,
            "chain_received_at": ts + timedelta(seconds=1),
            "spot": spot,
            "expiry": expiry,
            "contracts": {
                (25500.0, "CE"): {"strike": 25500.0, "side": "CE", "mid": 100.0, "spread": 1.0, "source": "midpoint",
                                  "iv": 13.0, "oi": 5_000_000 + i * 10_000, "volume": None,
                                  "delta": 0.5, "gamma": 0.002, "theta": -12.0, "vega": 8.0},
                (25500.0, "PE"): {"strike": 25500.0, "side": "PE", "mid": 100.0, "spread": 1.0, "source": "midpoint",
                                  "iv": 13.2, "oi": 6_000_000 + i * 20_000, "volume": None,
                                  "delta": -0.5, "gamma": 0.002, "theta": -11.5, "vega": 8.0},
            },
        })
    return out


class _FakeClient:
    def __init__(self, nouls: dict[str, float], stage: str = "BUILDING"):
        self._nouls = nouls
        self._stage = stage

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def system_one(self, *, state, questions, timeout):
        return SimpleNamespace(
            nouls={k: SimpleNamespace(noul=v) for k, v in self._nouls.items()},
            choices={"stage": SimpleNamespace(choice=self._stage)},
        )


def test_build_features_respects_close_cutoff_gaps_and_same_contract_iv():
    start = datetime(2026, 12, 28, 10, 0, tzinfo=IST)
    samples = _samples(start, count=16, step=2.0)
    features = build_features(samples, floor_points=20.0)
    assert features is not None
    assert features["distance_points"] == 20
    assert features["changes"]["1m"]["ce_iv_change_same_contract"] == 0.0
    assert features["changes"]["15m"]["spot_change"] == 30.0

    # Shifted ATM without matching prior strike must not report a fake IV spike.
    shifted = deepcopy(samples)
    shifted[-1]["spot"] = 25600.0
    shifted[-1]["contracts"] = {
        (25600.0, "CE"): {**samples[-1]["contracts"][(25500.0, "CE")], "strike": 25600.0, "iv": 22.0},
        (25600.0, "PE"): {**samples[-1]["contracts"][(25500.0, "PE")], "strike": 25600.0, "iv": 22.0},
    }
    shifted_feat = build_features(shifted, floor_points=20.0)
    assert shifted_feat is not None
    assert shifted_feat["changes"]["1m"]["ce_iv_change_same_contract"] is None

    # Gap > 90s rejected.
    gapped = deepcopy(samples)
    gapped[-1]["observed_at"] = gapped[-2]["observed_at"] + timedelta(seconds=95)
    assert build_features(gapped, floor_points=20.0) is None

    # Expiry change rejected.
    exp_changed = deepcopy(samples)
    exp_changed[-1]["expiry"] = "2027-01-07"
    assert build_features(exp_changed, floor_points=20.0) is None

    # Close cutoff: 15:15 valid (deadline 15:30), 15:16 rejected.
    assert build_features(_samples(datetime(2026, 12, 28, 15, 0, tzinfo=IST), count=16), 20.0) is not None
    assert build_features(_samples(datetime(2026, 12, 28, 15, 1, tzinfo=IST), count=16), 20.0) is None


def test_forecast_validates_cumulative_order_bounds_and_late_inference(monkeypatch):
    monkeypatch.setenv("JEV_MARKET_OUTLOOK_RELEASED", "false")
    start = datetime(2026, 12, 28, 10, 0, tzinfo=IST)
    features = build_features(_samples(start, count=16), floor_points=20.0)
    obs = datetime.fromisoformat(features["observed_at"])

    result = forecast(
        features,
        client_factory=lambda: _FakeClient({
            "le_s2d_down": 0.05,
            "le_sd_down": 0.15,
            "le_spot": 0.30,
            "lt_sd_up": 0.42,
            "lt_s2d_up": 0.85,
        }),
        now_fn=lambda: obs + timedelta(seconds=4),
    )
    assert result is not None
    assert result["down"] == pytest.approx(0.15)
    assert result["middle"] == pytest.approx(0.27)
    assert result["up"] == pytest.approx(0.58)
    assert result["highlight"] is True
    assert result["shadow"] is True
    assert result["released"] is False

    # Out-of-order cumulative probabilities rejected.
    bad_order = forecast(
        features,
        client_factory=lambda: _FakeClient({
            "le_s2d_down": 0.25,
            "le_sd_down": 0.15,
            "le_spot": 0.30,
            "lt_sd_up": 0.42,
            "lt_s2d_up": 0.85,
        }),
        now_fn=lambda: obs + timedelta(seconds=4),
    )
    assert bad_order is None

    # Late inference (>= 75s) discarded.
    late = forecast(
        features,
        client_factory=lambda: _FakeClient({
            "le_s2d_down": 0.05,
            "le_sd_down": 0.15,
            "le_spot": 0.30,
            "lt_sd_up": 0.42,
            "lt_s2d_up": 0.85,
        }),
        now_fn=lambda: obs + timedelta(seconds=75),
    )
    assert late is None

    # Exact endpoint classification boundaries.
    assert classify_endpoint(25470.0, 25500.0, 30.0) == "DOWN"
    assert classify_endpoint(25530.0, 25500.0, 30.0) == "UP"
    assert classify_endpoint(25529.9, 25500.0, 30.0) == "MIDDLE"


def test_outlook_disabled_allocates_no_history_or_thread():
    outlook = Outlook(enabled=False)
    start = datetime(2026, 12, 28, 10, 0, tzinfo=IST)
    outlook.observe(start, start, 25500.0, "2026-12-31", _chain(25500.0))
    assert outlook._history is None
    assert outlook._worker is None
    assert outlook.public_outlook(start) is None


def test_outlook_no_trade_isolation_shadow_leak_guard_and_failure_survival():
    calls = []
    done = threading.Event()
    writes = []

    class _FakeTable:
        def upsert(self, row, on_conflict=None, returning=None):
            writes.append((row, on_conflict))
            done.set()
            return self

        def execute(self):
            return SimpleNamespace(data=[])

    class _FakeDB:
        def table(self, name):
            assert name == "nifty_market_outlook"
            return _FakeTable()

    start = datetime(2026, 12, 28, 10, 0, tzinfo=IST)
    current = [start]

    def _forecaster(feat):
        calls.append(feat)
        return {
            "symbol": "NIFTY",
            "observed_at": feat["observed_at"],
            "predicted_at": (datetime.fromisoformat(feat["observed_at"]) + timedelta(seconds=3)).isoformat(),
            "deadline": feat["deadline"],
            "spot": feat["spot"],
            "distance_points": feat["distance_points"],
            "down": 0.15,
            "middle": 0.27,
            "up": 0.58,
            "stage": "EARLY",
            "highlight": True,
            "range": {"low": None, "high": None, "median": None},
            "reason": "Spot +10.0 pts over 5m",
            "released": False,
            "shadow": True,
            "inference_status": "READY",
        }

    # Shadow mode writes privately and never leaks public_outlook.
    outlook = Outlook(
        enabled=True,
        released=False,
        floor_points=20.0,
        forecaster=_forecaster,
        now_fn=lambda: current[0],
    )
    try:
        for i in range(16):
            ts = start + timedelta(minutes=i)
            current[0] = ts + timedelta(seconds=1)
            spot = 25500.0 + i * 2.0
            raw_chain = _chain(spot)
            snapshot_copy = deepcopy(raw_chain)
            outlook.observe(ts, ts, spot, "2026-12-31", raw_chain, db=_FakeDB())
            assert raw_chain == snapshot_copy  # Input chain never mutated.
        assert done.wait(timeout=3.0)
        assert len(writes) == 1
        assert writes[0][1] == "model_version,observed_at"
        assert writes[0][0]["shadow"] is True
        assert outlook.public_outlook(current[0]) is None

        # Crossed quote is rejected silently without crashing or writing.
        bad_ts = start + timedelta(minutes=16)
        current[0] = bad_ts + timedelta(seconds=1)
        outlook.observe(bad_ts, bad_ts, 25532.0, "2026-12-31", _chain(25532.0, crossed=True), db=_FakeDB())
        time_mod.sleep(0.05)
        assert len(writes) == 1
    finally:
        outlook.close(timeout=1.0)


def test_outlook_anchors_observed_at_to_candle_end_for_1515_cutoff():
    done = threading.Event()
    writes = []

    class _FakeTable:
        def upsert(self, row, on_conflict=None, returning=None):
            writes.append(row)
            done.set()
            return self

        def execute(self):
            return SimpleNamespace(data=[])

    class _FakeDB:
        def table(self, name):
            return _FakeTable()

    start = datetime(2026, 12, 28, 15, 0, tzinfo=IST)
    current = [start]

    def _forecaster(feat):
        return {
            "symbol": "NIFTY",
            "observed_at": feat["observed_at"],
            "predicted_at": (datetime.fromisoformat(feat["observed_at"]) + timedelta(seconds=5)).isoformat(),
            "deadline": feat["deadline"],
            "spot": feat["spot"],
            "distance_points": feat["distance_points"],
            "down": 0.2,
            "middle": 0.5,
            "up": 0.3,
            "stage": "QUIET",
            "highlight": False,
            "range": None,
            "reason": "Spot +2.0 pts over 5m",
            "released": True,
            "shadow": False,
            "inference_status": "READY",
        }

    outlook = Outlook(enabled=True, released=True, floor_points=20.0, forecaster=_forecaster, now_fn=lambda: current[0])
    try:
        for i in range(16):
            candle_end = start + timedelta(minutes=i)
            chain_received = candle_end + timedelta(seconds=4)
            current[0] = chain_received
            outlook.observe(chain_received, candle_end, 25500.0 + i, "2026-12-31", _chain(25500.0 + i), db=_FakeDB())
        assert done.wait(timeout=3.0)
        assert len(writes) == 1
        assert datetime.fromisoformat(writes[0]["observed_at"]) == datetime(2026, 12, 28, 15, 15, tzinfo=IST)
        assert datetime.fromisoformat(writes[0]["deadline"]) == datetime(2026, 12, 28, 15, 30, tzinfo=IST)
        assert datetime.fromisoformat(writes[0]["chain_received_at"]) == datetime(2026, 12, 28, 15, 15, 4, tzinfo=IST)
    finally:
        outlook.close(timeout=1.0)


def test_outlook_hung_worker_replaces_pending_slot_and_closes_boundedly():
    started = threading.Event()
    release = threading.Event()
    seen_observed = []

    def _hung_forecaster(feat):
        seen_observed.append(feat["observed_at"])
        started.set()
        release.wait(timeout=2.0)
        return None

    start = datetime(2026, 12, 28, 10, 0, tzinfo=IST)
    current = [start]
    outlook = Outlook(enabled=True, released=False, floor_points=20.0, forecaster=_hung_forecaster, now_fn=lambda: current[0])
    try:
        for i in range(16):
            ts = start + timedelta(minutes=i)
            current[0] = ts + timedelta(seconds=1)
            outlook.observe(current[0], ts, 25500.0 + i, "2026-12-31", _chain(25500.0 + i))
        assert started.wait(timeout=2.0)

        # Five rapid observations must return immediately and keep only the latest pending slot.
        t0 = time_mod.monotonic()
        for i in range(16, 21):
            ts = start + timedelta(minutes=i)
            current[0] = ts + timedelta(seconds=1)
            outlook.observe(current[0], ts, 25500.0 + i, "2026-12-31", _chain(25500.0 + i))
        assert time_mod.monotonic() - t0 < 0.2
        assert outlook._pending is not None
        assert outlook._pending[0]["observed_at"] == start + timedelta(minutes=20)
        assert len(seen_observed) == 1

        close_t0 = time_mod.monotonic()
        outlook.close(timeout=0.15)
        assert time_mod.monotonic() - close_t0 < 0.6
    finally:
        release.set()
        outlook.close(timeout=1.0)


def test_outlook_db_failure_deadline_and_released_expiry():
    done = threading.Event()

    class _FailingTable:
        def upsert(self, *_args, **_kwargs):
            return self

        def execute(self):
            done.set()
            raise RuntimeError("db down")

    class _FailingDB:
        def table(self, _name):
            return _FailingTable()

    start = datetime(2026, 12, 28, 10, 0, tzinfo=IST)
    current = [start]

    def _fast_forecaster(feat):
        return {
            "symbol": "NIFTY",
            "observed_at": feat["observed_at"],
            "predicted_at": (datetime.fromisoformat(feat["observed_at"]) + timedelta(seconds=3)).isoformat(),
            "deadline": feat["deadline"],
            "spot": feat["spot"],
            "distance_points": feat["distance_points"],
            "down": 0.15,
            "middle": 0.27,
            "up": 0.58,
            "stage": "EARLY",
            "highlight": True,
            "range": None,
            "reason": "Spot +8.0 pts over 5m",
            "released": True,
            "shadow": False,
            "inference_status": "READY",
        }

    # DB write failure leaves worker alive and public_outlook None.
    outlook = Outlook(enabled=True, released=True, floor_points=20.0, forecaster=_fast_forecaster, now_fn=lambda: current[0])
    try:
        for i in range(16):
            ts = start + timedelta(minutes=i)
            current[0] = ts + timedelta(seconds=1)
            outlook.observe(current[0], ts, 25500.0 + i, "2026-12-31", _chain(25500.0 + i), db=_FailingDB())
        assert done.wait(timeout=2.0)
        time_mod.sleep(0.05)
        assert outlook.public_outlook(current[0]) is None
    finally:
        outlook.close(timeout=1.0)

    # Released forecast returned when <75s old, hidden when >=75s old, and dropped if >WORKER_DEADLINE_SECONDS.
    pub_done = threading.Event()
    class _OkTable:
        def upsert(self, *_args, **_kwargs):
            return self

        def execute(self):
            pub_done.set()
            return SimpleNamespace(data=[])

    class _OkDB:
        def table(self, _name):
            return _OkTable()

    current[0] = start
    released_outlook = Outlook(enabled=True, released=True, floor_points=20.0, forecaster=_fast_forecaster, now_fn=lambda: current[0])
    try:
        for i in range(16):
            ts = start + timedelta(minutes=i)
            current[0] = ts + timedelta(seconds=1)
            released_outlook.observe(current[0], ts, 25500.0 + i, "2026-12-31", _chain(25500.0 + i), db=_OkDB())
        assert pub_done.wait(timeout=2.0)
        obs = start + timedelta(minutes=15)
        pub = released_outlook.public_outlook(obs + timedelta(seconds=74))
        assert pub is not None
        assert pub["released"] is True and pub["shadow"] is False
        assert released_outlook.public_outlook(obs + timedelta(seconds=75)) is None
    finally:
        released_outlook.close(timeout=1.0)

    # Inference exceeding WORKER_DEADLINE_SECONDS (12s) is discarded even if <75s from observation.
    slow_done = threading.Event()
    slow_writes = []

    def _slow_forecaster(feat):
        current[0] = current[0] + timedelta(seconds=13)
        slow_done.set()
        return _fast_forecaster(feat)

    class _SpyTable:
        def upsert(self, row, *_args, **_kwargs):
            slow_writes.append(row)
            return self

        def execute(self):
            return SimpleNamespace(data=[])

    class _SpyDB:
        def table(self, _name):
            return _SpyTable()

    current[0] = start
    slow_outlook = Outlook(enabled=True, released=True, floor_points=20.0, forecaster=_slow_forecaster, now_fn=lambda: current[0])
    try:
        for i in range(16):
            ts = start + timedelta(minutes=i)
            current[0] = ts + timedelta(seconds=1)
            slow_outlook.observe(current[0], ts, 25500.0 + i, "2026-12-31", _chain(25500.0 + i), db=_SpyDB())
        assert slow_done.wait(timeout=2.0)
        time_mod.sleep(0.05)
        assert slow_writes == []
        assert slow_outlook.public_outlook(current[0]) is None
    finally:
        slow_outlook.close(timeout=1.0)
