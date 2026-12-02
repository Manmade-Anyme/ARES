import asyncio
import builtins
import sys
import types
from datetime import datetime
from unittest.mock import AsyncMock, Mock

import numpy as np
import pandas as pd
import pytest

from ml_signal.config import MLConfig
from ml_signal import discord
from ml_signal.live import LiveRunner
from ml_signal.labeling import (
    classify_ares_outcome,
    label_candle_forward,
    label_candle_forward_bidirectional,
    label_from_ares_outcome,
)
from ml_signal.pipeline_market_movement import MarketMovementPipeline
from ml_signal import live as live_module


def test_fetch_candle_passes_configured_instrument_type():
    config = MLConfig(instrument_type="INDEX")
    runner = LiveRunner(config)
    runner._dhan = Mock()
    runner._dhan.intraday_minute_data.return_value = {
        "status": "success",
        "data": {
            "timestamp": [datetime(2026, 1, 2).timestamp()],
            "open": [10],
            "high": [12],
            "low": [9],
            "close": [11],
            "volume": [100],
        },
    }

    asyncio.run(runner.fetch_candle("13", "IDX_I", "2026-01-02"))

    runner._dhan.intraday_minute_data.assert_called_once_with(
        "13", "IDX_I", "INDEX", "2026-01-02", "2026-01-02"
    )


@pytest.mark.parametrize("response", [None, {}, {"status": "failure"}, {"status": "success"}])
def test_fetch_candle_returns_none_for_unusable_response(response):
    runner = LiveRunner()
    runner._dhan = Mock()
    runner._dhan.intraday_minute_data.return_value = response

    assert asyncio.run(runner.fetch_candle("13", "IDX_I", "2026-01-02")) is None


def test_fetch_candle_converts_latest_values_and_millisecond_timestamp():
    runner = LiveRunner()
    runner._dhan = Mock()
    runner._dhan.intraday_minute_data.return_value = {
        "status": "success",
        "data": {
            "start_Time": [1_700_000_000_000],
            "open": ["10.5"],
            "high": ["12"],
            "low": ["9"],
            "close": ["11.5"],
            "volume": ["123"],
        },
    }

    candle = asyncio.run(runner.fetch_candle("13", "IDX_I", "2026-01-02"))

    assert candle == {
        "timestamp": datetime.fromtimestamp(1_700_000_000),
        "open": 10.5,
        "high": 12.0,
        "low": 9.0,
        "close": 11.5,
        "volume": 123,
    }


def test_fetch_candle_propagates_api_exception():
    runner = LiveRunner()
    runner._dhan = Mock()
    runner._dhan.intraday_minute_data.side_effect = RuntimeError("expired token")

    with pytest.raises(RuntimeError, match="expired token"):
        asyncio.run(runner.fetch_candle("13", "IDX_I", "2026-01-02"))


def test_fetch_candle_treats_expired_token_response_as_unavailable():
    runner = LiveRunner()
    runner._dhan = Mock()
    runner._dhan.intraday_minute_data.return_value = {
        "status": "failure",
        "remarks": "Invalid access token",
    }

    assert asyncio.run(runner.fetch_candle("13", "IDX_I", "2026-01-02")) is None


def test_fetch_option_chain_validates_response_and_coerces_security_id():
    runner = LiveRunner()
    runner._dhan = Mock()
    runner._dhan.option_chain.return_value = {"status": "success", "data": {"oc": {}}}

    result = asyncio.run(runner.fetch_option_chain("13", "IDX_I", "2026-01-29"))

    assert result == {"status": "success", "data": {"oc": {}}}
    runner._dhan.option_chain.assert_called_once_with(
        under_security_id=13, under_exchange_segment="IDX_I", expiry="2026-01-29"
    )
    runner._dhan.option_chain.return_value = {"status": "failure"}
    assert asyncio.run(runner.fetch_option_chain("13", "IDX_I", "2026-01-29")) is None


