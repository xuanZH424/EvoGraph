import asyncio
import os
import sys
from pathlib import Path

import pytest

from evograph.integrations.harbor.resources import ResourceRegistry
from evograph.integrations.harbor.isolation import GuardedDockerEnvironment
from harbor.models.task.config import EnvironmentConfig
from harbor.models.trial.paths import TrialPaths

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("EVOGRAPH_DOCKER_IMAGE"),
        reason="requires explicitly selected local Python Docker image",
    ),
]


def environment(root, name, registry, **kwargs):
    paths = TrialPaths(root / name)
    paths.mkdir()
    definition = root / (name + "-definition")
    definition.mkdir(exist_ok=True)
    return GuardedDockerEnvironment(
        session_id=name,
        environment_dir=definition,
        environment_name=name,
        trial_paths=paths,
        task_env_config=EnvironmentConfig(
            docker_image=os.environ["EVOGRAPH_DOCKER_IMAGE"]
        ),
        resource_registry=str(registry),
        **kwargs,
    )


async def child(root, phase):
    root = Path(root)
    registry = root / "resources"
    first = environment(root, "solver", registry)
    if phase == "intent":
        print("READY", flush=True)
        await asyncio.Event().wait()
    if phase == "started_unrecorded":
        save = first.registry.save

        def pause_before_active(record):
            if record["status"] == "active":
                print("READY", flush=True)
                sys.stdin.read()
            save(record)

        first.registry.save = pause_before_active
    await first.start(force_build=False)
    if phase == "cleanup":
        from evograph.integrations.harbor import resources

        command = resources.docker

        async def pause_before_remove(*arguments):
            if arguments and arguments[0] == "rm":
                print("READY", flush=True)
                await asyncio.Event().wait()
            return await command(*arguments)

        resources.docker = pause_before_remove
        await first.stop(delete=True)
    if phase == "pair":
        second = environment(root, "verifier", registry)
        await second.start(force_build=False)
        await first.stop(delete=True)
    print("READY", flush=True)
    await asyncio.Event().wait()


@pytest.mark.parametrize(
    "phase", ["intent", "started_unrecorded", "running", "cleanup", "pair"]
)
async def test_restart_recovers_only_owned_resources(tmp_path, phase):
    unrelated = environment(tmp_path, "unrelated", tmp_path / "unrelated-registry")
    await unrelated.start(force_build=False)
    process = None
    ledger = ResourceRegistry(tmp_path / "resources")
    try:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import asyncio,sys; from tests.integration.evograph.test_resource_recovery import child; asyncio.run(child(*sys.argv[1:]))",
            str(tmp_path),
            phase,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert process.stdout is not None
        async with asyncio.timeout(90):
            while True:
                line = await process.stdout.readline()
                if line.strip() == b"READY":
                    break
                if not line:
                    _, error = await process.communicate()
                    pytest.fail(error.decode())
        process.kill()
        await process.wait()
        records = ledger.records()
        assert len(records) == (2 if phase == "pair" else 1)
        if phase != "intent":
            alive = [await ledger.observe(r) for r in records]
            assert sum(len(r["container"]) for r in alive) == 1
        await ledger.recover()
        await ledger.recover()
        for record in ledger.records():
            assert not any((await ledger.observe(record)).values())
            assert record["status"] == "released"
        assert (await unrelated.registry.observe(unrelated.resource))["container"]
    finally:
        if process is not None and process.returncode is None:
            process.kill()
            await process.wait()
        await ledger.recover()
        await unrelated.stop(delete=True)


