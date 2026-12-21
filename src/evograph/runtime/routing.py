from __future__ import annotations

from evograph.runtime.session_backend import session_backend

from pathlib import Path, PurePosixPath
from typing import Annotated, override
from uuid import uuid4

from pydantic import Field

from evograph.claude.installation import install_claude, python_command
from evograph.claude.learning import LearningRunner
from evograph.claude.session import AccessManifest, SessionSpec
from evograph.domain.base import ContractModel
from evograph.domain.evidence import ArtifactEntry, ArtifactManifest
from evograph.evidence.paths import PathRegistry
from evograph.evidence.reads import audit_reads
from evograph.knowledge.io import atomic_write, canonical_bytes, digest
from evograph.runtime.bank_transfer import OutputTreeTransfer
from evograph.integrations.harbor.resources import ManagedDockerEnvironment
from evograph.runtime.cleanup import finish_owned_resource
from evograph.runtime.transport import ArtifactTransport
from harbor.models.task.config import EnvironmentConfig
from harbor.models.trial.paths import TrialPaths


class RouterConfig(ContractModel):
    timeout_sec: Annotated[float, Field(gt=0, allow_inf_nan=False)] = 120
    max_output_bytes: Annotated[int, Field(strict=True, gt=0)] = 1_000_000


ROUTING_ROOT = PurePosixPath("/evograph/routing")
ROUTING_OUTPUT = ROUTING_ROOT / "output/selection.json"