def test_live_initializers_and_credential_loader(monkeypatch):
    runner = LiveRunner()
    dhan_client = Mock()
    context = object()
    fake_dhan_module = types.SimpleNamespace(
        DhanContext=lambda client_id, token: context,
    )
    monkeypatch.setitem(sys.modules, "dhanhq", fake_dhan_module)
    monkeypatch.setattr(live_module, "dhanhq", lambda ctx: dhan_client)
    runner._init_dhan("client", "token")
    assert runner._dhan is dhan_client

    real_import = builtins.__import__

    def import_without_context(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "dhanhq" and "DhanContext" in fromlist:
            raise ImportError("legacy dhanhq")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", import_without_context)
    legacy_client = Mock()
    monkeypatch.setattr(live_module, "dhanhq", lambda *args: legacy_client)
    runner._init_dhan("client", "token")
    assert runner._dhan is legacy_client

    monkeypatch.setattr(live_module, "create_client", lambda *args: object())
    monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
    runner._init_supabase("url", "anon", "")
    assert runner._supabase is None
    logger = Mock()
    monkeypatch.setattr(live_module, "PredictionLogger", lambda **kwargs: logger)
    runner._init_supabase("url", "anon", "service")
    assert runner.prediction_logger is logger
    monkeypatch.setattr(
        live_module, "PredictionLogger",
        Mock(side_effect=RuntimeError("logger unavailable")),
    )
    runner._init_supabase("url", "anon", "service")
    assert runner.prediction_logger is None
    assert runner._supabase is None

    table = Mock()
    table.select.return_value.eq.return_value.execute.return_value.data = [
        {"client_id": "id", "access_token": "token"}
    ]
    monkeypatch.setattr(live_module, "create_client", lambda *args: Mock(table=lambda _: table))
    assert live_module.load_dhan_credentials_from_supabase("url", "key") == ("id", "token")
    table.select.return_value.eq.return_value.execute.return_value.data = []
    with pytest.raises(ValueError, match="No DHAN credentials"):
        live_module.load_dhan_credentials_from_supabase("url", "key")


def test_log_prediction_no_logger_success_defaults_and_failure(caplog):
    runner = LiveRunner()
    asyncio.run(runner.log_prediction({"probability": 0.5}))

    runner.prediction_logger = Mock()
    asyncio.run(runner.log_prediction({"features": {"x": 1}}))
    kwargs = runner.prediction_logger.log_prediction.call_args.kwargs
    assert kwargs["feature_snapshot"] == {"x": 1}
    assert kwargs["confidence_tier"] == "LOW"
    assert kwargs["source"] == "continuous"

    runner.prediction_logger.log_prediction.side_effect = RuntimeError("offline")
    asyncio.run(runner.log_prediction({}))
    assert "Failed to log prediction: offline" in caplog.text


def test_parse_option_chain_nested_data_and_invalid_values():
    runner = LiveRunner()
    ce, pe = runner._parse_option_chain({
        "data": {"data": {"oc": {
            "24000": {
                "ce": {
                    "implied_volatility": "12.5", "oi": "bad",
                    "greeks": {"gamma": "0.1", "theta": "-2", "delta": "0.6", "vega": "3"},
                },
                "pe": {
                    "implied_volatility": "bad", "oi": None, "greeks": "bad",
                },
            },
            "24100": {"ce": {}, "pe": {}},
        }}},
    }, 24010)
    assert ce == {
        "iv": 12.5, "oi": None, "oi_change_pct": None,
        "gamma": 0.1, "theta": -2.0, "delta": 0.6, "vega": 3.0,
    }
    assert pe == {
        "iv": None, "oi": None, "oi_change_pct": None,
        "gamma": None, "theta": None, "delta": None, "vega": None,
    }
    assert runner._parse_option_chain(None, 24000) == (None, None)
    assert runner._parse_option_chain({"data": []}, 24000) == (None, None)


def test_prediction_and_summary_formatting(monkeypatch):
    monkeypatch.setattr(discord, "ist_now", lambda: "02-Jan-2026 09:30:00")
    high = discord.format_prediction_alert(0.7, "HIGH", 24000, "continuous", "s1", "BREAKOUT", "v2")
    low = discord.format_prediction_alert(0.69, "OTHER", 24000, "signal", model_version="v1")
    assert "+ 🧠 🟢 ML CONTINUOUS SCAN" in high
    assert "📡 Signal   : #s1 (BREAKOUT)" in high
    assert "02-Jan-2026 09:30:00 IST" in high
    assert "🎯 Prob(T1) : 70.0%" in high
    assert "- 🧠 🔴 ML SIGNAL VERIFICATION" in low
    assert "📡 Signal" not in low
    summary = discord.format_prediction_summary(3, 1, 1, 1, 0.6, "v2", 15)
    assert "ML PREDICTION SUMMARY (15-min)" in summary
    assert "📈 Avg Prob: 60.0%" in summary


@pytest.mark.asyncio
async def test_discord_senders_skip_disabled_and_filter_probability(monkeypatch):
    config = MLConfig(discord_webhook_url="", discord_min_probability_for_alert=0.7)
    send = AsyncMock()
    monkeypatch.setattr(discord, "send_discord", send)
    await discord.send_prediction_alert(config, 0.9, "HIGH", 10, "continuous")
    await discord.send_summary_alert(config, 0, 0, 0, 0, 0.0)
    assert send.await_count == 0

    config.discord_webhook_url = "https://example.invalid"
    await discord.send_prediction_alert(config, 0.69, "LOW", 10, "continuous")
    assert send.await_count == 0
    await discord.send_prediction_alert(config, 0.7, "HIGH", 10, "continuous")
    await discord.send_summary_alert(config, 1, 1, 0, 0, 0.7)
    assert send.await_count == 2


@pytest.mark.asyncio
async def test_send_discord_success_and_http_error_are_contained(monkeypatch, capsys):
    class Response:
        def raise_for_status(self):
            raise RuntimeError("bad response")

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json):
            self.payload = (url, json)
            return Response()

    monkeypatch.setattr(discord.httpx, "AsyncClient", Client)
    await discord.send_discord("", "ignored")
    await discord.send_discord("https://example.invalid", "hello")
    assert "Discord ML alert failed: RuntimeError - bad response" in capsys.readouterr().out


