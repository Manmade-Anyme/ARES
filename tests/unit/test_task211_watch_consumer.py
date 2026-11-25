"""Public worker contracts with isolated RPC/HTTP/inference substitutes."""
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from threading import Barrier, Event, Lock, current_thread
import pytest
import httpx

from system_one import watch_consumer as worker


RUN_ID = "bf7b7c18-c9f3-4f11-9d73-dde0619975e1"


@pytest.fixture(autouse=True)
def launcher_run(monkeypatch):
    monkeypatch.setenv("ARES_WATCH_RUN_ID", RUN_ID)
    monkeypatch.setenv("ARES_WATCH_RUN_STARTED_AT", "2026-10-09T03:45:00+00:00")


class FakeDB:
    """In-memory RPC boundary; production clients are never constructed."""
    def __init__(self, rows=None):
        self.rows = rows or {}
        self.calls = []

    def rpc(self, name, params=None):
        self.calls.append((name, deepcopy(params or {})))
        value = self.rows.get(name, [{}] if name == "complete_oi_watch_inference" else [])
        def execute():
            if isinstance(value, Exception):
                raise value
            return SimpleNamespace(data=deepcopy(value))
        return SimpleNamespace(execute=execute)


def watch(**updates):
    data = {"event_id": "event", "input_state": {"spot": 22489.75},
            "prediction_status": "COMPLETED", "prediction": {"close_probability": .7},
            "base_payload": {"embeds": [{"title": "original", "fields": [{"name": "Time", "value": "09:28:33"}],
                                          "footer": {"text": "original footer"}}]},
            "remaining_seconds": 5.0, "is_cancellation": False,
            "prediction_available_within_deadline": True}
    data.update(updates)
    return data


@pytest.fixture
def formatter(monkeypatch):
    monkeypatch.setattr(worker, "format_watch_prediction", lambda state, prediction=None: "prediction" if prediction else "unavailable")


def test_combined_watch_preserves_every_original_field(formatter):
    row = watch(); original = deepcopy(row["base_payload"])
    payload = worker.compose_watch_payload(row)
    assert row["base_payload"] == original
    assert payload["embeds"][0]["fields"][:-1] == original["embeds"][0]["fields"]
    assert payload["embeds"][0]["fields"][-1] == {"name": "🧠 JEV Prediction", "value": "prediction", "inline": False}
    assert payload["embeds"][0]["footer"] == original["embeds"][0]["footer"]
    assert payload["embeds"][0]["title"] == "original"
    assert worker.compose_watch_payload(watch(prediction_status="INVOKING"))["embeds"][0]["fields"][-1]["value"] == "unavailable"
    assert worker.compose_watch_payload(watch(prediction_available_within_deadline=False))["embeds"][0]["fields"][-1]["value"] == "unavailable"


def test_cancellation_payload_preserves_actual_time_and_stamps_restart_only():
    actual = {"embeds": [{"fields": [{"name": "Cancelled at", "value": "08-Oct-2026 09:29:00 IST"}]}]}
    assert worker.compose_watch_payload(watch(is_cancellation=True,cancellation_payload=actual)) == actual
    restart = deepcopy(actual); restart["embeds"][0]["fields"][0]["value"] = "__WORKER_TIME__"
    result = worker.compose_watch_payload(watch(is_cancellation=True,cancellation_payload=restart))
    assert result["embeds"][0]["fields"][0]["value"].endswith(" IST")
    assert "__WORKER_TIME__" not in str(result)
    assert restart["embeds"][0]["fields"][0]["value"] == "__WORKER_TIME__"


@pytest.mark.parametrize("budget", [0,-1,float("nan"),float("inf"),"invalid",None])
def test_inference_invalid_db_budget_never_calls_jev(monkeypatch,budget):
    db=FakeDB({"claim_oi_watch_inference":[watch(remaining_seconds=budget)]})
    monkeypatch.setattr(worker,"invoke_watch_jev",lambda *a,**kw: pytest.fail("SDK invoked"))
    assert worker.process_watch_inference(db,watch()) == "FAILED"
    assert db.calls[-1][1]["p_prediction"] is None


