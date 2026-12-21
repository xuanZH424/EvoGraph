import asyncio
from types import SimpleNamespace

import pytest

from evograph.integrations.harbor.learning_job import LearningQueue
from harbor.trial.queue import TrialQueue

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("capacity", [1, 3, 10])
@pytest.mark.parametrize("learning", [False, True])
async def test_complete_lifetime_bounds_admission_and_cancel_returns_capacity(
    capacity, learning
):
    queue = (
        LearningQueue(SimpleNamespace(config=SimpleNamespace(concurrency=capacity)))
        if learning
        else TrialQueue(capacity)
    )
    gates = [asyncio.Event() for _ in range(capacity + 1)]
    entered, active, cleaned = [], set(), []

    async def execute(index):
        entered.append(index)
        active.add(index)
        assert len(active) <= capacity
        try:
            await gates[index].wait()
        finally:
            active.remove(index)
            cleaned.append(index)
        return index

    queue._execute_trial_with_retries = execute
    tasks = [asyncio.create_task(queue.submit(i)) for i in range(capacity + 1)]
    for _ in range(3):
        await asyncio.sleep(0)
    assert entered == list(range(capacity))
    tasks[0].cancel()
    with pytest.raises(asyncio.CancelledError):
        await tasks[0]
    for _ in range(3):
        await asyncio.sleep(0)
    assert entered == list(range(capacity + 1))
    assert cleaned == [0]
    for gate in gates:
        gate.set()
    assert await asyncio.gather(*tasks[1:]) == list(range(1, capacity + 1))
    assert not active
    assert sorted(cleaned) == list(range(capacity + 1))
