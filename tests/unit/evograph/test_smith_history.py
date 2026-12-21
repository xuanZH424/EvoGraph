import asyncio
import json
import shlex
import subprocess
import sys
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from evograph.benchmarks import resolve_task_contract
from evograph.domain.evidence import EvidenceInventory, RetrospectiveLocator
from evograph.domain.execution import SolverOutcome
from evograph.domain.task import TaskInput
from evograph.evidence.bundle import build_bundle, validate_references
from evograph.evidence.git_history import patch_id, resolve
from evograph.evidence.reads import audit_read_stream
from evograph.experiments import smith_history
from evograph.experiments.prepare import prepare_experiment
from evograph.knowledge.io import canonical_bytes, digest
from evograph.runtime.extraction import ExtractionConfig, freeze_history, seal_output
from tests.unit.evograph.test_evidence_streams import session
from tests.unit.evograph.test_solver_evidence_handoff import inputs
from tests.unit.evograph.test_task_profiles import task_payload


def git(repo, *args):
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    ).stdout.strip()


@pytest.fixture
def history_repo(tmp_path):
    repo = tmp_path / "repository"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.invalid")
    (repo / "tests").mkdir()
    (repo / "tests/test_case.py").write_text("def test_behavior(): pass\n")
    for name, content in {
        "deleted.py": "old\n",
        "modified.py": "correct\n",
        "renamed-old.py": "moved\n",
        "empty.py": "was text\n",
    }.items():
        (repo / name).write_text(content)
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "correct parent")
    correct = git(repo, "rev-parse", "HEAD")
    (repo / "deleted.py").unlink()
    (repo / "added.py").write_text("new\n")
    (repo / "modified.py").write_text("defective\n")
    (repo / "empty.py").write_text("")
    (repo / "renamed-old.py").rename(repo / "renamed-new.py")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "Bug Patch")
    defective = git(repo, "rev-parse", "HEAD")
    git(repo, "tag", "example-instance")
    return repo, correct, defective


class LocalGitEnvironment:
    def __init__(self, repo):
        self.repo = repo

    async def exec(self, command, **kwargs):
        argv = shlex.split(command)
        payload = json.loads(argv[-1])
        payload["root"] = str(self.repo)
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-B",
            "-c",
            argv[-2],
            json.dumps(payload),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), 30)
        return SimpleNamespace(
            return_code=proc.returncode, stdout=stdout.decode(), stderr=stderr.decode()
        )


def contract_for(repo, **updates):
    observation = resolve(str(repo), "example-instance")
    payload = task_payload("swesmith")
    payload.update(
        initial_revision="example-instance",
        history={
            "authorization_ref": "authorized-test",
            "from_revision": observation["correct_revision"],
            "to_revision": observation["injection_revision"],
            "source_paths": observation["source_paths"],
        },
    )
    payload["history"].update(updates)
    return resolve_task_contract(TaskInput.model_validate(payload))


async def evidence(tmp_path, contract, history):
    fixture = tmp_path / "run-inputs"
    fixture.mkdir()
    _, _, _, solve, stream, report = inputs(fixture)
    bundle = await build_bundle(
        SimpleNamespace(),
        contract,
        solve,
        stream=stream,
        report=report,
        destination=tmp_path / "published",
        history=history,
        solver_outcome=SolverOutcome(
            trial_id="trial",
            session_id=solve.session_id,
            termination="completed",
            budget_sec=10,
            elapsed_sec=1,
            exit_code=0,
        ),
    )
    return bundle


