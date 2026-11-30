import psutil
import logging
import platform
import asyncio
import hashlib
import json

from psutil._common import scpufreq
from datetime import datetime, timezone
from datatorch.utils.package import get_version
from datatorch.utils.aio import wait_within
from datatorch.runner.directory import runner_directory
from collections import namedtuple

logger = logging.getLogger(__name__)


def print_stats(metrics):
    cpuUsage = metrics.get("cpuUsage")
    memUsage = metrics.get("memoryUsage")
    diskUsage = metrics.get("diskUsage")
    logger.debug(
        f"System stats: CPU: {cpuUsage}, Memory: {memUsage}, Disk: {diskUsage}"
    )


class AgentSystemStats(object):
    @staticmethod
    def initial_stats():
        """Returns stats that do not change over time."""
        # initialize averaging
        psutil.cpu_percent()

        # For M1 macs psutil doesnt work to get freq
        try:
            cpu_freq: scpufreq = psutil.cpu_freq()
        except:
            logger.info("CPU Freq could not be obtained and will be logged as 0.")
            cpu_freq = scpufreq(0, 0, 0)

        mem = psutil.virtual_memory()

        return {
            "version": get_version(),
            "os": platform.system(),
            "osRelease": platform.release(),
            "osVersion": platform.version(),
            "pythonVersion": platform.python_version(),
            "totalMemory": round(mem.total / 1024),
            "cpuName": platform.processor(),
            "cpuFreqMin": cpu_freq.min,
            "cpuFreqMax": cpu_freq.max,
            "cpuCoresPhysical": psutil.cpu_count(logical=False),
            "cpuCoresLogical": psutil.cpu_count(logical=True),
        }

    @staticmethod
    def stats():
        mem = psutil.virtual_memory()
        la_1, la_5, la_15 = psutil.getloadavg()

        stats = {
            "sampledAt": datetime.now(timezone.utc).isoformat()[:-9] + "Z",
            "avgLoad1": la_1,
            "avgLoad5": la_5,
            "avgLoad15": la_15,
            "cpuUsage": psutil.cpu_percent(),
            "memoryUsage": mem.percent,
            "diskUsage": psutil.disk_usage("/").percent,
        }
        print_stats(stats)
        return stats

    # Consecutive failed reports before the connection is considered dead.
    # The steps subscription can sit silently on a half-open socket (e.g.
    # after sleep); the report failing is the signal that reaches us.
    MAX_REPORT_FAILURES = 3
    REPORT_TIMEOUT = 30

    def __init__(self, agent, sample_rate=60):
        self.agent = agent
        self.sample_rate = sample_rate
        self.sample = 0
        self.report_failures = 0
        self.local_actions_digest = None
        self.stopped = False

    def stop(self) -> None:
        """This monitor's connection is over: its loop ends at the next
        check and sends nothing more.

        The daemon also cancels the task; the flag is what ends the loop
        when that cancel does not come through. One monitor serves one
        connection, so a monitor that outlives its connection reports
        beside the next one's: before 0.8.5 a websocket that dropped under
        a metric report in flight left the old loop running (see
        `datatorch.utils.aio.wait_within`), and each such drop added one."""
        self.stopped = True

    async def start(self):
        try:
            logger.info("Sending initial system metrics.")
            logger.info(self.initial_stats())
            await self.agent.api.initial_metrics(self.initial_stats())
            await self._report_local_actions()

            logger.info("Starting system monitoring task.")
            await self._task_monitoring()
            logger.info("Exiting system monitoring task.")
        except asyncio.CancelledError:
            logger.info("Exiting system monitoring task.")

    async def _task_monitoring(self):
        logger.debug(f"Sampling system stats every {self.sample_rate} seconds.")
        psutil.cpu_percent()

        while not self.stopped:
            self.sample += 1
            stats = self.stats()
            if self.sample != 1:
                await self._report(stats)
                if self.stopped:
                    break
                # A folder dropped into actions/local shows up in the
                # editor within a minute, no restart needed.
                await self._report_local_actions()
            await asyncio.sleep(self.sample_rate)

    async def _report_local_actions(self):
        """Sends the actions/local folders when they changed since last sent.
        A failure is logged and retried on the next sample; it never counts
        toward the reconnect threshold (the metric report does that)."""
        try:
            actions = runner_directory.local_actions()
        except Exception as ex:  # a broken folder must not stop the runner
            logger.warning(f"Could not read local actions: {ex}")
            return
        digest = hashlib.sha256(
            json.dumps(actions, sort_keys=True).encode("utf-8")
        ).hexdigest()
        if digest == self.local_actions_digest:
            return
        try:
            await wait_within(
                self.agent.api.report_local_actions(actions),
                timeout=self.REPORT_TIMEOUT,
            )
            self.local_actions_digest = digest
            logger.info(
                f"Reported {len(actions)} local action(s) from {runner_directory.local_actions_dir}."
            )
        except Exception as ex:
            logger.warning(f"Could not report local actions: {ex}")

    async def _report(self, stats):
        """Sends one metric report; repeated failures force a reconnect."""
        try:
            await wait_within(
                self.agent.api.metrics(stats), timeout=self.REPORT_TIMEOUT
            )
            self.report_failures = 0
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if self.stopped:
                # The connection this monitor served is already gone; its
                # last report failing says nothing about the next one.
                return
            self.report_failures += 1
            logger.warning(
                f"Metric report failed ({self.report_failures}/{self.MAX_REPORT_FAILURES}): {e}"
            )
            if self.report_failures >= self.MAX_REPORT_FAILURES:
                logger.error("Connection looks dead; forcing a reconnect.")
                self.report_failures = 0
                await self.agent.api.force_reconnect()