def test_inference_single_dispatch_and_same_result_persistence_retry(monkeypatch):
    db=FakeDB({"claim_oi_watch_inference":[watch()]})
    supplied=[]
    def invoke(state,**kwargs):
        supplied.append((state,kwargs)); return {"close_probability": .7}
    monkeypatch.setattr(worker,"invoke_watch_jev",invoke)
    assert worker.process_watch_inference(db,watch()) == "COMPLETED"
    assert supplied[0][0] == {"spot":22489.75}
    assert 0 < supplied[0][1]["timeout"] <=5
    assert supplied[0][1]["dispatch_deadline"] >0
    assert db.calls[-1][1]["p_prediction"] == {"close_probability":.7}
    assert worker.process_watch_inference(FakeDB(),watch()) == "NONE"


def test_inference_failure_and_unacknowledged_completion(monkeypatch):
    db=FakeDB({"claim_oi_watch_inference":[watch()],"complete_oi_watch_inference":RuntimeError("DB")})
    monkeypatch.setattr(worker,"invoke_watch_jev",lambda *a,**kw: {"close_probability":.7})
    assert worker.process_watch_inference(db,watch()) == "UNKNOWN"
    monkeypatch.setattr(worker,"invoke_watch_jev",lambda *a,**kw: (_ for _ in ()).throw(ValueError("bad output")))
    assert worker.process_watch_inference(db,watch()) == "FAILED"
    assert db.calls[-1][1]["p_error"] == "ValueError"
    assert worker.process_watch_inference(FakeDB({"claim_oi_watch_inference":RuntimeError("DB")}),watch()) == "NONE"


class FakeHTTP:
    def __init__(self,response=None,error=None): self.response=response; self.error=error; self.sent=[]
    def __enter__(self): return self
    def __exit__(self,*args): pass
    def post(self,url,**kwargs):
        self.sent.append((url,kwargs))
        if self.error: raise self.error
        return self.response


@pytest.mark.parametrize("response,status",[
    (httpx.Response(200,json={"id":"discord-id"}),"SENT"),
    (httpx.Response(200,json={}),"UNKNOWN"),
    (httpx.Response(204),"UNKNOWN"),
    (httpx.Response(500),"UNKNOWN"),
    (httpx.Response(400),"UNKNOWN"),
    (httpx.Response(429,json={"retry_after":2.5}),"RETRY"),
    (httpx.Response(429,json={"retry_after":-1}),"UNKNOWN"),
])
def test_delivery_archives_known_acceptance_or_ambiguity(monkeypatch,formatter,response,status):
    payload={"content":"pinned"}; row=watch(delivery_payload=payload)
    db=FakeDB({"begin_oi_watch_delivery":[row],"finish_oi_watch_delivery":[{}]})
    http=FakeHTTP(response); monkeypatch.setattr(worker.httpx,"Client",lambda **kwargs:http)
    assert worker.deliver_watch(db,watch(),webhook_url="https://discord.invalid") == status
    assert http.sent[0][1]["json"] == payload
    assert http.sent[0][1]["params"] == {"wait":"true"}
    assert db.calls[-1][1]["p_status"] == status
    if status=="RETRY": assert db.calls[-1][1]["p_retry_after_seconds"] ==2.5


def test_delivery_network_failure_or_lost_ack_never_posts_again(monkeypatch,formatter):
    db=FakeDB({"begin_oi_watch_delivery":[watch(delivery_payload={})],"finish_oi_watch_delivery":RuntimeError("DB")})
    http=FakeHTTP(error=httpx.ReadTimeout("timeout")); monkeypatch.setattr(worker.httpx,"Client",lambda **kwargs:http)
    assert worker.deliver_watch(db,watch(),webhook_url="https://discord.invalid") =="UNKNOWN"
    assert len(http.sent)==1
    http.error=None; http.response=httpx.Response(200,json={"id":"id"})
    assert worker.deliver_watch(db,watch(),webhook_url="https://discord.invalid") =="UNKNOWN"
    assert len(http.sent)==2 # Two distinct invocations here; never retried within either call.