async def test_freeze_and_publish_presence_direction_and_empty_file(
    history_repo, tmp_path
):
    repo, correct, defective = history_repo
    contract = contract_for(repo)
    records = await freeze_history(
        LocalGitEnvironment(repo), contract, ExtractionConfig()
    )
    by_key = {(r["revision"], r["path"]): r for r in records}
    assert by_key[correct, "added.py"]["content"] is None
    assert by_key[defective, "deleted.py"]["presence"] == "absent"
    assert by_key[defective, "empty.py"]["content"] == ""
    assert by_key[defective, "empty.py"]["presence"] == "present"
    assert by_key[correct, "renamed-new.py"]["presence"] == "absent"
    assert by_key[defective, "renamed-old.py"]["presence"] == "absent"
    assert (
        by_key[correct, "renamed-old.py"]["content"]
        == by_key[defective, "renamed-new.py"]["content"]
    )
    assert all(
        r["direction"] == "correct_to_defective"
        and r["logical_inverse"] == {"before": defective, "after": correct}
        for r in records
    )
    bundle = await evidence(tmp_path, contract, records)
    assert bundle.inventory.schema_version == "2"
    locators = [
        r.locator for r in bundle.inventory.references if r.kind == "retrospective"
    ]
    for locator in locators:
        record = by_key[locator.revision, str(locator.repo_relative_path)]
        if record["presence"] == "absent":
            assert locator.blob_digest is None and locator.line_range is None
        elif record["content"] == "":
            assert (
                locator.blob_digest == sha256(b"").hexdigest()
                and locator.line_range is None
            )
        else:
            assert locator.blob_digest == digest(record["content"].encode())
            assert locator.line_range.start == 1
    history_artifacts = [
        a for a in bundle.artifacts if a.entry.artifact_id.startswith("history-")
    ]
    assert all(
        a.entry.readable_by_roles == ("extract", "edit") for a in history_artifacts
    )
    assert all(a.entry.schema_version == "2" for a in history_artifacts)
    assert (
        contract.history.authorized_range.authorization_ref
        not in contract.public_projection().model_dump_json()
    )
    assert correct not in contract.public_projection().model_dump_json()
    assert defective not in contract.public_projection().model_dump_json()
    assert (
        EvidenceInventory.model_validate_json(canonical_bytes(bundle.inventory))
        == bundle.inventory
    )


@pytest.mark.parametrize(
    "fault", ["wrong_sha", "wrong_parent", "extra_path", "missing_rename_side"]
)
async def test_freeze_rejects_bad_identity_parent_or_paths(history_repo, fault):
    repo, correct, defective = history_repo
    changes = {}
    if fault == "wrong_sha":
        changes["to_revision"] = "f" * 40
    elif fault == "wrong_parent":
        git(repo, "commit", "--allow-empty", "-qm", "unrelated successor")
        changes["from_revision"] = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "--detach", defective)
    else:
        paths = list(contract_for(repo).history.authorized_range.source_paths)
        if fault == "extra_path":
            paths.append("not-authorized.py")
        else:
            paths.remove(Path("renamed-old.py"))
        changes["source_paths"] = [str(p) for p in paths]
    with pytest.raises(ValueError, match="authorized"):
        await freeze_history(
            LocalGitEnvironment(repo), contract_for(repo, **changes), ExtractionConfig()
        )


@pytest.mark.parametrize(
    "fault",
    [
        "unknown_ref",
        "ambiguous_ref",
        "ambiguous_remote",
        "multiple_parents",
        "not_commit",
    ],
)
def test_resolver_rejects_unknown_or_ambiguous_injection(history_repo, fault):
    repo, correct, defective = history_repo
    instance = "example-instance"
    if fault == "unknown_ref":
        instance = "missing-instance"
    elif fault == "ambiguous_ref":
        git(repo, "branch", instance, correct)
    elif fault == "ambiguous_remote":
        git(repo, "update-ref", "refs/remotes/origin/" + instance, correct)
    elif fault == "not_commit":
        instance = git(repo, "rev-parse", defective + ":modified.py")
    else:
        tree = git(repo, "rev-parse", defective + "^{tree}")
        merged = git(
            repo, "commit-tree", tree, "-p", correct, "-p", defective, "-m", "merge"
        )
        git(repo, "tag", "-f", instance, merged)
    with pytest.raises(ValueError):
        resolve(str(repo), instance)


def test_resolver_accepts_origin_task_before_local_checkout(history_repo):
    repo, correct, defective = history_repo
    git(repo, "tag", "-d", "example-instance")
    git(repo, "update-ref", "refs/remotes/origin/example-instance", defective)
    observation = resolve(str(repo), "example-instance")
    assert observation["correct_revision"] == correct
    assert observation["injection_revision"] == defective
    git(repo, "branch", "example-instance", defective)
    assert resolve(str(repo), "example-instance") == observation


