import asyncio
import json
from pathlib import Path
import sys

import pytest

from evograph.integrations.harbor.resources import ResourceRegistry
from evograph.integrations.harbor.resource_commands import (
    execute_creation,
    read_completion,
)

pytestmark = pytest.mark.unit


async def creation_child(root, gate):
    root = Path(root)
    registry = ResourceRegistry(root / "registry")
    record = registry.intent("fixture", root, root)
    if gate == "before_authorization":
        save = registry.save

        def pause(value):
            save(value)
            if value.get("creation_commands"):
                print("READY", flush=True)
                sys.stdin.read()

        registry.save = pause
    await execute_creation(
        registry,
        record,
        [
            sys.executable,
            "-c",
            "from pathlib import Path; import sys,time; p=Path(sys.argv[1]); "
            "(p/'started').touch(); "
            "exec(\"while not (p/'release').exists(): time.sleep(.01)\"); "
            "(p/'finished').touch()",
            str(root),
        ],
    )


@pytest.mark.parametrize("gate", ["before_authorization", "running"])
async def test_creation_recovery_requires_completion_witness_after_host_death(
    tmp_path, gate
):
    owner = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import asyncio,sys; from tests.unit.evograph.test_resource_commands import creation_child; asyncio.run(creation_child(*sys.argv[1:]))",
        str(tmp_path),
        gate,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    registry = ResourceRegistry(tmp_path / "registry")
    try:
        async with asyncio.timeout(5):
            if gate == "before_authorization":
                assert await owner.stdout.readline() == b"READY\n"
            else:
                while not (tmp_path / "started").exists():
                    if owner.returncode is not None:
                        _, error = await owner.communicate()
                        pytest.fail(error.decode())
                    await asyncio.sleep(0.01)
        owner.kill()
        await owner.wait()
        record = registry.records()[0]
        token = record["creation_commands"][0]["token"]
        if gate == "running":
            assert read_completion(registry, record, token) is None
        (tmp_path / "release").touch()
        async with asyncio.timeout(5):
            while read_completion(registry, record, token) is None:
                await asyncio.sleep(0.01)
        result = read_completion(registry, record, token)
        assert result["status"] == (
            "finished" if gate == "running" else "failed_to_start"
        )
        assert (tmp_path / "finished").exists() is (gate == "running")
    finally:
        (tmp_path / "release").touch()
        if owner.returncode is None:
            owner.kill()
            await owner.wait()


async def test_managed_subnet_retries_real_stderr_overlap_and_preserves_network_id(
    tmp_path, monkeypatch
):
    from evograph.integrations.harbor import resources
    from evograph.runtime import subnets
    from harbor.models.task.config import EnvironmentConfig
    from harbor.models.trial.paths import TrialPaths

    paths = TrialPaths(tmp_path / "trial")
    paths.mkdir()
    definition = tmp_path / "definition"
    definition.mkdir()
    environment = resources.ManagedDockerEnvironment(
        session_id="fixture",
        environment_name="fixture",
        environment_dir=definition,
        trial_paths=paths,
        task_env_config=EnvironmentConfig(docker_image="unused"),
        resource_registry=str(tmp_path / "registry"),
    )
    count = tmp_path / "count"
    observations = []
    program = (
        "from pathlib import Path;import sys;p=Path(sys.argv[1]);"
        "n=int(p.read_text()) if p.exists() else 0;p.write_text(str(n+1));"
        "print('Pool overlaps with other one on this address space' if n==0 else 'owned-network-id',file=sys.stderr if n==0 else sys.stdout);"
        "sys.exit(1 if n==0 else 0)"
    )

    async def queries(*args):
        if args[:2] == ("ip", "-j"):
            return 0, "[]", ""
        if args == ("docker", "network", "ls", "-q"):
            return 0, "", ""
        raise AssertionError(args)

    async def creation(registry, record, args, **kwargs):
        assert args[:3] == ("docker", "network", "create")
        result = await execute_creation(
            registry, record, [sys.executable, "-c", program, str(count)], **kwargs
        )
        observations.append(result)
        return result

    monkeypatch.setattr(subnets, "command", queries)
    monkeypatch.setattr(resources, "execute_creation", creation)
    result = await subnets.allocate(
        "198.18.0.0/29", 30, environment.session_id, execute=environment._subnet_command
    )
    assert count.read_text() == "2"
    assert result["id"] == "owned-network-id"
    assert observations[0].stdout == ""
    assert "overlaps" in observations[0].stderr
    assert observations[1].stdout == "owned-network-id\n"
    assert observations[1].stderr == ""
    assert len(environment.registry.records()[0]["creation_commands"]) == 2


