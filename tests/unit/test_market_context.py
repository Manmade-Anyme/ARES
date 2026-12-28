import asyncio
import copy
from datetime import datetime, timedelta
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

from market_context import MarketContextPublisher
from oi_watch_context import IST


def _make_atm(spot: float, ce_iv: float, pe_iv: float):
    return SimpleNamespace(
        spot_price=spot,
        ce=SimpleNamespace(strike=round(spot / 50) * 50, iv=ce_iv),
        pe=SimpleNamespace(strike=round(spot / 50) * 50, iv=pe_iv),
    )


def _make_chain(expiry: str = "2026-12-31", ce_oi_scale: float = 1.0, pe_oi_scale: float = 1.0, ce_chg: float = 3.0, pe_chg: float = 2.0):
    strikes = [24300, 24350, 24400, 24450, 24500, 24550, 24600, 24650, 24700]
    rows = []
    for k in strikes:
        rows.append(
            {
                "strike": k,
                "expiry_date": expiry,
                "ce_oi": int((5_000_000 if k >= 24500 else 1_000_000) * ce_oi_scale) + (k - 24300) * 1000,
                "pe_oi": int((6_000_000 if k <= 24500 else 1_000_000) * pe_oi_scale) + (24700 - k) * 1000,
                "ce_oi_change_pct": ce_chg,
                "pe_oi_change_pct": pe_chg,
                "ce_iv": 13.0,
                "pe_iv": 13.4,
            }
        )
    return rows


def test_market_hours_guard_and_read_only_inputs():
    pub = MarketContextPublisher()
    chain = _make_chain()
    snapshot_before = copy.deepcopy(chain)
    atm = _make_atm(24500.0, 13.0, 13.4)

    assert pub.build_snapshot(datetime(2026, 12, 28, 9, 14, tzinfo=IST), 24500, "2026-12-31", chain, atm) is None
    assert pub.build_snapshot(datetime(2026, 12, 28, 15, 30, tzinfo=IST), 24500, "2026-12-31", chain, atm) is None

    payload = pub.build_snapshot(datetime(2026, 12, 28, 9, 15, tzinfo=IST), 24500, "2026-12-31", chain, atm)
    assert payload is not None
    assert payload["id"] == "NIFTY"
    assert payload["symbol"] == "NIFTY"
    assert payload["session_date"] == "2026-12-28"
    assert payload["expiry_date"] == "2026-12-31"
    assert chain == snapshot_before


def test_iv_regimes_anchor_and_monotonic_series():
    pub = MarketContextPublisher()
    chain = _make_chain()
    t0 = datetime(2026, 12, 28, 9, 30, tzinfo=IST)

    # First sample: insufficient history.
    p0 = pub.build_snapshot(t0, 24500, "2026-12-31", chain, _make_atm(24500, 20.0, 20.0))
    assert p0["iv_state"]["regime"] == "INSUFFICIENT_HISTORY"
    assert len(p0["iv_series"]) == 1

    # Rising IV sequence.
    last = None
    for i in range(1, 6):
        iv = 20.0 + i * 0.25
        last = pub.build_snapshot(t0 + timedelta(minutes=i), 24500 + i, "2026-12-31", chain, _make_atm(24500 + i, iv, iv))
    assert last["iv_state"]["regime"] == "RISING"

    # Deep session crush from post-09:30 peak.
    for i in range(6, 20):
        iv = max(14.5, 21.25 - (i - 5) * 0.5)
        last = pub.build_snapshot(t0 + timedelta(minutes=i), 24500, "2026-12-31", chain, _make_atm(24500, iv, iv))
    assert last["iv_state"]["regime"] == "CRUSHING"
    assert last["iv_state"]["session_drop_pct"] < -20.0

    # Sudden rebound while background remains fallen.
    rebound = pub.build_snapshot(t0 + timedelta(minutes=20), 24500, "2026-12-31", chain, _make_atm(24500, 15.0, 15.0))
    assert rebound["iv_state"]["regime"] == "REBOUNDING"
    ts_list = [pt["t"] for pt in rebound["iv_series"]]
    assert ts_list == sorted(set(ts_list))


