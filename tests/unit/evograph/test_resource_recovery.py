import asyncio
import json
from types import SimpleNamespace

import pytest

from evograph.integrations.harbor import resources
from evograph.integrations.harbor.network import BridgeNetworkConfig
from evograph.runtime.routing import create_environment


class DockerBackend:
    def __init__(self):
        self.items = {"container": {}, "network": {}, "volume": {}, "image": {}}
        self.keep = False
        self.unavailable = False

    def add(self, registry, record, identity):
        self.items["container"][identity] = {
            "Id": identity,
            "Config": {"Labels": registry.labels(record)},
            "State": {"Running": True},
        }

    async def __call__(self, *args):
        if self.unavailable:
            raise resources.ResourceCleanupError("backend unavailable")
        if args[0] == "ps" or args[1] == "ls":
            kind = "container" if args[0] == "ps" else args[0]
            if "--filter" not in args:
                return "\n".join(self.items[kind])
            selector = args[-1]
            project = selector.split("=", 2)[-1]
            if not selector.startswith("label="):
                return "\n".join(key for key in self.items[kind] if key == project)
            return "\n".join(
                key
                for key, value in self.items[kind].items()
                if (value.get("Config", value).get("Labels") or {}).get(
                    "com.docker.compose.project"
                )
                == project
            )
        if args[1] == "inspect":
            return json.dumps([self.items[args[0]][args[2]]])
        if args[0] in {"rm", "stop"}:
            if not self.keep:
                if args[0] == "rm":
                    del self.items["container"][args[-1]]
                else:
                    self.items["container"][args[-1]]["State"]["Running"] = False
            return ""
        if args[1] == "rm":
            if not self.keep:
                del self.items[args[0]][args[2]]
            return ""
        raise AssertionError(args)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    registry = resources.ResourceRegistry(tmp_path / "ledger")
    backend = DockerBackend()
    monkeypatch.setattr(resources, "docker", backend)
    return registry, backend


async def test_independent_environments_share_policy_without_overwriting_identity(
    tmp_path, setup
):
    registry, backend = setup
    config = SimpleNamespace(
        network=BridgeNetworkConfig(),
        output_dir=tmp_path,
        resource_registry=registry.root,
    )
    first = create_environment(config, tmp_path / "solver", "trial")
    second = create_environment(config, tmp_path / "verifier", "trial")
    assert first.session_id != second.session_id
    assert len(registry.records()) == 2
    backend.add(registry, first.resource, "solver")
    backend.add(registry, second.resource, "verifier")
    foreign = resources.ResourceRegistry(tmp_path / "foreign")
    unrelated = foreign.intent("other", tmp_path, tmp_path)
    backend.add(foreign, unrelated, "unrelated")
    await registry.reconcile(first.resource)
    assert set(backend.items["container"]) == {"verifier", "unrelated"}
    await resources.ResourceRegistry(registry.root).recover()
    await resources.ResourceRegistry(registry.root).recover()
    assert set(backend.items["container"]) == {"unrelated"}
    assert all(r["status"] == "released" for r in registry.records())


@pytest.mark.parametrize("failure", ["still_alive", "unavailable", "ownership"])
async def test_unconfirmed_cleanup_blocks_admission_and_can_be_retried(
    tmp_path, setup, failure
):
    registry, backend = setup
    record = registry.intent("router", tmp_path, tmp_path)
    backend.add(registry, record, "router")
    if failure == "still_alive":
        backend.keep = True
    elif failure == "unavailable":
        backend.unavailable = True
    else:
        backend.items["container"]["router"]["Config"]["Labels"]["evograph.owner"] = (
            "someone-else"
        )
    with pytest.raises(resources.ResourceCleanupError):
        await registry.recover()
    assert "router" in backend.items["container"]
    with pytest.raises(resources.ResourceCleanupError, match="admission"):
        registry.intent("next", tmp_path, tmp_path)
    assert registry.records()[0]["status"] != "released"
    backend.keep = backend.unavailable = False
    backend.items["container"]["router"]["Config"]["Labels"] = registry.labels(record)
    await registry.recover()
    registry.intent("next", tmp_path, tmp_path)


async def test_retained_resources_remain_stopped_on_recovery(tmp_path, setup):
    registry, backend = setup
    record = registry.intent("debug", tmp_path, tmp_path)
    backend.add(registry, record, "debug")
    await registry.reconcile(record, delete=False)
    await registry.recover()
    assert "debug" in backend.items["container"]
    assert not backend.items["container"]["debug"]["State"]["Running"]
    assert registry.records()[0]["status"] == "retained"


