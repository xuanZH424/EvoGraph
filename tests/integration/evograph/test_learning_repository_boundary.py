import asyncio
import json
import os
from pathlib import PurePosixPath
from uuid import uuid4

import pytest

from evograph.claude.installation import python_command
from evograph.claude.session import AccessManifest, SessionSpec
from evograph.integrations.harbor.isolation import (
    GuardedDockerEnvironment,
    LeakagePolicy,
    PhaseIsolation,
)
from harbor.models.task.config import EnvironmentConfig
from harbor.models.trial.paths import TrialPaths

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("EVOGRAPH_DOCKER_IMAGE")
        or not os.environ.get("EVOGRAPH_DOCKER_REPOSITORY"),
        reason="requires an explicitly selected task image and its repository path",
    ),
]


async def test_learning_hides_old_source_and_restores_access_after_failure(tmp_path):
    repository = PurePosixPath(os.environ["EVOGRAPH_DOCKER_REPOSITORY"])
    policy = LeakagePolicy()
    paths = TrialPaths(tmp_path / "trial")
    paths.mkdir()
    definition = tmp_path / "definition"
    definition.mkdir()
    environment = GuardedDockerEnvironment(
        session_id="learning-source-boundary-" + uuid4().hex,
        environment_name="learning-source-boundary",
        environment_dir=definition,
        trial_paths=paths,
        task_env_config=EnvironmentConfig(
            docker_image=os.environ["EVOGRAPH_DOCKER_IMAGE"]
        ),
        resource_registry=str(tmp_path / "resources"),
        bridge={"subnet_pool": "172.28.0.0/16"},
    )
    isolation = PhaseIsolation(
        environment,
        policy=policy,
        repository=repository,
        repo_id="controlled/repository",
        home=PurePosixPath("/home/evograph"),
        model_urls=(),
        archive_root=tmp_path / "isolation",
    )
    try:
        await environment.start(force_build=False)
        await isolation.prepare()
        await isolation.restrict()
        setup = r"""
import json,pathlib,sys
root=pathlib.Path(json.loads(sys.argv[1]));source=pathlib.Path('/evograph/learning-source')
source.mkdir(parents=True)
(source/'learning_marker.py').write_text("value = 'supplied-source'\n")
(source/'learning_marker.py').chmod(0o444);source.chmod(0o555)
(root/'learning_marker.py').write_text("value = 'old-worktree'\n")
"""
        result = await environment.exec(
            python_command(setup, str(repository)), user="root"
        )
        assert result.return_code == 0, result.stderr
        probe = r"""
import json,os,pathlib,sys
root=pathlib.Path(json.loads(sys.argv[1]));info=root.stat()
try:
    (root/'learning_marker.py').read_text();accessible=True
except PermissionError:
    accessible=False
sys.path.insert(0,'/evograph/learning-source')
import learning_marker
print(json.dumps({'old_accessible':accessible,'source_value':learning_marker.value,
                 'source_file':learning_marker.__file__,
                 'metadata':[info.st_uid,info.st_gid,info.st_mode & 0o7777]}))
"""

        async def observe():
            result = await environment.exec(
                python_command(probe, str(repository)), user=policy.agent_user
            )
            assert result.return_code == 0, result.stderr
            return json.loads(result.stdout)

        before = await observe()
        assert before["old_accessible"]
        for role in ("extract", "edit", "consolidate"):
            for failure in (
                None,
                ValueError("controlled failure"),
                asyncio.CancelledError("cancel"),
            ):
                identity = str(uuid4())
                log = PurePosixPath("/evograph/boundary-session") / identity
                spec = SessionSpec(
                    role=role,
                    session_id=identity,
                    rollout_id="boundary-rollout",
                    attempt_id="boundary-attempt",
                    executable_path=PurePosixPath("/usr/bin/python3"),
                    cli_version="controlled-probe",
                    model_config_ref="unused",
                    cwd="/evograph/learning-source",
                    user=policy.agent_user,
                    group=policy.agent_user,
                    home=isolation.home,
                    claude_config_dir=log / "config",
                    tool_profile="controlled-probe",
                    access_manifest=AccessManifest(
                        read_paths=(PurePosixPath("/evograph/learning-source"),),
                        write_paths=(PurePosixPath("/evograph/bank/output"),),
                        denied_paths=(repository,),
                    ),
                    user_prompt_path=log / "user.txt",
                    stdout_path=log / "stdout.txt",
                    stderr_path=log / "stderr.txt",
                    stream_path=log / "stream.jsonl",
                    timeout_sec=30,
                    expected_outputs=(),
                )

                async def exercise():
                    async with isolation.learning_phase(spec):
                        during = await observe()
                        assert not during["old_accessible"]
                        assert during["source_value"] == "supplied-source"
                        assert during["source_file"].startswith(
                            "/evograph/learning-source/"
                        )
                        if failure is not None:
                            raise failure

                if failure is None:
                    await exercise()
                else:
                    with pytest.raises(type(failure)) as caught:
                        await exercise()
                    assert caught.value is failure
                after = await observe()
                assert after["old_accessible"]
                assert after["metadata"] == before["metadata"]
    finally:
        await environment.stop(delete=True)
    assert all(r["status"] == "released" for r in environment.registry.records())
