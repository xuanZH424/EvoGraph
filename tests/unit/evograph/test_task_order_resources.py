import json
from datetime import datetime, timezone

from evograph.experiments import task_order


def test_packaged_chronology_controls_admission_without_source_checkout(
    tmp_path, monkeypatch
):
    package = tmp_path / "package"
    (package / "task_orders").mkdir(parents=True)
    dataset = tmp_path / "dataset"
    records = []
    for name, timestamp in (("z-first", 1), ("a-last", 2)):
        directory = dataset / name
        (directory / "tests").mkdir(parents=True)
        (directory / "task.toml").write_text("[metadata]\n")
        (directory / "tests/config.json").write_text(
            json.dumps(
                {"repo": "owner/repo", "instance_id": name, "base_commit": "a" * 40}
            )
        )
        records.append(
            dict(
                task_name=name,
                instance_id=name,
                repo_id="owner/repo",
                base_commit="a" * 40,
                commit_time=timestamp,
                commit_time_utc=datetime.fromtimestamp(
                    timestamp, timezone.utc
                ).isoformat(),
                image_ref="offline",
                image_id="image",
                git_root="/testbed",
            )
        )
    manifest = task_order.TaskOrder(
        benchmark="swebench", repository_order=("owner/repo",), tasks=tuple(records)
    )
    (package / "task_orders/swebench.json").write_text(manifest.model_dump_json())
    monkeypatch.setattr(
        task_order,
        "__file__",
        str(tmp_path / "installed/src/evograph/experiments/task_order.py"),
    )
    monkeypatch.setattr(task_order, "files", lambda package_name: package)
    selected, metadata = task_order.ordered_tasks(dataset, "swebench")
    assert [path.name for path in selected] == ["z-first", "a-last"]
    assert metadata["policy"] == manifest.policy