async def test_release_marker_does_not_hide_real_resources(tmp_path, setup):
    registry, backend = setup
    record = registry.intent("router", tmp_path, tmp_path)
    await registry.reconcile(record)
    backend.add(registry, record, "late-resource")
    await registry.recover()
    assert not backend.items["container"]


async def test_recovery_finishes_other_owned_sets_before_reporting_failure(
    tmp_path, setup, monkeypatch
):
    registry, backend = setup
    failed = registry.intent("failed", tmp_path, tmp_path)
    healthy = registry.intent("healthy", tmp_path, tmp_path)
    backend.add(registry, failed, "failed")
    backend.add(registry, healthy, "healthy")
    recovering = asyncio.Event()
    observe = registry.observe

    async def controlled_observe(record):
        if record["resource_id"] == failed["resource_id"]:
            await recovering.wait()
            raise resources.ResourceCleanupError("controlled unavailable resource")
        recovering.set()
        return await observe(record)

    monkeypatch.setattr(registry, "observe", controlled_observe)
    async with asyncio.timeout(5):
        with pytest.raises(resources.ResourceCleanupError, match="controlled"):
            await registry.recover()
    assert set(backend.items["container"]) == {"failed"}
    with pytest.raises(resources.ResourceCleanupError, match="admission"):
        registry.admit()


async def test_failed_persistence_does_not_reopen_capacity(
    tmp_path, setup, monkeypatch
):
    registry, backend = setup
    record = registry.intent("solver", tmp_path, tmp_path)
    backend.add(registry, record, "solver")
    write = resources.atomic_write

    def fail(*args):
        raise OSError("disk unavailable")

    monkeypatch.setattr(resources, "atomic_write", fail)
    with pytest.raises(OSError):
        await registry.recover()
    with pytest.raises(resources.ResourceCleanupError, match="admission"):
        resources.ResourceRegistry(registry.root).admit()
    monkeypatch.setattr(resources, "atomic_write", write)
    await registry.recover()
    registry.admit()


async def test_scope_cleanup_does_not_stop_concurrent_work(tmp_path, setup):
    registry, backend = setup
    first = registry.intent("router", tmp_path, tmp_path / "first")
    second = registry.intent("solver", tmp_path, tmp_path / "second")
    backend.add(registry, first, "first")
    backend.add(registry, second, "second")
    await registry.recover(tmp_path / "first")
    assert set(backend.items["container"]) == {"second"}


async def test_live_cleanup_allows_other_admissions_in_the_same_registry(
    tmp_path, setup
):
    registry, backend = setup
    record = registry.intent("first", tmp_path, tmp_path)
    backend.add(registry, record, "first")
    entered, release = asyncio.Event(), asyncio.Event()

    async def pause_cleanup():
        entered.set()
        await release.wait()

    cleanup = asyncio.create_task(
        registry.reconcile(record, before_delete=pause_cleanup)
    )
    try:
        await asyncio.wait_for(entered.wait(), 1)
        assert registry.records()[0]["status"] == "cleanup_pending"
        another = resources.ResourceRegistry(registry.root)
        next_record = another.intent("next", tmp_path, tmp_path / "next")
        backend.add(another, next_record, "next")
    finally:
        release.set()
        await cleanup
    assert set(backend.items["container"]) == {"next"}
    another.admit()


@pytest.mark.parametrize("status", ["cleanup_pending", "unknown", "cleanup_failed"])
async def test_unowned_pending_or_failed_cleanup_still_blocks_admission(
    tmp_path, setup, status
):
    registry, _ = setup
    record = registry.intent("previous-process", tmp_path, tmp_path)
    record["status"] = status
    registry.save(record)
    with pytest.raises(resources.ResourceCleanupError, match="admission"):
        resources.ResourceRegistry(registry.root).intent("next", tmp_path, tmp_path)