def test_delivery_gates_no_webhook_no_claim_or_expired(monkeypatch,formatter):
    monkeypatch.setattr(worker,"WEBHOOK_URL","")
    assert worker.deliver_watch(FakeDB(),watch())=="NONE"
    http=FakeHTTP(); monkeypatch.setattr(worker.httpx,"Client",lambda **kwargs:http)
    assert worker.deliver_watch(FakeDB(),watch(),webhook_url="https://discord.invalid")=="NONE"
    db=FakeDB({"begin_oi_watch_delivery":[watch(remaining_seconds=0)],"finish_oi_watch_delivery":[{}]})
    assert worker.deliver_watch(db,watch(),webhook_url="https://discord.invalid")=="UNKNOWN"
    assert http.sent==[]


def test_delivery_processing_pause_cannot_renew_claim_window(monkeypatch,formatter):
    # Older/invalid metadata cannot authorize a transport start after 5 seconds.
    db=FakeDB({"begin_oi_watch_delivery":[watch(remaining_seconds=60, delivery_payload={"content": "frozen"})],"finish_oi_watch_delivery":[{}]})
    http=FakeHTTP(); monkeypatch.setattr(worker.httpx,"Client",lambda **kwargs:http)
    clock=iter([0.0,.1,5.1]); monkeypatch.setattr(worker.time,"monotonic",lambda:next(clock))
    assert worker.deliver_watch(db,watch(),webhook_url="https://discord.invalid")=="UNKNOWN"
    assert http.sent==[]
    assert db.calls[-1][1]["p_status"]=="UNKNOWN"


def test_disabled_worker_starts_no_threads(monkeypatch):
    monkeypatch.setattr(worker, "OI_WATCH_JEV_CONFIG",
                        replace(worker.OI_WATCH_JEV_CONFIG, oi_watch_jev_enabled=False))
    assert worker.start_watch_workers(Event(),lambda:pytest.fail("client"))==[]


@pytest.mark.parametrize("run_id", [None, "invalid"])
def test_uncoordinated_consumer_cannot_send_prior_run_watches(monkeypatch, run_id):
    if run_id is None:
        monkeypatch.delenv("ARES_WATCH_RUN_ID")
    else:
        monkeypatch.setenv("ARES_WATCH_RUN_ID", run_id)
    assert worker.start_watch_workers(Event(), lambda: pytest.fail("uncoordinated DB access")) == []


@pytest.mark.parametrize("started_at", [None, "invalid", "2026-10-09T03:45:00"])
def test_missing_or_invalid_run_epoch_disables_only_watch_workers(monkeypatch, started_at):
    if started_at is None:
        monkeypatch.delenv("ARES_WATCH_RUN_STARTED_AT")
    else:
        monkeypatch.setenv("ARES_WATCH_RUN_STARTED_AT", started_at)
    assert worker.start_watch_workers(Event(), lambda: pytest.fail("uncoordinated DB access")) == []


def test_restart_recovery_preserves_current_run_and_suppresses_prior_run(monkeypatch):
    stop = Event(); barrier = Barrier(2); lock = Lock(); processed = []

    class RestartDB(FakeDB):
        def __init__(self):
            super().__init__()
            self.active = [{**watch(), "event_id": "prior", "producer_run_id": "prior-run"},
                           {**watch(), "event_id": "current", "producer_run_id": RUN_ID}]

        def rpc(self, name, params=None):
            if name == "restart_oi_watches":
                self.active = [r for r in self.active if r["producer_run_id"] == params["p_producer_run_id"]]
                return SimpleNamespace(execute=lambda: SimpleNamespace(data=[]))
            return SimpleNamespace(execute=lambda: SimpleNamespace(data=deepcopy(self.active)))

    def factory():
        db = RestartDB()
        barrier.wait(timeout=3)
        return db

    def process(db, row):
        with lock:
            processed.append(row["event_id"])
            if len(processed) == 2:
                stop.set()

    monkeypatch.setattr(worker, "process_watch_inference", process)
    monkeypatch.setattr(worker, "deliver_watch", process)
    threads = worker.start_watch_workers(stop, factory)
    for thread in threads:
        thread.join(timeout=3)
    stop.set()
    assert processed == ["current", "current"]


def test_recovery_failure_never_polls_or_dispatches(monkeypatch):
    stop = Event()
    db = FakeDB({"restart_oi_watches": RuntimeError("recovery unavailable")})
    monkeypatch.setattr(stop, "wait", lambda delay: stop.set())
    monkeypatch.setattr(worker, "process_watch_inference", lambda *args: pytest.fail("inference"))
    monkeypatch.setattr(worker, "deliver_watch", lambda *args: pytest.fail("delivery"))
    threads = worker.start_watch_workers(stop, lambda: db)
    for thread in threads:
        thread.join(timeout=3)
    assert db.calls and all(name == "restart_oi_watches" for name, _ in db.calls)


