"""User callbacks and storage errors must not break health checks or polling."""
import asyncio
import signal
import subprocess
import sys
import textwrap

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from fastapi_watch import HealthRegistry
from fastapi_watch.models import ProbeResult, ProbeStatus
from fastapi_watch.probes.base import BaseProbe
from fastapi_watch.storage import InMemoryProbeStorage


class _Flip(BaseProbe):
    """HEALTHY on the first check, UNHEALTHY afterwards — one state change."""

    name = "flip"

    def __init__(self):
        self.calls = 0

    async def check(self):
        self.calls += 1
        status = ProbeStatus.HEALTHY if self.calls == 1 else ProbeStatus.UNHEALTHY
        return ProbeResult(name=self.name, status=status)


def _boom(*_):
    raise RuntimeError("callback bug")


async def _async_boom(*_):
    raise RuntimeError("async callback bug")


@pytest.mark.parametrize("bad_callback", [_boom, _async_boom])
def test_raising_callback_does_not_fail_ready(bad_callback, caplog):
    app = FastAPI()
    registry = HealthRegistry(app, poll_interval_ms=None)
    registry.add(_Flip())
    seen = []
    registry.on_state_change(bad_callback)
    registry.on_state_change(lambda name, old, new: seen.append((name, old, new)))
    client = TestClient(app)

    client.get("/health/ready")
    with caplog.at_level("ERROR", logger="fastapi_watch"):
        resp = client.get("/health/ready")

    assert resp.status_code == 503  # the probe's real verdict, not a 500
    assert seen == [("flip", ProbeStatus.HEALTHY, ProbeStatus.UNHEALTHY)]  # later callbacks still run
    assert any("on_state_change callback" in r.getMessage() for r in caplog.records)
    assert len(client.get("/health/alerts").json()["alerts"]) == 1


class _FailOnceStorage(InMemoryProbeStorage):
    def __init__(self):
        super().__init__()
        self.failures_left = 1

    async def set_latest(self, result):
        if self.failures_left:
            self.failures_left -= 1
            raise ConnectionError("storage down")
        await super().set_latest(result)


@pytest.mark.asyncio
async def test_poll_loop_survives_a_failing_iteration(caplog, monkeypatch):
    registry = HealthRegistry(FastAPI(), poll_interval_ms=1000)
    registry.add(_Flip())
    registry._active_connections = 1  # a stream client keeps registry-interval probes polled

    async def _fails(pairs):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(registry, "_execute_probes", _fails)
    with caplog.at_level("ERROR", logger="fastapi_watch"):
        task = asyncio.create_task(registry._poll_loop())
        await asyncio.sleep(0.05)
    try:
        assert not task.done()  # still alive after the failed iteration
        assert any("poll iteration failed" in r.getMessage() for r in caplog.records)
    finally:
        task.cancel()


@pytest.mark.asyncio
async def test_poll_loop_storage_error_is_contained_in_the_probe_run(caplog):
    registry = HealthRegistry(FastAPI(), poll_interval_ms=1000, storage=_FailOnceStorage())
    probe = _Flip()
    registry.add(probe)
    registry._active_connections = 1

    with caplog.at_level("WARNING", logger="fastapi_watch"):
        task = asyncio.create_task(registry._poll_loop())
        await asyncio.sleep(0.05)
    try:
        assert probe.calls == 1
        assert not task.done()
        assert registry._last_results["flip"].status == ProbeStatus.HEALTHY
        assert any("storage set_latest failed" in r.getMessage() for r in caplog.records)
    finally:
        task.cancel()


@pytest.mark.asyncio
async def test_on_connect_restarts_a_dead_poll_task():
    registry = HealthRegistry(FastAPI(), poll_interval_ms=1000)

    async def _died():
        return None

    dead = asyncio.create_task(_died())
    await dead
    registry._poll_task = dead
    await registry._on_connect()
    try:
        assert registry._poll_task is not dead
        assert not registry._poll_task.done()
    finally:
        registry._cancel_poll_task()
        await registry._on_disconnect()


# ---------------------------------------------------------------------------
# Early shutdown hook: signal handler defers task cancellation to the loop
# ---------------------------------------------------------------------------

def _capture_signal_handlers(monkeypatch):
    installed, chained_to = {}, []
    monkeypatch.setattr(signal, "getsignal", lambda sig: (lambda signum, frame: chained_to.append(signum)))
    monkeypatch.setattr(signal, "signal", lambda sig, handler: installed.__setitem__(sig, handler))
    return installed, chained_to