@pytest.mark.parametrize(
    "delete,keep,retained",
    [(False, False, True), (True, True, True), (True, False, False)],
)
async def test_native_separate_verifier_uses_independent_registry_records(
    tmp_path, monkeypatch, delete, keep, retained
):
    monkeypatch.setenv("BUILDX_CONFIG", str(tmp_path / "buildx"))
    from tests.integration.evograph.test_verifier_supervision import (
        task_config,
        ObservedHandoff,
    )
    from evograph.integrations.harbor.trial import create_evograph_trial
    from harbor.models.trial.config import EnvironmentConfig as TrialEnvironmentConfig

    config = task_config(
        tmp_path, "printf '1' > /logs/verifier/reward.txt\n", mode="separate"
    )
    registry = ResourceRegistry(tmp_path / "resources")
    config.environment = TrialEnvironmentConfig(
        import_path="evograph.integrations.harbor.isolation:GuardedDockerEnvironment",
        delete=delete,
        kwargs={"resource_registry": str(registry.root), "keep_containers": keep},
    )
    hooks = ObservedHandoff()
    trial = await create_evograph_trial(config, hooks=hooks)
    try:
        await trial.run()
        assert trial.result.verifier_result.rewards == {"reward": 1}
        assert hooks.learned
        records = registry.records()
        assert len(records) == 2
        assert len({r["project"] for r in records}) == 2
        for record in records:
            assert record["status"] == ("retained" if retained else "released")
            observed = await registry.observe(record)
            assert bool(observed["container"]) is retained
            assert all(not item["State"]["Running"] for item in observed["container"])
        await ResourceRegistry(registry.root).recover()
        assert all(
            r["release_policy"] == ("retain" if retained else "delete")
            for r in registry.records()
        )
    finally:
        for record in registry.records():
            await registry.reconcile(record, delete=True)


async def test_stop_rejects_same_project_foreign_identity_before_any_delete(tmp_path):
    from evograph.integrations.harbor.resources import docker, ResourceCleanupError

    owned = environment(tmp_path, "owned", tmp_path / "resources")
    await owned.start(force_build=False)
    foreign = None
    try:
        foreign = (
            await docker(
                "run",
                "-d",
                "--label",
                "com.docker.compose.project=" + owned.resource["project"],
                "--label",
                "evograph.owner=other-owner",
                "--label",
                "evograph.resource=other-resource",
                os.environ["EVOGRAPH_DOCKER_IMAGE"],
                "sleep",
                "infinity",
            )
        ).strip()
        before = (
            await docker(
                "ps",
                "-aq",
                "--filter",
                "label=com.docker.compose.project=" + owned.resource["project"],
            )
        ).split()
        assert len(before) == 2
        with pytest.raises(ResourceCleanupError, match="ownership mismatch"):
            await owned.stop(delete=True)
        after = (
            await docker(
                "ps",
                "-aq",
                "--filter",
                "label=com.docker.compose.project=" + owned.resource["project"],
            )
        ).split()
        assert sorted(after) == sorted(before)
        with pytest.raises(ResourceCleanupError, match="unresolved"):
            owned.registry.admit()
    finally:
        if foreign:
            await docker("rm", "-f", foreign)
        await owned.registry.recover()


async def test_retained_real_resource_survives_failed_query_and_recovery(
    tmp_path, monkeypatch
):
    from evograph.integrations.harbor import resources

    owned = environment(
        tmp_path, "retained", tmp_path / "resources", keep_containers=True
    )
    assert owned.registry.records()[0]["release_policy"] == "retain"
    await owned.start(force_build=False)
    try:
        await owned.stop(delete=True)
        command = resources.docker

        async def unavailable(*args):
            raise resources.ResourceCleanupError("controlled query outage")

        with monkeypatch.context() as fault:
            fault.setattr(resources, "docker", unavailable)
            with pytest.raises(resources.ResourceCleanupError):
                await owned.registry.recover()
        restarted = resources.ResourceRegistry(owned.registry.root)
        await restarted.recover()
        record = restarted.records()[0]
        assert record["release_policy"] == "retain" and record["status"] == "retained"
        containers = (await restarted.observe(record))["container"]
        assert len(containers) == 1 and not containers[0]["State"]["Running"]
        await restarted.recover()
        assert (
            await command(
                "ps",
                "-aq",
                "--filter",
                "label=com.docker.compose.project=" + record["project"],
            )
        ).strip()
    finally:
        await owned.registry.reconcile(owned.registry.records()[0], delete=True)