def test_recovery_retry_resumes_both_watch_paths_only_after_success(monkeypatch):
    stop = Event(); barrier = Barrier(2); lock = Lock(); processed = []

    class RetryDB(FakeDB):
        def __init__(self):
            super().__init__()
            self.attempts = 0
            self.recovered = False

        def rpc(self, name, params=None):
            def execute():
                if name == "restart_oi_watches":
                    self.attempts += 1
                    if self.attempts == 1:
                        raise RuntimeError("temporary recovery failure")
                    self.recovered = True
                    return SimpleNamespace(data=[])
                assert self.recovered, "poll before successful recovery"
                barrier.wait(timeout=3)
                return SimpleNamespace(data=[watch()])
            return SimpleNamespace(execute=execute)

    def process(db, row):
        with lock:
            processed.append(current_thread().name)
            if len(processed) == 2:
                stop.set()

    real_wait = stop.wait
    monkeypatch.setattr(stop, "wait", lambda delay: False if delay == 30 else real_wait(delay))
    monkeypatch.setattr(worker, "process_watch_inference", process)
    monkeypatch.setattr(worker, "deliver_watch", process)
    threads = worker.start_watch_workers(stop, RetryDB)
    for thread in threads:
        thread.join(timeout=3)
    stop.set()
    assert set(processed) == {"jev-watch-inference", "jev-watch-delivery"}


def test_current_run_watch_arriving_after_recovery_is_delivered(monkeypatch):
    stop = Event(); delivered = []

    class ArrivingDB(FakeDB):
        def __init__(self):
            super().__init__()
            self.delivery_polls = 0

        def rpc(self, name, params=None):
            if name == "poll_oi_watch_delivery":
                self.delivery_polls += 1
                rows = [watch(event_id="new-current-watch")] if self.delivery_polls > 1 else []
            else:
                rows = []
            return SimpleNamespace(execute=lambda: SimpleNamespace(data=rows))

    def deliver(db, row):
        delivered.append(row["event_id"])
        stop.set()

    monkeypatch.setattr(worker, "deliver_watch", deliver)
    threads = worker.start_watch_workers(stop, ArrivingDB)
    for thread in threads:
        thread.join(timeout=3)
    stop.set()
    assert delivered == ["new-current-watch"]


def test_unacknowledged_claim_never_starts_http(monkeypatch,formatter):
    http=FakeHTTP(); monkeypatch.setattr(worker.httpx,"Client",lambda **kwargs:http)
    db=FakeDB({"begin_oi_watch_delivery":RuntimeError("DB")})
    assert worker.deliver_watch(db,watch(),webhook_url="https://discord.invalid")=="NONE"
    assert http.sent==[]


def test_workers_own_clients_and_independent_loops(monkeypatch):
    stop=Event(); barrier=Barrier(2); lock=Lock(); clients={}; processed=[]
    def factory():
        name=current_thread().name
        db=FakeDB({"poll_oi_watch_inference":[watch()],"poll_oi_watch_delivery":[watch()]})
        clients[name]=db
        barrier.wait(timeout=3)
        return db
    def process(db,row):
        with lock:
            processed.append((current_thread().name,db,row))
            if len(processed)==2: stop.set()
    monkeypatch.setattr(worker,"process_watch_inference",process)
    monkeypatch.setattr(worker,"deliver_watch",process)
    threads=worker.start_watch_workers(stop,factory)
    for thread in threads: thread.join(timeout=3)
    assert all(not thread.is_alive() for thread in threads)
    assert set(clients)=={"jev-watch-inference","jev-watch-delivery"}
    assert len({id(db) for db in clients.values()})==2
    assert len(processed)==2


