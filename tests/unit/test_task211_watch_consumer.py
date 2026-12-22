"""Public worker contracts with isolated RPC/HTTP/inference substitutes."""
from copy import deepcopy
from datetime import datetime
from dataclasses import replace
from types import SimpleNamespace
from threading import Barrier, Event, Lock, current_thread
import pytest
import httpx

from system_one import watch_consumer as worker


RUN_ID = "bf7b7c18-c9f3-4f11-9d73-dde0619975e1"


@pytest.fixture(autouse=True)
def launcher_run(monkeypatch):
    class SessionClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 14, 10, tzinfo=worker.IST).astimezone(tz)

    monkeypatch.setattr(worker, "datetime", SessionClock)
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

    monkeypatch.setattr(worker, "WATCH_IDLE_POLL_SEC", 0.05)
    monkeypatch.setattr(worker, "WATCH_OFF_HOURS_POLL_SEC", 0.05)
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


def test_watch_loop_uses_adaptive_active_idle_and_off_hours_delays(monkeypatch):
    from datetime import datetime

    # 1. Market-hours check excludes weekends and off-hours
    assert worker._is_watch_market_hours(datetime(2026, 12, 14, 10, 0, tzinfo=worker.IST)) is True   # Monday 10:00 IST
    assert worker._is_watch_market_hours(datetime(2026, 12, 13, 10, 0, tzinfo=worker.IST)) is False  # Sunday 10:00 IST
    assert worker._is_watch_market_hours(datetime(2026, 12, 14, 20, 0, tzinfo=worker.IST)) is False  # Monday 20:00 IST

    # 2. Empty poll uses market-hours idle (5s) vs off-hours (60s), active poll stays 0.5s
    recorded = []
    polls = [[watch()], [], []]
    stop = Event()

    class TimedDB(FakeDB):
        def rpc(self, name, params=None):
            if name == "restart_oi_watches":
                return SimpleNamespace(execute=lambda: SimpleNamespace(data=[]))
            rows = polls.pop(0) if polls else []
            return SimpleNamespace(execute=lambda: SimpleNamespace(data=rows))

    def fake_wait(delay):
        recorded.append(delay)
        if not polls:
            stop.set()
        return stop.is_set()

    monkeypatch.setattr(stop, "wait", fake_wait)
    monkeypatch.setattr(worker, "process_watch_inference", lambda *a: "COMPLETED")
    monkeypatch.setattr(worker, "_is_watch_market_hours", lambda now=None: len(recorded) < 2)
    worker._watch_loop(stop, TimedDB, inference=True, producer_run_id=RUN_ID, producer_started_at="2026-10-09T03:45:00+00:00")
    assert recorded == [worker.WATCH_ACTIVE_POLL_SEC, worker.WATCH_IDLE_POLL_SEC, worker.WATCH_OFF_HOURS_POLL_SEC]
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
    monkeypatch.setattr(worker, "WATCH_IDLE_POLL_SEC", 0.05)
    monkeypatch.setattr(worker, "WATCH_OFF_HOURS_POLL_SEC", 0.05)
    monkeypatch.setattr(worker,"process_watch_inference",lambda *a:pytest.fail("inference"))
    monkeypatch.setattr(worker,"deliver_watch",lambda *a:pytest.fail("delivery"))
    threads=worker.start_watch_workers(stop,StoppingDB)
    for thread in threads: thread.join(timeout=3)
    assert all(not thread.is_alive() for thread in threads)


def test_watch_loop_uses_adaptive_active_idle_and_off_hours_delays(monkeypatch):
    from datetime import datetime

    # 1. Market-hours check excludes weekends and off-hours
    assert worker._is_watch_market_hours(datetime(2026, 12, 14, 10, 0, tzinfo=worker.IST)) is True   # Monday 10:00 IST
    assert worker._is_watch_market_hours(datetime(2026, 12, 13, 10, 0, tzinfo=worker.IST)) is False  # Sunday 10:00 IST
    assert worker._is_watch_market_hours(datetime(2026, 12, 14, 20, 0, tzinfo=worker.IST)) is False  # Monday 20:00 IST

    # 2. Empty poll uses market-hours idle (5s) vs off-hours (60s), active poll stays 0.5s
    recorded = []
    polls = [[watch()], [], []]
    stop = Event()

    class TimedDB(FakeDB):
        def rpc(self, name, params=None):
            if name == "restart_oi_watches":
                return SimpleNamespace(execute=lambda: SimpleNamespace(data=[]))
            rows = polls.pop(0) if polls else []
            return SimpleNamespace(execute=lambda: SimpleNamespace(data=rows))

    def fake_wait(delay):
        recorded.append(delay)
        if not polls:
            stop.set()
        return stop.is_set()

    monkeypatch.setattr(stop, "wait", fake_wait)
    monkeypatch.setattr(worker, "process_watch_inference", lambda *a: "COMPLETED")
    monkeypatch.setattr(worker, "_is_watch_market_hours", lambda now=None: len(recorded) < 2)
    worker._watch_loop(stop, TimedDB, inference=True, producer_run_id=RUN_ID, producer_started_at="2026-10-09T03:45:00+00:00")
    assert recorded == [worker.WATCH_ACTIVE_POLL_SEC, worker.WATCH_IDLE_POLL_SEC, worker.WATCH_OFF_HOURS_POLL_SEC]


def test_inference_pause_matches_daily_sql_window():
    def pause(hour, minute, second=0):
        return worker._inference_pause(datetime(2026, 12, 13, hour, minute, second, tzinfo=worker.IST))

    assert pause(9, 14, 59) == 1
    assert pause(9, 15) == pause(15, 29, 59) == 0
    assert pause(15, 30) == 17.75 * 3600


@pytest.mark.parametrize("inference", [True, False])
def test_preopen_recovery_delivery_and_inference_wake(monkeypatch, inference):
    times = iter([1.0, 0.0])
    monkeypatch.setattr(worker, "_inference_pause", lambda now: next(times))
    stop = Event()
    db = FakeDB()
    waits = []

    def wait(delay):
        waits.append(delay)
        if len(waits) == 2:
            stop.set()

    monkeypatch.setattr(stop, "wait", wait)
    worker._watch_loop(stop, lambda: db, inference=inference, producer_run_id=RUN_ID,
                       producer_started_at="2026-10-09T03:45:00+00:00")
    polls = ["poll_oi_watch_inference"] if inference else ["poll_oi_watch_delivery"] * 2
    assert [name for name, _ in db.calls] == ["restart_oi_watches", *polls]
    if inference:
        assert waits[0] == min(worker.WATCH_IDLE_POLL_SEC, 1.0)