def test_oi_walls_are_retained_when_cooling_unwinding_or_breached():
    pub = MarketContextPublisher()
    t0 = datetime(2026, 12, 28, 10, 0, tzinfo=IST)
    atm = _make_atm(24500, 13.0, 13.0)

    # Initial snapshot: CE 24600 is elevated and building.
    c1 = _make_chain(ce_chg=4.0, pe_chg=1.5)
    p1 = pub.build_snapshot(t0, 24500, "2026-12-31", c1, atm)
    assert any(w["strike"] == 24600 and w["status"] == "BUILDING" for w in p1["oi_walls"]["ce_walls"])

    # Growth eases to steady +0.2% at peak OI: retained as HOLDING.
    c2 = _make_chain(ce_chg=0.2, pe_chg=1.5)
    p2 = pub.build_snapshot(t0 + timedelta(minutes=1), 24500, "2026-12-31", c2, atm)
    w_hold = next(w for w in p2["oi_walls"]["ce_walls"] if w["strike"] == 24600)
    assert w_hold["status"] == "HOLDING"

    # Negative drift (-0.5%) while above 90% peak: retained as COOLING.
    c2b = _make_chain(ce_chg=-0.5, pe_chg=1.5)
    p2b = pub.build_snapshot(t0 + timedelta(minutes=2), 24500, "2026-12-31", c2b, atm)
    w_cool = next(w for w in p2b["oi_walls"]["ce_walls"] if w["strike"] == 24600)
    assert w_cool["status"] == "COOLING"

    # Unwinding: OI drops below 90% of peak / negative change -> retained as UNWINDING.
    c3 = _make_chain(ce_oi_scale=0.8, ce_chg=-3.0, pe_chg=2.0)
    p3 = pub.build_snapshot(t0 + timedelta(minutes=3), 24500, "2026-12-31", c3, atm)
    w_unwind = next(w for w in p3["oi_walls"]["ce_walls"] if w["strike"] == 24600)
    assert w_unwind["status"] == "UNWINDING"

    # Spot crosses above 24600: wall MUST still appear as BREACHED with accurate evidence wording.
    c4 = _make_chain(ce_oi_scale=0.8, ce_chg=-3.0, pe_chg=3.5)
    p4 = pub.build_snapshot(t0 + timedelta(minutes=4), 24625, "2026-12-31", c4, _make_atm(24625, 13.0, 13.0))
    breached = [w for w in p4["oi_walls"]["ce_walls"] if w["strike"] == 24600]
    assert len(breached) == 1
    assert breached[0]["status"] == "BREACHED"
    assert any("Spot 24625 breached above CE 24600 wall" in line for line in p4["summary"]["evidence"])


def test_summary_bias_evidence_separates_iv_from_oi_direction():
    pub = MarketContextPublisher()
    t0 = datetime(2026, 12, 28, 10, 15, tzinfo=IST)
    # Heavy PE support & growing PE OI vs weaker CE -> BULLISH.
    chain = _make_chain(ce_oi_scale=0.7, pe_oi_scale=1.5, ce_chg=0.5, pe_chg=5.0)
    payload = pub.build_snapshot(t0, 24510, "2026-12-31", chain, _make_atm(24510, 14.0, 14.0))
    summary = payload["summary"]
    assert summary["bias"] == "BULLISH"
    assert summary["strength"] in ("MODERATE", "HIGH")
    assert any("PCR" in line for line in summary["evidence"])
    assert any("volatility context only" in line for line in summary["evidence"])


def test_session_rollover_resets_state():
    pub = MarketContextPublisher()
    chain = _make_chain()
    p1 = pub.build_snapshot(datetime(2026, 12, 28, 11, 0, tzinfo=IST), 24500, "2026-12-31", chain, _make_atm(24500, 14.0, 14.0))
    assert len(p1["iv_series"]) == 1

    p2 = pub.build_snapshot(datetime(2026, 12, 29, 9, 20, tzinfo=IST), 24600, "2026-12-31", chain, _make_atm(24600, 15.0, 15.0))
    assert p2["session_date"] == "2026-12-29"
    assert len(p2["iv_series"]) == 1
    assert p2["iv_state"]["session_open_iv"] == 15.0


