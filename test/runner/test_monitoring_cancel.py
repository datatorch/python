"""
One monitoring loop per connection (0.8.5).

Before Python 3.12, `asyncio.wait_for` drops a cancel that arrives in the
same event-loop tick as the awaited call's own result or error. A websocket
dying under a metric report in flight produces that tick: the report fails
and the daemon cancels its per-connection tasks. The monitoring loop took
the failure for an ordinary failed report and kept running beside the next
connection's loop; the prod runner had 19 of them on 2026-11-27, fifteen
days after its last restart.

These tests fail on Python 3.10 and 3.11 with `asyncio.wait_for` and pass
on every version with `wait_within` and the monitor's stop flag.

No network: a fake API stands in for the session.
"""

import asyncio

import pytest

import datatorch.runner.daemon as daemon_module
from datatorch.runner.daemon import RunnerDaemon, tasks
from datatorch.runner.monitoring import AgentSystemStats
from datatorch.utils.aio import wait_within


class FakeApi:
    """Holds each metric report in flight until the test settles it."""

    def __init__(self):
        self.in_flight = None
        self.reports = 0
        self.forced_reconnects = 0

    async def initial_metrics(self, metrics):
        return {}

    async def report_local_actions(self, actions):
        return {}

    async def metrics(self, stats):
        self.reports += 1
        self.in_flight = asyncio.get_running_loop().create_future()
        try:
            return await self.in_flight
        finally:
            self.in_flight = None

    async def force_reconnect(self):
        self.forced_reconnects += 1

    def attach(self, session):
        pass

    def detach(self):
        pass


class FakeAgent:
    def __init__(self):
        self.api = FakeApi()


@pytest.fixture(autouse=True)
def clean_tasks():
    tasks.clear()
    yield
    tasks.clear()


async def _until(predicate, timeout=5):
    async def wait():
        while not predicate():
            await asyncio.sleep(0.005)

    await asyncio.wait_for(wait(), timeout)


def _run(coro):
    asyncio.run(asyncio.wait_for(coro, timeout=10))


# -- wait_within ------------------------------------------------------------


def test_wait_within_returns_the_result_and_raises_the_error():
    async def inner():
        async def ok():
            return 7

        async def bad():
            raise ValueError("refused")

        assert await wait_within(ok(), 1) == 7
        assert await wait_within(ok(), None) == 7
        with pytest.raises(ValueError):
            await wait_within(bad(), 1)

    _run(inner())


def test_wait_within_times_out_and_stops_the_call():
    async def inner():
        state = {"cancelled": False}

        async def slow():
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                state["cancelled"] = True
                raise

        with pytest.raises(asyncio.TimeoutError):
            await wait_within(slow(), 0.01)
        assert state["cancelled"]

    _run(inner())


@pytest.mark.parametrize("outcome", ["error", "result"])
def test_wait_within_keeps_a_cancel_that_lands_with_the_outcome(outcome):
    """The tick `asyncio.wait_for` loses before Python 3.12."""

    async def inner():
        loop = asyncio.get_running_loop()
        call = loop.create_future()
        seen = {}

        async def caller():
            try:
                seen["value"] = await wait_within(call, 30)
            except asyncio.CancelledError:
                seen["cancelled"] = True
                raise
            except Exception as e:
                seen["error"] = e

        task = loop.create_task(caller())
        await asyncio.sleep(0.01)  # the caller is waiting on the call

        if outcome == "error":
            call.set_exception(ConnectionError("keepalive ping timeout"))
        else:
            call.set_result("late answer")
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task
        assert seen == {"cancelled": True}

    _run(inner())


def test_wait_within_passes_a_cancel_through_to_the_call():
    async def inner():
        state = {"cancelled": False}

        async def slow():
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                state["cancelled"] = True
                raise

        task = asyncio.get_running_loop().create_task(wait_within(slow(), 30))
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert state["cancelled"]

    _run(inner())


# -- the monitoring loop ----------------------------------------------------


def test_monitor_exits_when_cancelled_as_its_report_in_flight_fails():
    async def inner():
        agent = FakeAgent()
        stats = AgentSystemStats(agent, sample_rate=0.01)
        task = asyncio.get_running_loop().create_task(stats.start())
        await _until(lambda: agent.api.in_flight is not None)

        # The socket drops: the report in flight fails, and in the same
        # tick the daemon cancels the monitoring task.
        agent.api.in_flight.set_exception(
            ConnectionError("sent 1011 keepalive ping timeout")
        )
        task.cancel()

        await asyncio.wait_for(task, timeout=2)
        assert agent.api.reports == 1
        assert stats.report_failures == 0

    _run(inner())


def test_stopped_monitor_ends_without_a_cancel():
    """The flag alone ends the loop, whatever happened to the cancel."""

    async def inner():
        agent = FakeAgent()
        stats = AgentSystemStats(agent, sample_rate=0.01)
        task = asyncio.get_running_loop().create_task(stats.start())
        await _until(lambda: agent.api.in_flight is not None)

        stats.stop()
        agent.api.in_flight.set_exception(ConnectionError("gone"))

        await asyncio.wait_for(task, timeout=2)
        assert agent.api.reports == 1
        # A report that failed after the connection ended is not counted
        # against the next connection.
        assert stats.report_failures == 0
        assert agent.api.forced_reconnects == 0

    _run(inner())


def test_three_failed_reports_still_force_a_reconnect():
    async def inner():
        agent = FakeAgent()
        stats = AgentSystemStats(agent, sample_rate=0.01)
        task = asyncio.get_running_loop().create_task(stats.start())

        for expected in (1, 2, 3):
            await _until(
                lambda: agent.api.reports == expected
                and agent.api.in_flight is not None
            )
            agent.api.in_flight.set_exception(ConnectionError("half-open"))
        await _until(lambda: agent.api.forced_reconnects == 1)

        task.cancel()
        await asyncio.wait_for(task, timeout=2)

    _run(inner())


def test_disconnect_leaves_no_monitoring_loop_behind(monkeypatch):
    """Ten connections that each die under a report in flight: one loop."""

    def fast_stats(agent):
        return AgentSystemStats(agent, sample_rate=0.01)

    monkeypatch.setattr(daemon_module, "AgentSystemStats", fast_stats)

    async def inner():
        api = FakeApi()
        daemon = RunnerDaemon(api)
        monitors = []

        for _ in range(10):
            daemon._start_services()
            monitors.append(daemon.system_stats)
            await _until(lambda: api.in_flight is not None)
            api.in_flight.set_exception(ConnectionError("keepalive ping timeout"))
            daemon.disconnect()
            await asyncio.sleep(0.03)

        assert all(monitor.stopped for monitor in monitors)
        assert tasks == []
        # One report per connection, none from a loop that outlived its own.
        assert api.reports == 10

    _run(inner())
