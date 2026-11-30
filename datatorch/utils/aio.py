import asyncio
from typing import Awaitable, Optional, TypeVar

T = TypeVar("T")


def _consume(task: "asyncio.Future") -> None:
    """Marks a discarded call's error as seen, so asyncio does not log
    "Task exception was never retrieved" for it."""
    if not task.cancelled():
        task.exception()


async def _stop(task: "asyncio.Future") -> None:
    """Cancels `task` and waits until it has really finished. A cancel of
    the caller that lands during the wait passes through."""
    task.add_done_callback(_consume)
    if task.done():
        return
    waiter = asyncio.get_running_loop().create_future()

    def release(_):
        if not waiter.done():
            waiter.set_result(None)

    task.add_done_callback(release)
    task.cancel()
    try:
        await waiter
    finally:
        task.remove_done_callback(release)


async def wait_within(awaitable: Awaitable[T], timeout: Optional[float]) -> T:
    """Awaits `awaitable` for at most `timeout` seconds (None: no limit).

    Raises `asyncio.TimeoutError` when the time runs out, after cancelling
    the call and waiting for it to finish.

    Use it instead of `asyncio.wait_for` wherever the caller may be
    cancelled. Before Python 3.12, `wait_for` drops a cancel that arrives in
    the same event-loop tick as the call's own result or error: the caller
    gets that result or error and never learns it was cancelled. A websocket
    dying under a call in flight produces exactly that tick (the call fails,
    and the daemon cancels its per-connection tasks), which left one extra
    monitoring loop behind per such drop: the prod runner was sending 19
    metric reports a minute on 2026-11-27. Here a cancel of the caller is
    always re-raised, whatever the call did.
    """
    task = asyncio.ensure_future(awaitable)
    try:
        await asyncio.wait({task}, timeout=timeout)
    except asyncio.CancelledError:
        await _stop(task)
        raise
    if not task.done():
        await _stop(task)
        if task.cancelled():
            raise asyncio.TimeoutError()
    return task.result()