@pytest.mark.parametrize(
    "fault", [None, "ambiguous", "different_patch", "missing_remote"]
)
def test_smith_fetches_only_missing_task_branch(
    history_repo, tmp_path, monkeypatch, fault
):
    upstream, correct, defective = history_repo
    git(upstream, "rm", "tests/test_case.py")
    git(upstream, "commit", "-qm", "Remove F2P Tests")
    if fault != "missing_remote":
        git(upstream, "branch", "example-instance")
    image = tmp_path / "image"
    image.mkdir()
    git(image, "init", "-q")
    if fault == "ambiguous":
        git(image, "fetch", str(upstream), "HEAD")
        git(image, "tag", "example-instance", correct)
        git(image, "branch", "example-instance", defective)

    task = tmp_path / "task"
    (task / "environment").mkdir(parents=True)
    (task / "environment/Dockerfile").write_text("FROM fixture\n")
    (task / "tests").mkdir()
    patch = git(upstream, "diff", "--binary", "--no-renames", correct, defective) + "\n"
    (task / "tests/config.json").write_text(
        json.dumps(
            {
                "repo": "swesmith/example",
                "patch": patch.replace("+defective", "+different")
                if fault == "different_patch"
                else patch,
            }
        )
    )
    native_run = subprocess.run
    fetches = []

    def local_process(command, **kwargs):
        if command[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(command, 0, "sha256:" + "e" * 64, "")
        if command[:2] == ["docker", "run"]:
            request = json.loads(command[-1])
            request["root"] = str(image)
            command = [sys.executable, "-c", command[-2], json.dumps(request)]
        if command[0] == "git" and "fetch" in command:
            fetches.append(command)
            command = command.copy()
            command[command.index("https://github.com/swesmith/example.git")] = (
                upstream.as_uri()
            )
        return native_run(command, **kwargs)

    monkeypatch.setattr(smith_history.subprocess, "run", local_process)
    if fault:
        message = {
            "ambiguous": "ambiguous",
            "different_patch": "dataset injection patch",
            "missing_remote": "example-instance",
        }[fault]
        with pytest.raises(ValueError, match=message):
            smith_history.inspect_smith_image(task, "example-instance")
    else:
        _, observed = smith_history.inspect_smith_image(task, "example-instance")
        assert observed["correct_revision"] == correct
        assert observed["injection_revision"] == defective
        assert observed["basis"] == "swesmith-test-hiding-parent-v1"
        assert observed["fetched_from"] == "https://github.com/swesmith/example.git"
        assert not git(image, "for-each-ref")
    assert len(fetches) == (0 if fault == "ambiguous" else 1)


async def test_history_excludes_harness_test_removal(history_repo):
    repo, correct, defective = history_repo
    expected = patch_id(
        (
            git(repo, "diff", "--binary", "--no-renames", correct, defective) + "\n"
        ).encode()
    )
    git(repo, "rm", "tests/test_case.py")
    git(repo, "commit", "-qm", "Remove F2P Tests")
    tip = git(repo, "rev-parse", "HEAD")
    git(repo, "tag", "-f", "example-instance")
    observed = resolve(str(repo), "example-instance", include_patch=True)
    assert patch_id(observed.pop("injection_patch").encode()) == expected
    assert observed["correct_revision"] == correct
    assert observed["injection_revision"] == defective
    assert "tests/test_case.py" not in observed["source_paths"]
    assert observed["basis"] == "swesmith-test-hiding-parent-v1"
    contract = contract_for(repo)
    records = await freeze_history(
        LocalGitEnvironment(repo), contract, ExtractionConfig()
    )
    assert {r["revision"] for r in records} == {correct, defective}
    assert all(r["path"] != "tests/test_case.py" for r in records)
    stale = contract_for(repo, from_revision=defective, to_revision=tip)
    with pytest.raises(ValueError, match="could not be frozen"):
        await freeze_history(LocalGitEnvironment(repo), stale, ExtractionConfig())
    git(repo, "checkout", defective)
    with pytest.raises(ValueError, match="checkout differs"):
        await freeze_history(LocalGitEnvironment(repo), contract, ExtractionConfig())


def test_history_requires_matching_dataset_patch(history_repo):
    repo, correct, defective = history_repo
    reverse = patch_id(git(repo, "diff", defective, correct).encode())
    observed = resolve(str(repo), "example-instance", include_patch=True)
    assert patch_id(observed["injection_patch"].encode()) != reverse


def test_patch_identity_preserves_python_indentation():
    template = (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n"
        "@@ -1,2 +1,2 @@\n def f():\n-    return 0\n+    return 2\n"
    )
    different_program = template.replace("+    return 2", "+        return 2")
    assert patch_id(template.encode()) != patch_id(different_program.encode())


def test_history_diff_never_executes_repository_diff_driver(history_repo, tmp_path):
    repo, _, _ = history_repo
    marker = tmp_path / "external-driver-ran"
    driver = tmp_path / "driver.py"
    driver.write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('executed')\n"
    )
    git(
        repo,
        "config",
        "diff.external",
        f"{shlex.quote(sys.executable)} {shlex.quote(str(driver))}",
    )
    observation = resolve(str(repo), "example-instance", include_patch=True)
    assert not marker.exists()
    assert "modified.py" in observation["injection_patch"]