def test_observe_publishes_single_row_once_per_minute():
    async def run():
        pub = MarketContextPublisher()
        db = MagicMock()
        table = db.table.return_value
        table.select.return_value.eq.return_value.limit.return_value.execute.return_value = SimpleNamespace(data=[])
        table.upsert.return_value.execute.return_value = SimpleNamespace(data=[])

        chain = _make_chain()
        atm = _make_atm(24500, 13.0, 13.2)
        t0 = datetime(2026, 12, 28, 10, 5, 10, tzinfo=IST)

        pub.observe(t0, 24500, "2026-12-31", chain, atm, db)
        assert pub._pending is not None
        await pub._pending

        # Same minute bucket must NOT upsert again.
        pub.observe(t0 + timedelta(seconds=25), 24505, "2026-12-31", chain, atm, db)
        assert table.upsert.call_count == 1

        # Next minute bucket publishes.
        pub.observe(t0 + timedelta(minutes=1), 24510, "2026-12-31", chain, atm, db)
        await pub._pending
        assert table.upsert.call_count == 2
        db.table.assert_called_with("nifty_market_context")

    asyncio.run(run())


def test_mid_session_restart_hydrates_open_iv_pcr_and_wall_peaks():
    async def run():
        pub = MarketContextPublisher()
        db = MagicMock()
        table = db.table.return_value
        prior_row = {
            "session_date": "2026-12-28",
            "iv_series": [
                {"t": "2026-12-28T09:15+05:30", "iv": 16.5, "ce": 16.6, "pe": 16.4, "spot": 24450.0},
                {"t": "2026-12-28T10:19+05:30", "iv": 14.2, "ce": 14.3, "pe": 14.1, "spot": 24495.0},
            ],
            "oi_walls": {
                "pcr_open": 1.38,
                "ce_walls": [
                    {
                        "strike": 24600,
                        "side": "CE",
                        "oi": 5_200_000,
                        "peak_oi": 7_500_000,
                        "oi_change_pct": -1.0,
                        "relative_percentile": 90.0,
                        "distance_pts": 100.0,
                        "above_ares_floor": True,
                        "status": "UNWINDING",
                        "first_seen": "2026-12-28T09:16:00+05:30",
                        "last_seen": "2026-12-28T10:19:00+05:30",
                    }
                ],
                "pe_walls": [],
            },
        }
        table.select.return_value.eq.return_value.limit.return_value.execute.return_value = SimpleNamespace(
            data=[prior_row]
        )
        table.upsert.return_value.execute.return_value = SimpleNamespace(data=[])

        chain = _make_chain(ce_oi_scale=1.0, pe_oi_scale=1.0, ce_chg=2.0, pe_chg=1.0)
        atm = _make_atm(24500, 14.0, 14.0)
        pub.observe(datetime(2026, 12, 28, 10, 20, 5, tzinfo=IST), 24500, "2026-12-31", chain, atm, db)
        await pub._pending

        table.select.assert_called_once_with("session_date,iv_series,oi_walls,wall_history,updated_at")
        payload = table.upsert.call_args.args[0]
        assert payload["iv_state"]["session_open_iv"] == 16.5
        assert payload["iv_state"]["regime"] != "INSUFFICIENT_HISTORY"
        assert payload["oi_walls"]["pcr_open"] == 1.38
        assert len(payload["iv_series"]) == 3
        wall_24600 = next(w for w in payload["oi_walls"]["ce_walls"] if w["strike"] == 24600)
        assert wall_24600["peak_oi"] == 7_500_000
        assert wall_24600["first_seen"] == "2026-12-28T09:16:00+05:30"

    asyncio.run(run())


def test_pre_anchor_iv_high_is_labeled_session_high():
    pub = MarketContextPublisher()
    chain = _make_chain()
    payload = pub.build_snapshot(
        datetime(2026, 12, 28, 9, 20, tzinfo=IST), 24500, "2026-12-31", chain, _make_atm(24500, 15.0, 15.0)
    )
    assert payload["iv_state"]["session_high_anchored"] is False
    assert any("vs session high" in line for line in payload["summary"]["evidence"])


