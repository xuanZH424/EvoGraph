from pathlib import PurePosixPath
import pytest
from pydantic import ValidationError
from evograph.benchmarks import resolve_task_contract, get_profile
from evograph.domain.task import TaskInput, ControlledHistoryRange, TaskContract
from evograph.evidence.paths import PathRegistry


def task_payload(profile: str = "swebenchpro") -> dict:
    return {
        "schema_version": "1",
        "task_id": "private-dataset-row-123",
        "benchmark_profile_id": profile,
        "repo_id": " Example/Project.git ",
        "initial_revision": "a" * 40,
        "problem_statement": "Return an empty collection for an empty request.",
        "runtime": {
            "solver_user": "worker",
            "maintenance_user": "author",
            "verifier_mode": "shared",
            "environment_config_ref": "private-environment-config",
        },
    }


@pytest.mark.parametrize(
    "benchmark,root",
    [("swesmith", "/testbed"), ("swebench", "/testbed"), ("swebenchpro", "/app")],
)
def test_contract_roundtrip_preserves_execution_binding(benchmark, root):
    task = TaskInput.model_validate(task_payload(benchmark))
    contract = resolve_task_contract(task)
    assert contract.repository.repo_id == "example/project"
    assert str(contract.repository.logical_root) == root
    assert contract.repository.physical_root is None
    assert contract.runtime.solver_user == "worker"
    assert contract.runtime.maintenance_user == "author"
    assert (
        str(contract.paths.source_path(root, "src/feature.py"))
        == root + "/src/feature.py"
    )
    assert TaskContract.model_validate_json(contract.model_dump_json()) == contract
    public = task.to_public_problem().model_dump_json()
    assert "private-dataset" not in public and "private-environment" not in public
    assert str(contract.native_verifier.entrypoint) == "/tests/test.sh"


@pytest.mark.parametrize("benchmark", ["swesmith", "swebench", "swebenchpro"])
def test_declared_roots_cannot_be_rebound_to_another_checkout(benchmark):
    with pytest.raises(ValidationError):
        resolve_task_contract(
            TaskInput.model_validate(task_payload(benchmark)),
            physical_root=PurePosixPath("/elsewhere"),
        )


def test_history_requires_authorized_fixed_revisions_and_permitted_benchmark():
    history = dict(
        authorization_ref="host-authorization",
        from_revision="a" * 40,
        to_revision="b" * 40,
        source_paths=["src/a.py"],
    )
    task = TaskInput.model_validate({**task_payload("swesmith"), "history": history})
    assert resolve_task_contract(
        task
    ).history.authorized_range == ControlledHistoryRange(**history)
    for benchmark in ("swebench", "swebenchpro"):
        with pytest.raises(ValidationError):
            TaskInput.model_validate({**task_payload(benchmark), "history": history})
    for change in (
        {"from_revision": "HEAD~1"},
        {"to_revision": "a" * 40},
        {"source_paths": ["../secret"]},
        {"source_paths": [".git/config"]},
    ):
        with pytest.raises(ValidationError):
            ControlledHistoryRange(**{**history, **change})


def test_retrieval_uses_problem_semantics_without_harness_instructions():
    raw = {
        **task_payload(),
        "requirements": ["Preserve API"],
        "interface": ["Client.call"],
        "allowed_actions": ["HARNESS"],
        "prepared_test_claim": "PRIVATE_TEST_CLAIM",
    }
    problem = TaskInput.model_validate(raw).to_public_problem()
    text = problem.retrieval_text()
    assert "Preserve API" in text and "Client.call" in text
    assert "HARNESS" not in text and "PRIVATE_TEST_CLAIM" not in text


@pytest.mark.parametrize(
    "path", ["../outside", "/tests/private", "a/../../outside", r"a\b"]
)
def test_source_path_cannot_escape_repository(path):
    with pytest.raises(ValueError):
        PathRegistry().source_path("/testbed", path)


def test_unknown_benchmark_has_no_implicit_profile():
    with pytest.raises(ValueError):
        get_profile("unknown")