def _market_rows(closes):
    return [
        {
            "timestamp": f"2026-01-02T09:{15 + i:02d}:00Z",
            "raw_candle": {"close": close},
            "candle_features": {"body_pct": 0.1},
            "detector_scores": {"continuation": 0.9},
            "structure_features": {"dist_to_nearest_support": 5},
            "greek_features": {"net_delta": 0.2},
        }
        for i, close in enumerate(closes)
    ]


def test_market_movement_prepare_dataset_empty_and_filtered_features():
    pipeline = MarketMovementPipeline(MLConfig(lookforward_candles=1, mm_tp_points=5, mm_sl_points=5))
    assert pipeline.prepare_dataset([]).empty
    frame = pipeline.prepare_dataset(_market_rows([100, 110, 100]))
    assert frame["label"].tolist() == [1, 1]
    assert frame["timestamp"].is_monotonic_increasing


def test_market_movement_prepare_dataset_empty_label_result(monkeypatch):
    monkeypatch.setattr(
        "ml_signal.pipeline_market_movement.build_labeled_frame",
        lambda *args, **kwargs: pd.DataFrame(),
    )
    assert MarketMovementPipeline().prepare_dataset([{"timestamp": "ignored"}]).empty


def test_market_movement_empty_walk_forward():
    model, metrics = MarketMovementPipeline().run_walk_forward(pd.DataFrame())
    assert model is None
    assert metrics == {}