def test_hydrate_failure_defers_write_and_retries():
    async def run():
        pub = MarketContextPublisher()
        db = MagicMock()
        table = db.table.return_value
        table.select.return_value.eq.return_value.limit.return_value.execute.side_effect = RuntimeError("db timeout")
        chain = _make_chain()
        atm = _make_atm(24500, 13.5, 13.5)

        pub.observe(datetime(2026, 12, 28, 10, 20, 5, tzinfo=IST), 24500, "2026-12-31", chain, atm, db)
        await pub._pending

        assert pub._hydrated is False
        assert table.upsert.call_count == 0

    asyncio.run(run())


def test_full_375_bar_session_fits_postgres_jsonb_size_limits():
    pub = MarketContextPublisher()
    chain = _make_chain()
    t0 = datetime(2026, 12, 28, 9, 15, tzinfo=IST)
    payload = None
    # 09:15..15:29 IST is 375 one-minute observations.
    for i in range(375):
        iv = 13.0 + (i % 15) * 0.1
        spot = 24500.0 + (i % 20) * 5.0
        payload = pub.build_snapshot(
            t0 + timedelta(minutes=i), spot, "2026-12-31", chain, _make_atm(spot, iv, iv + 0.25)
        )
    assert payload is not None
    assert len(payload["iv_series"]) == 375
    # Postgres jsonb::text formats with ", " and ": " separators.
    spaced = lambda obj: len(json.dumps(obj, separators=(", ", ": ")).encode("utf-8"))
    assert spaced(payload["iv_series"]) <= 45056
    assert spaced(payload["oi_walls"]) <= 16384
    assert spaced(payload["iv_state"]) <= 4096
    assert spaced(payload["summary"]) <= 4096


def test_current_leaders_survive_stale_and_outranked_walls():
    pub = MarketContextPublisher()
    now = datetime(2026, 12, 28, 10, 0, tzinfo=IST)
    chain = _make_chain(ce_chg=0.2)
    chain[4]["ce_oi"] = 12_000_000
    prior = pub.build_snapshot(now, 24500, "2026-12-31", chain)
    old = prior["oi_walls"]["ce_walls"][0]
    chain[4]["ce_oi"] = None
    chain.extend(dict(chain[-1], strike=k, ce_oi=7_000_000) for k in (24750, 24800))
    snapshot = pub.build_snapshot(now + timedelta(minutes=1), 24500, "2026-12-31", chain)
    walls = {w["strike"]: w for w in snapshot["oi_walls"]["ce_walls"]}
    assert {24600, 24650, 24700, 24750, 24800} <= walls.keys()
    assert walls[24550]["status"] == "HOLDING"  # outranked but observed
    assert not walls[24550]["stale"]
    assert walls[24500]["stale"] and walls[24500]["last_seen"] == old["last_seen"]
    assert snapshot["oi_walls"]["range_high"] == 24550
    assert all("CE 24500" not in line for line in snapshot["summary"]["evidence"])

    del chain[4]
    crossed = pub.build_snapshot(now + timedelta(minutes=2), 24510, "2026-12-31", chain)
    assert crossed["oi_walls"]["ce_walls"][0]["stale"]
    assert all("CE 24500" not in line for line in crossed["summary"]["evidence"])


def test_iv_requires_both_legs_at_exact_atm_strike():
    pub = MarketContextPublisher()
    now = datetime(2026, 12, 28, 10, 0, tzinfo=IST)
    chain = _make_chain()
    chain[4]["pe_iv"] = None
    for atm in (_make_atm(24500, 14, None), None, _make_atm(24600, 13, 14)):
        snapshot = pub.build_snapshot(now, 24500, "2026-12-31", chain, atm)
        assert snapshot["iv_state"]["atm_avg_iv"] is None
        assert snapshot["iv_series"] == []
    chain[4]["pe_iv"] = 13.4
    assert pub.build_snapshot(now, 24500, "2026-12-31", chain)["iv_state"]["atm_avg_iv"] == 13.2


