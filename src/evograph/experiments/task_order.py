"""Reproducible repository-round-robin order from actual base-commit timestamps."""

from __future__ import annotations

import argparse
import io
from importlib.resources import files
import json
import re
import subprocess
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4
from typing import Literal

from pydantic import Field

from evograph.domain.base import ContractModel
from evograph.domain.task import BenchmarkProfileId, normalize_repository_id
from evograph.knowledge.io import atomic_write, canonical_bytes, digest


class OrderedTask(ContractModel):
    task_name: str
    instance_id: str
    repo_id: str
    base_commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    commit_time: int
    commit_time_utc: str
    image_ref: str
    image_id: str
    git_root: str


class TaskOrder(ContractModel):
    schema_version: Literal["1"] = "1"
    benchmark: BenchmarkProfileId
    policy: Literal["repository_round_robin_base_commit_committer_time_v1"] = (
        "repository_round_robin_base_commit_committer_time_v1"
    )
    repository_order: tuple[str, ...]
    tasks: tuple[OrderedTask, ...]


def round_robin(tasks: list[OrderedTask]) -> tuple[OrderedTask, ...]:
    if len({t.task_name for t in tasks}) != len(tasks):
        raise ValueError("duplicate task name")
    groups: dict[str, list[OrderedTask]] = defaultdict(list)
    for task in tasks:
        groups[task.repo_id].append(task)
    for group in groups.values():
        group.sort(key=lambda t: (t.commit_time, t.instance_id, t.task_name))
    repos = sorted(groups)
    return tuple(
        groups[repo][index]
        for index in range(max(map(len, groups.values()), default=0))
        for repo in repos
        if index < len(groups[repo])
    )


def ordered_tasks(
    dataset: Path, benchmark: BenchmarkProfileId, task_list: Path | None = None
) -> tuple[list[Path], dict[str, object]]:
    available = {p.parent.name for p in dataset.glob("*/task.toml")}
    names = None
    if task_list and task_list.suffix != ".json":
        names = [
            line.strip() for line in task_list.read_text().splitlines() if line.strip()
        ]
        if len(names) != len(set(names)) or any(
            Path(n).name != n or n in {".", ".."} for n in names
        ):
            raise ValueError("task list requires unique immediate task directory names")
    root = Path(__file__).resolve().parents[3]
    catalog = (
        task_list
        if task_list and task_list.suffix == ".json"
        else root / "configs/task-orders" / f"{benchmark}.json"
    )
    required = (task_list is not None and task_list.suffix == ".json") or (
        benchmark in {"swebench", "swebenchpro"}
        and dataset.resolve() == root / "datasets" / benchmark
    )
    if not catalog.is_file() and not (task_list and task_list.suffix == ".json"):
        packaged = files("evograph.experiments") / "task_orders" / f"{benchmark}.json"
        if packaged.is_file():
            catalog = packaged
    if catalog.is_file():
        order = TaskOrder.model_validate_json(catalog.read_bytes())
        known = {t.task_name for t in order.tasks}
        selected = set(names) if names is not None else available
        if required or selected & known:
            if (
                order.benchmark != benchmark
                or order.repository_order
                != tuple(sorted({t.repo_id for t in order.tasks}))
                or order.tasks != round_robin(list(order.tasks))
            ):
                raise ValueError("invalid chronological task order")
            if not selected <= known or not selected <= available:
                raise ValueError(
                    "task selection is outside the frozen order or dataset"
                )
            records = [t for t in order.tasks if t.task_name in selected]
            expected = [t.task_name for t in records]
            if names is not None and names != expected:
                raise ValueError("task list changes the frozen chronological order")
            for t in records:
                if Path(t.task_name).name != t.task_name or t.task_name in {".", ".."}:
                    raise ValueError("invalid task directory in chronology")
                raw = json.loads(
                    (dataset / t.task_name / "tests/config.json").read_text()
                )
                if (
                    normalize_repository_id(raw["repo"]) != t.repo_id
                    or raw["base_commit"] != t.base_commit
                    or raw["instance_id"] != t.instance_id
                    or datetime.fromtimestamp(t.commit_time, timezone.utc).isoformat()
                    != t.commit_time_utc
                ):
                    raise ValueError(
                        f"task differs from frozen chronology: {t.task_name}"
                    )
            return [dataset / n for n in expected], {
                "policy": order.policy,
                "manifest_sha256": digest(order),
                "selection_sha256": digest({"ordered_tasks": expected}),
                "ordered_tasks": expected,
                "commits": [
                    {
                        "task_name": t.task_name,
                        "repo_id": t.repo_id,
                        "base_commit": t.base_commit,
                        "commit_time": t.commit_time,
                    }
                    for t in records
                ],
            }
    elif required:
        raise FileNotFoundError(catalog)
    names = sorted(available) if names is None else names
    return [dataset / n for n in names], {
        "policy": "explicit_list" if task_list else "directory_name_order",
        "selection_sha256": digest({"ordered_tasks": names}),
        "ordered_tasks": names,
    }


