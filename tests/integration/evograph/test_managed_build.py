import os

import pytest

from evograph.integrations.harbor.resources import ManagedDockerEnvironment
from harbor.models.task.config import EnvironmentConfig
from harbor.models.trial.paths import TrialPaths

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("EVOGRAPH_DOCKER_IMAGE"),
        reason="requires an explicitly selected local Docker image",
    ),
]


async def test_build_and_start_use_writable_job_state(tmp_path, monkeypatch):
    monkeypatch.delenv("BUILDX_CONFIG", raising=False)
    docker_config = tmp_path / "docker"
    docker_config.mkdir()
    (docker_config / "config.json").write_text("{}")
    (docker_config / "buildx").write_text("caller-owned sentinel")
    monkeypatch.setenv("DOCKER_CONFIG", str(docker_config))
    paths = TrialPaths(tmp_path / "trial")
    paths.mkdir()
    definition = tmp_path / "definition"
    definition.mkdir()
    (definition / "marker").write_text("managed build marker\n")
    (definition / "Dockerfile").write_text(
        f"FROM {os.environ['EVOGRAPH_DOCKER_IMAGE']}\n"
        "ENTRYPOINT []\nCOPY marker /evograph-build-marker\n"
    )
    environment = ManagedDockerEnvironment(
        session_id="build-probe",
        environment_dir=definition,
        environment_name="build-probe",
        trial_paths=paths,
        task_env_config=EnvironmentConfig(),
        resource_registry=str(tmp_path / "registry"),
        bridge={"subnet_pool": "172.28.0.0/16"},
    )
    try:
        await environment.start(force_build=True)
        result = await environment.exec("cat /evograph-build-marker")
        assert result.return_code == 0
        assert result.stdout == "managed build marker\n"
        assert (docker_config / "buildx").read_text() == "caller-owned sentinel"
    finally:
        await environment.stop(delete=True)
    assert environment.registry.records()[0]["status"] == "released"