def test_missing_migration_fails_soft_and_backs_off(monkeypatch):
    stop=Event(); delays=[]
    def wait(delay): delays.append(delay); stop.set(); return True
    monkeypatch.setattr(stop,"wait",wait)
    db=FakeDB({"poll_oi_watch_inference":RuntimeError("missing RPC"),"poll_oi_watch_delivery":RuntimeError("missing RPC")})
    threads=worker.start_watch_workers(stop,lambda:db)
    for thread in threads: thread.join(timeout=3)
    # Both independent workers may reach the failure before either stops them.
    assert delays and set(delays) == {30}
    assert all(not thread.is_alive() for thread in threads)


def test_stop_after_poll_does_not_dispatch(monkeypatch):
    stop=Event()
    class StoppingDB:
        def __init__(self): self.polls=0
        def rpc(self,name,params):
            def execute():
                self.polls+=1
                if self.polls==1: return SimpleNamespace(data=[])
                stop.set(); return SimpleNamespace(data=[watch()])
            return SimpleNamespace(execute=execute)
    monkeypatch.setattr(worker,"process_watch_inference",lambda *a:pytest.fail("inference"))
    monkeypatch.setattr(worker,"deliver_watch",lambda *a:pytest.fail("delivery"))
    threads=worker.start_watch_workers(stop,StoppingDB)
    for thread in threads: thread.join(timeout=3)
    assert all(not thread.is_alive() for thread in threads)


def test_telegram_target_and_embed_html_rendering(monkeypatch):
    assert worker._telegram_target("", "") == ("", "")
    assert worker._telegram_target("tok", "chat") == ("tok", "chat")
    monkeypatch.setenv("TELEGRAM_ALERTS_ENABLED", "false")
    assert worker._telegram_target() == ("", "")
    monkeypatch.setenv("TELEGRAM_ALERTS_ENABLED", "true")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "env-tok")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "env-chat")
    assert worker._telegram_target() == ("env-tok", "env-chat")

    plain = worker._embed_to_telegram_html({"content": "Alert <ready & safe>"})
    assert plain == "Alert &lt;ready &amp; safe&gt;"
    assert worker._embed_to_telegram_html({"embeds": [{"fields": [{"name": "W", "value": "v"}]}]}) == "<b>W:</b> v"
    long_fields = [{"name": "", "value": "val **b** " + ("x" * 200)} for _ in range(25)]
    html_out = worker._embed_to_telegram_html({"embeds": [{"title": "T&1", "fields": long_fields}]})
    assert html_out.startswith("<b>T&amp;1</b>")
    assert len(html_out) <= 4000
    assert html_out.endswith("\n...[truncated]")


@pytest.mark.parametrize("response,status", [
    (httpx.Response(200, json={"ok": True, "result": {"message_id": 1}}), "SENT"),
    (httpx.Response(200, json={"ok": False}), "UNKNOWN"),
    (httpx.Response(429, json={"parameters": {"retry_after": 3}}), "RETRY"),
    (httpx.Response(500), "UNKNOWN"),
])
def test_telegram_only_watch_delivery_outcomes(monkeypatch, formatter, response, status):
    monkeypatch.setattr(worker, "WEBHOOK_URL", "")
    row = watch(delivery_payload={"embeds": [{"title": "Watch", "fields": [{"name": "Wall", "value": "**25900 PE**"}]}]})
    db = FakeDB({"begin_oi_watch_delivery": [row], "finish_oi_watch_delivery": [{}]})
    http = FakeHTTP(response)
    monkeypatch.setattr(worker.httpx, "Client", lambda **kwargs: http)
    result = worker.deliver_watch(db, watch(), telegram_bot_token="bot-tok", telegram_chat_id="-100123")
    assert result == status
    assert http.sent[0][0] == "https://api.telegram.org/botbot-tok/sendMessage"
    assert http.sent[0][1]["json"]["parse_mode"] == "HTML"
    if status == "RETRY":
        assert db.calls[-1][1]["p_retry_after_seconds"] == 3.0