def commit_times(data: bytes, commits: list[str]) -> dict[str, int]:
    stream = io.BytesIO(data)
    times = {}
    for commit in commits:
        header = stream.readline().decode().strip().split()
        if header == [commit, "missing"]:
            continue
        if len(header) != 3 or header[:2] != [commit, "commit"]:
            raise ValueError(f"unexpected commit object header: {header}")
        body = stream.read(int(header[2]))
        if stream.read(1) != b"\n":
            raise ValueError("truncated commit object")
        headers = body.split(b"\n\n", 1)[0].splitlines()
        line = next(line for line in headers if line.startswith(b"committer "))
        times[commit] = int(line.rsplit(b" ", 2)[-2])
    if stream.read():
        raise ValueError("unexpected trailing commit objects")
    return times


def image_times(
    image: str, root: str, commits: list[str]
) -> tuple[str, dict[str, int]]:
    image_id = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{.Id}}", image],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    ).stdout.strip()
    name = "evograph-order-" + uuid4().hex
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
        "-i",
        "--entrypoint=git",
        image_id,
        "-c",
        f"safe.directory={root}",
        "-C",
        root,
        "cat-file",
        "--batch",
    ]
    try:
        result = subprocess.run(
            command,
            input=("\n".join(commits) + "\n").encode(),
            capture_output=True,
            check=True,
            timeout=90,
        )
    except BaseException:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=30)
        raise
    return image_id, commit_times(result.stdout, commits)


def build_task_order(
    dataset: Path, benchmark: BenchmarkProfileId, output: Path
) -> TaskOrder:
    if output.exists() or output.with_suffix(".txt").exists():
        raise ValueError("task order already exists; never overwrite a frozen list")
    groups: dict[str, list[dict[str, str]]] = defaultdict(list)
    for task in sorted(dataset.glob("*/task.toml")):
        path = task.parent
        raw = json.loads((path / "tests/config.json").read_text())
        repo = str(normalize_repository_id(raw["repo"]))
        commit = raw["base_commit"]
        if not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise ValueError(f"invalid base_commit for {path.name}")
        images = re.findall(
            r"(?im)^FROM\s+(\S+)", (path / "environment/Dockerfile").read_text()
        )
        if len(images) != 1 or "$" in images[0] or images[0].startswith("--"):
            raise ValueError(f"expected one explicit source image for {path.name}")
        groups[repo].append(
            dict(
                task_name=path.name,
                instance_id=raw["instance_id"],
                repo_id=repo,
                base_commit=commit,
                image_ref=images[0],
            )
        )
    if not groups:
        raise ValueError("no benchmark tasks found")
    records = []
    root = "/app" if benchmark == "swebenchpro" else "/testbed"
    for repo, tasks in sorted(groups.items()):
        pending = {t["base_commit"] for t in tasks}
        evidence: dict[str, tuple[int, str, str]] = {}
        failures = []
        for task in tasks:
            if not pending:
                break
            if evidence and task["base_commit"] not in pending:
                continue
            try:
                image_id, times = image_times(task["image_ref"], root, sorted(pending))
            except (subprocess.SubprocessError, ValueError) as error:
                failures.append(f"{task['task_name']}: {type(error).__name__}")
                continue
            for commit, timestamp in times.items():
                evidence[commit] = (timestamp, task["image_ref"], image_id)
                pending.remove(commit)
        if pending:
            raise ValueError(
                f"missing verified commit times for {repo}: {sorted(pending)}; {failures}"
            )
        for task in tasks:
            timestamp, image_ref, image_id = evidence[task["base_commit"]]
            records.append(
                OrderedTask(
                    **{**task, "image_ref": image_ref},
                    commit_time=timestamp,
                    commit_time_utc=datetime.fromtimestamp(
                        timestamp, timezone.utc
                    ).isoformat(),
                    image_id=image_id,
                    git_root=root,
                )
            )
        print(
            f"{repo}: verified {len(tasks)} tasks / {len(evidence)} commits", flush=True
        )
    order = TaskOrder(
        benchmark=benchmark,
        repository_order=tuple(sorted(groups)),
        tasks=round_robin(records),
    )
    atomic_write(output, canonical_bytes(order))
    atomic_write(
        output.with_suffix(".txt"),
        ("\n".join(t.task_name for t in order.tasks) + "\n").encode(),
    )
    print(f"{len(order.tasks)} tasks; sha256={digest(order)}; {output}", flush=True)
    return order


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument(
        "--benchmark", choices=("swebench", "swebenchpro"), required=True
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    build_task_order(args.dataset, args.benchmark, args.output)
