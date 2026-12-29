"""Small asyncio helpers shared by the session, the apps and the services."""

from __future__ import annotations

import asyncio
from typing import Any


def cancelling() -> bool:
    """True when the current task has a cancellation request pending
    (``Task.cancelling()`` on Python 3.11+); False outside a task."""
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


async def join(task: "asyncio.Future[Any]") -> None:
    """Wait for ``task`` to finish, ignoring how it finished.

    Awaiting another task forwards a cancellation of the caller into it and
    a plain ``suppress(CancelledError)`` around the await would then swallow
    the caller's own cancellation, so the caller keeps running as if nothing
    had happened. This helper swallows the joined task's failure or
    cancellation but re-raises when the *caller* was cancelled.
    """
    try:
        await task
    except (asyncio.CancelledError, Exception):
        if cancelling():
            raise


__all__ = ["cancelling", "join"]