async def test_creation_callback_retains_output_channel(tmp_path):
    registry = ResourceRegistry(tmp_path / "registry")
    record = registry.intent("fixture", tmp_path, tmp_path)
    observed = []

    async def output(text, channel):
        observed.append((text, channel))

    result = await execute_creation(
        registry,
        record,
        [
            sys.executable,
            "-c",
            "import sys;print('normal');print('diagnostic',file=sys.stderr)",
        ],
        on_output=output,
    )
    assert result.stdout == "normal\n" and result.stderr == "diagnostic\n"
    assert set(observed) == {("normal\n", "stdout"), ("diagnostic\n", "stderr")}


@pytest.mark.parametrize("explicit_buildx", [False, True])
@pytest.mark.parametrize("command,exit_code", [("build", 0), ("build", 17), ("up", 17)])
async def test_compose_build_state_and_failure_diagnostics(
    tmp_path, monkeypatch, explicit_buildx, command, exit_code
):
    from evograph.integrations.harbor import resources
    from harbor.environments.base import ExecResult
    from harbor.environments.docker.docker import DockerEnvironment
    from harbor.models.task.config import EnvironmentConfig
    from harbor.models.trial.paths import TrialPaths

    docker_config = tmp_path / "docker-config"
    docker_config.mkdir()
    config = docker_config / "config.json"
    config.write_text('{"credsStore":"existing-helper"}')
    original = config.stat()
    monkeypatch.setenv("DOCKER_CONFIG", str(docker_config))
    monkeypatch.setenv("DOCKER_CONTEXT", "existing-context")
    monkeypatch.delenv("BUILDX_CONFIG", raising=False)
    configured_buildx = tmp_path / "explicit-builder"
    if explicit_buildx:
        configured_buildx.mkdir()
        monkeypatch.setenv("BUILDX_CONFIG", str(configured_buildx))

    paths = TrialPaths(tmp_path / "trial")
    paths.mkdir()
    definition = tmp_path / "definition"
    definition.mkdir()
    environment = resources.ManagedDockerEnvironment(
        session_id="build-fixture",
        environment_name="build-fixture",
        environment_dir=definition,
        trial_paths=paths,
        task_env_config=EnvironmentConfig(docker_image="unused"),
        resource_registry=str(tmp_path / "registry"),
    )

    async def compose_config(self, command, **kwargs):
        return ExecResult(
            return_code=0,
            stdout='{"services":{"main":{"network_mode":"none"}}}',
            stderr="",
        )

    observation = tmp_path / "observed.json"
    program = (
        "import json,os,sys;from pathlib import Path;"
        "p=Path(os.environ['BUILDX_CONFIG']);p.mkdir(parents=True,exist_ok=True);"
        "(p/'activity-witness').write_text('built');"
        "Path(sys.argv[1]).write_text(json.dumps({k:os.environ[k] for k in "
        "['BUILDX_CONFIG','DOCKER_CONFIG','DOCKER_CONTEXT']}));"
        "print('build output');print('build diagnostic',file=sys.stderr);"
        "sys.exit(int(sys.argv[2]))"
    )

    async def creation(registry, record, args, **kwargs):
        return await execute_creation(
            registry,
            record,
            [sys.executable, "-c", program, str(observation), str(exit_code)],
            **kwargs,
        )

    monkeypatch.setattr(
        DockerEnvironment, "_run_docker_compose_command", compose_config
    )
    monkeypatch.setattr(resources, "execute_creation", creation)
    try:
        if exit_code:
            with pytest.raises(resources.ResourceCreationError) as caught:
                await environment._run_docker_compose_command([command])
            error = caught.value
            assert not isinstance(error, resources.ResourceCleanupError)
            assert error.operation == command
            assert error.result.return_code == exit_code
            assert error.result.stderr == "build diagnostic\n"
            assert (error.logs / "stderr.log").read_text() == error.result.stderr
            assert (error.logs / "output.log").read_text() == "build output\n"
        else:
            result = await environment._run_docker_compose_command([command])
            assert result.return_code == 0
        observed = json.loads(observation.read_text())
        buildx = Path(observed["BUILDX_CONFIG"])
        assert (buildx / "activity-witness").read_text() == "built"
        if explicit_buildx:
            assert buildx == configured_buildx
        else:
            assert buildx.is_relative_to(environment.registry.root)
        assert observed["DOCKER_CONFIG"] == str(docker_config)
        assert observed["DOCKER_CONTEXT"] == "existing-context"
        assert config.stat().st_mtime_ns == original.st_mtime_ns
        assert not (docker_config / "buildx").exists()
    finally:
        environment._bridge_directory.cleanup()
        environment._resource_directory.cleanup()
