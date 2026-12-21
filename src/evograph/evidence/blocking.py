import asyncio
from collections.abc import Callable
from threading import Event
from typing import TypeVar

T = TypeVar("T")


class _OperationCancelled(Exception):
    pass


def check_cancelled(stop: Event | None) -> None:
    if stop is not None and stop.is_set():
        raise _OperationCancelled("evidence operation was cancelled")


async def run_blocking(operation: Callable[[Event], T]) -> T:
    stop = Event()
    worker = asyncio.create_task(asyncio.to_thread(operation, stop))
    cancelled = None
    while not worker.done():
        try:
            await asyncio.shield(worker)
        except asyncio.CancelledError as error:
            if cancelled is None:
                cancelled = error
            stop.set()
        except BaseException:
            break
    if cancelled is not None:
        try:
            worker.result()
        except _OperationCancelled:
            pass
        except BaseException as error:
            raise cancelled from error
        raise cancelled
    return worker.result()
