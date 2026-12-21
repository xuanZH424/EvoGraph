import asyncio
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace

import pytest

from evograph.integrations.harbor.resources import ResourceRegistry
from tests.integration.evograph.test_resource_recovery import environment

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("EVOGRAPH_DOCKER_IMAGE"),
        reason="requires local Python Docker image",
    ),
]


async def router_child(root, window):
    from evograph.claude.installation import ClaudeInstallationSpec, REQUIRED_FLAGS
    from evograph.graph import induced
    from evograph.runtime import routing
    from evograph.integrations.harbor import resources
    from tests.unit.evograph.streaming_support import make_runner

    root = Path(root)
    runner = make_runner(root / "inputs", count=1, enabled=False)
    await runner.initialize()
    (root / "coordinator.json").write_text(runner.config.model_dump_json())
    config = runner.run_config(0, 1)
    program = root / "router-cli"
    program.write_text(
        "#!/usr/local/bin/python3\nimport json,os,pathlib,sys,time\n"
        "if '--version' in sys.argv: print('2.1.229 (Claude Code)');sys.exit()\n"
        + "if '--help' in sys.argv: print("
        + repr(" ".join(REQUIRED_FLAGS))
        + ");sys.exit()\n"
        + "def flag(name):return sys.argv[sys.argv.index(name)+1]\n"
        + "print(json.dumps({'type':'system','subtype':'init','session_id':flag('--session-id'),'cwd':os.getcwd(),'claude_code_version':'2.1.229','tools':flag('--tools').split(','),'skills':[],'plugins':[],'mcp_servers':[]}),flush=True)\n"
        + (
            "pathlib.Path('/evograph/routing/output/started').write_text(flag('--session-id'))\ntime.sleep(90)\n"
            if window == "running"
            else ""
        )
        + "pathlib.Path('/evograph/routing/output/selection.json').write_text('[]')\n"
        + "print(json.dumps({'type':'result','is_error':False,'result':'selected'}),flush=True)\n"
    )
    config = config.model_copy(
        update={
            "installation": ClaudeInstallationSpec(
                source_path=program,
                sha256=hashlib.sha256(program.read_bytes()).hexdigest(),
            )
        }
    )
    if window == "inflight":
        docker = shutil.which("docker")
        tools = root / "tools"
        tools.mkdir()
        wrapper = tools / "docker"
        wrapper.write_text(
            "#!"
            + sys.executable
            + "\nimport os,pathlib,sys,time\n"
            + "if 'compose' in sys.argv and 'up' in sys.argv:\n"
            + " pathlib.Path("
            + repr(str(root / "creation-entered"))
            + ").touch()\n"
            + " while not pathlib.Path("
            + repr(str(root / "creation-release"))
            + ").exists():time.sleep(.02)\n"
            + "os.execv("
            + repr(docker)
            + ",["
            + repr(docker)
            + ",*sys.argv[1:]])\n"
        )
        wrapper.chmod(0o755)
        os.environ["PATH"] = str(tools) + os.pathsep + os.environ["PATH"]
    save = resources.ResourceRegistry.save

    def checkpoint(self, record):
        if window == "active_unrecorded" and record["status"] == "active":
            print("READY", flush=True)
            sys.stdin.read()
        save(self, record)
        if window == "intent" and record["status"] == "intent":
            print("READY", flush=True)
            sys.stdin.read()

    resources.ResourceRegistry.save = checkpoint
    native_exec = resources.ManagedDockerEnvironment.exec

    async def execute(self, command, **kwargs):
        if window == "running" and "--output-format=stream-json" in command:
            running = asyncio.create_task(native_exec(self, command, **kwargs))
            async with asyncio.timeout(30):
                while True:
                    probe = await native_exec(
                        self, "test -s /evograph/routing/output/started", user="root"
                    )
                    if probe.return_code == 0:
                        break
                    if running.done():
                        await running
                        raise AssertionError(
                            "Router CLI exited before its start marker"
                        )
                    await asyncio.sleep(0.05)
            print("READY", flush=True)
            return await running
        return await native_exec(self, command, **kwargs)

    resources.ManagedDockerEnvironment.exec = execute
    docker_command = resources.docker

    async def clean(*arguments):
        if window == "cleanup" and arguments[0] == "rm":
            print("READY", flush=True)
            await asyncio.Event().wait()
        return await docker_command(*arguments)

    resources.docker = clean
    snapshot = runner.store.load()
    backend = routing.ClaudeCodeRouterBackend(
        config, config.output_dir / "router", "rollout", "attempt"
    )
    await backend.prepare(
        snapshot,
        SimpleNamespace(
            snapshot_id=snapshot.graph.snapshot_id,
            candidate_graph=induced(snapshot.graph, ("A@1",)),
        ),
    )
    await backend.complete("Choose a candidate", "public task")


@pytest.mark.parametrize(
    "window", ["intent", "inflight", "active_unrecorded", "running", "cleanup"]
)
async def test_router_host_death_recovers_before_new_admission(tmp_path, window):
    from evograph.runtime.job import JobConfig
    from evograph.runtime.streaming import StreamingJobRunner

    unrelated = environment(tmp_path, "unrelated", tmp_path / "unrelated-registry")
    await unrelated.start(force_build=False)
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import asyncio,sys;from tests.integration.evograph.test_router_recovery import router_child;asyncio.run(router_child(*sys.argv[1:]))",
        str(tmp_path),
        window,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    registry = ResourceRegistry(tmp_path / "inputs/job/resources")
    recovering = None
    try:
        async with asyncio.timeout(120):
            if window == "inflight":
                while not (tmp_path / "creation-entered").exists():
                    if child.returncode is not None:
                        _, error = await child.communicate()
                        pytest.fail(error.decode())
                    await asyncio.sleep(0.05)
            else:
                while True:
                    line = await child.stdout.readline()
                    if line.strip() == b"READY":
                        break
                    if not line:
                        _, error = await child.communicate()
                        pytest.fail(error.decode())
        child.kill()
        await child.wait()
        assert len(registry.records()) == 1
        config = JobConfig.model_validate_json(
            (tmp_path / "coordinator.json").read_bytes()
        )
        previous_issues = json.loads((config.job_dir / "stream-job.json").read_bytes())[
            "issues"
        ]
        resumed = StreamingJobRunner(config, legacy_results=False)
        recovering = asyncio.create_task(resumed.initialize(resume=True))
        if window == "inflight":
            await asyncio.sleep(0.3)
            assert not recovering.done()
            assert registry.records()[0]["status"] != "released"
            (tmp_path / "creation-release").touch()
        await recovering
        await StreamingJobRunner(config, legacy_results=False).initialize(resume=True)
        assert registry.records()[0]["status"] == "released"
        assert not any((await registry.observe(registry.records()[0])).values())
        assert (await unrelated.registry.observe(unrelated.resource))["container"]
        assert resumed.state["issues"] == previous_issues
    finally:
        (tmp_path / "creation-release").touch()
        if child.returncode is None:
            child.kill()
            await child.wait()
        if recovering is not None and not recovering.done():
            await recovering
        await registry.recover()
        await unrelated.stop(delete=True)