def test_telegram_watch_invalid_retry_after_and_dual_channel_isolation(monkeypatch, formatter):
    monkeypatch.setattr(worker, "WEBHOOK_URL", "")
    row = watch(delivery_payload={"embeds": [{"title": "Watch", "fields": []}]})
    db = FakeDB({"begin_oi_watch_delivery": [row], "finish_oi_watch_delivery": [{}]})
    bad_http = FakeHTTP(httpx.Response(429, json={"parameters": {"retry_after": -1}}))
    monkeypatch.setattr(worker.httpx, "Client", lambda **kwargs: bad_http)
    assert worker.deliver_watch(db, watch(), telegram_bot_token="bot-tok", telegram_chat_id="-100123") == "UNKNOWN"

    # Both Discord + Telegram: Telegram failure is isolated and Discord still finishes SENT.
    calls = []

    class DualHTTP:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def post(self, url, **kwargs):
            calls.append(url)
            if "api.telegram.org" in url:
                raise httpx.ReadTimeout("tg timeout")
            return httpx.Response(200, json={"id": "discord-msg-1"})

    db2 = FakeDB({"begin_oi_watch_delivery": [row], "finish_oi_watch_delivery": [{}]})
    monkeypatch.setattr(worker.httpx, "Client", lambda **kwargs: DualHTTP())
    res = worker.deliver_watch(
        db2, watch(),
        webhook_url="https://discord.invalid/hook",
        telegram_bot_token="bot-tok",
        telegram_chat_id="-100123",
    )
    assert res == "SENT"
    assert calls == ["https://discord.invalid/hook", "https://api.telegram.org/botbot-tok/sendMessage"]


