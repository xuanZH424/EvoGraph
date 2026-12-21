from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NotRequired, TypedDict

from evograph.domain.operations import OperationIdentity
from evograph.domain.skill import scope_key
from evograph.graph.consolidation import ConsolidationCandidate
from evograph.knowledge.commit import EvolutionWriter
from evograph.knowledge.io import atomic_write, canonical_bytes, digest
from evograph.knowledge.snapshots import SnapshotStore
from evograph.runtime.aggregation_environment import cleanup_abandoned, propose_merge
from evograph.runtime.budgets import StageBudget, StageBudgetExhausted
from evograph.runtime.aggregation_planning import (
    assessment_policy,
    build_candidates,
)


@dataclass(frozen=True)
class AggregationResources:
    concurrency: int = 10

    def __post_init__(self) -> None:
        if type(self.concurrency) is not int or self.concurrency < 1:
            raise ValueError("aggregation concurrency must be a positive integer")


class AggregationResult(TypedDict):
    key: str
    status: str
    proposal_digest: str
    merges: list[dict[str, Any]]
    error_type: NotRequired[str]


class AggregationState(TypedDict):
    schema_version: int
    cycle_id: str
    job_id: str
    rollout_id: str
    maintenance_round_id: str
    base_snapshot_id: str
    config_digest: str
    head: str
    status: str
    calls: list[dict[str, Any]]
    results: list[AggregationResult]
    consumed: list[str]


class InterruptedLearningError(RuntimeError):
    pass


def completed_count(state):
    return len(state["results"]) - int(
        bool(state["results"]) and state["results"][-1]["status"] == "publishing"
    )


def validate_state(state):
    if state.get("schema_version") != 5:
        raise ValueError("unsupported aggregation journal; use a new validation job")
    calls, results = state["calls"], state["results"]
    if state["status"] not in {"running", "complete"} or len(results) > len(calls):
        raise ValueError("invalid aggregation progress")
    grouped = set()
    for call in calls:
        candidate = ConsolidationCandidate.model_validate(call["candidate"])
        if list(candidate.sources) != call["context"]["sources"]:
            raise ValueError("aggregation context differs from its candidate")
        if grouped.intersection(candidate.sources):
            raise ValueError("connected-component candidate groups must be disjoint")
        grouped.update(candidate.sources)
    if len({c["key"] for c in calls}) != len(calls):
        raise ValueError("aggregation repeats a candidate")
    consumed = []
    for index, (call, result) in enumerate(zip(calls, results, strict=False)):
        if call["key"] != result["key"]:
            raise ValueError("aggregation result differs from its candidate")
        if result["status"] not in {"publishing", "merged", "skip", "error"}:
            raise ValueError("invalid aggregation result status")
        if result["status"] == "publishing" and index != len(results) - 1:
            raise ValueError("only the last group may have unfinished publication")
        if result["status"] in {"skip", "error"} and result["merges"]:
            raise ValueError("skip/error cannot publish replacements")
        if result["status"] == "merged" and not result["merges"]:
            raise ValueError("merged group requires a replacement")
        for merge in result["merges"]:
            sources = merge["sources"]
            if (
                len(sources) < 2
                or len(set(sources)) != len(sources)
                or not set(sources) <= set(call["candidate"]["sources"])
                or set(sources).intersection(consumed)
                or not merge["commit_id"]
            ):
                raise ValueError("aggregation has invalid or overlapping merge subsets")
            consumed.extend(sources)
    if consumed != state["consumed"]:
        raise ValueError("aggregation lost published source versions")
    if state["status"] == "complete" and completed_count(state) != len(calls):
        raise ValueError("aggregation completed with unfinished groups")


def validate_proposal(value, call, frozen, store, archive):
    if value["status"] not in {"merge", "skip", "error"}:
        raise ValueError("invalid aggregation proposal status")
    merges = value.get("merges", [])
    if (value["status"] == "merge") != bool(merges):
        raise ValueError("aggregation decision and replacement list disagree")
    nodes = {n.version.node_id: n for n in frozen.graph.nodes}
    used, paths = set(), set()
    for merge in merges:
        sources = merge["sources"]
        if (
            len(sources) < 2
            or len(set(sources)) != len(sources)
            or not set(sources) <= set(call["candidate"]["sources"])
            or used.intersection(sources)
        ):
            raise ValueError(
                "aggregation merge subsets must be disjoint candidate subsets"
            )
        used.update(sources)
        output = Path(merge["path"])
        if (
            output.is_symlink()
            or not output.resolve().is_relative_to(archive.resolve())
            or output.resolve() in paths
            or store.packages.inspect(output).package_digest != merge["package_digest"]
        ):
            raise ValueError("sealed aggregation package changed or was reused")
        paths.add(output.resolve())
        scopes = {scope_key(nodes[n].version) for n in sources}
        metadata = store.packages.frontmatter(merge["package_digest"])
        if len(scopes) != 1 or scope_key(metadata) not in scopes:
            raise ValueError("aggregation replacement must preserve source scope")
    return merges


