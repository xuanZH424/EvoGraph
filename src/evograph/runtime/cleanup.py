import asyncio
from collections.abc import Awaitable


_overdue: set[asyncio.Future[None]] = set()


def _observe_overdue(task):
    _overdue.discard(task)
    if not task.cancelled():
        task.exception()


async def complete_cleanup(
    operation: Awaitable[None], *, timeout_sec: float = 40
) -> None:
    pending = asyncio.ensure_future(operation)
    deadline = asyncio.create_task(asyncio.wait({pending}, timeout=timeout_sec))
    cancelled = None
    while not deadline.done():
        try:
            await asyncio.shield(deadline)
        except asyncio.CancelledError as error:
            if cancelled is None:
                cancelled = error
    done, _ = deadline.result()
    if not done:
        _overdue.add(pending)
        pending.add_done_callback(_observe_overdue)
        pending.cancel()
        error = TimeoutError("cleanup deadline expired; completion is unconfirmed")
        if cancelled is not None:
            raise cancelled from error
        raise error
    try:
        pending.result()
    except BaseException as error:
        if cancelled is not None:
            raise cancelled from error
        raise
    if cancelled is not None:
        raise cancelled


async def preserve_primary_cleanup(
    operation: Awaitable[None], *, timeout_sec: float = 40
) -> None:
    import sys

    primary = sys.exception()
    try:
        await complete_cleanup(operation, timeout_sec=timeout_sec)
    except BaseException as secondary:
        if primary is None:
            raise
        if isinstance(secondary, asyncio.CancelledError) and not isinstance(
            primary, asyncio.CancelledError
        ):
            raise secondary from primary
        observed = set()
        detail = secondary
        while detail is not None and id(detail) not in observed:
            observed.add(id(detail))
            primary.add_note(f"Cleanup failed: {type(detail).__name__}")
            detail = detail.__cause__
        raise primary from secondary


async def finish_owned_resource(environment, archive) -> None:
    from evograph.knowledge.io import atomic_write, canonical_bytes

    async def finish():
        await environment.stop(delete=True)
        atomic_write(
            archive / "environment-stopped.json", canonical_bytes({"stopped": True})
        )

    await preserve_primary_cleanup(finish(), timeout_sec=180)
