from __future__ import annotations

from pathlib import PurePosixPath
from typing import TYPE_CHECKING, override
from uuid import uuid4

from evograph.claude.learning import LearningRunner
from evograph.claude.session import AccessManifest, SessionSpec
from evograph.runtime.retries import RetryConfig

if TYPE_CHECKING:
    from evograph.runtime.solver import SolverHooks


class ConflictRunner(LearningRunner):
    @override
    def parameters(self, spec: SessionSpec) -> dict[str, object]:
        if (
            spec.role != "consolidate"
            or spec.expected_outputs
            or len(spec.access_manifest.write_paths) != 1
        ):
            raise ValueError("invalid consolidation session")
        allowed = [f"Read(/{p}/**)" for p in spec.access_manifest.read_paths]
        allowed += [f"Edit(/{p}/**)" for p in spec.access_manifest.write_paths]
        denied = [
            f"{t}(/{p}/**)"
            for t in ("Read", "Edit")
            for p in spec.access_manifest.denied_paths
        ]
        return self.session_parameters(spec, allowed, denied)


def merge_session(
    hooks: SolverHooks, remote: PurePosixPath, attempt: int, policy: RetryConfig
) -> SessionSpec:
    identity = str(uuid4())
    directory = hooks.contract.paths.session_directory("consolidate", identity)
    return hooks.session.model_copy(
        update={
            "role": "consolidate",
            "cwd": str(remote),
            "session_id": identity,
            "attempt_id": f"consolidate-{attempt}",
            "claude_config_dir": directory / "config",
            "tool_profile": "consolidate-bank-only",
            "system_prompt_path": None,
            "user_prompt_path": directory / "user.txt",
            "stdout_path": directory / "stdout.txt",
            "stderr_path": directory / "stderr.txt",
            "stream_path": directory / "stream.jsonl",
            "expected_outputs": (),
            "timeout_sec": policy.consolidation_timeout_sec,
            "access_manifest": AccessManifest(
                read_paths=(remote,),
                write_paths=(remote / "output",),
                denied_paths=tuple(
                    PurePosixPath(p)
                    for p in (
                        hooks.session.cwd,
                        "/tests",
                        "/solution",
                        "/logs",
                        "/tmp",
                        "/proc",
                        "/root",
                        str(hooks.contract.paths.artifact_root / "evidence"),
                        str(hooks.contract.paths.artifact_root / "experience"),
                        str(hooks.contract.paths.artifact_root / "bank"),
                        str(hooks.contract.paths.artifact_root / "input"),
                    )
                ),
            ),
        }
    )
