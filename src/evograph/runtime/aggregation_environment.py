from __future__ import annotations

from evograph.runtime.session_backend import session_backend

from pathlib import Path, PurePosixPath
from typing import Annotated, override
from uuid import uuid4

from pydantic import Field, model_validator

from evograph.claude.installation import install_claude, python_command
from evograph.claude.learning import LearningRunner
from evograph.claude.session import AccessManifest, SessionSpec
from evograph.domain.base import ContractModel
from evograph.domain.evidence import ArtifactEntry, ArtifactManifest
from evograph.domain.skill import VersionNodeId, scope_key
from evograph.evidence.paths import PathRegistry
from evograph.evidence.reads import audit_reads
from evograph.knowledge.authoring import finalize_package
from evograph.knowledge.io import atomic_write, canonical_bytes, digest
from evograph.knowledge.snapshots import SnapshotStore
from evograph.methods.policy import MethodVariant
from evograph.prompts.bundle import consolidation_template
from evograph.prompts.render import render_prompt
from evograph.runtime.bank_transfer import OutputTreeTransfer
from evograph.integrations.harbor.resources import (
    ManagedDockerEnvironment,
    ResourceRegistry,
)
from evograph.runtime.cleanup import finish_owned_resource
from evograph.runtime.transport import ArtifactTransport
from harbor.models.task.config import EnvironmentConfig
from harbor.models.trial.paths import TrialPaths

AGGREGATION_IMAGE = "python:3.12"


class MergeSubset(ContractModel):
    sources: tuple[VersionNodeId, ...]
    package: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$")]

    @model_validator(mode="after")
    def distinct_sources(self):
        if len(self.sources) < 2 or len(set(self.sources)) != len(self.sources):
            raise ValueError(
                "each merge requires at least two distinct source versions"
            )
        return self


class MergeDecision(ContractModel):
    merges: tuple[MergeSubset, ...]

    @model_validator(mode="after")
    def disjoint_subsets(self):
        sources = [n for merge in self.merges for n in merge.sources]
        if len(set(sources)) != len(sources):
            raise ValueError("merge subsets must be disjoint")
        packages = [merge.package for merge in self.merges]
        if len(set(packages)) != len(packages):
            raise ValueError("each merge requires its own replacement package")
        return self


class ConsolidationRunner(LearningRunner):
    @override
    def parameters(self, spec):
        if spec.role != "consolidate" or len(spec.access_manifest.write_paths) != 1:
            raise ValueError("invalid aggregation role")
        allowed = [f"Read(/{p}/**)" for p in spec.access_manifest.read_paths]
        allowed += [f"Edit(/{p}/**)" for p in spec.access_manifest.write_paths]
        denied = [
            f"{t}(/{p}/**)"
            for t in ("Read", "Edit")
            for p in spec.access_manifest.denied_paths
        ]
        return self.session_parameters(spec, allowed, denied)


def create_environment(config, archive, session_id):
    paths = TrialPaths(archive / "environment")
    paths.mkdir()
    environment_dir = archive / "environment-definition"
    environment_dir.mkdir(exist_ok=True)
    return ManagedDockerEnvironment(
        environment_dir=environment_dir,
        environment_name="evograph-aggregation",
        session_id=session_id,
        resource_registry=str(
            getattr(config, "resource_registry", None)
            or config.output_dir / "resources"
        ),
        resource_archive=str(archive),
        resource_scope=str(archive),
        trial_paths=paths,
        task_env_config=EnvironmentConfig(docker_image=AGGREGATION_IMAGE),
        bridge=config.network.model_copy(update={"published_ports": ()}).model_dump(
            mode="json"
        ),
    )


async def cleanup_abandoned(config, archive):
    registry = ResourceRegistry(
        getattr(config, "resource_registry", None) or config.output_dir / "resources"
    )
    await registry.recover(archive, recursive=True)