async def test_cancelled_live_cleanup_closes_admission(tmp_path, setup):
    registry, backend = setup
    record = registry.intent("cancelled", tmp_path, tmp_path)
    backend.add(registry, record, "cancelled")
    entered = asyncio.Event()

    async def pause_cleanup():
        entered.set()
        await asyncio.Event().wait()

    cleanup = asyncio.create_task(
        registry.reconcile(record, before_delete=pause_cleanup)
    )
    await asyncio.wait_for(entered.wait(), 1)
    cleanup.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cleanup
    assert registry.records()[0]["status"] == "unknown"
    with pytest.raises(resources.ResourceCleanupError, match="admission"):
        resources.ResourceRegistry(registry.root).intent("next", tmp_path, tmp_path)
    await registry.recover()
    registry.admit()


async def test_timed_out_delete_reobserves_then_releases_all_related_resources(
    tmp_path, setup, monkeypatch
):
    registry, backend = setup
    record = registry.intent("solver", tmp_path, tmp_path)
    backend.add(registry, record, "solver")
    labels = registry.labels(record)
    backend.items["network"]["network"] = {
        "Id": "network",
        "Labels": labels,
        "Containers": {},
    }
    backend.items["volume"]["volume"] = {"Name": "volume", "Labels": labels}
    backend.items["image"]["image"] = {
        "Id": "image",
        "Config": {"Labels": labels},
    }

    async def daemon_completed_but_cli_timed_out(*args):
        result = await backend(*args)
        if args[:2] == ("rm", "-f"):
            raise TimeoutError("daemon removed the container before CLI timeout")
        return result

    monkeypatch.setattr(resources, "docker", daemon_completed_but_cli_timed_out)
    await registry.reconcile(record)
    assert not any(backend.items.values())
    assert registry.records()[0]["status"] == "released"
    registry.intent("next", tmp_path, tmp_path)


@pytest.mark.parametrize("failure", ["still_alive", "unavailable", "ownership"])
async def test_timed_out_delete_cannot_hide_unconfirmed_or_foreign_resources(
    tmp_path, setup, monkeypatch, failure
):
    registry, backend = setup
    record = registry.intent("solver", tmp_path, tmp_path)
    backend.add(registry, record, "solver")

    async def deletion_timed_out(*args):
        if args[:2] == ("rm", "-f"):
            if failure == "unavailable":
                backend.unavailable = True
            elif failure == "ownership":
                backend.items["container"]["solver"]["Config"]["Labels"][
                    "evograph.owner"
                ] = "foreign"
            raise TimeoutError("controlled CLI timeout")
        return await backend(*args)

    monkeypatch.setattr(resources, "docker", deletion_timed_out)
    with pytest.raises(resources.ResourceCleanupError) as caught:
        await registry.reconcile(record)
    if failure == "still_alive":
        assert "docker rm -f solver" in str(caught.value)
        assert isinstance(caught.value.__cause__, TimeoutError)
    assert "solver" in backend.items["container"]
    assert registry.records()[0]["status"] == "cleanup_failed"
    with pytest.raises(resources.ResourceCleanupError, match="admission"):
        registry.admit()


async def test_timed_out_stop_preserves_confirmed_stopped_resources(
    tmp_path, setup, monkeypatch
):
    registry, backend = setup
    record = registry.intent("debug", tmp_path, tmp_path, retain=True)
    backend.add(registry, record, "debug")

    async def stopped_before_timeout(*args):
        result = await backend(*args)
        if args[0] == "stop":
            raise TimeoutError("daemon stopped the container")
        return result

    monkeypatch.setattr(resources, "docker", stopped_before_timeout)
    await registry.reconcile(record, delete=False)
    assert not backend.items["container"]["debug"]["State"]["Running"]
    assert registry.records()[0]["status"] == "retained"
    registry.admit()


async def test_retention_policy_survives_failed_observation(tmp_path, setup):
    registry, backend = setup
    record = registry.intent("debug", tmp_path, tmp_path)
    backend.add(registry, record, "debug")
    await registry.reconcile(record, delete=False)
    backend.unavailable = True
    with pytest.raises(resources.ResourceCleanupError):
        await registry.recover()
    backend.unavailable = False
    await registry.recover()
    assert "debug" in backend.items["container"]
    assert registry.records()[0]["status"] == "retained"


