from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Protocol

from pydantic import BaseModel

from evograph.claude.session import SessionSpec
from evograph.domain.evidence import AgentRole, ArtifactEntry, ArtifactManifest
from evograph.domain.experience import ExperienceBatch
from evograph.knowledge.io import atomic_write, canonical_bytes, digest
from evograph.runtime.journal import JournalWriter
from evograph.runtime.transport import ArtifactTransport, TransferEnvironment


@dataclass(frozen=True)
class LocalArtifact:
    source: Path
    entry: ArtifactEntry


class FreshSessionRunner(Protocol):
    async def prepare(
        self, environment: TransferEnvironment, spec: SessionSpec
    ) -> None: ...

    async def run(
        self, environment: TransferEnvironment, spec: SessionSpec
    ) -> None: ...


@dataclass(frozen=True)
class EditorAccess:
    readonly_paths: tuple[PurePosixPath, ...] = ()
    writable_paths: tuple[PurePosixPath, ...] = ()
    artifacts: tuple[LocalArtifact, ...] = ()


EditorPreparation = Callable[[ExperienceBatch], Awaitable[EditorAccess]]
EditorCompletion = Callable[[ExperienceBatch], Awaitable[None]]


class FileHandoff:
    def __init__(
        self,
        transport: ArtifactTransport,
        *,
        extract: SessionSpec,
        edit: SessionSpec,
        runner: FreshSessionRunner,
        archive_root: Path,
        journal: JournalWriter,
        prepare_editor: EditorPreparation,
        complete: EditorCompletion,
    ) -> None:
        if (extract.role, edit.role) != ("extract", "edit"):
            raise ValueError("handoff requires extract and edit session roles")
        if (extract.rollout_id, extract.attempt_id) != (
            edit.rollout_id,
            edit.attempt_id,
        ):
            raise ValueError("learning sessions must share the rollout and attempt")
        if extract.cwd != edit.cwd:
            raise ValueError(
                "learning sessions must use the same native repository root"
            )
        if extract.session_id == edit.session_id:
            raise ValueError("extract and edit must use distinct fresh session IDs")
        if extract.claude_config_dir == edit.claude_config_dir:
            raise ValueError(
                "learning sessions must not share a configuration directory"
            )
        if (journal.value.rollout_id, journal.value.attempt_id) != (
            extract.rollout_id,
            extract.attempt_id,
        ):
            raise ValueError("journal belongs to a different attempt")
        raw_path = transport.paths.raw_experiences(extract.attempt_id)
        if extract.expected_outputs != (raw_path,):
            raise ValueError(
                "extract output must be the registered attempt-specific raw file"
            )
        for spec in (extract, edit):
            if spec.user in {"root", "0"}:
                raise ValueError("learning sessions require a non-root user")
            directory = transport.paths.session_directory(spec.role, spec.session_id)
            for path in (
                spec.stdout_path,
                spec.stderr_path,
                spec.stream_path,
                spec.claude_config_dir,
            ):
                if not path.is_relative_to(directory):
                    raise ValueError(
                        "session logs and configuration must use its private directory"
                    )
        self.transport = transport
        self.extract = extract
        self.edit = edit
        self.runner = runner
        self.archive_root = archive_root
        self.journal = journal
        self.prepare_editor = prepare_editor
        self.complete = complete
        self.batch: ExperienceBatch | None = None
        self._started = False

    def _manifest(
        self, entries: tuple[ArtifactEntry, ...], name: str
    ) -> ArtifactManifest:
        return ArtifactManifest(
            manifest_id=name, rollout_id=self.extract.rollout_id, entries=entries
        )

    async def _publish(self, artifacts: tuple[LocalArtifact, ...]) -> None:
        for artifact in artifacts:
            if (artifact.entry.rollout_id, artifact.entry.attempt_id) != (
                self.extract.rollout_id,
                self.extract.attempt_id,
            ):
                raise ValueError("artifact belongs to a different rollout or attempt")
            await self.transport.upload_file(artifact.source, artifact.entry)

    async def _prepare(self, spec: SessionSpec) -> None:
        await asyncio.wait_for(
            self.runner.prepare(self.transport.environment, spec), spec.timeout_sec
        )

    async def _run(self, spec: SessionSpec) -> None:
        await asyncio.wait_for(
            self.runner.run(self.transport.environment, spec), spec.timeout_sec
        )

    async def run(self, inputs: tuple[LocalArtifact, ...]) -> ExperienceBatch:
        if self._started:
            raise RuntimeError("handoff attempt may run only once")
        self._started = True
        manifest = self._manifest(
            tuple(item.entry for item in inputs), "reflection-inputs"
        )
        report = self.transport.paths.test_report
        trajectory = PurePosixPath(
            self.transport.paths.environment_paths()["trajectory_index"]
        )
        for required in (report, trajectory):
            matches = [
                entry
                for entry in manifest.entries
                if entry.environment_path == required
            ]
            if not matches or not {"extract", "edit"} <= set(
                matches[0].readable_by_roles
            ):
                raise ValueError(
                    "reflection requires the fixed-path report and trajectory for both roles"
                )
        if any(
            entry.environment_path == self.transport.paths.experiences
            for entry in manifest.entries
        ):
            raise ValueError(
                "reflection inputs cannot contain a stale experience batch"
            )
        with self.journal.stage("publish_evidence", inputs=(digest(manifest),)):
            await self._publish(inputs)
            manifest_artifact = await self._publish_json(
                "evidence-manifest",
                manifest,
                PurePosixPath(
                    self.transport.paths.environment_paths()["evidence_manifest"]
                ),
                roles=("extract", "edit"),
            )
            atomic_write(
                self.archive_root / "evidence-manifest.json", canonical_bytes(manifest)
            )
        with self.journal.stage("extract", inputs=(digest(manifest),)):
            await self._prepare(self.extract)
            access_manifest = self._manifest(
                (*manifest.entries, manifest_artifact.entry), "extract-access"
            )
            await self.transport.probe_session(self.extract, access_manifest)
            await self._run(self.extract)
        with self.journal.stage("seal_experiences"):
            raw = self.archive_root / "experiences.raw.json"
            raw.parent.mkdir(parents=True, exist_ok=True)
            await self.transport.download_output(
                self.transport.paths.raw_experiences(self.extract.attempt_id),
                raw,
                spec=self.extract,
            )
            if raw.is_symlink() or not raw.is_file():
                raise ValueError("extractor did not produce a regular experience file")
            batch = ExperienceBatch.model_validate_json(raw.read_bytes())
            if (
                batch.rollout_id,
                batch.producer_session_id,
                batch.evidence_manifest_digest,
            ) != (self.extract.rollout_id, self.extract.session_id, digest(manifest)):
                raise ValueError(
                    "experience batch does not match its session and evidence"
                )
            experience = await self._publish_json(
                "experiences",
                batch,
                self.transport.paths.experiences,
                roles=("edit",),
                producer=self.extract.session_id,
            )
            self.batch = batch
        if batch.experiences:
            with self.journal.stage("prepare_editor"):
                access = await asyncio.wait_for(
                    self.prepare_editor(batch), self.edit.timeout_sec
                )
                editor_manifest = self._manifest(
                    (
                        *manifest.entries,
                        manifest_artifact.entry,
                        experience.entry,
                        *(item.entry for item in access.artifacts),
                    ),
                    "editor-inputs",
                )
                await self._publish(access.artifacts)
                await self._prepare(self.edit)
                probe = await self.transport.probe_session(
                    self.edit,
                    editor_manifest,
                    readonly_paths=access.readonly_paths,
                    writable_paths=access.writable_paths,
                )
                atomic_write(
                    self.archive_root / "editor-access.json",
                    canonical_bytes(
                        {
                            "session_id": probe.session_id,
                            "effective_uid": probe.effective_uid,
                            "effective_gid": probe.effective_gid,
                            "checked_artifact_ids": probe.checked_artifact_ids,
                        }
                    ),
                )
            with self.journal.stage("edit", inputs=(digest(editor_manifest),)):
                await self._run(self.edit)
        with self.journal.stage("complete_maintenance", inputs=(digest(batch),)):
            await asyncio.wait_for(self.complete(batch), self.edit.timeout_sec)
        return batch

    async def _publish_json(
        self,
        name: str,
        value: BaseModel,
        path: PurePosixPath,
        *,
        roles: tuple[AgentRole, ...],
        producer: str | None = None,
    ) -> LocalArtifact:
        data = canonical_bytes(value)
        source = self.archive_root / f"{name}.json"
        atomic_write(source, data)
        artifact = LocalArtifact(
            source,
            ArtifactEntry(
                artifact_id=name,
                environment_path=path,
                sha256=digest(data),
                byte_count=len(data),
                media_type="application/json",
                schema_version="1",
                produced_by_session=producer,
                rollout_id=self.extract.rollout_id,
                attempt_id=self.extract.attempt_id,
                readable_by_roles=roles,
            ),
        )
        await self._publish((artifact,))
        return artifact