def test_test_hiding_label_cannot_hide_source_modifications(history_repo):
    repo, _, _ = history_repo
    (repo / "modified.py").write_text("another change\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "Remove F2P Tests")
    git(repo, "tag", "-f", "example-instance")
    with pytest.raises(ValueError, match="only delete"):
        resolve(str(repo), "example-instance")


@pytest.mark.parametrize("fault", ["binary", "symlink", "oversized"])
async def test_git_or_content_failure_never_becomes_absent(history_repo, fault):
    repo, _, _ = history_repo
    path = repo / "unsupported"
    if fault == "symlink":
        path.symlink_to("modified.py")
    else:
        path.write_bytes(b"\x00" if fault == "binary" else b"x" * 20)
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "unsupported observation")
    git(repo, "tag", "-f", "example-instance")
    with pytest.raises(ValueError, match="could not be frozen"):
        await freeze_history(
            LocalGitEnvironment(repo),
            contract_for(repo),
            ExtractionConfig(max_source_bytes=10),
        )


async def test_publisher_rejects_untrusted_history_before_materializing_it(
    history_repo, tmp_path
):
    repo, _, _ = history_repo
    contract = contract_for(repo)
    records = await freeze_history(
        LocalGitEnvironment(repo), contract, ExtractionConfig()
    )
    records[0]["path"] = "outside-authorization.py"
    with pytest.raises(ValueError, match="outside authorization"):
        await evidence(tmp_path, contract, records)
    assert not (tmp_path / "published").exists()


def legacy_locator(content="old\n"):
    return {
        "history_artifact_id": "history-one",
        "authorized_revision_pair": {"before": "a" * 40, "after": "b" * 40},
        "revision": "a" * 40,
        "repo_relative_path": "file.py",
        "blob_digest": digest(content.encode()),
        "line_range": {"start": 1, "end": 1},
    }


@pytest.mark.parametrize("content", ["old\n", ""])
def test_v1_locator_and_inventory_keep_serialization_and_digest(content):
    locator = legacy_locator(content)
    inventory = {
        "schema_version": "1",
        "inventory_id": "original",
        "artifact_manifest_digest": "c" * 64,
        "references": [
            {
                "evidence_id": "r",
                "artifact_id": "history-one",
                "content_digest": "d" * 64,
                "kind": "retrospective",
                "locator": locator,
                "supports": ["observed"],
                "availability": "complete",
            }
        ],
    }
    original = canonical_bytes(inventory)
    original_digest = digest(original)
    read = EvidenceInventory.model_validate_json(original)
    assert canonical_bytes(read) == original
    assert digest(read) == original_digest
    assert "presence" not in read.model_dump()["references"][0]["locator"]


@pytest.mark.parametrize(
    "presence,blob,line,valid",
    [
        ("absent", None, None, True),
        ("absent", "c" * 64, None, False),
        ("absent", None, {"start": 1, "end": 1}, False),
        ("present", None, None, False),
        ("present", sha256(b"").hexdigest(), None, True),
        ("present", sha256(b"").hexdigest(), {"start": 1, "end": 1}, False),
        ("present", "c" * 64, None, False),
        ("present", "c" * 64, {"start": 1, "end": 1}, True),
    ],
)
def test_v2_locator_presence_and_empty_contract(presence, blob, line, valid):
    data = {
        **legacy_locator(),
        "presence": presence,
        "blob_digest": blob,
        "line_range": line,
    }
    if valid:
        assert RetrospectiveLocator.model_validate(data).model_dump(mode="json") == data
    else:
        with pytest.raises(ValidationError):
            RetrospectiveLocator.model_validate(data)