async def test_other_scope_recovery_cannot_clear_unpersisted_failure(
    tmp_path, setup, monkeypatch
):
    registry, backend = setup
    first = registry.intent("first", tmp_path, tmp_path / "first")
    second = registry.intent("second", tmp_path, tmp_path / "second")
    backend.add(registry, first, "first")
    backend.add(registry, second, "second")
    write = resources.atomic_write

    def fail_first(path, data):
        if path.stem == first["resource_id"]:
            raise OSError("first record disk failure")
        return write(path, data)

    monkeypatch.setattr(resources, "atomic_write", fail_first)
    with pytest.raises(OSError):
        await registry.recover(tmp_path / "first")
    await registry.recover(tmp_path / "second")
    with pytest.raises(resources.ResourceCleanupError):
        resources.ResourceRegistry(registry.root).admit()
    assert "first" in backend.items["container"]
    monkeypatch.setattr(resources, "atomic_write", write)
    await registry.recover(tmp_path / "first")
    registry.admit()


async def test_complete_stop_never_deletes_foreign_ownership(tmp_path, setup):
    registry, backend = setup
    config = SimpleNamespace(
        network=BridgeNetworkConfig(),
        output_dir=tmp_path,
        resource_registry=registry.root,
    )
    env = create_environment(config, tmp_path / "environment", "router")
    backend.add(registry, env.resource, "foreign")
    backend.items["container"]["foreign"]["Config"]["Labels"]["evograph.owner"] = (
        "foreign"
    )
    with pytest.raises(resources.ResourceCleanupError, match="ownership"):
        await env.stop(delete=True)
    assert "foreign" in backend.items["container"]
    assert registry.records()[0]["status"] == "cleanup_failed"


async def test_changed_labels_do_not_hide_a_bound_handle(tmp_path, setup):
    registry, backend = setup
    record = registry.intent("solver", tmp_path, tmp_path)
    backend.add(registry, record, "solver")
    record["handles"] = {"container": ["solver"]}
    registry.save(record)
    backend.items["container"]["solver"]["Config"]["Labels"] = {}
    with pytest.raises(resources.ResourceCleanupError, match="ownership"):
        await registry.recover()
    assert "solver" in backend.items["container"]
    assert registry.records()[0]["status"] != "released"


@pytest.mark.parametrize(
    "delete,keep,retained",
    [(False, False, True), (True, True, True), (True, False, False)],
)
async def test_trial_assembly_records_policy_before_start(
    tmp_path, setup, delete, keep, retained
):
    from evograph.integrations.harbor.trial import create_evograph_trial
    from harbor.models.trial.config import (
        AgentConfig,
        EnvironmentConfig,
        TaskConfig,
        TrialConfig,
    )

    registry, backend = setup
    task = tmp_path / "task"
    (task / "environment").mkdir(parents=True)
    (task / "tests").mkdir()
    (task / "task.toml").write_text('[environment]\ndocker_image="unused"\n')
    (task / "instruction.md").write_text("controlled task")
    (task / "tests/test.sh").write_text("#!/bin/sh\nexit 0\n")
    config = TrialConfig(
        task=TaskConfig(path=task),
        trials_dir=tmp_path / "trials",
        agent=AgentConfig(
            import_path="tests.unit.evograph.test_harbor_boundary:LifecycleAgent"
        ),
        environment=EnvironmentConfig(
            import_path="evograph.integrations.harbor.isolation:GuardedDockerEnvironment",
            delete=delete,
            kwargs={"keep_containers": keep, "resource_registry": str(registry.root)},
        ),
    )
    trial = await create_evograph_trial(config, hooks=SimpleNamespace())
    try:
        assert config.environment.kwargs["keep_containers"] is keep
        record = registry.records()[0]
        assert record["release_policy"] == ("retain" if retained else "delete")
        backend.add(registry, record, "solver")
        await resources.ResourceRegistry(registry.root).recover()
        await resources.ResourceRegistry(registry.root).recover()
        assert bool(backend.items["container"]) is retained
        if retained:
            assert not backend.items["container"]["solver"]["State"]["Running"]
    finally:
        await registry.reconcile(trial.agent_environment.resource, delete=True)
        trial._close_logger_handler()


async def test_concurrent_removal_in_progress_reobserves_and_releases_cleanly(
    tmp_path, setup, monkeypatch
):
    registry, backend = setup
    record = registry.intent("solver", tmp_path, tmp_path)
    backend.add(registry, record, "solver")
    rm_calls = 0

    async def racing_docker(*args):
        nonlocal rm_calls
        if args[:2] == ("rm", "-f"):
            rm_calls += 1
            backend.items["container"].pop(args[-1], None)
            raise resources.ResourceCleanupError(
                f"Error response from daemon: removal of container {args[-1]} is already in progress"
            )
        return await backend(*args)

    monkeypatch.setattr(resources, "docker", racing_docker)
    await registry.reconcile(record, delete=True)
    assert rm_calls == 1
    assert registry.records()[0]["status"] == "released"
    registry.intent("next", tmp_path, tmp_path)