def test_iv_horizons_require_elapsed_time_even_after_restart():
    pub = MarketContextPublisher()
    chain = _make_chain()
    now = datetime(2026, 12, 28, 9, 15, 59, tzinfo=IST)
    first = pub.build_snapshot(now, 24500, "2026-12-31", chain, _make_atm(24500, 15, 15))
    restored = MarketContextPublisher()
    restored.reset_session(now.date())
    restored._hydrate_from_row(first, now.date())
    for publisher in (pub, restored):
        recent = publisher.build_snapshot(now + timedelta(seconds=2), 24500, "2026-12-31", chain)
        assert recent["iv_state"]["d1_iv"] is None
        assert recent["iv_state"]["regime"] == "INSUFFICIENT_HISTORY"

    pub = MarketContextPublisher()
    for minute in range(16):
        iv = 15 + minute
        snapshot = pub.build_snapshot(now + timedelta(seconds=minute * 60 - 3), 24500, "2026-12-31",
                                      chain, _make_atm(24500, iv, iv))
        state = snapshot["iv_state"]
        for horizon in (1, 3, 5):
            assert state[f"d{horizon}_iv"] == (horizon if minute >= horizon else None)
        assert state["tr15_iv"] == (13 if minute == 15 else None)
    chain[4]["ce_iv"] = None
    missing = pub.build_snapshot(now + timedelta(minutes=16), 24500, "2026-12-31", chain)
    assert missing["iv_state"]["tr15_iv"] is None


def test_gaps_do_not_get_rescaled_into_other_horizons():
    now = datetime(2026, 12, 28, 10, 0, tzinfo=IST)
    chain = _make_chain()
    for elapsed in (120, 240, 360):
        pub = MarketContextPublisher()
        pub.build_snapshot(now, 24500, "2026-12-31", chain, _make_atm(24500, 15, 15))
        state = pub.build_snapshot(now + timedelta(seconds=elapsed), 24500, "2026-12-31", chain)["iv_state"]
        assert state["d1_iv"] is state["d3_iv"] is state["d5_iv"] is None

    pub = MarketContextPublisher()
    pub.build_snapshot(now, 24500, "2026-12-31", chain, _make_atm(24500, 15, 15))
    pub.build_snapshot(now + timedelta(seconds=5), 24500, "2026-12-31", chain, _make_atm(24500, 14, 14))
    snapshot = pub.build_snapshot(now + timedelta(seconds=69), 24500, "2026-12-31", chain)
    assert len(snapshot["iv_series"]) == 2
    assert snapshot["iv_state"]["d1_iv"] == -0.75


def test_fully_unwound_walls_are_history_only():
    pub = MarketContextPublisher()
    now = datetime(2026, 12, 28, 10, 0, tzinfo=IST)
    chain = _make_chain()
    pub.build_snapshot(now, 24500, "2026-12-31", chain)
    chain[4].update(ce_oi=0, pe_oi=0, ce_oi_change_pct=-100, pe_oi_change_pct=-100)
    chain.extend([dict(chain[0], strike=24250), dict(chain[-1], strike=24750)])
    snapshot = pub.build_snapshot(now + timedelta(minutes=1), 24500, "2026-12-31", chain)
    walls = snapshot["oi_walls"]
    for side in ("ce_walls", "pe_walls"):
        history = next(w for w in walls[side] if w["strike"] == 24500)
        assert history["oi"] == 0 and not history["stale"]
    assert walls["range_high"] == 24550
    assert walls["range_low"] == 24450
    assert all("E 24500" not in line for line in snapshot["summary"]["evidence"])


def test_missing_oi_withholds_bias_and_preserves_valid_open_through_recovery():
    now = datetime(2026, 12, 28, 9, 15, tzinfo=IST)
    for sides in (("ce",), ("pe",), ("ce", "pe")):
        pub = MarketContextPublisher()
        missing = _make_chain()
        for i, row in enumerate(missing):
            for side in sides:
                row[f"{side}_oi"] = (None, -1, float("nan"), "invalid")[i % 4]
        opening = None
        for minute in range(4):
            chain = missing if minute % 2 == 0 else _make_chain(pe_oi_scale=minute)
            snapshot = pub.build_snapshot(now + timedelta(minutes=minute), 24500, "2026-12-31", chain)
            walls = snapshot["oi_walls"]
            summary = snapshot["summary"]
            if minute % 2 == 0:
                assert all(walls[f"total_{side}_oi"] is None for side in sides)
                assert walls["pcr_oi"] is walls["pcr_delta"] is None
                assert walls["pcr_open"] == opening
                assert summary["structure"] == "INSUFFICIENT_OI"
                assert (summary["bias"], summary["strength"]) == ("NEUTRAL", "LOW")
                assert all(side.upper() in summary["evidence"][0] for side in sides)
            else:
                if opening is None:
                    opening = walls["pcr_oi"]
                assert walls["pcr_open"] == opening
                assert walls["pcr_delta"] == round(walls["pcr_oi"] - opening, 3)
                assert summary["structure"] != "INSUFFICIENT_OI"