_SETUP = r"""
import json,os,pathlib,pwd,subprocess,sys
p=json.loads(sys.argv[1]);user='evograph'
subprocess.run(['useradd','--create-home','--shell','/bin/bash',user],check=True)
uid=pwd.getpwnam(user).pw_uid
for name in ['/app','/evograph','/evograph/sessions','/home/evograph/.local/bin']:
    path=pathlib.Path(name);path.mkdir(parents=True,exist_ok=True)
if p.get('executable'):
    path=pathlib.Path('/home/evograph/.local/bin/claude');path.symlink_to(p['executable'])
if p.get('executable'):
    pathlib.Path('/usr/local/bin/claude').symlink_to(p['executable'])
for name in ['/home/evograph/.local','/home/evograph/.local/bin']:
    os.chown(name,uid,uid)
"""

_QUIESCE = r"""
import os,pathlib,pwd,signal
uid=pwd.getpwnam('evograph').pw_uid
for path in pathlib.Path('/proc').iterdir():
    if path.name.isdigit():
        try:
            if path.stat().st_uid==uid:os.kill(int(path.name),signal.SIGKILL)
        except (FileNotFoundError,ProcessLookupError):pass
"""


def read_proposal(store, tree: Path, sources: tuple[str, ...], variant: MethodVariant):
    output = tree / "output"
    decision_path = output / "decision.json"
    if decision_path.is_symlink() or not decision_path.is_file():
        raise ValueError("aggregation requires a regular decision.json")
    decision = MergeDecision.model_validate_json(decision_path.read_bytes())
    names = {p.name for p in output.iterdir()}
    if names != {"decision.json", *(m.package for m in decision.merges)}:
        raise ValueError(
            "output must contain exactly decision.json and declared packages"
        )
    if not set(n for m in decision.merges for n in m.sources) <= set(sources):
        raise ValueError("Agent selected sources outside its candidate")
    replacements = []
    for merge in decision.merges:
        package = output / merge.package
        if package.is_symlink() or not package.is_dir():
            raise ValueError("replacement must be a regular package directory")
        finalize_package(package, variant)
        manifest = store.packages.ingest(package)
        metadata = store.packages.frontmatter(manifest.package_digest)
        replacements.append(
            {
                "sources": sorted(merge.sources),
                "path": str(package.resolve()),
                "package_digest": manifest.package_digest,
                "scope": scope_key(metadata),
            }
        )
    return {"status": "merge" if replacements else "skip", "merges": replacements}


