import asyncio
from types import SimpleNamespace

import pytest

from evograph.application import learning
from evograph.application.learning import LearningCoordinator
from evograph.knowledge.workspace import prepare_workspace
from evograph.runtime.consolidation import InterruptedLearningError
from tests.unit.evograph.job_support import configuration
from tests.unit.evograph.knowledge_support import experiences, package

pytestmark = pytest.mark.unit


async def proposed_edits(tmp_path, count):
    coordinator = LearningCoordinator(configuration(tmp_path, count=count))
    await coordinator.initialize()
    proposals = []
    for index in range(count):
        coordinator.state["issues"][index].update(status="running", attempt=1)
        operation = coordinator.operation(index)
        run = coordinator.run_config(index, 1)
        evidence = experiences().model_copy(update={"rollout_id": operation.rollout_id})
        workspace = prepare_workspace(
            coordinator.input_snapshot(index),
            repo_id="owner/repo",
            selected_node_ids=(),
            destination=run.output_dir / "editing/workspace",
            workspace_id=f"workspace-{index}",
            maintenance_round_id=operation.maintenance_round_id,
            experiences=evidence,
        )
        package(workspace.root / "output" / f"new-{index}")
        proposals.append(
            SimpleNamespace(
                index=index,
                operation=operation,
                workspace=workspace,
                config=run,
                root=run.output_dir,
                experience_batch=evidence,
                session=SimpleNamespace(rollout_id=operation.rollout_id),
                invocations=SimpleNamespace(invoked_node_ids=()),
                retry_policy=None,
                journal=SimpleNamespace(prefix=""),
            )
        )
    coordinator.save()
    return coordinator, proposals


async def test_editing_remains_live_while_ready_proposals_wait_for_one_publication_lock(
    tmp_path, monkeypatch
):
    coordinator, proposals = await proposed_edits(tmp_path, 3)
    entered_editor = [asyncio.Event() for _ in proposals]
    allow_proposal = [asyncio.Event() for _ in proposals]
    requested_publish = [asyncio.Event() for _ in proposals]
    first_inside = asyncio.Event()
    release_first = asyncio.Event()
    published = []
    real_publish = learning.publish_proposal

    async def edit(hooks, trial):
        entered_editor[hooks.index].set()
        await allow_proposal[hooks.index].wait()
        requested_publish[hooks.index].set()
        await hooks.publish_workspace(hooks.operation, hooks.workspace)

    async def publish(hooks, trial, operation, workspace, **kwargs):
        assert kwargs["publication_lock"] is coordinator.maintenance_lock
        assert coordinator.maintenance_lock.locked()
        if hooks.index == 2:
            first_inside.set()
            await release_first.wait()
        result = await real_publish(hooks, trial, operation, workspace, **kwargs)
        published.append(hooks.index)
        return result

    monkeypatch.setattr(learning, "edit_skills", edit)
    monkeypatch.setattr(learning, "publish_proposal", publish)
    tasks = [
        asyncio.create_task(coordinator.maintain(index, hooks, None))
        for index, hooks in enumerate(proposals)
    ]
    try:
        await asyncio.wait_for(
            asyncio.gather(*(event.wait() for event in entered_editor)), 5
        )
        allow_proposal[2].set()
        await asyncio.wait_for(first_inside.wait(), 5)
        for index in (0, 1):
            allow_proposal[index].set()
            await asyncio.wait_for(requested_publish[index].wait(), 5)
        assert published == []
        release_first.set()
        await asyncio.wait_for(asyncio.gather(*tasks), 10)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert published == coordinator.state["maintenance_order"] == [2, 0, 1]
    assert len(set(coordinator.state["completed_receipts"])) == 3
    restarted = LearningCoordinator(coordinator.config)
    await restarted.initialize(resume=True)
    assert (
        restarted.state["completed_receipts"] == coordinator.state["completed_receipts"]
    )
    assert restarted.store.head() == coordinator.store.head()


async def test_unpublished_editor_failure_does_not_poison_other_ready_work(
    tmp_path, monkeypatch
):
    coordinator, proposals = await proposed_edits(tmp_path, 2)
    second_complete = asyncio.Event()

    async def edit(hooks, trial):
        if hooks.index == 0:
            await second_complete.wait()
            raise ValueError("invalid edit")
        receipt = await hooks.publish_workspace(hooks.operation, hooks.workspace)
        second_complete.set()
        return receipt

    monkeypatch.setattr(learning, "edit_skills", edit)
    outcomes = await asyncio.wait_for(
        asyncio.gather(
            *(
                coordinator.maintain(i, hooks, None)
                for i, hooks in enumerate(proposals)
            ),
            return_exceptions=True,
        ),
        10,
    )
    assert isinstance(outcomes[0], ValueError)
    assert outcomes[1] is None
    assert coordinator.state["maintenance_order"] == [1]
    assert not coordinator.fatal_error


async def test_receipt_precedes_checkpoint_failure_and_stops_other_writers_until_reconciled(
    tmp_path, monkeypatch
):
    coordinator, proposals = await proposed_edits(tmp_path, 2)
    durable = asyncio.Event()
    fail_checkpoint = asyncio.Event()
    original_finish = coordinator.finish_publication

    async def edit(hooks, trial):
        return await hooks.publish_workspace(hooks.operation, hooks.workspace)

    async def finish(index, run):
        if index == 0:
            assert coordinator.maintenance_lock.locked()
            durable.set()
            await fail_checkpoint.wait()
            raise InterruptedLearningError("post-commit journal interruption")
        await original_finish(index, run)

    monkeypatch.setattr(learning, "edit_skills", edit)
    coordinator.finish_publication = finish
    first = asyncio.create_task(coordinator.maintain(0, proposals[0], None))
    await asyncio.wait_for(durable.wait(), 5)
    second = asyncio.create_task(coordinator.maintain(1, proposals[1], None))
    await asyncio.sleep(0)
    fail_checkpoint.set()
    outcomes = await asyncio.wait_for(
        asyncio.gather(first, second, return_exceptions=True), 10
    )
    assert all(isinstance(value, InterruptedLearningError) for value in outcomes)
    assert coordinator.fatal_error and coordinator.state["maintenance_order"] == [0]
    durable_head = coordinator.store.head()
    restarted = LearningCoordinator(coordinator.config)
    await restarted.initialize(resume=True)
    assert restarted.store.head() == durable_head
    assert restarted.state["issues"][0]["status"] == "complete"
    assert restarted.state["maintenance_order"] == [0]
    assert len(restarted.state["completed_receipts"]) == 1