async def run_cycle(
    config,
    policy,
    root: Path,
    *,
    cycle_id: str,
    job_id: str,
    rollout_id: str,
    maintenance_round_id: str,
    base_snapshot_id: str,
    resources: AggregationResources = AggregationResources(),
) -> AggregationState:
    if not config.method_config.method.consolidation.enabled:
        raise ValueError("this method variant cannot run aggregation")
    store = SnapshotStore(config.bank)
    writer = EvolutionWriter(store)
    state_path = root / "cycle.json"
    ledger_path = root.parent / "aggregation-queue.json"
    ledger = (
        json.loads(ledger_path.read_bytes())
        if ledger_path.exists()
        else {"checked": {}, "pending": []}
    )
    identity = {
        "cycle_id": cycle_id,
        "job_id": job_id,
        "rollout_id": rollout_id,
        "maintenance_round_id": maintenance_round_id,
        "base_snapshot_id": base_snapshot_id,
    }
    settings = config.method_config.method.consolidation
    config_digest = digest(
        {
            "settings": settings.model_dump(mode="json"),
            "policy": assessment_policy(config),
        }
    )
    state: AggregationState
    if state_path.exists():
        state = json.loads(state_path.read_bytes())
        validate_state(state)
        if (
            any(state[k] != v for k, v in identity.items())
            or state["config_digest"] != config_digest
        ):
            raise ValueError(
                "aggregation identity or configuration changed during recovery"
            )
    else:
        snapshot = store.load(base_snapshot_id)
        if store.load().graph.snapshot_id != base_snapshot_id:
            raise ValueError("aggregation cannot start on a stale snapshot")
        if policy.retrieval_attempts < 1:
            raise ValueError("retrieval_attempts must be positive")
        ready = []
        candidate_budget = StageBudget(
            root / "candidate-budget.json",
            stage="aggregation_candidates",
            limit=policy.retrieval_attempts,
        )
        for attempt in candidate_budget.remaining():
            try:
                with candidate_budget.invocation(attempt):
                    ready = await build_candidates(config, snapshot, ledger, root)
                break
            except Exception as error:
                atomic_write(
                    root / f"candidate-attempt-{attempt}.json",
                    canonical_bytes({"error_type": type(error).__name__}),
                )
                if attempt == policy.retrieval_attempts or not policy.permits(
                    type(error).__name__
                ):
                    raise
                await asyncio.sleep(policy.backoff(attempt))
        state = {
            "schema_version": 5,
            "cycle_id": cycle_id,
            "job_id": job_id,
            "rollout_id": rollout_id,
            "maintenance_round_id": maintenance_round_id,
            "base_snapshot_id": base_snapshot_id,
            "config_digest": config_digest,
            "head": base_snapshot_id,
            "status": "running",
            "calls": ready,
            "results": [],
            "consumed": [],
        }

    def save():
        validate_state(state)
        atomic_write(state_path, canonical_bytes(dict(state)))

    save()
    frozen = store.load(base_snapshot_id)
    eligible = {n.version.node_id for n in frozen.graph.nodes if n.activity == "active"}
    for call in state["calls"]:
        if not set(call["candidate"]["sources"]) <= eligible:
            raise ValueError("aggregation candidate is outside the frozen active graph")

    async def assess(sources, context, snapshot_id, archive, assessment_id):
        budget = StageBudget(
            archive / "budget.json",
            stage="consolidation",
            limit=policy.consolidation_attempts,
        )
        result: dict[str, Any] = {
            "status": "error",
            "error_type": "StageBudgetExhausted",
        }
        try:
            attempts = budget.remaining()
        except StageBudgetExhausted:
            attempts = ()
        for attempt in attempts:
            attempt_archive = archive / f"attempt-{attempt}"
            try:
                with budget.invocation(attempt):
                    result = await propose_merge(
                        config,
                        policy,
                        base_snapshot_id=snapshot_id,
                        sources=sources,
                        context=context,
                        archive=attempt_archive,
                        rollout_id=f"{assessment_id}-{attempt}",
                    )
                    atomic_write(
                        attempt_archive / "proposal.json", canonical_bytes(result)
                    )
                break
            except Exception as error:
                if (attempt_archive / "proposal.json").exists():
                    raise
                await cleanup_abandoned(config, archive)
                result = {"status": "error", "error_type": type(error).__name__}
                if attempt == policy.consolidation_attempts or not policy.permits(
                    type(error).__name__
                ):
                    break
                await asyncio.sleep(policy.backoff(attempt))
        result["assessed_sources"] = list(sources)
        atomic_write(archive / "proposal.json", canonical_bytes(result))

    for index in range(completed_count(state), len(state["calls"])):
        archive = root / f"candidate-{index:06d}"
        if (archive / "started.json").exists():
            await cleanup_abandoned(config, archive)
            if not (archive / "proposal.json").exists():
                budget_path = archive / "budget.json"
                if not budget_path.exists():
                    raise ValueError(
                        "interrupted assessment lacks a durable stage budget"
                    )
                budget = StageBudget(
                    budget_path,
                    stage="consolidation",
                    limit=policy.consolidation_attempts,
                )
                for invocation in reversed(budget.value["attempts"]):
                    sealed = (
                        archive / f"attempt-{invocation['attempt']}" / "proposal.json"
                    )
                    if sealed.exists():
                        atomic_write(archive / "proposal.json", sealed.read_bytes())
                        break

    semaphore = asyncio.Semaphore(resources.concurrency)

    async def queued_assessment(index, call):
        async with semaphore:
            archive = root / f"candidate-{index:06d}"
            if (archive / "proposal.json").exists():
                return
            budget = StageBudget(
                archive / "budget.json",
                stage="consolidation",
                limit=policy.consolidation_attempts,
            )
            budget.save()
            atomic_write(
                archive / "started.json", canonical_bytes({"key": call["key"]})
            )
            current = store.load()
            active = {
                n.version.node_id for n in current.graph.nodes if n.activity == "active"
            }
            sources = tuple(call["candidate"]["sources"])
            if not set(sources) <= active:
                raise ValueError("unassessed candidate versions are no longer active")
            await assess(
                sources,
                call["context"],
                base_snapshot_id,
                archive,
                f"{cycle_id}-{index}",
            )

    parent = asyncio.current_task()
    cancellations: list[asyncio.CancelledError] = []

    async def supervised_assessment(index, call):
        try:
            await queued_assessment(index, call)
        except asyncio.CancelledError as error:
            if parent is not None and not parent.cancelling():
                cancellations.append(error)
                parent.cancel()
            raise

    try:
        async with asyncio.TaskGroup() as group:
            for index in range(completed_count(state), len(state["calls"])):
                group.create_task(supervised_assessment(index, state["calls"][index]))
    except asyncio.CancelledError:
        if cancellations:
            raise cancellations[0]
        raise

    for index in range(completed_count(state), len(state["calls"])):
        call = state["calls"][index]
        archive = root / f"candidate-{index:06d}"
        await cleanup_abandoned(config, archive)
        proposal = archive / "proposal.json"
        if not proposal.exists():
            atomic_write(
                proposal,
                canonical_bytes(
                    {"status": "error", "error_type": "InterruptedAssessment"}
                ),
            )
        value = json.loads(proposal.read_bytes())
        merges = validate_proposal(value, call, frozen, store, archive)
        proposal_digest = digest(value)
        if len(state["results"]) == index:
            result = AggregationResult(
                key=call["key"],
                status="publishing" if merges else value["status"],
                proposal_digest=proposal_digest,
                merges=[],
            )
            if value["status"] == "error":
                result["error_type"] = value.get("error_type", "AssessmentError")
            state["results"].append(result)
            save()
        else:
            result = state["results"][index]
            if result["proposal_digest"] != proposal_digest:
                raise ValueError("sealed multi-merge decision changed during recovery")
        for merge_index in range(len(result["merges"]), len(merges)):
            merge = merges[merge_index]
            operation = OperationIdentity(
                job_id=job_id,
                rollout_id=rollout_id,
                maintenance_round_id=maintenance_round_id,
                operation_id=f"{cycle_id}-candidate-{index}-merge-{merge_index}",
            )
            merge_archive = archive / f"merge-{merge_index:06d}"
            atomic_write(merge_archive / "operation.json", canonical_bytes(operation))
            receipt = writer.recover(operation)
            sources = tuple(merge["sources"])
            if receipt is None:
                if store.load().graph.snapshot_id != state["head"]:
                    raise ValueError("aggregation HEAD changed outside this cycle")
                metadata = store.packages.frontmatter(merge["package_digest"])
                receipt = writer.consolidate(
                    operation,
                    base_snapshot_id=state["head"],
                    source_node_ids=sources,
                    merged_package=Path(merge["path"]),
                    objective=metadata.description,
                    consolidation_cycle_id=cycle_id,
                )
            if receipt.commit.base_snapshot_id != state["head"]:
                raise ValueError("recovered aggregation does not extend recorded HEAD")
            published = sorted(e.source_node_id for e in receipt.commit.added_edges)
            if published != sorted(sources):
                raise ValueError("recovered merge differs from its selected subset")
            atomic_write(
                merge_archive / "commit-receipt.json", canonical_bytes(receipt)
            )
            state["head"] = receipt.commit.snapshot_id
            state["consumed"].extend(published)
            result["merges"].append(
                {"sources": published, "commit_id": receipt.commit.commit_id}
            )
            save()
        if merges:
            result["status"] = "merged"
            save()

    if store.load().graph.snapshot_id != state["head"]:
        raise ValueError("completed aggregation differs from bank HEAD")
    state["status"] = "complete"
    save()
    active = {
        n.version.node_id for n in store.load().graph.nodes if n.activity == "active"
    }
    pending = []
    for call, result in zip(state["calls"], state["results"], strict=True):
        if result["status"] == "skip":
            ledger["checked"][call["key"]] = {
                "key": call["key"],
                "sources": call["candidate"]["sources"],
                "status": "skip",
            }
        elif result["status"] == "error":
            pending.append(call)
    ledger["pending"] = list(
        {
            c["key"]: c for c in pending if set(c["candidate"]["sources"]) <= active
        }.values()
    )
    atomic_write(ledger_path, canonical_bytes(ledger))
    return state