@pytest.mark.parametrize(
    "during",
    [
        "discovery_inspect",
        "attachment_inspect",
        "delete",
        "delete_stale_listing",
        "delete_still_present",
    ],
)
async def test_network_disappearance_during_cleanup(
    tmp_path, setup, monkeypatch, during
):
    registry, backend = setup
    record = registry.intent("solver", tmp_path, tmp_path)
    backend.items["network"]["bridge"] = {
        "Id": "bridge",
        "Labels": registry.labels(record),
        "Containers": {},
    }
    backend.items["volume"]["volume"] = {
        "Name": "volume",
        "Labels": registry.labels(record),
    }
    inspections = 0
    stale_network_listing = False
    missing_network = "Error response from daemon: network bridge not found"

    async def racing_docker(*args):
        nonlocal inspections, stale_network_listing
        if args[:2] == ("network", "ls") and stale_network_listing:
            assert "volume" in backend.items["volume"]
            stale_network_listing = False
            return "bridge\n"
        if args == ("network", "inspect", "bridge"):
            inspections += 1
            if (inspections, during) in {
                (1, "discovery_inspect"),
                (2, "attachment_inspect"),
            }:
                del backend.items["network"]["bridge"]
            if "bridge" not in backend.items["network"]:
                raise resources.ResourceCleanupError(
                    f"docker network inspect bridge failed (exit 1): {missing_network}"
                )
        if args == ("network", "rm", "bridge"):
            if during != "delete_still_present":
                del backend.items["network"]["bridge"]
            stale_network_listing = during == "delete_stale_listing"
            raise resources.ResourceCleanupError(
                f"docker network rm bridge failed (exit 1): {missing_network}"
            )
        return await backend(*args)

    monkeypatch.setattr(resources, "docker", racing_docker)
    if during == "delete_still_present":
        with pytest.raises(resources.ResourceCleanupError, match=missing_network):
            await registry.recover()
        assert registry.records()[0]["status"] == "cleanup_failed"
        with pytest.raises(resources.ResourceCleanupError, match="admission"):
            registry.admit()
        return

    await registry.recover()
    assert not any(backend.items.values())
    assert registry.records()[0]["status"] == "released"
    registry.admit()


async def test_recovery_waits_for_cleanup_of_the_same_resource(
    tmp_path, setup, monkeypatch
):
    registry, backend = setup
    record = registry.intent("solver", tmp_path, tmp_path)
    backend.add(registry, record, "solver")
    entered, release = asyncio.Event(), asyncio.Event()

    async def pause_cleanup():
        entered.set()
        await release.wait()
        assert "solver" in backend.items["container"]

    cleanup = asyncio.create_task(
        registry.reconcile(record, before_delete=pause_cleanup)
    )
    async with asyncio.timeout(5):
        await entered.wait()
        recovery = resources.ResourceRegistry(registry.root)
        recovering = asyncio.Event()
        reconcile = recovery.reconcile

        async def begin_recovery(*args, **kwargs):
            recovering.set()
            await reconcile(*args, **kwargs)

        monkeypatch.setattr(recovery, "reconcile", begin_recovery)
        pending = asyncio.create_task(recovery.recover(tmp_path))
        try:
            await recovering.wait()
            assert "solver" in backend.items["container"]
            assert recovery.records()[0]["status"] == "cleanup_pending"
        finally:
            release.set()
            await asyncio.gather(cleanup, pending)
    assert not backend.items["container"]
    assert registry.records()[0]["status"] == "released"


async def test_docker_retries_transient_timeout_and_kills_stalled_process(monkeypatch):
    monkeypatch.setattr(resources, "DOCKER_TIMEOUT_ATTEMPTS", 3)
    monkeypatch.setattr(resources, "DOCKER_TIMEOUT_BACKOFF_SEC", (0.0, 0.0))
    killed = []

    class FakeProcess:
        def __init__(self, should_timeout: bool, out: bytes = b"ok\n"):
            self.should_timeout = should_timeout
            self.out = out
            self.returncode: int | None = None

        async def communicate(self):
            if self.should_timeout:
                raise TimeoutError("simulated daemon stall")
            self.returncode = 0
            return self.out, b""

        def kill(self):
            killed.append(True)
            self.returncode = -9

        async def wait(self):
            return self.returncode

    attempts = [FakeProcess(True), FakeProcess(False, b"net-1\n")]

    async def fake_exec(*args, **kwargs):
        return attempts.pop(0)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    output = await resources.docker("network", "ls", "-q")
    assert output == "net-1\n"
    assert len(killed) == 1