def test_market_movement_walk_forward_model_and_degenerate_folds(monkeypatch):
    class FakeCV:
        def __init__(self, **kwargs):
            assert kwargs["n_splits"] == 1
            assert kwargs["embargo_window"] == pd.Timedelta(minutes=15)

        def split(self, frame, **kwargs):
            assert kwargs == {"timestamp_col": "timestamp", "resolution_col": "resolution_timestamp"}
            yield [0, 1], [2, 3], {"fold": 1}

    class FakeModel:
        def __init__(self, **kwargs):
            pass

        def fit(self, features, labels, eval_set=None):
            self.columns = list(features.columns)

        def predict_proba(self, features):
            return np.array([[0.1, 0.9], [0.9, 0.1]])

    monkeypatch.setattr("ml_signal.pipeline_market_movement.WalkForwardPurgedCV", FakeCV)
    monkeypatch.setattr("ml_signal.pipeline_market_movement.assert_train_test_purged", lambda *args: None)
    monkeypatch.setattr("ml_signal.pipeline_market_movement.xgb.XGBClassifier", FakeModel)
    frame = pd.DataFrame({
        "timestamp": pd.date_range("2026-01-01", periods=4, freq="min"),
        "resolution_timestamp": pd.date_range("2026-01-01 00:01", periods=4, freq="min"),
        "label": [0, 1, 0, 1],
        "feature": [1, 2, 3, 4],
        "detector_scores__x": [1, 1, 1, 1],
        "structure__flag": [1, 1, 1, 1],
        "greek__flag": [1, 1, 1, 1],
    })
    model, metrics = MarketMovementPipeline().run_walk_forward(frame, n_splits=1)
    assert isinstance(model, FakeModel)
    assert model.columns == ["feature"]
    assert metrics["leakage_guard_passed"] is True

    class DegenerateCV(FakeCV):
        def split(self, frame, **kwargs):
            yield [0, 1], [2, 3], {"fold": 1}

    monkeypatch.setattr("ml_signal.pipeline_market_movement.WalkForwardPurgedCV", DegenerateCV)
    frame["label"] = [0, 0, 0, 1]
    model, metrics = MarketMovementPipeline().run_walk_forward(frame, n_splits=1)
    assert isinstance(model, FakeModel)
    assert metrics["fold_results"][0]["reason"] == "single_class_train"

    frame["label"] = [0, 1, 0, 0]
    model, metrics = MarketMovementPipeline().run_walk_forward(frame, n_splits=1, feat_cols=["feature"])
    assert isinstance(model, FakeModel)
    assert metrics["fold_results"][0]["reason"] == "single_class_test"

    frame["label"] = [0, 0, 0, 0]
    model, metrics = MarketMovementPipeline().run_walk_forward(frame, n_splits=1, feat_cols=["feature"])
    assert model is None


@pytest.mark.parametrize(
    "state,expected",
    [
        ("T2_HIT", 1), ("T1_HIT", 1), ("STOPPED_OUT_AT_BE", 1),
        ("ATR_SL_HIT", 1), ("SL_HIT", 0), ("STOPPED_OUT", 0),
        ("TIME_STOP", 0), ("OPEN", None), ("OTHER", None),
    ],
)
def test_classify_legacy_outcome_states(state, expected):
    assert classify_ares_outcome(state) == expected


def test_classify_option_milestones_and_invalid_records():
    policy = {"policy_version": "option_atr_v1", "remaining_fraction": 0, "highest_milestone": 2}
    assert classify_ares_outcome("SL_HIT", option_trailing=policy) == 1
    assert classify_ares_outcome("OPTION_SL_FLOOR_HIT", option_trailing={**policy, "highest_milestone": 1}, t1_is_win=False) == 0
    assert classify_ares_outcome("SL_HIT", option_trailing={**policy, "highest_milestone": 0}) == 0
    assert classify_ares_outcome("OPTION_SL_FLOOR_HIT", option_trailing={**policy, "highest_milestone": 0}) is None
    assert classify_ares_outcome("SL_HIT", option_trailing={**policy, "remaining_fraction": 0.1}) is None
    assert classify_ares_outcome("SL_HIT", option_trailing={**policy, "remaining_fraction": "bad"}) is None
    assert classify_ares_outcome("OPEN", option_trailing=policy) is None
    assert classify_ares_outcome("NOT_TERMINAL", option_trailing=policy) is None