async def test_v1_history_bytes_preserved_and_v2_not_disguised_as_v1(
    history_repo, tmp_path
):
    repo, correct, _ = history_repo
    contract = contract_for(repo)
    record = {"revision": correct, "path": "modified.py", "content": "correct\n"}
    original = canonical_bytes(record)
    bundle = await evidence(tmp_path, contract, [record])
    artifact = next(
        a for a in bundle.artifacts if a.entry.artifact_id.startswith("history-")
    )
    assert artifact.source.read_bytes() == original
    assert artifact.entry.sha256 == digest(original)
    assert bundle.inventory.schema_version == "1"
    data = bundle.inventory.model_dump(mode="json")
    historical = next(r for r in data["references"] if r["kind"] == "retrospective")
    historical["locator"]["presence"] = "present"
    with pytest.raises(ValidationError, match="inventory version"):
        EvidenceInventory.model_validate(data)
    data["schema_version"] = "2"
    assert EvidenceInventory.model_validate(data).schema_version == "2"
    data["schema_version"] = "3"
    with pytest.raises(ValidationError):
        EvidenceInventory.model_validate(data)


async def test_absence_evidence_requires_actual_read_not_access_or_publication(
    history_repo, tmp_path
):
    repo, _, _ = history_repo
    contract = contract_for(repo)
    records = await freeze_history(
        LocalGitEnvironment(repo), contract, ExtractionConfig()
    )
    bundle = await evidence(tmp_path, contract, records)
    absent = next(
        r
        for r in bundle.inventory.references
        if r.kind == "retrospective" and r.locator.presence == "absent"
    )
    validate_references(bundle, (absent.evidence_id,))
    stream = tmp_path / "no-model-stream.jsonl"
    stream.write_text("")
    audit = audit_read_stream(
        stream,
        session(),
        bundle.manifest,
        artifact_contents={a.entry.artifact_id: a.source for a in bundle.artifacts},
    )
    assert audit.receipts == ()
    raw = tmp_path / "experience.json"
    raw.write_text(
        json.dumps(
            {
                "experiences": [
                    {
                        "experience_id": "missing-side",
                        "knowledge_kind": "contract",
                        "claim": "A historical side is absent; no executed repair is established.",
                        "evidence_refs": [absent.evidence_id],
                        "source_locations": [],
                    }
                ]
            }
        )
    )
    batch = seal_output(raw.read_bytes(), session(), bundle, read_audit=audit)
    assert batch.experiences[0].unverified_parts


