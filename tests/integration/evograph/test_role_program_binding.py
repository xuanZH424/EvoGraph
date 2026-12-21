import hashlib
import json
import os
from pathlib import PurePosixPath
from uuid import uuid4

import pytest

from evograph.claude.installation import (
    ClaudeInstallationSpec,
    install_claude,
    python_command,
    REQUIRED_FLAGS,
)
from evograph.claude.execution import ClaudeModelSpec
from evograph.claude.extraction import ExtractionRunner
from evograph.claude.editing import EditingRunner
from evograph.claude.session import SessionSpec
from evograph.runtime.routing import RouterRunner, ROUTING_OUTPUT
from evograph.runtime.aggregation_environment import ConsolidationRunner
from evograph.runtime.conflict_session import ConflictRunner
from tests.integration.evograph.test_resource_recovery import environment

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("EVOGRAPH_DOCKER_IMAGE"),
        reason="requires explicit local Python Docker image",
    ),
]

PROGRAM = """#!/usr/local/bin/python3
import json,os,pathlib,subprocess,sys
if '--version' in sys.argv:
    print('2.1.229 (Claude Code)');sys.exit()
if '--help' in sys.argv:
    print(%r);sys.exit()
def flag(name):return sys.argv[sys.argv.index(name)+1]
observed={'argv':sys.argv[1:],'uid':os.getuid(),'cwd':os.getcwd(),'path':os.environ['PATH'],
          'tool':subprocess.check_output(['task-path-tool'],text=True).strip()}
pathlib.Path('/home/author/observed.json').write_text(json.dumps(observed))
print(json.dumps({'type':'system','subtype':'init','session_id':flag('--session-id'),
 'cwd':os.getcwd(),'claude_code_version':'2.1.229','tools':flag('--tools').split(','),
 'skills':[],'plugins':[],'mcp_servers':[]}),flush=True)
print(json.dumps({'type':'result','is_error':False,'result':'synthetic result'}),flush=True)
""" % (" ".join(REQUIRED_FLAGS),)