def test_label_from_ares_outcome_skips_unresolved_and_fills_defaults():
    frame = label_from_ares_outcome([
        {"result_state": "OPEN", "entry_timestamp": "2026-01-02"},
        {"result_state": "SL_HIT", "entry_timestamp": "2026-01-03"},
    ])
    assert len(frame) == 1
    assert frame.iloc[0]["label"] == 0
    assert frame.iloc[0]["spot"] == 0
    assert frame.iloc[0]["setup_type"] == ""


def test_candle_label_no_lookahead_empty_and_simultaneous_hits():
    candles = pd.DataFrame({"close": [100.0, 100.0, 120.0]})
    result = label_candle_forward(candles, lookforward=1, tp_pct=10, sl_pct=10)
    assert result["label"].tolist() == [1]
    assert label_candle_forward(pd.DataFrame({"close": []})).empty
    tied = label_candle_forward(
        pd.DataFrame({"close": [100.0, 100.0]}),
        lookforward=1, tp_pct=0, sl_pct=0, exclude_inconclusive=False,
    )
    assert tied.iloc[0]["label"] == 0


def test_candle_label_first_stop_and_bidirectional_losses():
    stopped = label_candle_forward(
        pd.DataFrame({"close": [100.0, 80.0, 100.0]}),
        lookforward=1, tp_pct=10, sl_pct=10,
    )
    assert stopped.iloc[0]["label"] == 0

    bull_loss = label_candle_forward_bidirectional(
        pd.DataFrame({"close": [100.0, 90.0]}), lookforward=1,
        tp_bull_pct=20, sl_bull_pct=5, tp_bear_pct=20, sl_bear_pct=5,
    )
    bear_loss = label_candle_forward_bidirectional(
        pd.DataFrame({"close": [100.0, 110.0]}), lookforward=1,
        tp_bull_pct=20, sl_bull_pct=5, tp_bear_pct=20, sl_bear_pct=5,
    )
    assert bull_loss.iloc[0]["label"] == 0
    assert bear_loss.iloc[0]["label"] == 0


def test_bidirectional_candle_labels_win_loss_and_ties():
    wins = label_candle_forward_bidirectional(
        pd.DataFrame({"close": [100.0, 120.0, 100.0]}), lookforward=1,
        tp_bull_pct=10, sl_bull_pct=5, tp_bear_pct=10, sl_bear_pct=5,
    )
    assert wins["label"].tolist() == [1, 1]
    tied = label_candle_forward_bidirectional(
        pd.DataFrame({"close": [100.0, 100.0]}), lookforward=1,
    )
    assert tied.empty
    flat = label_candle_forward_bidirectional(
        pd.DataFrame({"close": [100.0, 100.0]}), lookforward=1, exclude_inconclusive=False,
    )
    assert flat["label"].tolist() == [0, -1]


