import json

import pytest

from evograph.experiments.prepare import normalized_task, prepare_experiment


def task(root, name, benchmark):
    path = root / name
    (path / "tests").mkdir(parents=True)
    (path / "task.toml").write_text('[metadata]\nrepository="owner/repo"\n')
    (path / "tests/config.json").write_text(
        json.dumps(
            {
                "repo": "owner/repo",
                "instance_id": name,
                "base_commit": "a" * 40,
                "problem_statement": "Fix unicode \U0001f600 behavior",
                "requirements": "Public requirements",
                "interface": ["Public API"],
                "patch": "PRIVATE_PATCH",
                "test_patch": "PRIVATE_TEST",
                "FAIL_TO_PASS": ["PRIVATE_TEST_ID"],
            }
        )
    )
    return path


@pytest.mark.parametrize("benchmark", ["swesmith", "swebench", "swebenchpro"])
def test_normalization_has_no_solution_or_test_identity_fields(tmp_path, benchmark):
    normalized = normalized_task(
        task(tmp_path, "issue", benchmark), benchmark, "worker"
    )
    assert "PRIVATE_" not in normalized.model_dump_json()
    assert normalized.problem_statement == "Fix unicode \U0001f600 behavior"
    assert bool(normalized.requirements) == (benchmark == "swebenchpro")


def test_pro_public_problem_matches_plain_text_for_encoded_fields(tmp_path):
    path = task(tmp_path, "issue", "swebenchpro")
    config = path / "tests/config.json"
    record = json.loads(config.read_text())
    record.update(
        problem_statement='Fix "quoted" names\nKeep Unicode 😀',
        requirements="[CLI] Keep existing flags",
        interface="TestSubsonicApi",
    )
    config.write_text(json.dumps(record))
    plain = normalized_task(path, "swebenchpro", "worker").to_public_problem()
    assert plain.issue == record["problem_statement"]
    assert plain.requirements == (record["requirements"],)
    assert plain.interface == (record["interface"],)

    record["problem_statement"] = json.dumps(record["problem_statement"])
    record["requirements"] = json.dumps(record["requirements"])
    record["interface"] = json.dumps(json.dumps([record["interface"]]))
    config.write_text(json.dumps(record))
    decoded = normalized_task(path, "swebenchpro", "worker").to_public_problem()
    assert decoded == plain


def test_preparation_never_overwrites_an_existing_job(tmp_path):
    output = tmp_path / "job"
    output.mkdir()
    sentinel = output / "keep"
    sentinel.write_text("existing")
    with pytest.raises(ValueError, match="new directory"):
        _prepare_runtime_fixture(tmp_path, {})
    assert sentinel.read_text() == "existing"


def _prepare_runtime_fixture(root, embedding, *, resources=None, variant="full"):
    dataset = root / "dataset"
    task_path = task(dataset, "issue", "swebench")
    with (task_path / "task.toml").open("a") as stream:
        stream.write("\n[environment]\ncpus = 1\nmemory_mb = 4096\n")
    runtime = {
        "resource_registry": "registry",
        "embedding": {
            "endpoint": "http://example.invalid/embeddings",
            "model": "test",
            **embedding,
        },
        "model": {"base_url": "http://example.invalid", "model": "test"},
        "installation": {"source": "npm"},
        **(resources or {}),
    }
    (root / "runtime.json").write_text(json.dumps(runtime))
    (root / "preset.json").write_text(
        json.dumps(
            {
                "benchmark": "swebench",
                "runtime": "runtime.json",
                "bank_initialization": "empty",
                "method_config": {
                    "method": {
                        "variant": variant,
                        "consolidation": {"enabled": False},
                    }
                },
            }
        )
    )
    (root / "order.txt").write_text("issue\n")
    return prepare_experiment(
        root / "preset.json", dataset, root / "job", task_list=root / "order.txt"
    )


def test_freezing_rejects_inline_credentials_before_writing_plan(tmp_path):
    with pytest.raises(ValueError, match="credentials via api_key_env"):
        _prepare_runtime_fixture(tmp_path, {"api_key": "synthetic-test-secret"})
    assert not (tmp_path / "job").exists()


@pytest.mark.parametrize("variant", ["full", "vanilla"])
@pytest.mark.parametrize("resources", [{"cpus": 0}, {"memory_mb": -1}])
def test_evaluation_rejects_invalid_resource_limits(tmp_path, variant, resources):
    with pytest.raises(ValueError):
        _prepare_runtime_fixture(tmp_path, {}, variant=variant, resources=resources)
    assert not (tmp_path / "job").exists()