def test_discord_failure_and_slow_telegram_do_not_block_each_other(monkeypatch, formatter):
    row = watch(delivery_payload={"embeds": [{"title": "Watch", "fields": []}]})

    # 1. Discord failure (ReadTimeout) must NOT skip Telegram delivery.
    seen_calls = []

    class DiscordTimeoutHTTP:
        def __init__(self):
            self.timeout = None
            self.timeouts = []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def post(self, url, **kwargs):
            seen_calls.append(url)
            self.timeouts.append(self.timeout)
            if "discord.invalid" in url:
                raise httpx.ReadTimeout("discord down")
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 42}})

    http1 = DiscordTimeoutHTTP()
    db1 = FakeDB({"begin_oi_watch_delivery": [row], "finish_oi_watch_delivery": [{}]})
    monkeypatch.setattr(worker.httpx, "Client", lambda **kwargs: http1)
    res1 = worker.deliver_watch(
        db1, watch(),
        webhook_url="https://discord.invalid/hook",
        telegram_bot_token="bot-tok",
        telegram_chat_id="-100123",
    )
    assert res1 == "UNKNOWN"
    assert seen_calls == ["https://discord.invalid/hook", "https://api.telegram.org/botbot-tok/sendMessage"]

    # 2. Discord gets the DB-deadline timeout first without Telegram stealing it; Telegram resets to 5.0s.
    seen_calls.clear()
    clock = [100.0]

    def fake_monotonic():
        return clock[0]

    class SlowDiscordHTTP:
        def __init__(self):
            self.timeout = None
            self.timeouts = []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def post(self, url, **kwargs):
            seen_calls.append(url)
            self.timeouts.append(getattr(self.timeout, "read", self.timeout))
            if "discord.invalid" in url:
                clock[0] += 4.2
                return httpx.Response(200, json={"id": "msg-ok"})
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 99}})

    http2 = SlowDiscordHTTP()
    db2 = FakeDB({"begin_oi_watch_delivery": [row], "finish_oi_watch_delivery": [{}]})
    monkeypatch.setattr(worker.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(worker.httpx, "Client", lambda **kwargs: http2)
    res2 = worker.deliver_watch(
        db2, watch(),
        webhook_url="https://discord.invalid/hook",
        telegram_bot_token="bot-tok",
        telegram_chat_id="-100123",
    )
    assert res2 == "SENT"
    assert seen_calls == ["https://discord.invalid/hook", "https://api.telegram.org/botbot-tok/sendMessage"]
    assert http2.timeouts == [5.0, pytest.approx(3.8)]


def test_embed_to_telegram_html_description_and_single_long_line_truncation():
    desc_out = worker._embed_to_telegram_html({
        "embeds": [{"title": "OI", "description": "Line <1> **strong**", "fields": []}],
    })
    assert desc_out == "<b>OI</b>\nLine &lt;1&gt; <b>strong</b>"

    # Single unbroken line >4000 chars with bold tags and entities must truncate cleanly <= 4000.
    raw_value = "**bold** & " + ("z" * 3985) + " **tail**"
    long_single = worker._embed_to_telegram_html({
        "embeds": [{"fields": [{"name": "", "value": raw_value}]}],
    })
    assert len(long_single) <= 4000
    assert long_single.endswith("\n...[truncated]")
    assert long_single.count("<b>") == long_single.count("</b>")

    # Dangling partial tag/entity near cut boundary is stripped cleanly.
    prefix = ("a" * 3965) + "**" + ("b" * 30) + "**"
    balanced = worker._embed_to_telegram_html({
        "embeds": [{"fields": [{"name": "", "value": prefix}]}],
    })
    assert len(balanced) <= 4000
    assert balanced.count("<b>") == balanced.count("</b>")
    assert balanced.endswith("</b>\n...[truncated]")

    entity_near_edge = ("x" * 3982) + "&" + ("y" * 40)
    ent_out = worker._embed_to_telegram_html({"content": entity_near_edge})
    assert len(ent_out) <= 4000
    assert ent_out.endswith("x\n...[truncated]")

    torn_tag_edge = ("a" * 3984) + "**bold**" + ("c" * 20)
    tag_out = worker._embed_to_telegram_html({"embeds": [{"fields": [{"name": "", "value": torn_tag_edge}]}]})
    assert len(tag_out) <= 4000
    assert tag_out == ("a" * 3984) + "\n...[truncated]"


def test_telegram_target_reads_env_only_without_config_settings(monkeypatch):
    monkeypatch.setattr(worker, "__name__", worker.__name__)
    monkeypatch.setenv("TELEGRAM_ALERTS_ENABLED", "false")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "env-tok")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "env-chat")
    assert worker._telegram_target() == ("", "")

    monkeypatch.setenv("TELEGRAM_ALERTS_ENABLED", "true")
    assert worker._telegram_target() == ("env-tok", "env-chat")

    monkeypatch.delenv("TELEGRAM_ALERTS_ENABLED", raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    assert worker._telegram_target() == ("", "")


def test_deliver_watch_caps_telegram_timeout_under_10s_reaper_and_skips_exhausted(monkeypatch, formatter):
    row = watch(delivery_payload={"embeds": [{"title": "Watch", "fields": []}]})
    clock = [200.0]

    def fake_monotonic():
        return clock[0]

    class BudgetHTTP:
        def __init__(self, discord_delay):
            self.timeout = None
            self.timeouts = []
            self.calls = []
            self.discord_delay = discord_delay

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def post(self, url, **kwargs):
            self.calls.append(url)
            self.timeouts.append(getattr(self.timeout, "read", self.timeout))
            if "discord.invalid" in url:
                clock[0] += self.discord_delay
                return httpx.Response(200, json={"id": "ok"})
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    # Discord takes 4.2s -> Telegram timeout must stay <= 3.8s (within 8.0s reaper-safe ceiling).
    http_capped = BudgetHTTP(discord_delay=4.2)
    db1 = FakeDB({"begin_oi_watch_delivery": [row], "finish_oi_watch_delivery": [{}]})
    monkeypatch.setattr(worker.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(worker.httpx, "Client", lambda **kwargs: http_capped)
    res1 = worker.deliver_watch(
        db1, watch(),
        webhook_url="https://discord.invalid/hook",
        telegram_bot_token="bot-tok",
        telegram_chat_id="-100123",
    )
    assert res1 == "SENT"
    assert http_capped.timeouts[0] == 5.0
    assert http_capped.timeouts[1] == pytest.approx(3.8)
    assert 4.2 + http_capped.timeouts[1] == pytest.approx(8.0)

    # Discord stalls >= 8.0s -> skip Telegram instead of overrunning 10s DB reaper.
    clock[0] = 300.0
    http_exhausted = BudgetHTTP(discord_delay=8.2)
    db2 = FakeDB({"begin_oi_watch_delivery": [row], "finish_oi_watch_delivery": [{}]})
    monkeypatch.setattr(worker.httpx, "Client", lambda **kwargs: http_exhausted)
    res2 = worker.deliver_watch(
        db2, watch(),
        webhook_url="https://discord.invalid/hook",
        telegram_bot_token="bot-tok",
        telegram_chat_id="-100123",
    )
    assert res2 == "SENT"
    assert http_exhausted.calls == ["https://discord.invalid/hook"]
