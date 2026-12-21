import json
from contextlib import nullcontext


from types import SimpleNamespace


from typing import cast


from tests.unit.evograph.knowledge_support import experiences, package


from tests.unit.evograph.test_solver import configured_run, routed


from evograph.benchmarks import resolve_task_contract


from evograph.domain.evidence import ArtifactEntry, ArtifactManifest


from evograph.domain.task import TaskInput


from evograph.knowledge.io import atomic_write, canonical_bytes, digest


from evograph.runtime import editing


from evograph.runtime.extraction import ExtractionConfig


from evograph.runtime.journal import JournalWriter


from evograph.runtime.solver import SolverHooks, make_solver_session


from evograph.runtime.trial import EvoGraphSingleStepTrial


def read_events(path, data):
    text = data.decode()
    return [
        {"type": "system", "message": "native progress status"},
        {
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "name": "Read",
                        "id": "read-exp",
                        "input": {"file_path": str(path)},
                    }
                ]
            }
        },
        {
            "message": {
                "content": [
                    {"type": "tool_result", "tool_use_id": "read-exp", "content": text}
                ]
            },
            "tool_use_result": {
                "file": {
                    "filePath": str(path),
                    "startLine": 1,
                    "numLines": len(text.split("\n")),
                    "totalLines": len(text.split("\n")),
                    "content": text,
                }
            },
        },
    ]


def setup_case(
    tmp_path, monkeypatch, *, mode="update", empty=False, selected=("A@1", "B@1")
):
    config, snapshot = configured_run(tmp_path)
    config = config.model_copy(
        update={"extraction": ExtractionConfig(), "editing": editing.EditingConfig()}
    )
    contract = resolve_task_contract(
        TaskInput.model_validate_json(config.task_input.read_bytes())
    )
    session = make_solver_session(config, contract, "rollout")
    evidence = ArtifactManifest(
        manifest_id="evidence", rollout_id="rollout", entries=()
    )
    batch = experiences(0 if empty else 1).model_copy(
        update={"evidence_manifest_digest": digest(evidence)}
    )
    source = config.output_dir / "extraction/experiences.json"
    atomic_write(source, canonical_bytes(batch))
    entry = ArtifactEntry(
        artifact_id="experiences",
        environment_path=contract.paths.experiences,
        sha256=digest(source.read_bytes()),
        byte_count=source.stat().st_size,
        media_type="application/json",
        schema_version="1",
        produced_by_session=batch.producer_session_id,
        rollout_id="rollout",
        attempt_id="extract-1",
        readable_by_roles=("extract", "edit"),
    )
    manifest = ArtifactManifest(
        manifest_id="sealed", rollout_id="rollout", entries=(entry,)
    )
    atomic_write(source.parent / "sealed-inputs.json", canonical_bytes(manifest))
    atomic_write(source.parent / "evidence/manifest.json", canonical_bytes(evidence))
    state = SimpleNamespace(started=0, probes=0, workspace=None)

    async def quiesce():
        pass

    async def probe(*args, **kwargs):
        state.probes += 1
        if mode == "unreadable":
            raise PermissionError("experience unreadable")
        if mode == "tamper-evidence" and state.probes > 1:
            raise ValueError("artifact digest mismatch")
        return SimpleNamespace(
            effective_uid=10001,
            checked_artifact_ids=("experiences",),
            readonly_paths=(),
            writable_paths=(),
        )

    async def publish(name, data, *args, **kwargs):
        atomic_write(config.output_dir / "public" / name, data)

    hooks = SimpleNamespace(
        evidence_contents={},
        config=config,
        contract=contract,
        session=session,
        root=config.output_dir,
        experience_batch=batch,
        transport=SimpleNamespace(probe_session=probe),
        isolation=SimpleNamespace(
            quiesce=quiesce,
            learning_phase=lambda spec: nullcontext(),
            restricted=True,
            git=SimpleNamespace(verifier_open=False),
        ),
        invocations=SimpleNamespace(invoked_node_ids=("A@1",) if selected else ()),
        reuse=routed(snapshot, selected),
        journal=JournalWriter(
            config.output_dir / "stages.json",
            rollout_id="rollout",
            attempt_id=session.attempt_id,
        ),
        _publish=publish,
        editing_started=False,
        maintenance_receipt=None,
        publish_workspace=None,
        learning_attempt=1,
    )

    class Transfer:
        def __init__(self, transport, workspace):
            state.workspace = workspace

        async def publish(self, spec):
            pass

        async def collect(self, *args, **kwargs):
            pass

    class Runner:
        def __init__(self, installation, model, archive):
            self.archive = archive

        async def prepare(self, env, spec):
            pass

        async def run(self, env, spec):
            state.started += 1
            if mode == "timeout":
                raise TimeoutError("editor timed out")
            events = read_events(contract.paths.experiences, source.read_bytes())
            write = {
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "name": "Write",
                            "id": "write",
                            "input": {
                                "file_path": str(
                                    contract.paths.bank_output / "A/resource.txt"
                                ),
                                "content": "new",
                            },
                        }
                    ]
                }
            }
            if mode == "before-read":
                events.insert(0, write)
            elif mode == "missing-read":
                events = [write]
            else:
                events.append(write)
            atomic_write(
                self.archive / "stream.jsonl",
                "".join(json.dumps(e) + "\n" for e in events).encode(),
            )
            if mode not in ("noop", "create-only"):
                (state.workspace.root / "output/A/resource.txt").write_text(
                    "new resource"
                )
            if mode == "update":
                (state.workspace.root / "output/B/resource.txt").write_text(
                    "selected but uncalled"
                )
                package(state.workspace.root / "output/new", scope="owner/repo")
            if mode == "create-only":
                package(state.workspace.root / "output/new", scope="owner/repo")
            if mode == "scope":
                p = state.workspace.root / "output/A/SKILL.md"
                p.write_text(
                    p.read_text().replace("scope: general", "scope: owner/repo")
                )
            if mode == "readonly":
                p = state.workspace.root / "input/A/SKILL.md"
                p.chmod(0o644)
                p.write_text("corrupt")

    monkeypatch.setattr(editing, "BankTransfer", Transfer)
    monkeypatch.setattr(editing, "EditingRunner", Runner)
    return (
        cast(SolverHooks, hooks),
        cast(EvoGraphSingleStepTrial, SimpleNamespace(agent_environment=None)),
        state,
        snapshot,
    )
