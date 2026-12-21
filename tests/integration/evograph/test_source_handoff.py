import os
from pathlib import PurePosixPath

import pytest

from evograph.claude.installation import python_command
from evograph.domain.evidence import ArtifactEntry, ArtifactManifest
from evograph.evidence.paths import PathRegistry
from evograph.evidence.source import capture_sources, observe_sources, source_changes
from evograph.knowledge.io import digest
from evograph.runtime.transport import ArtifactTransport, TransportError
from tests.integration.evograph.test_resource_recovery import environment
from tests.unit.evograph.test_evidence_streams import session

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("EVOGRAPH_DOCKER_IMAGE"),
        reason="requires explicit local Docker image",
    ),
]


@pytest.mark.parametrize("extra_files", [0, 1024])
async def test_verifier_changes_do_not_replace_learning_source(tmp_path, extra_files):
    sandbox = environment(tmp_path, "source", tmp_path / "resources")
    await sandbox.start(force_build=False)
    try:
        setup = await sandbox.exec("useradd -m author && mkdir /testbed", user="root")
        assert setup.return_code == 0
        result = await sandbox.exec(
            python_command(
                "import pathlib; p=pathlib.Path('/testbed'); (p/'source.py').write_bytes(b'solver\\n'); (p/'binary').write_bytes(b'\\x00\\xff'); (p/'.git').mkdir(); (p/'.git/private').write_text('private history')",
                {},
            ),
            user="root",
        )
        assert result.return_code == 0
        large = await sandbox.exec(
            python_command(
                "import pathlib,json,sys; p=pathlib.Path('/testbed'); "
                "[(p/('resource-'+str(n)+'x'*160)).write_bytes(b'resource') "
                "for n in range(json.loads(sys.argv[1])['count'])]",
                {"count": extra_files},
            ),
            user="root",
        )
        assert large.return_code == 0
        protected = await sandbox.exec(
            python_command(
                "import pathlib; p=pathlib.Path('/testbed'); (p/'restricted').write_text('private fixture'); (p/'restricted').chmod(0o600); (p/'.gitignore').write_text('generated.py\\n'); (p/'generated.py').write_text('solver generated')",
                {},
            ),
            user="root",
        )
        assert protected.return_code == 0
        denied = await sandbox.exec("cat /testbed/restricted", user="author")
        assert denied.return_code != 0
        snapshot = await capture_sources(
            sandbox,
            PurePosixPath("/testbed"),
            tmp_path / "snapshot",
            reader_user="author",
        )
        assert not (snapshot.root / "restricted").exists()
        assert snapshot.file("generated.py").read_text() == "solver generated"
        result = await sandbox.exec(
            python_command(
                "import pathlib; p=pathlib.Path('/testbed'); (p/'source.py').write_text('verifier replacement'); (p/'binary').unlink(); (p/'private_test.py').write_text('hidden test')",
                {},
            ),
            user="root",
        )
        assert result.return_code == 0
        changes = source_changes(
            snapshot,
            await observe_sources(
                sandbox, PurePosixPath("/testbed"), reader_user="author"
            ),
        )
        assert {e["path"] for e in changes["changes"]} == {
            "source.py",
            "binary",
            "private_test.py",
        }
        paths = PathRegistry()
        destination = paths.artifact_root / "evidence/source-view"
        transport = ArtifactTransport(sandbox, paths)
        await transport.upload_tree(snapshot.root, destination)
        spec = session().model_copy(
            update={
                "cwd": str(destination),
                "access_manifest": session().access_manifest.model_copy(
                    update={
                        "read_paths": (destination,),
                        "write_paths": (),
                        "denied_paths": (PurePosixPath("/testbed"),),
                    }
                ),
                "expected_outputs": (),
            }
        )
        entries = tuple(
            ArtifactEntry(
                artifact_id="source-" + digest(e["path"].encode()),
                environment_path=destination / e["path"],
                sha256=e["sha256"],
                byte_count=e["size"],
                media_type="application/octet-stream",
                schema_version=None,
                produced_by_session=None,
                rollout_id=spec.rollout_id,
                attempt_id=spec.attempt_id,
                readable_by_roles=("extract",),
            )
            for e in snapshot.entries
            if e["kind"] == "file"
        )
        probe = await transport.probe_session(
            spec,
            ArtifactManifest(
                manifest_id="sources", rollout_id=spec.rollout_id, entries=entries
            ),
            readonly_paths=(destination,),
        )
        assert probe.effective_uid != 0
        assert set(probe.checked_artifact_ids) == {
            entry.artifact_id for entry in entries
        }
        if extra_files:
            target = destination / ("resource-1023" + "x" * 160)
            changed = await sandbox.exec(
                python_command(
                    "import pathlib,json,sys; pathlib.Path(json.loads(sys.argv[1])['path']).write_bytes(b'changed')",
                    {"path": str(target)},
                ),
                user="root",
            )
            assert changed.return_code == 0
            with pytest.raises(TransportError, match="digest or size mismatch"):
                await transport.probe_session(
                    spec,
                    ArtifactManifest(
                        manifest_id="sources",
                        rollout_id=spec.rollout_id,
                        entries=entries,
                    ),
                    readonly_paths=(destination,),
                )
        result = await sandbox.exec(
            python_command(
                "import json,pathlib,sys; p=pathlib.Path(json.loads(sys.argv[1])['root']); assert (p/'source.py').read_bytes()==b'solver\\n'; assert (p/'binary').read_bytes()==b'\\x00\\xff'; assert not (p/'private_test.py').exists(); assert not (p/'.git').exists(); assert not (p/'restricted').exists(); assert (p/'generated.py').read_text()=='solver generated'",
                {"root": str(destination)},
            ),
            user="author",
        )
        assert result.return_code == 0
    finally:
        await sandbox.stop(delete=True)
