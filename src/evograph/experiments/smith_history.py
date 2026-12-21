from importlib.resources import files
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4
from typing import Any

from evograph.domain.task import ControlledHistoryRange, TaskInput
from evograph.evidence.history import HistoryIdentity
from evograph.evidence.git_history import patch_id, resolve
from evograph.knowledge.io import digest


def _fetch_missing_history(repo: str | None, instance: str) -> dict[str, Any]:
    if not repo or not re.fullmatch(r"swesmith/[A-Za-z0-9][A-Za-z0-9_.-]*", repo):
        raise ValueError(f"Smith reference probe failed: missing {instance} in {repo}")
    url = f"https://github.com/{repo}.git"
    with TemporaryDirectory() as root:
        try:
            subprocess.run(
                ["git", "init", "--bare", "--quiet", root], check=True, timeout=30
            )
            subprocess.run(
                [
                    "git",
                    "-C",
                    root,
                    "fetch",
                    "--no-tags",
                    "--depth=3",
                    url,
                    f"refs/heads/{instance}:refs/remotes/origin/{instance}",
                ],
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
                check=True,
                capture_output=True,
                timeout=120,
            )
        except subprocess.SubprocessError as error:
            raise ValueError(
                f"Smith reference probe failed: could not fetch {instance} from {url}"
            ) from error
        return {**resolve(root, instance, include_patch=True), "fetched_from": url}


def _source_image_id(image: str) -> str:
    command = ["docker", "image", "inspect", "--format", "{{.Id}}", image]
    result = subprocess.run(command, capture_output=True, text=True, timeout=30)
    if result.returncode and re.search(r"no such (image|object)", result.stderr, re.I):
        pull = subprocess.run(["docker", "pull", image], stdout=sys.stderr)
        if pull.returncode:
            raise RuntimeError(f"Cannot pull Docker image {image}")
        result = subprocess.run(command, capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise RuntimeError(
            f"Cannot inspect Docker image {image}: {result.stderr.strip()}"
        )
    image_id = result.stdout.strip()
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
        raise ValueError("invalid local image identity")
    return image_id


def inspect_smith_image(task: Path, instance: str) -> tuple[str, dict[str, Any]]:
    metadata = json.loads((task / "tests/config.json").read_text())
    patch = metadata.get("patch")
    if not isinstance(patch, str) or not patch.strip():
        raise ValueError("Smith history requires the dataset injection patch")
    expected_patch_id = patch_id(patch.encode())
    images = re.findall(
        r"(?im)^FROM\s+(\S+)", (task / "environment/Dockerfile").read_text()
    )
    if len(images) != 1 or "$" in images[0] or images[0].startswith("-"):
        raise ValueError("Smith history requires one explicit source image")
    image_id = _source_image_id(images[0])
    name = "evograph-smith-history-" + uuid4().hex
    script = (files("evograph.evidence") / "git_history.py").read_text()
    command = [
        "docker",
        "run",
        "--rm",
        "--pull=never",
        "--name",
        name,
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--pids-limit=32",
        "--memory=256m",
        "--cpus=1",
        "--entrypoint=python3",
        image_id,
        "-B",
        "-c",
        script,
        json.dumps(
            {
                "operation": "resolve",
                "root": "/testbed",
                "instance": instance,
                "include_patch": True,
            }
        ),
    ]
    try:
        result = subprocess.run(
            command, check=True, capture_output=True, text=True, timeout=120
        )
    except subprocess.CalledProcessError as error:
        detail = (error.stderr or "Git query failed").splitlines()[-1]
        raise ValueError("Smith reference probe failed: " + detail) from error
    except BaseException as error:
        try:
            subprocess.run(
                ["docker", "rm", "-f", name],
                check=True,
                capture_output=True,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as cleanup:
            error.add_note("Smith probe cleanup failed: " + type(cleanup).__name__)
        raise
    observation = json.loads(result.stdout)
    if observation.get("missing_ref") == instance:
        observation = _fetch_missing_history(metadata.get("repo"), instance)
    actual_patch = observation.pop("injection_patch")
    if patch_id(actual_patch.encode()) != expected_patch_id:
        raise ValueError("Smith history differs from the dataset injection patch")
    return image_id, observation


def authorize_smith_history(
    task_path: Path, task: TaskInput
) -> tuple[TaskInput, dict[str, Any]]:
    if task.benchmark_profile_id != "swesmith":
        raise ValueError("Smith history cannot authorize another benchmark")
    image_id, observation = inspect_smith_image(task_path, task.initial_revision)
    fetched_from = observation.pop("fetched_from", None)
    identity = HistoryIdentity.model_validate(observation)
    provenance = {
        "schema_version": "2",
        "repo_id": task.repo_id,
        "instance_id": task.task_id,
        "image_id": image_id,
        **({"fetched_from": fetched_from} if fetched_from else {}),
        **identity.model_dump(mode="json"),
    }
    authorization_ref = "smith-history-" + digest(provenance)
    history = ControlledHistoryRange(
        authorization_ref=authorization_ref,
        from_revision=identity.correct_revision,
        to_revision=identity.injection_revision,
        source_paths=identity.source_paths,
    )
    normalized = TaskInput.model_validate({**task.model_dump(), "history": history})
    return normalized, {"authorization_ref": authorization_ref, **provenance}