def test_explicit_zero_oi_is_available_but_zero_denominator_has_no_ratio():
    now = datetime(2026, 12, 28, 9, 15, tzinfo=IST)
    for side in ("ce", "pe"):
        chain = _make_chain()
        for row in chain:
            row[f"{side}_oi"] = 0
        snapshot = MarketContextPublisher().build_snapshot(now, 24500, "2026-12-31", chain)
        walls = snapshot["oi_walls"]
        assert walls[f"total_{side}_oi"] == 0
        assert walls["pcr_oi"] == walls["pcr_open"] == (0 if side == "pe" else None)
        assert snapshot["summary"]["structure"] != "INSUFFICIENT_OI"


def test_restart_preserves_omitted_walls_and_day_reset():
    now = datetime(2026, 12, 28, 10, 0, 5, 123456, tzinfo=IST)
    pub = MarketContextPublisher()
    chain = _make_chain()
    pub.build_snapshot(now, 24500, "2026-12-31", chain)
    chain.extend(dict(chain[-1], strike=k, ce_oi=10_000_000) for k in range(24750, 25000, 50))
    prior = pub.build_snapshot(now + timedelta(minutes=1), 24500, "2026-12-31", chain)
    visible = prior["oi_walls"]["ce_walls"]
    assert len(visible) == 8 and all(w["strike"] != 24500 for w in visible)
    restored = MarketContextPublisher()
    restored.reset_session(now.date())
    saved = json.loads(json.dumps(prior))
    saved["wall_history"].extend([
        ["CE", 24500, 99999999, 1, 0, now.isoformat(), now.isoformat()],
        ["CE", 26000, 10, 20, 1, now.isoformat(), now.isoformat()],
        ["CE", 26050, 10, 5, 1, "invalid", now.isoformat()],
    ])
    restored._hydrate_from_row(saved, now.date())
    assert restored._tracked_walls.keys() == pub._tracked_walls.keys()
    assert len(prior["wall_history"]) == 2
    for minute, rows in enumerate((chain[5:], _make_chain(ce_oi_scale=0.8)), 2):
        args = (now + timedelta(minutes=minute), 24500, "2026-12-31", rows)
        expected = pub.build_snapshot(*args)
        actual = restored.build_snapshot(*args)
        assert actual["oi_walls"] == expected["oi_walls"]
        assert actual["wall_history"] == expected["wall_history"]
    wall = actual["oi_walls"]["ce_walls"][0]
    assert wall["strike"] == 24500 and wall["status"] == "UNWINDING"
    assert wall["peak_oi"] == 5_200_000 and wall["first_seen"] == now.isoformat()
    fresh = restored.build_snapshot(now + timedelta(days=1), 24500, "2026-12-31", _make_chain())
    assert fresh["wall_history"] == []
    assert fresh["oi_walls"]["ce_walls"][0]["first_seen"] != now.isoformat()


def test_internal_history_fits_daily_promotion_bound():
    now = datetime(2026, 12, 28, 10, 0, 5, 123456, tzinfo=IST)
    pub = MarketContextPublisher()
    pub.reset_session(now.date())
    for strike in range(10000, 13750):
        pub._tracked_walls[("CE", strike)] = dict(
            peak_oi=999999999999, oi=999999999998, oi_change_pct=-99.99,
            first_seen=now.isoformat(), last_seen=now.isoformat(),
        )
    history = pub._wall_history({"ce_walls": [], "pe_walls": []})
    assert len(history) == 3750
    assert len(json.dumps(history).encode()) <= 655360