@pytest.mark.asyncio
async def test_signal_handler_defers_cancellation_to_the_loop(monkeypatch):
    class _RecordingTask:
        cancel_calls = 0

        def cancel(self):
            self.cancel_calls += 1

    installed, chained_to = _capture_signal_handlers(monkeypatch)
    registry = HealthRegistry(FastAPI())
    registry._install_early_shutdown_hook()
    stream_task = _RecordingTask()
    registry._sse_tasks.add(stream_task)

    installed[signal.SIGTERM](signal.SIGTERM, None)
    assert registry._shutting_down is True
    assert chained_to == [signal.SIGTERM]  # the previous handler still runs
    assert stream_task.cancel_calls == 0  # nothing cancelled from inside the handler

    await asyncio.sleep(0)  # let the loop run the scheduled cancellation
    assert stream_task.cancel_calls == 1


def test_signal_handler_without_a_running_loop_only_sets_the_flag(monkeypatch):
    installed, chained_to = _capture_signal_handlers(monkeypatch)
    registry = HealthRegistry(FastAPI())
    registry._install_early_shutdown_hook()  # called from sync code: no running loop

    installed[signal.SIGINT](signal.SIGINT, None)
    assert registry._shutting_down is True
    assert chained_to == [signal.SIGINT]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal semantics")
def test_signal_hook_keeps_default_sigterm_fatal():
    # With no Python handler (SIG_DFL), the hook used to swallow SIGTERM: the
    # process kept running until SIGKILL.
    script = textwrap.dedent("""
        import asyncio, os, signal
        from fastapi import FastAPI
        from fastapi_watch import HealthRegistry

        async def main():
            HealthRegistry(FastAPI()).set_started()
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.sleep(2)
            print("survived")

        asyncio.run(main())
    """)
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=30)
    assert "survived" not in proc.stdout
    assert proc.returncode == -signal.SIGTERM


# ---------------------------------------------------------------------------
# Startup probes run through the same guarded path
# ---------------------------------------------------------------------------

class _RaisingProbe(BaseProbe):
    name = "boot"

    async def check(self):
        raise RuntimeError("init failed")


class _HangingStartupProbe(BaseProbe):
    name = "boot"

    async def check(self):
        await asyncio.sleep(3600)


def test_raising_startup_probe_answers_503_not_500():
    app = FastAPI()
    HealthRegistry(app, startup_probes=[_RaisingProbe()]).set_started()
    resp = TestClient(app, raise_server_exceptions=False).get("/health/startup")
    assert resp.status_code == 503
    assert resp.json()["failing"] == ["boot"]


@pytest.mark.asyncio
async def test_hung_startup_probe_is_bounded_by_probe_timeout():
    app = FastAPI()
    HealthRegistry(app, startup_probes=[_HangingStartupProbe()], probe_timeout=0.05).set_started()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        resp = await asyncio.wait_for(client.get("/health/startup"), 2)
    assert resp.status_code == 503
    assert resp.json()["probes"][0]["error"] == "probe timed out after 0.05 s"


# ---------------------------------------------------------------------------
# Custom-interval probes poll in the background without a stream client
# ---------------------------------------------------------------------------

class _Counting(BaseProbe):
    def __init__(self, name="counted", poll_interval_ms=None):
        self.name = name
        self.poll_interval_ms = poll_interval_ms
        self.calls = 0

    async def check(self):
        self.calls += 1
        return ProbeResult(name=self.name, status=ProbeStatus.HEALTHY)


@pytest.mark.asyncio
async def test_set_started_starts_background_polling_for_custom_intervals():
    registry = HealthRegistry(FastAPI(), poll_interval_ms=None)
    probe = _Counting(poll_interval_ms=1000)
    registry.add(probe)
    registry.set_started()
    try:
        assert registry._poll_task is not None and not registry._poll_task.done()
        await asyncio.sleep(1.2)  # no stream client, no requests
        assert probe.calls >= 2
    finally:
        await registry._shutdown()


@pytest.mark.asyncio
async def test_first_request_starts_polling_when_set_started_had_no_loop():
    registry = HealthRegistry(FastAPI(), poll_interval_ms=None)
    registry.add(_Counting(poll_interval_ms=1000))
    await asyncio.to_thread(registry.set_started)  # sync context: no running loop there
    assert registry._poll_task is None
    try:
        await registry.get_report()
        assert registry._poll_task is not None and not registry._poll_task.done()
    finally:
        await registry._shutdown()