@pytest.mark.asyncio
async def test_live_run_processes_tiers_and_emits_summary(monkeypatch, capsys):
    base = datetime(2026, 1, 2, 10, 0)
    times = iter([base, base.replace(minute=15), base.replace(minute=15)])

    class FixedDateTime:
        @classmethod
        def now(cls, tz=None):
            return next(times)

    class StopLoop(Exception):
        pass

    sleeps = 0

    async def stop_after_three(_):
        nonlocal sleeps
        sleeps += 1
        if sleeps == 3:
            raise StopLoop

    config = MLConfig(
        discord_webhook_url="https://example.invalid",
        discord_summary_interval_minutes=15,
        poll_interval_seconds=0,
    )
    runner = LiveRunner(config)
    runner._init_dhan = Mock()
    runner._init_supabase = Mock()
    runner.predictor.load_model = Mock()
    runner.predictor.predict_from_raw = Mock(side_effect=[
        {"probability": 0.8, "confidence_tier": "HIGH"},
        {"probability": 0.6, "confidence_tier": "MEDIUM"},
        {"probability": 0.4, "confidence_tier": "LOW"},
    ])
    runner.fetch_candle = AsyncMock(return_value={
        "timestamp": base, "open": 23990, "high": 24010, "low": 23980,
        "close": 24000, "volume": 100,
    })
    runner.fetch_option_chain = AsyncMock(return_value={
        "data": {"oc": {
            "24000": {
                "ce": {"implied_volatility": "12.5", "oi": "100", "greeks": {}},
                "pe": {"implied_volatility": "13.5", "oi": "200", "greeks": {}},
            },
        }},
    })
    monkeypatch.setattr(live_module, "datetime", FixedDateTime)
    monkeypatch.setattr(live_module, "days_to_expiry", lambda _: 1)
    alert = AsyncMock()
    summary = AsyncMock()
    monkeypatch.setattr(live_module, "send_prediction_alert", alert)
    monkeypatch.setattr(live_module, "send_summary_alert", summary)
    monkeypatch.setattr(live_module.asyncio, "sleep", stop_after_three)

    with pytest.raises(StopLoop):
        await runner.run("id", "token", "url", "key", expiry="2026-01-29")

    assert runner.predictor.predict_from_raw.call_count == 3
    assert alert.await_count == 1
    assert summary.await_count == 1
    assert summary.await_args.kwargs["total_predictions"] == 2
    assert summary.await_args.kwargs["high_count"] == 1
    assert summary.await_args.kwargs["med_count"] == 1
    assert runner._total_predictions == 1
    assert runner._low_count == 1
    assert list(runner.iv_history) == [12.5, 12.5, 12.5]
    assert "Prob(T1)=40.00%" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_live_run_candle_failure_waits_then_retries(monkeypatch):
    class FixedDateTime:
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 1, 2, 10)

    class StopLoop(Exception):
        pass

    sleeps = 0

    async def sleep_until_stopped(_):
        nonlocal sleeps
        sleeps += 1
        if sleeps >= 4:
            raise StopLoop

    runner = LiveRunner(MLConfig(poll_interval_seconds=0))
    runner._init_dhan = Mock()
    runner._init_supabase = Mock()
    runner.predictor.load_model = Mock()
    runner.fetch_candle = AsyncMock(return_value=None)
    monkeypatch.setattr(live_module, "datetime", FixedDateTime)
    monkeypatch.setattr(live_module.asyncio, "sleep", sleep_until_stopped)

    with pytest.raises(StopLoop):
        await runner.run("id", "token", "url", "key")
    assert runner.fetch_candle.await_count == 4
    assert sleeps == 5


@pytest.mark.asyncio
async def test_live_main_env_validation_and_fake_runner(monkeypatch, capsys):
    runners = []

    class FakeTable:
        def select(self, _):
            return self

        def eq(self, *_):
            return self

        def execute(self):
            return types.SimpleNamespace(data=[{"client_id": "id", "access_token": "token"}])

    class FakeRunner:
        def __init__(self, config):
            self.config = config
            self.run = AsyncMock()
            runners.append(self)

    config = MLConfig()
    monkeypatch.setattr(live_module, "DEFAULT_CONFIG", config)
    monkeypatch.setattr(live_module, "create_client", lambda *args: types.SimpleNamespace(table=lambda _: FakeTable()))
    monkeypatch.setattr(live_module, "LiveRunner", FakeRunner)
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_KEY", raising=False)
    with pytest.raises(ValueError, match="SUPABASE_URL and SUPABASE_KEY"):
        await live_module.main()

    monkeypatch.setenv("SUPABASE_URL", "url")
    monkeypatch.setenv("SUPABASE_KEY", "key")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "service")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "hook")
    monkeypatch.setenv("SECURITY_ID", "123")
    monkeypatch.setenv("EXCHANGE_SEGMENT", "IDX_I")
    monkeypatch.setenv("EXPIRY", "2026-01-29")
    await live_module.main()
    assert config.discord_webhook_url == "hook"
    assert runners[0].run.await_args.kwargs["security_id"] == "123"
    monkeypatch.delenv("DISCORD_WEBHOOK_URL")
    config.discord_webhook_url = ""
    await live_module.main()
    assert config.discord_webhook_url == ""
    output = capsys.readouterr().out
    assert "Discord alerts enabled." in output
    assert "DISCORD_WEBHOOK_URL not set" in output