async def propose_merge(
    config, policy, *, base_snapshot_id, sources, context, archive, rollout_id
):
    store = SnapshotStore(config.bank)
    frozen = store.load(base_snapshot_id)
    nodes = {n.version.node_id: n for n in frozen.graph.nodes}
    tree = archive / "workspace"
    for name in ("input", "history", "output"):
        (tree / name).mkdir(parents=True, exist_ok=False)
    for node_id in context["package_nodes"]:
        version = nodes[node_id].version
        location = "input" if node_id in sources else "history"
        frozen.packages.materialize(
            version.package_digest, tree / location / node_id, expected_version=version
        )
    model_context = context
    if config.method_config.method.variant == "no_repository_scope":
        model_context = {key: value for key, value in context.items() if key != "scope"}
        model_context["nodes"] = [
            {
                **node,
                "version": {
                    key: value
                    for key, value in node["version"].items()
                    if key != "scope"
                },
            }
            for node in context["nodes"]
        ]
    atomic_write(tree / "context.json", canonical_bytes(model_context))
    remote = PurePosixPath("/evograph/aggregation")
    identity = str(uuid4())
    directory = PurePosixPath("/evograph/sessions") / identity
    spec = SessionSpec(
        role="consolidate",
        session_id=identity,
        rollout_id=rollout_id,
        attempt_id="aggregation-1",
        executable_path=config.installation.executable_path,
        cli_version=config.installation.version,
        model_config_ref="aggregation-model",
        cwd="/app",
        user="evograph",
        group="evograph",
        home=PurePosixPath("/home/evograph"),
        claude_config_dir=directory / "config",
        tool_profile="consolidate-bank-only",
        access_manifest=AccessManifest(
            read_paths=(remote,),
            write_paths=(remote / "output",),
            denied_paths=tuple(
                PurePosixPath(p) for p in ("/logs", "/root", "/proc", "/tmp")
            ),
        ),
        user_prompt_path=directory / "user.txt",
        stdout_path=directory / "stdout.txt",
        stderr_path=directory / "stderr.txt",
        stream_path=directory / "stream.jsonl",
        timeout_sec=policy.consolidation_timeout_sec,
        expected_outputs=(),
    )
    prompt = render_prompt(
        consolidation_template(config),
        {
            "sources": sources,
            "input": str(remote / "input"),
            "history": str(remote / "history"),
            "output": str(remote / "output"),
        },
    )
    atomic_write(archive / "prompt.txt", prompt.encode())
    environment = create_environment(config, archive, "aggregation-" + uuid4().hex)
    atomic_write(
        archive / "environment.json",
        canonical_bytes({"session_id": environment.session_id}),
    )
    try:
        await environment.start(force_build=False)
        installed = None
        if session_backend() is None:
            installed = await install_claude(environment, config.installation)
            atomic_write(archive / "installation.json", canonical_bytes(installed))
        setup = await environment.exec(
            python_command(
                _SETUP,
                {
                    "executable": str(spec.executable_path)
                    if session_backend() is None
                    else None
                },
            ),
            user="root",
            timeout_sec=60,
        )
        if setup.return_code:
            raise RuntimeError(
                "aggregation environment setup failed: " + (setup.stderr or "")
            )
        transport = ArtifactTransport(
            environment, PathRegistry(), timeout_sec=config.transfer_timeout_sec
        )
        transfer = OutputTreeTransfer(transport, tree, remote)
        await transfer.publish(spec)

        def entry(path, target, name):
            return ArtifactEntry(
                artifact_id=name,
                environment_path=target,
                sha256=digest(path.read_bytes()),
                byte_count=path.stat().st_size,
                media_type="text/markdown",
                schema_version=None,
                produced_by_session=None,
                rollout_id=rollout_id,
                attempt_id=spec.attempt_id,
                readable_by_roles=("consolidate",),
            )

        await transport.upload_file(
            archive / "prompt.txt",
            entry(archive / "prompt.txt", spec.user_prompt_path, "prompt"),
        )
        manifest = ArtifactManifest(
            manifest_id="merge-inputs",
            rollout_id=rollout_id,
            entries=tuple(
                entry(
                    tree / "input" / n / "SKILL.md",
                    remote / "input" / n / "SKILL.md",
                    f"source-{i}",
                )
                for i, n in enumerate(sources)
            ),
        )
        await transport.probe_session(
            spec,
            manifest,
            readonly_paths=(remote / "input", remote / "history"),
            writable_paths=(remote / "output",),
        )

        async def quiesce():
            result = await environment.exec(
                python_command(_QUIESCE, {}), user="root", timeout_sec=60
            )
            if result.return_code:
                raise RuntimeError("could not stop aggregation processes")

        runner = ConsolidationRunner(
            config.installation.model_copy(
                update={
                    "sha256": installed.sha256
                    if installed
                    else config.installation.sha256
                }
            ),
            config.model,
            archive / "session",
        )
        runner.quiesce = quiesce
        await runner.prepare(environment, spec)
        await runner.run(environment, spec)
        reads = audit_reads(
            archive / "session/stream.jsonl",
            spec,
            manifest,
            artifact_contents={
                f"source-{i}": tree / "input" / node / "SKILL.md"
                for i, node in enumerate(sources)
            },
        )
        atomic_write(
            archive / "read-receipts.json",
            canonical_bytes({"receipts": [r.model_dump(mode="json") for r in reads]}),
        )
        editing = config.editing
        await transfer.collect(
            archive / "transfer",
            max_bytes=editing.max_output_bytes if editing else 16_000_000,
            max_entries=editing.max_output_entries if editing else 10000,
        )
        proposal = read_proposal(
            store, tree, sources, config.method_config.method.variant
        )
        for replacement in proposal["merges"]:
            if replacement.pop("scope") != scope_key(nodes[sources[0]].version):
                raise ValueError("aggregation changed scope")
        return proposal
    finally:
        await finish_owned_resource(environment, archive)
