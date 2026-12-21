import asyncio
import io
import json
import sys
import tarfile
from pathlib import PurePosixPath
from threading import Event

import pytest

from evograph.application.publication import ExclusiveProposalPublisher
from evograph.knowledge.bank import open_bank
from evograph.knowledge.io import atomic_write, canonical_bytes
from evograph.knowledge.snapshots import SnapshotStore
from evograph.runtime import editing
from evograph.runtime.bank_transfer import unpack_output
from tests.unit.evograph.editing_support import setup_case

pytestmark = pytest.mark.unit


async def test_complete_edit_updates_all_changes_with_only_real_invocations_as_sources(
    tmp_path, monkeypatch
):
    hooks, trial, state, initial = setup_case(tmp_path, monkeypatch)
    receipt = await editing.edit_skills(hooks, trial)
    current = SnapshotStore(hooks.config.bank).audit()
    assert receipt.status == "published"
    assert (
        len(
            {n.version.node_id for n in current.graph.nodes}
            - {n.version.node_id for n in initial.graph.nodes}
        )
        == 3
    )
    assert current.active_by_skill_id["A"] == "A@2"
    assert current.active_by_skill_id["B"] == "B@2"
    derivations = {
        (e.source_node_id, e.target_node_id)
        for e in current.graph.edges
        if e not in initial.graph.edges
        if e.relation == "derivation"
    }
    assert ("A@1", "B@2") in derivations
    assert ("A@1", "A@2") not in derivations
    assert all(source == "A@1" for source, _ in derivations)
    assert (
        current.package("A@1").package_digest == initial.package("A@1").package_digest
    )
    assert state.started == 1
    assert hooks.maintenance_receipt == receipt
    assert (
        json.loads((hooks.root / "editing/commit-receipt.json").read_text())[
            "publication_id"
        ]
        == receipt.publication_id
    )


@pytest.mark.parametrize("empty", [False, True])
async def test_no_changes_make_receipt_but_empty_experience_does_not_start_model(
    tmp_path, monkeypatch, empty
):
    hooks, trial, state, initial = setup_case(
        tmp_path, monkeypatch, mode="noop", empty=empty
    )
    receipt = await editing.edit_skills(hooks, trial)
    assert receipt.status == "noop"
    assert state.started == int(not empty)
    assert SnapshotStore(hooks.config.bank).audit().graph == initial.graph


@pytest.mark.parametrize(
    "mode", ["unreadable", "timeout", "scope", "readonly", "tamper-evidence"]
)
async def test_failed_session_or_validation_never_calls_publisher(
    tmp_path, monkeypatch, mode
):
    hooks, trial, state, initial = setup_case(tmp_path, monkeypatch, mode=mode)
    calls = []

    async def forbidden(*args):
        calls.append(args)
        raise AssertionError("unvalidated proposal")

    hooks.publish_workspace = forbidden
    with pytest.raises((ValueError, TimeoutError, PermissionError)):
        await editing.edit_skills(hooks, trial)
    assert not calls
    assert hooks.maintenance_receipt is None
    assert SnapshotStore(hooks.config.bank).audit().graph == initial.graph


@pytest.mark.parametrize(
    "artifact", ["experiences.json", "sealed-inputs.json", "evidence/manifest.json"]
)
async def test_sealed_input_mutation_is_detected_before_session_start(
    tmp_path, monkeypatch, artifact
):
    hooks, trial, state, initial = setup_case(tmp_path, monkeypatch)
    path = hooks.root / "extraction" / artifact
    data = json.loads(path.read_text())
    if artifact == "experiences.json":
        data["batch_id"] = "different"
    elif artifact == "sealed-inputs.json":
        data["entries"][0]["sha256"] = "0" * 64
    else:
        data["manifest_id"] = "different"
    atomic_write(path, canonical_bytes(data))
    with pytest.raises(ValueError):
        await editing.edit_skills(hooks, trial)
    assert state.started == 0
    assert SnapshotStore(hooks.config.bank).audit().graph == initial.graph


async def test_editor_input_validation_keeps_control_responsive_and_stops_on_cancel(
    tmp_path, monkeypatch
):
    hooks, trial, state, initial = setup_case(tmp_path, monkeypatch)
    entered, release = Event(), Event()
    read_batch = editing.read_experience_batch

    def wait_for_storage(*args, **kwargs):
        entered.set()
        if not release.wait(timeout=5):
            raise TimeoutError("validation blocked the control loop")
        return read_batch(*args, **kwargs)

    monkeypatch.setattr(editing, "read_experience_batch", wait_for_storage)
    task = asyncio.create_task(editing.edit_skills(hooks, trial))
    try:
        assert await asyncio.wait_for(asyncio.to_thread(entered.wait), timeout=2)
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "print('ready')", stdout=asyncio.subprocess.PIPE
        )
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=1)
        assert stdout == b"ready\n"
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert state.started == 0
    assert hooks.maintenance_receipt is None
    assert SnapshotStore(hooks.config.bank).audit().graph == initial.graph