async def test_ten_environments_can_start_and_release_during_live_cleanup(
    tmp_path, monkeypatch
):
    from evograph.integrations.harbor import resources

    ledger = ResourceRegistry(tmp_path / "resources")
    first = environment(tmp_path, "first", ledger.root)
    entered, release = asyncio.Event(), asyncio.Event()
    command = resources.docker
    cleanup = None
    try:
        async with asyncio.timeout(180):
            await first.start(force_build=False)
            container = (await ledger.observe(first.resource))["container"][0]["Id"]

            async def pause_first_delete(*arguments):
                if arguments == ("rm", "-f", container):
                    entered.set()
                    await release.wait()
                return await command(*arguments)

            monkeypatch.setattr(resources, "docker", pause_first_delete)
            cleanup = asyncio.create_task(first.stop(delete=True))
            await entered.wait()
            assert ledger.records()[0]["status"] == "cleanup_pending"
            others = [
                environment(tmp_path, f"parallel-{index}", ledger.root)
                for index in range(9)
            ]
            await asyncio.gather(*(item.start(force_build=False) for item in others))
            release.set()
            await cleanup
            await asyncio.gather(*(item.stop(delete=True) for item in others))
        records = ledger.records()
        assert len(records) == 10
        for record in records:
            assert record["status"] == "released"
            assert not any((await ledger.observe(record)).values())
    finally:
        release.set()
        if cleanup is not None:
            await asyncio.gather(cleanup, return_exceptions=True)
        await ledger.recover()


async def separate_child(root, policy, window):
    from tests.integration.evograph.test_verifier_supervision import (
        task_config,
        ObservedHandoff,
    )
    from evograph.integrations.harbor.trial import create_evograph_trial
    from harbor.models.trial.config import EnvironmentConfig as TrialEnvironmentConfig

    root = Path(root)
    os.environ["BUILDX_CONFIG"] = str(root / "buildx")
    config = task_config(
        root, "printf '1' > /logs/verifier/reward.txt\n", mode="separate"
    )
    config.environment = TrialEnvironmentConfig(
        import_path="evograph.integrations.harbor.isolation:GuardedDockerEnvironment",
        delete=policy != "nondelete",
        kwargs={
            "resource_registry": str(root / "resources"),
            "keep_containers": policy == "keep",
        },
    )

    async def ready():
        print("READY", flush=True)
        await asyncio.Event().wait()

    class Hooks(ObservedHandoff):
        async def collect_verifier_outputs(self, trial, environment):
            if window == "solver_released":
                await trial.agent_environment.stop(delete=config.environment.delete)
            if window != "verifier_released":
                await ready()

        async def after_verification(self, trial, **kwargs):
            if window == "verifier_released":
                await ready()

    trial = await create_evograph_trial(config, hooks=Hooks())
    await trial.run()


@pytest.mark.parametrize(
    "policy,window",
    [
        ("nondelete", "before_stop"),
        ("keep", "before_stop"),
        ("delete", "before_stop"),
        ("delete", "solver_released"),
        ("delete", "verifier_released"),
    ],
)
async def test_formal_separate_policy_survives_host_death(tmp_path, policy, window):
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import asyncio,sys; from tests.integration.evograph.test_resource_recovery import separate_child; asyncio.run(separate_child(*sys.argv[1:]))",
        str(tmp_path),
        policy,
        window,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    registry = ResourceRegistry(tmp_path / "resources")
    try:
        async with asyncio.timeout(120):
            while True:
                line = await process.stdout.readline()
                if line.strip() == b"READY":
                    break
                if not line:
                    _, error = await process.communicate()
                    pytest.fail(error.decode())
        records = registry.records()
        assert len(records) == 2
        assert all(
            r["release_policy"] == ("delete" if policy == "delete" else "retain")
            for r in records
        )
        if window != "before_stop":
            assert sum(r["status"] == "released" for r in records) == 1
        process.kill()
        await process.wait()
        await ResourceRegistry(registry.root).recover()
        await ResourceRegistry(registry.root).recover()
        for record in registry.records():
            observed = await registry.observe(record)
            assert bool(observed["container"]) is (policy != "delete")
            assert all(not item["State"]["Running"] for item in observed["container"])
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
        for record in registry.records():
            await registry.reconcile(record, delete=True)