@pytest.mark.asyncio
async def test_background_loop_polls_only_custom_interval_probes_without_clients():
    registry = HealthRegistry(FastAPI(), poll_interval_ms=1000)
    custom, inherited = _Flip(), _Flip()
    custom.name, custom.poll_interval_ms = "custom", 5000
    inherited.name = "inherited"
    registry.add(custom).add(inherited)
    task = asyncio.create_task(registry._poll_loop())
    try:
        await asyncio.sleep(0.05)
        # Registry-interval probes poll only while a stream client is connected.
        assert (custom.calls, inherited.calls) == (1, 0)
        registry._active_connections = 1
        registry._probe_last_run.clear()
        await asyncio.sleep(1.1)
        assert inherited.calls >= 1
    finally:
        task.cancel()


@pytest.mark.asyncio
async def test_no_background_polling_without_custom_intervals():
    registry = HealthRegistry(FastAPI(), poll_interval_ms=60_000)
    registry.add(_Counting())
    registry.set_started()
    await registry.get_report()
    assert registry._poll_task is None


@pytest.mark.asyncio
async def test_background_polling_not_restarted_after_shutdown():
    registry = HealthRegistry(FastAPI(), poll_interval_ms=None)
    registry.add(_Counting(poll_interval_ms=1000))
    await registry._shutdown()
    registry.set_started()
    assert registry._poll_task is None


# ---------------------------------------------------------------------------
# poll_when_idle: registry-interval probes poll without a stream client too
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_poll_when_idle_polls_registry_interval_probes_without_clients():
    registry = HealthRegistry(FastAPI(), poll_interval_ms=1000, poll_when_idle=True)
    probe = _Counting()  # no interval of its own
    registry.add(probe)
    registry.set_started()
    try:
        assert registry._poll_task is not None and not registry._poll_task.done()
        await asyncio.sleep(1.2)  # no stream client, no requests
        assert probe.calls >= 2
    finally:
        await registry._shutdown()


@pytest.mark.asyncio
async def test_poll_when_idle_has_no_effect_in_single_fetch_mode():
    registry = HealthRegistry(FastAPI(), poll_interval_ms=None, poll_when_idle=True)
    registry.add(_Counting())
    registry.set_started()
    await registry.get_report()
    assert registry._poll_task is None


@pytest.mark.asyncio
async def test_poll_when_idle_keeps_polling_after_the_last_client_leaves():
    registry = HealthRegistry(FastAPI(), poll_interval_ms=1000, poll_when_idle=True)
    registry.add(_Counting())
    try:
        await registry._on_connect()
        task = registry._poll_task
        await registry._on_disconnect()
        assert registry._poll_task is task and not task.done()
    finally:
        await registry._shutdown()


@pytest.mark.asyncio
async def test_poll_when_idle_follows_set_poll_interval():
    registry = HealthRegistry(FastAPI(), poll_interval_ms=None, poll_when_idle=True)
    registry.add(_Counting())
    registry.set_started()
    assert registry._poll_task is None
    try:
        registry.set_poll_interval(1000)
        assert registry._poll_task is not None and not registry._poll_task.done()
        registry.set_poll_interval(None)
        assert registry._poll_task is None
    finally:
        await registry._shutdown()


@pytest.mark.asyncio
async def test_without_poll_when_idle_polling_stops_with_the_last_client():
    registry = HealthRegistry(FastAPI(), poll_interval_ms=1000)
    registry.add(_Counting())
    await registry._on_connect()
    await registry._on_disconnect()
    assert registry._poll_task is None


# ---------------------------------------------------------------------------
# A probe failing on its first check alerts
# ---------------------------------------------------------------------------

class _Fixed(BaseProbe):
    def __init__(self, status: ProbeStatus):
        self.name = "fixed"
        self.status = status

    async def check(self):
        return ProbeResult(name=self.name, status=self.status)


class _RecordingAlerter:
    def __init__(self):
        self.alerts = []

    async def notify(self, alert):
        self.alerts.append(alert)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [ProbeStatus.UNHEALTHY, ProbeStatus.DEGRADED])
async def test_first_non_healthy_result_alerts(status):
    alerter = _RecordingAlerter()
    registry = HealthRegistry(FastAPI(), poll_interval_ms=None, alerters=[alerter])
    registry.add(_Fixed(status))
    events = []
    registry.on_state_change(lambda *event: events.append(event))

    await registry.run_all()
    await asyncio.sleep(0.05)  # let the alert worker drain
    assert events == [("fixed", ProbeStatus.HEALTHY, status)]
    assert [(a.old_status, a.new_status) for a in alerter.alerts] == [(ProbeStatus.HEALTHY, status)]
    assert len(await registry._storage.get_alerts()) == 1
    await registry._shutdown()