_SETUP = r"""
import json,os,pathlib,pwd,subprocess,sys
p=json.loads(sys.argv[1]);user='evograph'
subprocess.run(['useradd','--create-home','--shell','/bin/bash',user],check=True)
uid=pwd.getpwnam(user).pw_uid
for name in ['/app','/evograph','/evograph/sessions','/home/evograph/.local/bin']:
    pathlib.Path(name).mkdir(parents=True,exist_ok=True)
if p.get('executable'):
    pathlib.Path('/home/evograph/.local/bin/claude').symlink_to(p['executable'])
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


class RouterRunner(LearningRunner):
    @override
    def parameters(self, spec):
        if spec.role != "router" or spec.expected_outputs != (ROUTING_OUTPUT,):
            raise ValueError("invalid router session output contract")
        allowed = [f"Read(/{path}/**)" for path in spec.access_manifest.read_paths]
        allowed += [f"Edit(/{path}/**)" for path in spec.access_manifest.write_paths]
        denied = [
            f"{tool}(/{path}/**)"
            for tool in ("Read", "Edit")
            for path in spec.access_manifest.denied_paths
        ]
        return self.session_parameters(spec, allowed, denied)


def create_environment(config, archive, session_id):
    paths = TrialPaths(archive / "environment")
    paths.mkdir()
    definition = archive / "environment-definition"
    definition.mkdir(exist_ok=True)
    return ManagedDockerEnvironment(
        environment_dir=definition,
        environment_name="evograph-router",
        session_id=session_id,
        resource_registry=str(
            getattr(config, "resource_registry", None)
            or config.output_dir / "resources"
        ),
        resource_archive=str(archive),
        resource_scope=str(config.output_dir),
        trial_paths=paths,
        task_env_config=EnvironmentConfig(docker_image="python:3.12"),
        bridge=config.network.model_copy(update={"published_ports": ()}).model_dump(
            mode="json"
        ),
    )


def read_selection(tree: Path, *, max_bytes: int) -> str:
    output = tree / "output"
    selection = output / "selection.json"
    if output.is_symlink() or not output.is_dir():
        raise ValueError("router output must be a regular directory")
    if selection.is_symlink() or not selection.is_file():
        raise ValueError("router requires a regular selection.json")
    if {path.name for path in output.iterdir()} != {"selection.json"}:
        raise ValueError("router output must contain only selection.json")
    if selection.stat().st_size > max_bytes:
        raise ValueError("router selection exceeds output size limit")
    return selection.read_text(encoding="utf-8")


class ClaudeCodeRouterBackend:
    def __init__(self, config, archive: Path, rollout_id: str, attempt_id: str):
        self.config, self.archive = config, archive
        self.rollout_id, self.attempt_id = rollout_id, attempt_id
        self.tree = archive / "workspace"
        self.prepared = self.started = False
        self.paths: dict[str, str] = {}

    async def prepare(self, snapshot, retrieval):
        if self.prepared:
            raise RuntimeError("router candidates were already prepared")
        if snapshot.graph.snapshot_id != retrieval.snapshot_id:
            raise ValueError("router candidates belong to another snapshot")
        for name in ("candidates", "output"):
            (self.tree / name).mkdir(parents=True, exist_ok=False)
        for node in retrieval.candidate_graph.nodes:
            node_id = node.version.node_id
            snapshot.materialize(
                node_id, self.tree / "candidates" / node_id, readonly=True
            )
            self.paths[node_id] = str(ROUTING_ROOT / "candidates" / node_id)
        self.prepared = True
        return dict(self.paths)

    async def complete(self, system: str, user: str) -> str:
        if not self.prepared or self.started:
            raise RuntimeError("router requires one prepared, fresh session")
        self.started = True
        atomic_write(self.tree / "input.json", user.encode("utf-8"))
        prompt = system + "\n\n" + user
        atomic_write(self.archive / "prompt.txt", prompt.encode("utf-8"))
        identity = str(uuid4())
        directory = PurePosixPath("/evograph/sessions/router") / identity
        spec = SessionSpec(
            role="router",
            session_id=identity,
            rollout_id=self.rollout_id,
            attempt_id=self.attempt_id,
            executable_path=self.config.installation.executable_path,
            cli_version=self.config.installation.version,
            model_config_ref="router-model",
            cwd="/app",
            user="evograph",
            group="evograph",
            home=PurePosixPath("/home/evograph"),
            claude_config_dir=directory / "config",
            tool_profile="router-candidates-only",
            access_manifest=AccessManifest(
                read_paths=(ROUTING_ROOT,),
                write_paths=(ROUTING_ROOT / "output",),
                denied_paths=tuple(
                    PurePosixPath(p) for p in ("/logs", "/root", "/proc", "/tmp")
                ),
            ),
            user_prompt_path=directory / "user.txt",
            stdout_path=directory / "stdout.txt",
            stderr_path=directory / "stderr.txt",
            stream_path=directory / "stream.jsonl",
            timeout_sec=self.config.router.timeout_sec,
            expected_outputs=(ROUTING_OUTPUT,),
        )
        environment = create_environment(
            self.config, self.archive, "router-" + uuid4().hex
        )
        atomic_write(
            self.archive / "environment.json",
            canonical_bytes({"session_id": environment.session_id}),
        )
        try:
            await environment.start(force_build=False)
            installed = None
            if session_backend() is None:
                installed = await install_claude(environment, self.config.installation)
                atomic_write(
                    self.archive / "installation.json", canonical_bytes(installed)
                )
            result = await environment.exec(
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
            if result.return_code:
                raise RuntimeError("router environment setup failed")
            transport = ArtifactTransport(
                environment,
                PathRegistry(),
                timeout_sec=self.config.transfer_timeout_sec,
            )
            transfer = OutputTreeTransfer(transport, self.tree, ROUTING_ROOT)
            await transfer.publish(spec)

            def entry(path, target, name):
                return ArtifactEntry(
                    artifact_id=name,
                    environment_path=target,
                    sha256=digest(path.read_bytes()),
                    byte_count=path.stat().st_size,
                    media_type="text/plain",
                    schema_version=None,
                    produced_by_session=None,
                    rollout_id=self.rollout_id,
                    attempt_id=self.attempt_id,
                    readable_by_roles=("router",),
                )

            await transport.upload_file(
                self.archive / "prompt.txt",
                entry(self.archive / "prompt.txt", spec.user_prompt_path, "prompt"),
            )
            manifest = ArtifactManifest(
                manifest_id="router-inputs",
                rollout_id=self.rollout_id,
                entries=(
                    entry(
                        self.tree / "input.json",
                        ROUTING_ROOT / "input.json",
                        "router-input",
                    ),
                )
                + tuple(
                    entry(
                        self.tree / "candidates" / node_id / "SKILL.md",
                        PurePosixPath(remote) / "SKILL.md",
                        f"candidate-{index}",
                    )
                    for index, (node_id, remote) in enumerate(self.paths.items())
                ),
            )
            await transport.probe_session(
                spec,
                manifest,
                readonly_paths=(
                    ROUTING_ROOT / "candidates",
                    ROUTING_ROOT / "input.json",
                ),
                writable_paths=(ROUTING_ROOT / "output",),
            )

            async def quiesce():
                result = await environment.exec(
                    python_command(_QUIESCE, {}), user="root", timeout_sec=60
                )
                if result.return_code:
                    raise RuntimeError("could not stop router processes")

            runner = RouterRunner(
                self.config.installation.model_copy(
                    update={
                        "sha256": installed.sha256
                        if installed
                        else self.config.installation.sha256
                    }
                ),
                self.config.model,
                self.archive / "session",
            )
            runner.quiesce = quiesce
            await runner.prepare(environment, spec)
            await runner.run(environment, spec)
            reads = audit_reads(
                self.archive / "session/stream.jsonl",
                spec,
                manifest,
                artifact_contents={
                    "router-input": self.tree / "input.json",
                    **{
                        f"candidate-{index}": self.tree
                        / "candidates"
                        / node
                        / "SKILL.md"
                        for index, node in enumerate(self.paths)
                    },
                },
            )
            atomic_write(
                self.archive / "read-receipts.json",
                canonical_bytes(
                    {"receipts": [item.model_dump(mode="json") for item in reads]}
                ),
            )
            await transfer.collect(
                self.archive / "transfer",
                max_bytes=self.config.router.max_output_bytes,
                max_entries=2,
            )
            return read_selection(
                self.tree, max_bytes=self.config.router.max_output_bytes
            )
        finally:
            await finish_owned_resource(environment, self.archive)