@pytest.mark.parametrize(
    "variant", ["full", "no_repository_scope", "no_evolution_relation"]
)
@pytest.mark.parametrize("valid_instance", [True, False])
@pytest.mark.parametrize("matching_patch", [True, False])
def test_standard_prepare_resolves_authorized_history_without_optional_map(
    history_repo, tmp_path, monkeypatch, variant, valid_instance, matching_patch
):
    repo, correct, defective = history_repo
    native_run = subprocess.run
    observed = []

    def local_image_boundary(command, **kwargs):
        if command[0] != "docker":
            return native_run(command, **kwargs)
        observed.append(command)
        if command[1:3] == ["image", "inspect"]:
            return subprocess.CompletedProcess(
                command, 0, "sha256:" + "e" * 64 + "\n", ""
            )
        assert (
            "--network=none" in command
            and "--read-only" in command
            and "--pull=never" in command
        )
        payload = json.loads(command[-1])
        payload["root"] = str(repo)
        return native_run(
            [sys.executable, "-B", "-c", command[-2], json.dumps(payload)], **kwargs
        )

    monkeypatch.setattr(smith_history.subprocess, "run", local_image_boundary)
    dataset = tmp_path / "dataset"
    task = dataset / "case"
    (task / "tests").mkdir(parents=True)
    (task / "environment").mkdir()
    (task / "environment/Dockerfile").write_text("FROM local-fixture\n")
    (task / "task.toml").write_text('[metadata]\nrepository="owner/repo"\n')
    injection_patch = (
        git(repo, "diff", "--binary", "--no-renames", correct, defective) + "\n"
    )
    if not matching_patch:
        injection_patch = git(
            repo, "diff", "--binary", "--no-renames", defective, correct
        )
    (task / "tests/config.json").write_text(
        json.dumps(
            {
                "repo": "owner/repo",
                "instance_id": "example-instance",
                "problem_statement": "Restore the documented behavior",
                "patch": injection_patch,
            }
        )
    )
    (tmp_path / "runtime.json").write_text(
        json.dumps(
            {
                "model": {"base_url": "http://example.invalid", "model": "test"},
                "embedding": {
                    "endpoint": "http://example.invalid/embeddings",
                    "model": "test",
                },
                "installation": {"source": "npm"},
            }
        )
    )
    (tmp_path / "preset.json").write_text(
        json.dumps(
            {
                "benchmark": "swesmith",
                "runtime": "runtime.json",
                "bank_initialization": "empty",
                "method_config": {
                    "method": {"variant": variant, "consolidation": {"enabled": False}}
                },
            }
        )
    )
    output = tmp_path / "prepared"
    if not valid_instance:
        git(repo, "tag", "-d", "example-instance")
        with pytest.raises(ValueError, match="reference probe failed"):
            prepare_experiment(tmp_path / "preset.json", dataset, output)
        assert not output.exists()
        return
    if not matching_patch:
        with pytest.raises(ValueError, match="dataset injection patch"):
            prepare_experiment(tmp_path / "preset.json", dataset, output)
        assert not output.exists()
        return
    result = prepare_experiment(tmp_path / "preset.json", dataset, output)
    job = json.loads(Path(result["job_config"]).read_text())
    from evograph.runtime.solver import load_run_config

    run = load_run_config(Path(job["evograph"]["runs"][0]))
    normalized = TaskInput.model_validate_json(run.task_input.read_bytes())
    pair = normalized.history
    assert (pair.from_revision, pair.to_revision) == (correct, defective)
    assert {str(p) for p in pair.source_paths} == {
        "added.py",
        "deleted.py",
        "modified.py",
        "empty.py",
        "renamed-old.py",
        "renamed-new.py",
    }
    authorization = json.loads(
        next((output / "evograph/history-authorizations").glob("*.json")).read_text()
    )
    auth_ref = authorization.pop("authorization_ref")
    assert (
        auth_ref == pair.authorization_ref == "smith-history-" + digest(authorization)
    )
    assert authorization["image_id"] == "sha256:" + "e" * 64
    assert authorization["logical_inverse"] == {"before": defective, "after": correct}
    assert observed
    assert "diff --git" not in run.task_input.read_text()
    public = resolve_task_contract(normalized).public_projection().model_dump_json()
    assert (
        pair.authorization_ref not in public
        and correct not in public
        and defective not in public
    )


@pytest.mark.parametrize("benchmark", ["swebench", "swebenchpro"])
async def test_other_benchmarks_cannot_publish_reference_history(
    history_repo, tmp_path, benchmark
):
    repo, _, _ = history_repo
    records = await freeze_history(
        LocalGitEnvironment(repo), contract_for(repo), ExtractionConfig()
    )
    contract = resolve_task_contract(TaskInput.model_validate(task_payload(benchmark)))
    with pytest.raises(ValueError, match="unauthorized history"):
        await evidence(tmp_path, contract, records)
    with pytest.raises(ValidationError):
        TaskInput.model_validate(
            {
                **task_payload(benchmark),
                "history": contract_for(repo).history.authorized_range,
            }
        )


async def test_frozen_v1_reader_accepts_v1_and_explicitly_rejects_v2(
    history_repo, tmp_path
):
    from jsonschema import Draft202012Validator
    from jsonschema import ValidationError as JSONSchemaError

    old_schema = json.loads(
        (
            Path(__file__).parent / "fixtures/evidence-inventory-v1.schema.json"
        ).read_text()
    )
    reader = Draft202012Validator(old_schema)
    repo, correct, _ = history_repo
    contract = contract_for(repo)
    old_path = tmp_path / "old"
    old_path.mkdir()
    bundle = await evidence(
        old_path,
        contract,
        [{"revision": correct, "path": "modified.py", "content": "correct\n"}],
    )
    reader.validate(bundle.inventory.model_dump(mode="json"))
    new_path = tmp_path / "new"
    new_path.mkdir()
    records = await freeze_history(
        LocalGitEnvironment(repo), contract, ExtractionConfig()
    )
    new = await evidence(new_path, contract, records)
    with pytest.raises(JSONSchemaError):
        reader.validate(new.inventory.model_dump(mode="json"))