@pytest.mark.asyncio
async def test_first_healthy_result_is_silent():
    registry = HealthRegistry(FastAPI(), poll_interval_ms=None)
    registry.add(_Fixed(ProbeStatus.HEALTHY))
    events = []
    registry.on_state_change(lambda *event: events.append(event))
    await registry.run_all()
    assert events == []
    assert await registry._storage.get_alerts() == []


@pytest.mark.asyncio
async def test_first_failure_during_maintenance_is_recorded_but_not_sent():
    alerter = _RecordingAlerter()
    registry = HealthRegistry(FastAPI(), poll_interval_ms=None, alerters=[alerter])
    registry.add(_Fixed(ProbeStatus.UNHEALTHY))
    registry.set_maintenance()
    await registry.run_all()
    await asyncio.sleep(0.05)
    assert alerter.alerts == []
    assert len(await registry._storage.get_alerts()) == 1
    await registry._shutdown()


# ---------------------------------------------------------------------------
# Failure messages name the exception type, never its text
# ---------------------------------------------------------------------------

class _LeakyProbe(BaseProbe):
    name = "leaky"

    async def check(self):
        raise ValueError("password=hunter2 at db.internal")


@pytest.mark.asyncio
async def test_unhandled_probe_error_reports_type_not_message(caplog):
    registry = HealthRegistry(FastAPI(), poll_interval_ms=None)
    registry.add(_LeakyProbe())
    with caplog.at_level("DEBUG", logger="fastapi_watch"):
        [result] = await registry.run_all()
    assert result.error == "probe check failed: ValueError"
    assert "hunter2" not in result.error
    assert any(r.exc_info and "hunter2" in str(r.exc_info[1]) for r in caplog.records)  # detail kept in the log


@pytest.mark.asyncio
async def test_tcp_probe_names_the_failure():
    from fastapi_watch.probes import TCPProbe

    result = await TCPProbe("127.0.0.1", 1, timeout=2).check()  # nothing listens on port 1
    assert result.status == ProbeStatus.UNHEALTHY
    assert result.error.startswith("probe check failed: ")
    assert result.error != "probe check failed: "


# ---------------------------------------------------------------------------
# ThresholdProbe reports broken thresholds and keeps the inner probe's metadata
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_raising_threshold_is_reported_not_hidden(caplog):
    from fastapi_watch.probes import NoOpProbe, ThresholdProbe

    probe = ThresholdProbe(
        NoOpProbe(name="inner"),
        fail_if=lambda d: d["missing_key"] > 1,  # typo'd key
        warn_if=lambda d: True,
    )
    with caplog.at_level("WARNING", logger="fastapi_watch"):
        result = await probe.check()
    assert result.status == ProbeStatus.DEGRADED  # warn_if still evaluated
    assert result.details["threshold_errors"] == {"fail_if": "KeyError"}
    assert any("threshold" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_threshold_without_errors_adds_no_detail():
    from fastapi_watch.probes import NoOpProbe, ThresholdProbe

    result = await ThresholdProbe(NoOpProbe(name="inner"), fail_if=lambda d: False).check()
    assert result.status == ProbeStatus.HEALTHY
    assert "threshold_errors" not in (result.details or {})


def test_threshold_probe_carries_inner_metadata():
    from fastapi_watch import PassiveProbe
    from fastapi_watch.probes import ThresholdProbe

    inner = PassiveProbe("cache", description="session cache", tags=["redis"])
    wrapped = ThresholdProbe(inner, warn_if=lambda d: False)
    assert (wrapped.description, wrapped.tags) == ("session cache", ["redis"])
    assert wrapped.circuit_breaker_enabled is False  # passive inner keeps the breaker off


@pytest.mark.parametrize("returned", [None, {"status": "healthy"}])
def test_probe_returning_a_non_result_is_unhealthy_not_a_500(returned):
    class _Bad(BaseProbe):
        name = "bad"

        async def check(self):
            return returned

    class _Good(BaseProbe):
        name = "good"

        async def check(self):
            return ProbeResult(name="good", status=ProbeStatus.HEALTHY)

    app = FastAPI()
    HealthRegistry(app, poll_interval_ms=None).add(_Bad()).add(_Good())
    resp = TestClient(app, raise_server_exceptions=False).get("/health/status")
    assert resp.status_code == 207
    probes = {p["name"]: p for p in resp.json()["probes"]}
    assert probes["bad"]["status"] == "unhealthy" and "TypeError" in probes["bad"]["error"]
    assert probes["good"]["status"] == "healthy"