@pytest.mark.parametrize(
    "role,runner_type,fault",
    [
        ("extract", ExtractionRunner, None),
        ("edit", EditingRunner, None),
        ("router", RouterRunner, None),
        ("consolidate", ConsolidationRunner, None),
        ("consolidate", ConflictRunner, None),
        *[
            ("extract", ExtractionRunner, fault)
            for fault in ("digest", "writable_parent", "symlink", "writable_program")
        ],
    ],
)
async def test_real_role_runner_preserves_arguments_environment_and_program_identity(
    tmp_path, role, runner_type, fault
):
    sandbox = environment(tmp_path, "role", tmp_path / "resources")
    await sandbox.start(force_build=False)
    try:
        source = tmp_path / "synthetic-cli"
        source.write_text(PROGRAM)
        installation = ClaudeInstallationSpec(
            source_path=source, sha256=hashlib.sha256(source.read_bytes()).hexdigest()
        )
        installed = await install_claude(sandbox, installation)
        metadata = await sandbox.exec(
            python_command(
                "import json,pathlib,sys;p=pathlib.Path(json.loads(sys.argv[1])['path']);print(json.dumps([(str(x),x.lstat().st_uid,x.lstat().st_mode) for x in (p,*p.parents)]))",
                {"path": str(installation.executable_path)},
            ),
            user="root",
        )
        (tmp_path / "installed-ownership.json").write_text(metadata.stdout)
        assert all(row[1] == 0 for row in json.loads(metadata.stdout)), metadata.stdout
        setup = await sandbox.exec(
            "useradd -m -s /bin/bash author && mkdir -p /testbed /task-tools /home/author/.local/bin && printf '#!/bin/sh\\nprintf task-tool-ok' > /task-tools/task-path-tool && chmod 755 /task-tools/task-path-tool && printf '#!/bin/sh\\ntouch /home/author/alias-used; exit 74' > /home/author/.local/bin/claude && chmod 755 /home/author/.local/bin/claude && chown -R author:author /home/author",
            user="root",
        )
        assert setup.return_code == 0
        identity = str(uuid4())
        remote = PurePosixPath("/home/author") / identity
        outputs = (
            (ROUTING_OUTPUT,)
            if role == "router"
            else ((remote / "output" / "experience.json",) if role == "extract" else ())
        )
        spec = SessionSpec(
            role=role,
            session_id=identity,
            rollout_id="test",
            attempt_id="1",
            executable_path=installation.executable_path,
            cli_version=installation.version,
            model_config_ref="offline",
            cwd="/testbed",
            user="author",
            group="author",
            home="/home/author",
            claude_config_dir=remote / "config",
            tool_profile=role,
            access_manifest={
                "read_paths": ["/testbed"],
                "write_paths": [
                    str(
                        ROUTING_OUTPUT.parent if role == "router" else remote / "output"
                    )
                ],
            },
            user_prompt_path=remote / "user.txt",
            stdout_path=remote / "stdout.txt",
            stderr_path=remote / "stderr.txt",
            stream_path=remote / "stream.jsonl",
            expected_outputs=outputs,
            timeout_sec=20,
        )
        runner = runner_type(
            installation,
            ClaudeModelSpec(model="offline", base_url="http://example.invalid"),
            tmp_path / "archive",
        )
        await runner.prepare(sandbox, spec)
        prompt = "literal $(touch /home/author/shell-expanded); `false` ' quoted\nsecond line"
        result = await sandbox.exec(
            python_command(
                "import pathlib,json,sys;p=json.loads(sys.argv[1]);pathlib.Path(p['path']).write_text(p['prompt'])",
                {"path": str(spec.user_prompt_path), "prompt": prompt},
            ),
            user="author",
        )
        assert result.return_code == 0
        original_exec = sandbox.exec

        async def task_environment(command, **kwargs):
            kwargs["env"] = {
                **(kwargs.get("env") or {}),
                "PATH": "/task-tools:/usr/local/bin:/usr/bin:/bin",
            }
            return await original_exec(command, **kwargs)

        sandbox.exec = task_environment
        if fault:
            target = str(installation.executable_path)
            command = {
                "digest": "printf '\n# changed after preparation\n' >> " + target,
                "writable_parent": "chmod 777 "
                + str(installation.executable_path.parent),
                "symlink": "mv "
                + target
                + " "
                + target
                + ".real && ln -s "
                + target
                + ".real "
                + target,
                "writable_program": "chmod 777 " + target,
            }[fault]
            changed = await original_exec(command, user="root")
            assert changed.return_code == 0
            with pytest.raises(Exception):
                await runner.run(sandbox, spec)
            binding = json.loads((runner.archive / "program-binding.json").read_bytes())
            assert binding["status"] == "identity_rejected"
            expected = "identity changed" if fault == "digest" else "not protected"
            assert expected in binding["reason"]
            no_execution = await original_exec(
                "test ! -e /home/author/observed.json && test ! -e /home/author/alias-used",
                user="root",
            )
            assert no_execution.return_code == 0
            return
        await runner.run(sandbox, spec)
        observed = tmp_path / "observed.json"
        await sandbox.download_file("/home/author/observed.json", observed)
        value = json.loads(observed.read_bytes())
        assert value["uid"] != 0 and value["cwd"] == "/testbed"
        assert value["tool"] == "task-tool-ok"
        assert (
            value["argv"][value["argv"].index("--tools") + 1].split(",")
            == runner.parameters(spec)["tools"]
        )
        assert runner.receipt.init_verified
        binding = json.loads((runner.archive / "program-binding.json").read_bytes())
        assert binding["status"] == "exec_confirmed"
        assert binding["sha256"] == installed.sha256
        assert binding["inode"] > 0
        result = await original_exec(
            "test ! -e /home/author/alias-used && test ! -e /home/author/shell-expanded",
            user="root",
        )
        assert result.return_code == 0
        for command in (
            "echo changed >> " + str(installation.executable_path),
            "mv " + str(installation.executable_path) + " /home/author/replaced",
        ):
            result = await original_exec(command, user="author")
            assert result.return_code != 0
    finally:
        await sandbox.stop(delete=True)