@pytest.mark.parametrize(
    "fault",
    [
        "null_present",
        "text_absent",
        "direction",
        "authorization",
        "incomplete",
        "duplicate",
    ],
)
async def test_invalid_v2_observations_are_rejected(history_repo, tmp_path, fault):
    repo, _, _ = history_repo
    contract = contract_for(repo)
    records = await freeze_history(
        LocalGitEnvironment(repo), contract, ExtractionConfig()
    )
    if fault == "null_present":
        records[0].update(presence="present", content=None)
    elif fault == "text_absent":
        records[0].update(presence="absent", content="")
    elif fault == "direction":
        records[0]["logical_inverse"]["before"] = records[0]["correct_revision"]
    elif fault == "authorization":
        records[0]["authorization_ref"] = "other-authorization"
    elif fault == "incomplete":
        records.pop()
    else:
        records.append(dict(records[0]))
    with pytest.raises(ValueError):
        await evidence(tmp_path, contract, records)
    assert not (tmp_path / "published").exists()


async def test_missing_git_objects_are_errors_not_absence(history_repo):
    repo, correct, _ = history_repo
    contract = contract_for(repo)
    (repo / ".git/objects" / correct[:2] / correct[2:]).unlink()
    with pytest.raises(ValueError, match="Git history query failed"):
        await freeze_history(LocalGitEnvironment(repo), contract, ExtractionConfig())


async def test_tampered_absence_artifact_does_not_validate(history_repo, tmp_path):
    repo, _, _ = history_repo
    contract = contract_for(repo)
    records = await freeze_history(
        LocalGitEnvironment(repo), contract, ExtractionConfig()
    )
    bundle = await evidence(tmp_path, contract, records)
    ref = next(
        r
        for r in bundle.inventory.references
        if r.kind == "retrospective" and r.locator.presence == "absent"
    )
    artifact = next(
        a for a in bundle.artifacts if a.entry.artifact_id == ref.artifact_id
    )
    artifact.source.write_text("{}\n")
    with pytest.raises(ValueError):
        validate_references(bundle, (ref.evidence_id,))


async def test_valid_reference_does_not_authorize_a_different_solver_checkout(
    history_repo,
):
    repo, correct, _ = history_repo
    contract = contract_for(repo)
    git(repo, "checkout", "--detach", correct)
    with pytest.raises(ValueError, match="checkout differs"):
        await freeze_history(LocalGitEnvironment(repo), contract, ExtractionConfig())


@pytest.mark.parametrize(
    "variant", ["full", "no_repository_scope", "no_evolution_relation"]
)
async def test_editor_can_read_reference_without_restoring_ablated_bank_history(
    history_repo, tmp_path, variant
):
    from evograph.configuration import EvoGraphConfig
    from evograph.runtime.editing import editor_session

    repo, _, _ = history_repo
    contract = contract_for(repo)
    records = await freeze_history(
        LocalGitEnvironment(repo), contract, ExtractionConfig()
    )
    bundle = await evidence(tmp_path, contract, records)
    config = EvoGraphConfig.model_validate(
        {"method": {"variant": variant, "consolidation": {"enabled": False}}}
    )
    spec = editor_session(
        SimpleNamespace(
            session=session(),
            contract=contract,
            learning_attempt=1,
            config=SimpleNamespace(method_config=config),
        )
    )
    manifest = spec.access_manifest
    historical = [
        a.entry.environment_path
        for a in bundle.artifacts
        if a.entry.artifact_id.startswith("history-")
    ]
    assert historical
    for path in historical:
        assert any(path.is_relative_to(root) for root in manifest.read_paths)
        assert not any(path.is_relative_to(root) for root in manifest.denied_paths)
    bank_history = contract.paths.history_package("example@1")
    denied = any(bank_history.is_relative_to(root) for root in manifest.denied_paths)
    assert denied == (variant == "no_evolution_relation")