def test_reversal_through_both_walls_keeps_independent_bearish_bias():
    pub = MarketContextPublisher()
    now = datetime(2026, 12, 28, 10, 0, tzinfo=IST)
    chain = _make_chain(ce_chg=5, pe_chg=1)
    for row in chain:
        row.update(ce_oi=10_000_000, pe_oi=5_000_000 + row["strike"])
    for index, spot in enumerate((24450, 24550, 24500)):
        snapshot = pub.build_snapshot(now + timedelta(minutes=index), spot, "2026-12-31", chain)
    summary = snapshot["summary"]
    assert any("breached above CE" in line for line in summary["evidence"])
    assert any("breached below PE" in line for line in summary["evidence"])
    assert summary["structure"] == "TWO_SIDED_BREACH"
    assert summary["bias"] == "BEARISH" and summary["strength"] == "HIGH"
    assert "upward" not in summary["note"] and "downward" not in summary["note"]


def test_anchor_evidence_matches_effective_ist_setting(monkeypatch):
    from market_context import settings

    now = datetime(2026, 12, 28, 9, 20, tzinfo=IST)
    for setting, expected in (("9:45", "09:45"), ("bad", "09:30"), ("09:30", "09:30")):
        monkeypatch.setattr(settings, "iv_gate_session_high_anchor_ist", setting)
        pub = MarketContextPublisher()
        for minute in (20, 35, 45):
            snap = pub.build_snapshot(now.replace(minute=minute), 24500, "2026-12-31", _make_chain())
            assert snap["iv_state"]["session_high_anchor_ist"] == expected
            label = f"{expected} high" if minute >= int(expected[-2:]) else "session high"
            assert any(f"vs {label}" in line for line in snap["summary"]["evidence"])


def test_restart_skips_persisted_and_older_minutes_even_without_iv():
    async def run():
        pub = MarketContextPublisher()
        db = MagicMock()
        table = db.table.return_value
        prior = {"session_date": "2026-12-28", "updated_at": "2026-12-28T04:31:10Z", "iv_series": []}
        table.select.return_value.eq.return_value.limit.return_value.execute.return_value = SimpleNamespace(data=[prior])
        now = datetime(2026, 12, 28, 10, 1, 45, tzinfo=IST)
        for offset in (0, -1, -1440, 1, 0, 1440):
            pub.observe(now + timedelta(minutes=offset), 24500, "2026-12-31", _make_chain(),
                        _make_atm(24500, 12 if offset > 0 else 50, 12 if offset > 0 else 50), db)
            await pub._pending
        assert table.upsert.call_count == 2
        assert table.select.call_count == 2
        for call in table.upsert.call_args_list:
            assert call.args[0]["iv_state"]["session_open_iv"] == 12
            assert len(call.args[0]["iv_series"]) == 1

    asyncio.run(run())


def test_uncertain_write_reloads_before_retry_without_phantom_samples():
    async def run(committed):
        pub = MarketContextPublisher()
        db = MagicMock()
        table = db.table.return_value
        saved = []
        table.select.return_value.eq.return_value.limit.return_value.execute.return_value = SimpleNamespace(data=saved)
        table.upsert.return_value.execute.side_effect = [TimeoutError(), None, None]
        now = datetime(2026, 12, 28, 10, 1, 5, tzinfo=IST)
        for seconds, iv in ((0, 50), (25, 12), (60, 13)):
            pub.observe(now + timedelta(seconds=seconds), 24500, "2026-12-31", _make_chain(),
                        _make_atm(24500, iv, iv), db)
            await pub._pending
            if seconds == 0 and committed:
                saved.append(table.upsert.call_args.args[0])
        assert table.select.call_count == 2
        assert table.upsert.call_count == (2 if committed else 3)
        payload = table.upsert.call_args.args[0]
        assert payload["iv_state"]["session_open_iv"] == (50 if committed else 12)
        assert [point["iv"] for point in payload["iv_series"]] == ([50, 13] if committed else [12, 13])

    asyncio.run(run(True))
    asyncio.run(run(False))


def test_alternating_publishers_reload_missing_minutes_before_resuming():
    async def run():
        a, b = MarketContextPublisher(), MarketContextPublisher()
        db = MagicMock()
        table = db.table.return_value
        saved = []
        table.select.return_value.eq.return_value.limit.return_value.execute.return_value = SimpleNamespace(data=saved)
        now = datetime(2026, 12, 28, 10, 0, tzinfo=IST)
        for minute, pub in enumerate((a, b, a, b)):
            iv = 12 + minute
            pub.observe(now + timedelta(minutes=minute), 24500, "2026-12-31", _make_chain(),
                        _make_atm(24500, iv, iv), db)
            await pub._pending
            saved[:] = [table.upsert.call_args.args[0]]
        assert [point["iv"] for point in saved[0]["iv_series"]] == [12, 13, 14, 15]
        assert table.select.call_count == 4

    asyncio.run(run())