async def test_publisher_receives_latest_edit_baseline_and_original_solve_provenance(
    tmp_path, monkeypatch
):
    from evograph.knowledge.commit import EvolutionWriter
    from evograph.knowledge.workspace import prepare_workspace
    from tests.unit.evograph.knowledge_support import experiences, operation

    hooks, trial, state, solve = setup_case(tmp_path, monkeypatch, mode="noop")
    store = open_bank(hooks.config.bank)
    concurrent = prepare_workspace(
        solve,
        repo_id=hooks.contract.repository.repo_id,
        selected_node_ids=("A@1",),
        destination=tmp_path / "concurrent",
        workspace_id="concurrent",
        maintenance_round_id="round",
        experiences=experiences(),
    )
    (concurrent.root / "output/A/new.txt").write_text("published during reflection")
    EvolutionWriter(store).maintenance(
        operation("concurrent"), concurrent, invoked_node_ids=()
    )
    latest = store.head().snapshot_id
    calls = []

    async def publish(op, workspace):
        calls.append(op)
        assert workspace.manifest.editing_baseline.snapshot_id == latest
        assert (
            workspace.manifest.invocation_provenance.snapshot_id
            == solve.graph.snapshot_id
        )
        assert workspace.manifest.invocation_provenance.selected_node_ids == (
            "A@1",
            "B@1",
        )
        assert (
            workspace.root / "input/A/new.txt"
        ).read_text() == "published during reflection"
        return await ExclusiveProposalPublisher(
            store, hooks.invocations.invoked_node_ids
        )(op, workspace)

    hooks.publish_workspace = publish
    receipt = await editing.edit_skills(hooks, trial)
    assert receipt.status == "noop"
    assert len(calls) == 1


async def test_receipt_is_retained_if_post_commit_archive_upload_fails(
    tmp_path, monkeypatch
):
    hooks, trial, _, _ = setup_case(tmp_path, monkeypatch)
    publish = hooks._publish

    async def fail_after_commit(name, *args, **kwargs):
        if name == "commit-receipt.json":
            raise OSError("upload unavailable")
        await publish(name, *args, **kwargs)

    hooks._publish = fail_after_commit
    with pytest.raises(OSError):
        await editing.edit_skills(hooks, trial)
    assert hooks.maintenance_receipt.status == "published"
    assert SnapshotStore(hooks.config.bank).audit().active_by_skill_id["A"] == "A@2"


@pytest.mark.parametrize("privilege", ["verifier", "unrestricted"])
async def test_editor_refuses_exposed_evaluation_privileges(
    tmp_path, monkeypatch, privilege
):
    hooks, trial, state, _ = setup_case(tmp_path, monkeypatch)
    if privilege == "verifier":
        hooks.isolation.git.verifier_open = True
    else:
        hooks.isolation.restricted = False
    with pytest.raises(RuntimeError, match="verifier privileges"):
        await editing.edit_skills(hooks, trial)
    assert state.started == 0


def test_editor_session_has_fresh_identity_and_output_only_write_authority(
    tmp_path, monkeypatch
):
    hooks, _, _, _ = setup_case(tmp_path, monkeypatch)
    first, second = editing.editor_session(hooks), editing.editor_session(hooks)
    assert first.session_id != second.session_id != hooks.session.session_id
    assert first.access_manifest.write_paths == (hooks.contract.paths.bank_output,)
    assert hooks.contract.repository.logical_root in first.access_manifest.denied_paths
    assert PurePosixPath(first.cwd) in first.access_manifest.read_paths
    assert first.cwd != hooks.session.cwd
    custom = hooks.config.method_config.model_copy(
        update={
            "execution": hooks.config.method_config.execution.model_copy(
                update={"skill_edit_timeout_sec": 37}
            )
        }
    )
    hooks.config = hooks.config.model_copy(update={"method_config": custom})
    assert editing.editor_session(hooks).timeout_sec == 37


@pytest.mark.parametrize(
    "path,link",
    [
        ("../outside", None),
        ("/outside", None),
        ("output/pkg/link", "/outside"),
        ("output/pkg/link/child", "inside"),
    ],
)
def test_collected_archive_cannot_write_outside_output_tree(tmp_path, path, link):
    archive = tmp_path / "output.tar"
    with tarfile.open(archive, "w") as stream:
        if link is not None:
            member = tarfile.TarInfo("output/pkg/link")
            member.type = tarfile.SYMTYPE
            member.linkname = link
            stream.addfile(member)
        member = tarfile.TarInfo(path)
        member.size = 1
        stream.addfile(member, io.BytesIO(b"x"))
    with pytest.raises(ValueError):
        unpack_output(archive, tmp_path / "download")
    assert not (tmp_path / "outside").exists()


async def test_maintenance_workspace_excludes_unselected_retrieval_anchors(
    tmp_path, monkeypatch
):
    hooks, trial, state, _ = setup_case(
        tmp_path, monkeypatch, mode="noop", selected=("A@1",)
    )
    hooks.reuse = hooks.reuse.model_copy(
        update={
            "retrieval": hooks.reuse.retrieval.model_copy(
                update={"anchors": ("A@1", "B@1")}
            )
        }
    )
    receipt = await editing.edit_skills(hooks, trial)
    assert receipt.status == "noop"
    assert state.workspace.manifest.selected_node_ids == ("A@1",)
    assert {p.node_id for p in state.workspace.manifest.editable} == {"A@1"}
    assert state.workspace.manifest.invocation_provenance.selected_node_ids == ("A@1",)