async def test_docker_raises_timeout_after_exhausting_retries(monkeypatch):
    monkeypatch.setattr(resources, "DOCKER_TIMEOUT_ATTEMPTS", 2)
    monkeypatch.setattr(resources, "DOCKER_TIMEOUT_BACKOFF_SEC", (0.0,))
    created = 0

    class StalledProcess:
        returncode: int | None = None

        async def communicate(self):
            raise TimeoutError("simulated daemon stall")

        def kill(self):
            self.returncode = -9

        async def wait(self):
            return self.returncode

    async def fake_exec(*args, **kwargs):
        nonlocal created
        created += 1
        return StalledProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    with pytest.raises(TimeoutError, match="2 attempts"):
        await resources.docker("network", "ls", "-q")
    assert created == 2


async def test_docker_does_not_retry_mutating_rm_without_ownership_recheck(
    tmp_path, setup, monkeypatch
):
    registry, backend = setup
    record = registry.intent("solver", tmp_path, tmp_path)
    record["handles"] = {"volume": ["shared-vol"]}
    backend.items["volume"]["shared-vol"] = {
        "Name": "shared-vol",
        "Labels": registry.labels(record),
    }

    async def timed_out_rm(*args):
        if args[:2] == ("volume", "rm"):
            backend.items["volume"]["shared-vol"] = {
                "Name": "shared-vol",
                "Labels": {"evograph.owner": "other-owner"},
            }
            raise TimeoutError("docker volume rm timed out")
        return await backend(*args)

    monkeypatch.setattr(resources, "docker", timed_out_rm)
    with pytest.raises(resources.ResourceCleanupError, match="ownership mismatch"):
        await registry._release(record, "volume", "shared-vol", delete=True)
    assert (
        backend.items["volume"]["shared-vol"]["Labels"]["evograph.owner"]
        == "other-owner"
    )


async def test_recover_blocking_preserves_active_and_intent_records(tmp_path, setup):
    registry, backend = setup
    healthy_active = registry.intent("active-trial", tmp_path, tmp_path)
    healthy_active["status"] = "active"
    registry.save(healthy_active)
    backend.add(registry, healthy_active, "active-container")

    healthy_intent = registry.intent("intent-trial", tmp_path, tmp_path)
    backend.add(registry, healthy_intent, "intent-container")

    broken = registry.intent("broken-trial", tmp_path, tmp_path)
    broken["status"] = "cleanup_failed"
    registry.save(broken)
    backend.add(registry, broken, "broken-container")

    with pytest.raises(resources.ResourceCleanupError, match="admission"):
        registry.admit()

    await registry.recover_blocking()
    registry.admit()

    assert "broken-container" not in backend.items["container"]
    assert "active-container" in backend.items["container"]
    assert "intent-container" in backend.items["container"]
    by_id = {r["resource_id"]: r["status"] for r in registry.records()}
    assert by_id[broken["resource_id"]] == "released"
    assert by_id[healthy_active["resource_id"]] == "active"
    assert by_id[healthy_intent["resource_id"]] == "intent"


async def test_recover_blocking_cancels_shared_task_when_last_waiter_cancels(
    tmp_path, setup, monkeypatch
):
    registry, _ = setup
    broken = registry.intent("broken-trial", tmp_path, tmp_path)
    broken["status"] = "cleanup_failed"
    registry.save(broken)

    entered = asyncio.Event()
    cancelled = False

    async def slow_reconcile(record, *, delete=None):
        nonlocal cancelled
        entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled = True
            raise

    reconcile = registry.reconcile
    monkeypatch.setattr(registry, "reconcile", slow_reconcile)
    waiter = asyncio.create_task(registry.recover_blocking())
    await entered.wait()
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert cancelled is True
    monkeypatch.setattr(registry, "reconcile", reconcile)
    await asyncio.wait_for(registry.recover_blocking(), timeout=5)
    registry.admit()