def test_iv_precision_matches_before_and_after_hydration():
    chain = _make_chain()
    t0 = datetime(2026, 12, 28, 10, 0, 5, 900000, tzinfo=IST)
    t1 = datetime(2026, 12, 28, 10, 1, 20, 100000, tzinfo=IST)

    live = MarketContextPublisher()
    first = live.build_snapshot(t0, 24500, "2026-12-31", chain, _make_atm(24500, 13.1234, 13.1299))
    live_next = live.build_snapshot(t1, 24500, "2026-12-31", chain, _make_atm(24500, 13.6241, 13.6249))

    restored = MarketContextPublisher()
    restored.reset_session(t0.date())
    restored._hydrate_from_row(json.loads(json.dumps(first)), t0.date())
    hydrated_next = restored.build_snapshot(t1, 24500, "2026-12-31", chain, _make_atm(24500, 13.6241, 13.6249))

    assert hydrated_next["iv_state"] == live_next["iv_state"]
    assert hydrated_next["iv_series"] == live_next["iv_series"]


def test_price_breach_is_distinct_from_oi_unwinding():
    t0 = datetime(2026, 12, 28, 10, 0, tzinfo=IST)

    # CE breach with rising OI -> CALL_WALL_BREACHED (never unwinding).
    ce_pub = MarketContextPublisher()
    ce_pub.build_snapshot(t0, 24500, "2026-12-31", _make_chain(ce_chg=4.0, pe_chg=1.0))
    ce_breach = ce_pub.build_snapshot(t0 + timedelta(minutes=1), 24560, "2026-12-31", _make_chain(ce_chg=4.5, pe_chg=1.0))
    assert ce_breach["summary"]["structure"] == "CALL_WALL_BREACHED"
    assert ce_breach["summary"]["structure_label"] == "Call wall breached"

    # PE breach with rising OI -> PUT_WALL_BREACHED (never unwinding).
    pe_pub = MarketContextPublisher()
    pe_pub.build_snapshot(t0, 24500, "2026-12-31", _make_chain(ce_chg=1.0, pe_chg=4.0))
    pe_breach = pe_pub.build_snapshot(t0 + timedelta(minutes=1), 24440, "2026-12-31", _make_chain(ce_chg=1.0, pe_chg=4.5))
    assert pe_breach["summary"]["structure"] == "PUT_WALL_BREACHED"
    assert pe_breach["summary"]["structure_label"] == "Put wall breached"

    # Unbreached CE wall with OI reduction -> WALL_UNWINDING_UP.
    uw_ce = MarketContextPublisher()
    uw_ce.build_snapshot(t0, 24500, "2026-12-31", _make_chain(ce_oi_scale=1.0, pe_oi_scale=1.3, ce_chg=2.0, pe_chg=3.0))
    uw_ce_next = uw_ce.build_snapshot(t0 + timedelta(minutes=1), 24500, "2026-12-31", _make_chain(ce_oi_scale=0.8, pe_oi_scale=1.3, ce_chg=-3.0, pe_chg=4.0))
    assert uw_ce_next["summary"]["structure"] == "WALL_UNWINDING_UP"
    assert uw_ce_next["summary"]["structure_label"] == "Call wall unwinding"

    # Unbreached PE wall with OI reduction -> WALL_UNWINDING_DOWN.
    uw_pe = MarketContextPublisher()
    uw_pe.build_snapshot(t0, 24500, "2026-12-31", _make_chain(ce_oi_scale=1.3, pe_oi_scale=1.0, ce_chg=3.0, pe_chg=2.0))
    uw_pe_next = uw_pe.build_snapshot(t0 + timedelta(minutes=1), 24500, "2026-12-31", _make_chain(ce_oi_scale=1.3, pe_oi_scale=0.8, ce_chg=4.0, pe_chg=-3.0))
    assert uw_pe_next["summary"]["structure"] == "WALL_UNWINDING_DOWN"
    assert uw_pe_next["summary"]["structure_label"] == "Put wall unwinding"
