import json

import pytest

from evograph.benchmarks import resolve_task_contract
from evograph.domain.task import TaskInput
from evograph.evidence.feedback import normalize_feedback
from evograph.knowledge.io import digest
from evograph.runtime.feedback import CapturedNativeOutput, NativeOutputCapture

pytestmark = pytest.mark.unit


def contract(profile):
    return resolve_task_contract(
        TaskInput(
            task_id="example-task",
            benchmark_profile_id=profile,
            repo_id="owner/repo",
            initial_revision="a" * 40,
            problem_statement="Fix a repository defect.",
            runtime={
                "solver_user": "worker",
                "maintenance_user": "author",
                "verifier_mode": "shared",
                "environment_config_ref": "environment",
            },
        )
    )


def capture(tmp_path, task, contents):
    entries = []
    for index, artifact in enumerate(task.native_verifier.artifacts):
        raw = contents.get(artifact.artifact_id)
        if raw is None:
            entries.append(CapturedNativeOutput(artifact=artifact, available=False))
            continue
        raw = raw.encode() if isinstance(raw, str) else raw
        path = tmp_path / str(index)
        path.write_bytes(raw)
        entries.append(
            CapturedNativeOutput(
                artifact=artifact,
                available=True,
                host_path=path,
                sha256=digest(raw),
                byte_count=len(raw),
            )
        )
    return NativeOutputCapture(entries=tuple(entries))


@pytest.mark.parametrize("profile", ["swesmith", "swebench", "swebenchpro"])
@pytest.mark.parametrize("reward", [0, 1])
def test_verifier_console_cannot_prove_repository_test_failure(
    tmp_path, profile, reward
):
    task = contract(profile)
    observed = capture(
        tmp_path,
        task,
        {
            "verifier-console": "Traceback:\nAssertionError: PRIVATE_WRAPPER_DETAIL\nFAILED wrapper_check\n",
            "native-reward": str(reward),
        },
    )
    rewards = {"reward": reward}
    report = normalize_feedback(
        observed, task, rewards=rewards, verification_error=None
    )

    assert report.execution.command_started is None
    assert report.execution.phases_observed == ("unknown",)
    assert report.outcome.counts.level == "grading_wrapper"
    assert report.outcome.overall == ("passed" if reward else "failed")
    assert rewards == {"reward": reward}
    assert not any(f.category == "phase_failure_signal" for f in report.findings)
    signal = next(
        f for f in report.findings if f.category == "verifier_output_failure_signal"
    )
    assert signal.stage == "unknown"
    assert signal.evidence_refs == ("report-verifier-console",)
    assert "PRIVATE_WRAPPER_DETAIL" not in report.model_dump_json()


@pytest.mark.parametrize(
    "profile,source",
    [
        ("swesmith", "repository-test-log"),
        ("swebenchpro", "repository-test-stdout"),
        ("swebenchpro", "repository-test-stderr"),
    ],
)
def test_repository_failure_signal_is_bound_to_its_declared_source(
    tmp_path, profile, source
):
    task = contract(profile)
    observed = capture(
        tmp_path,
        task,
        {
            source: "AssertionError: PRIVATE_TEST_EXPECTATION\nFAILED test_function\n",
            "verifier-console": "AssertionError: wrapper failed too\n",
            "native-reward": "0",
        },
    )
    report = normalize_feedback(
        observed, task, rewards={"reward": 0}, verification_error=None
    )

    signal = next(f for f in report.findings if f.category == "phase_failure_signal")
    assert signal.stage == "assertion"
    assert signal.evidence_refs == ("report-" + source,)
    assert report.execution.command_started is True
    assert "assertion" in report.execution.phases_observed
    assert "PRIVATE_TEST_EXPECTATION" not in report.model_dump_json()


def test_wrapper_failure_does_not_override_passing_repository_counts(tmp_path):
    task = contract("swesmith")
    observed = capture(
        tmp_path,
        task,
        {
            "repository-test-log": "================ 3 passed in 0.12s ================\n",
            "verifier-console": "AssertionError: wrapper condition\nFAILED grading_wrapper\n",
            "native-reward": "0",
        },
    )
    report = normalize_feedback(
        observed, task, rewards={"reward": 0}, verification_error=None
    )
    assert report.outcome.overall == "failed"
    assert report.outcome.counts.passed == 3
    assert report.outcome.counts.failed == 0
    assert report.execution.phases_observed == ("execute",)
    counts = next(f for f in report.findings if f.category == "repository_test_counts")
    assert counts.evidence_refs == ("report-repository-test-log",)
    assert report.availability.parser_status == "partial"


def test_wrapper_summary_is_not_repository_test_counts(tmp_path):
    task = contract("swesmith")
    observed = capture(
        tmp_path,
        task,
        {
            "verifier-console": "================ 5 failed in 0.12s ================\n",
            "grading-wrapper-report": json.dumps(
                {"results": {"summary": {"failed": 5}}}
            ),
            "native-reward": "0",
        },
    )
    report = normalize_feedback(
        observed, task, rewards={"reward": 0}, verification_error=None
    )
    assert report.outcome.counts.level == "grading_wrapper"
    assert report.outcome.counts.failed is None
    assert report.execution.command_started is None


def test_evaluator_membership_does_not_claim_test_execution(tmp_path):
    task = contract("swebench")
    observed = capture(
        tmp_path,
        task,
        {
            "native-test-report": json.dumps(
                {
                    "example-task": {
                        "tests_status": {
                            "FAIL_TO_PASS": {"success": ["private-test"], "failure": []}
                        }
                    }
                }
            ),
            "verifier-console": "AssertionError: wrapper condition\n",
            "native-reward": "0",
        },
    )
    report = normalize_feedback(
        observed, task, rewards={"reward": 0}, verification_error=None
    )
    assert report.outcome.counts.passed == 1
    assert report.outcome.counts.basis == "evaluation_membership"
    assert report.execution.command_started is None
    assert report.execution.phases_observed == ("unknown",)
    counts = next(f for f in report.findings if f.category == "repository_test_counts")
    assert counts.evidence_refs == ("report-native-test-report",)
    assert "private-test" not in report.model_dump_json()


@pytest.mark.parametrize("raw", [b'{"tests":', b'{"tests": "not an array"}'])
def test_malformed_repository_report_remains_unknown_with_source(tmp_path, raw):
    task = contract("swebenchpro")
    observed = capture(
        tmp_path, task, {"native-test-report": raw, "native-reward": "1"}
    )
    report = normalize_feedback(
        observed, task, rewards={"reward": 1}, verification_error=None
    )
    assert report.outcome.overall == "passed"
    assert report.outcome.counts.level == "grading_wrapper"
    assert report.execution.command_started is None
    finding = next(f for f in report.findings if f.category == "unparsed_native_report")
    assert finding.certainty == "unknown"
    assert finding.evidence_refs == ("report-native-test-report",)


def test_capture_cannot_change_profile_source_semantics(tmp_path):
    task = contract("swesmith")
    observed = capture(
        tmp_path, task, {"verifier-console": "AssertionError: wrapper\n"}
    )
    console = next(
        e for e in observed.entries if e.artifact.artifact_id == "verifier-console"
    )
    renamed = console.model_copy(
        update={
            "artifact": console.artifact.model_copy(
                update={"artifact_id": "repository-test-log"}
            )
        }
    )
    with pytest.raises(ValueError):
        normalize_feedback(
            NativeOutputCapture(entries=(renamed,)),
            task,
            rewards={"reward": 0},
            verification_error=None,
        )