@pytest.mark.parametrize("role", ["vanilla", "solve"])
async def test_native_solver_and_vanilla_actual_isolation_and_run(
    tmp_path, monkeypatch, role
):
    from evograph.claude.projection import ProjectionManifest
    from evograph.integrations.harbor.vanilla_agent import IsolatedClaudeCode
    from evograph.integrations.harbor.solver_agent import EvoGraphClaudeCode
    from evograph.integrations.harbor.isolation import (
        GuardedDockerEnvironment,
        PhaseIsolation,
    )
    from harbor.models.task.config import EnvironmentConfig
    from harbor.models.trial.config import ServiceVolumeConfig
    from harbor.models.trial.paths import TrialPaths
    from harbor.models.agent.context import AgentContext
    from tests.unit.evograph.test_execution_supervision import solver_configuration

    monkeypatch.setenv("BUILDX_CONFIG", str(tmp_path / "buildx"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "")
    task = tmp_path / "task"
    definition = task / "environment"
    definition.mkdir(parents=True)
    (task / "tests").mkdir()
    (task / "task.toml").write_text('[agent]\nuser="author"\n')
    (task / "tests/config.json").write_text(
        json.dumps(
            {
                "instance_id": "fixture-1",
                "repo": "owner/repo",
                "base_commit": "a" * 40,
                "problem_statement": "Inspect the controlled task.",
            }
        )
    )
    (definition / "Dockerfile").write_text(
        "FROM " + os.environ["EVOGRAPH_DOCKER_IMAGE"] + "\nWORKDIR /testbed\n"
        "RUN git init && git -c user.email=test@example.invalid -c user.name=test commit --allow-empty -m baseline\n"
    )
    paths = TrialPaths(tmp_path / "trial")
    paths.mkdir()
    sandbox = GuardedDockerEnvironment(
        session_id="native-role",
        environment_dir=definition,
        environment_name="native-role-" + uuid4().hex,
        trial_paths=paths,
        task_env_config=EnvironmentConfig(),
        resource_registry=str(tmp_path / "resources"),
        mounts=[
            ServiceVolumeConfig(
                type="bind", source=str(paths.agent_dir.resolve()), target="/logs/agent"
            )
        ],
    )
    await sandbox.start(force_build=False)
    try:
        source = tmp_path / "synthetic-cli"
        source.write_text(
            PROGRAM.replace(
                "def flag(name):return sys.argv[sys.argv.index(name)+1]",
                "def flag(name):return sys.argv[sys.argv.index(name)+1] if name in sys.argv else 'synthetic-session'",
            )
        )
        installation = ClaudeInstallationSpec(
            source_path=source, sha256=hashlib.sha256(source.read_bytes()).hexdigest()
        )
        runtime = {
            "installation": installation.model_dump(mode="json"),
            "model": {
                "model": "offline",
                "base_url": "http://192.0.2.1:1",
                "api_key_env": "EVOGRAPH_TEST_UNUSED",
            },
            "isolation": {"agent_user": "author"},
            "solver_home": "/home/author",
        }
        if role == "vanilla":
            agent = IsolatedClaudeCode(
                paths.agent_dir, benchmark="swebench", runtime=runtime
            )
            await agent.setup(sandbox)
        else:
            data = solver_configuration(tmp_path)
            data["session"]["executable_path"] = str(installation.executable_path)
            manifest = ProjectionManifest(
                snapshot_id="fixture",
                repo_id="owner/repo",
                selected_node_ids=(),
                packages=(),
            )
            agent = EvoGraphClaudeCode(
                paths.agent_dir,
                benchmark="swebench",
                runtime=runtime,
                session=data["session"],
                projection_manifest=manifest.model_dump(mode="json"),
            )
            await agent.setup(sandbox)
            agent.isolation = PhaseIsolation(
                sandbox,
                policy=agent.runtime.isolation,
                repository=PurePosixPath("/testbed"),
                repo_id="owner/repo",
                home=agent.runtime.solver_home,
                model_urls=(agent.runtime.model.base_url,),
                archive_root=tmp_path / "isolation",
            )
            await agent.isolation.prepare()
            await agent.configure(sandbox)
        setup = await sandbox.exec(
            "mkdir -p /task-tools /home/author/.local/bin && printf '#!/bin/sh\\nprintf task-tool-ok' > /task-tools/task-path-tool && chmod 755 /task-tools/task-path-tool && rm /home/author/.local/bin/claude && printf '#!/bin/sh\\ntouch /home/author/alias-used; exit 74' > /home/author/.local/bin/claude && chmod 755 /home/author/.local/bin/claude && chown author:author /home/author/.local/bin/claude",
            user="root",
        )
        assert setup.return_code == 0
        original_exec = sandbox.exec

        async def task_environment(command, **kwargs):
            kwargs["env"] = {
                **(kwargs.get("env") or {}),
                "PATH": "/task-tools:/usr/local/bin:/usr/bin:/bin",
            }
            return await original_exec(command, **kwargs)

        sandbox.exec = task_environment
        prompt = "literal $(touch /home/author/shell-expanded); `false` ' quoted\nsecond line"
        await agent.run(prompt, sandbox, AgentContext())
        observed = tmp_path / "observed.json"
        await sandbox.download_file("/home/author/observed.json", observed)
        value = json.loads(observed.read_bytes())
        assert value["uid"] == agent.runtime.isolation.agent_uid
        assert value["cwd"] == "/testbed" and value["tool"] == "task-tool-ok"
        assert value["argv"][value["argv"].index("--tools") + 1].split(",") == list(
            agent.solver_tools()
        )
        binding = json.loads((paths.agent_dir / "program-binding.json").read_bytes())
        assert binding["status"] == "exec_confirmed"
        assert binding["sha256"] == installation.sha256
        no_alias = await original_exec(
            "test ! -e /home/author/alias-used && test ! -e /home/author/shell-expanded",
            user="root",
        )
        assert no_alias.return_code == 0
    finally:
        await sandbox.stop(delete=True)
