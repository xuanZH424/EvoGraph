from __future__ import annotations

import hashlib
import json
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import uuid4

from evograph.claude.installation import python_command
from evograph.knowledge.io import atomic_write, canonical_bytes
from evograph.runtime.transport import TransferEnvironment


class GitIsolationError(RuntimeError):
    pass


_SEAL = r"""
import hashlib,json,os,pathlib,shlex,shutil,subprocess,sys,tarfile,tempfile
p=json.loads(sys.argv[1]); root=pathlib.Path(p['root']); git=root/'.git'; out=pathlib.Path(p['archive'])
if not root.is_dir() or root.is_symlink(): raise ValueError('repository root must be a real directory')
if not git.is_dir() or git.is_symlink(): raise ValueError('linked/bare/missing root Git directories are not supported')
repositories=[root]
for directory,dirs,files in os.walk(root,followlinks=False):
    here=pathlib.Path(directory)
    if here!=root and ('.git' in dirs or '.git' in files):repositories.append(here)
    dirs[:]=[d for d in dirs if d!='.git']
for repo in repositories:
    metadata=repo/'.git'
    if metadata.is_symlink():raise ValueError('linked Git metadata is not supported')
    if metadata.is_file():
        text=metadata.read_text().strip()
        if not text.startswith('gitdir: '):raise ValueError('invalid submodule Git pointer')
        metadata=(repo/text[8:]).resolve()
        try:metadata.relative_to(git.resolve())
        except ValueError:raise ValueError('external submodule Git stores are not supported')
        if not metadata.is_dir():raise ValueError('missing submodule Git store')
    for directory,dirs,files in os.walk(metadata,followlinks=False):
        for name in dirs+files:
            item=pathlib.Path(directory)/name
            if item.is_symlink():
                if item.parent!=metadata/'hooks' or not item.is_file():raise ValueError('external Git metadata links are not supported')
                try:item.resolve().relative_to(root.resolve())
                except ValueError:raise ValueError('external Git hook link is not supported')
    if (metadata/'objects/info/alternates').exists():raise ValueError('external Git object stores are not supported')
env={k:v for k,v in os.environ.items() if not k.startswith('GIT_')}
with tempfile.TemporaryDirectory(prefix='evograph-git-config-') as git_home, tempfile.TemporaryDirectory(prefix='.evograph-sealed-',dir=root.parent) as temporary:
    global_config=str(pathlib.Path(git_home)/'.gitconfig')
    env.update(HOME=git_home,GIT_CONFIG_NOSYSTEM='1',GIT_CONFIG_GLOBAL=global_config,GIT_TERMINAL_PROMPT='0')
    def run(*args):
        result=subprocess.run(['git',*args],env=env,capture_output=True,text=True,timeout=p['timeout'])
        if result.returncode:raise RuntimeError(result.stderr)
        return result.stdout.strip()
    for repo in repositories:
        for trusted in (repo,repo/'.git'):run('config','--file',global_config,'--add','safe.directory',str(trusted))
    prepared=[]
    for index,repo in enumerate(repositories):
        head=run('-C',str(repo),'rev-parse','HEAD')
        safe=pathlib.Path(temporary)/str(index)
        run('init','--bare',str(safe))
        run('--git-dir',str(safe),'-c','protocol.file.allow=always','fetch','--no-tags','--depth=1',repo.as_uri(),head)
        run('--git-dir',str(safe),'update-ref','refs/heads/evograph-base','FETCH_HEAD')
        run('--git-dir',str(safe),'symbolic-ref','HEAD','refs/heads/evograph-base')
        run('--git-dir',str(safe),'config','core.bare','false')
        run('--git-dir',str(safe),'read-tree','HEAD')
        (safe/'FETCH_HEAD').unlink(missing_ok=True)
        shutil.rmtree(safe/'logs',ignore_errors=True);shutil.rmtree(safe/'hooks',ignore_errors=True)
        if run('--git-dir',str(safe),'rev-list','--all')!=head:raise ValueError('sealed repository retained additional commits')
        prepared.append((repo,safe,head))
    out.parent.mkdir(parents=True,exist_ok=True)
    with tarfile.open(out,'w',dereference=True) as tar:
        for repo in repositories:tar.add(repo/'.git',arcname=(repo/'.git').relative_to(root).as_posix(),recursive=True)
    out.chmod(0o600)
    for repo,safe,head in prepared:
        metadata=repo/'.git'
        if metadata.is_dir():shutil.rmtree(metadata)
        else:metadata.unlink()
        shutil.move(str(safe),str(metadata))
h=hashlib.sha256()
with out.open('rb') as stream:
    for chunk in iter(lambda:stream.read(1024*1024),b''):h.update(chunk)
print(json.dumps({'base_commit':prepared[0][2],'archive_sha256':h.hexdigest(),'history_policy':'baseline_only','metadata_paths':[(repo/'.git').relative_to(root).as_posix() for repo in repositories]}))
"""

_EXPORT = r"""
import hashlib,json,os,pathlib,sys,tarfile
p=json.loads(sys.argv[1]); root=pathlib.Path(p['root']); out=pathlib.Path(p['archive'])
with tarfile.open(out,'w',dereference=True) as tar:
    for name in p['metadata_paths']:
        git=root/name
        if not git.is_dir() or git.is_symlink():raise ValueError('Git metadata is not a plain directory')
        git.resolve().relative_to(root.resolve())
        for directory,dirs,files in os.walk(git,followlinks=False):
            if any((pathlib.Path(directory)/n).is_symlink() for n in dirs+files):raise ValueError('Agent Git metadata contains a link')
        tar.add(git,arcname=name,recursive=True)
out.chmod(0o600)
h=hashlib.sha256()
with out.open('rb') as stream:
    for chunk in iter(lambda:stream.read(1024*1024),b''):h.update(chunk)
sha=h.hexdigest()
print(json.dumps({'archive_sha256':sha}))
"""

_IMPORT = r"""
import hashlib,json,pathlib,shutil,sys,tarfile,tempfile
p=json.loads(sys.argv[1]); root=pathlib.Path(p['root']); archive=pathlib.Path(p['archive'])
h=hashlib.sha256()
with archive.open('rb') as stream:
    for chunk in iter(lambda:stream.read(1024*1024),b''):h.update(chunk)
sha=h.hexdigest()
if sha!=p['sha256']:raise ValueError('Git metadata archive changed in transfer')
with tempfile.TemporaryDirectory(prefix='.evograph-git-',dir=root.parent) as temporary:
    temporary=pathlib.Path(temporary)
    with tarfile.open(archive) as tar:
        for item in tar.getmembers():
            path=pathlib.PurePosixPath(item.name)
            allowed=any(item.name==name or item.name.startswith(name+'/') for name in p['metadata_paths'])
            if path.is_absolute() or '..' in path.parts or not allowed or not (item.isfile() or item.isdir()):raise ValueError('unsafe Git metadata archive')
        for item in tar.getmembers():
            target=temporary/item.name
            if item.isdir():target.mkdir(parents=True,exist_ok=True)
            else:
                target.parent.mkdir(parents=True,exist_ok=True)
                with tar.extractfile(item) as source,target.open('xb') as output:shutil.copyfileobj(source,output)
                target.chmod(item.mode & 0o777)
    for name in p['metadata_paths']:
        git=root/name
        git.parent.resolve().relative_to(root.resolve())
        if git.is_symlink() or not (git.is_dir() or git.is_file()):raise ValueError('invalid current Git metadata')
        if not (temporary/name).exists():raise ValueError('missing archived Git metadata')
    for name in p['metadata_paths']:
        git=root/name
        if git.is_dir():shutil.rmtree(git)
        else:git.unlink()
        shutil.move(str(temporary/name),str(git))
archive.unlink()
"""


class GitHistoryIsolation:
    def __init__(
        self,
        environment: TransferEnvironment,
        root: PurePosixPath,
        archive_root: Path,
        *,
        timeout_sec: int = 300,
    ):
        self.environment = environment
        self.root = root
        self.archive_root = archive_root
        self.timeout_sec = timeout_sec
        self.original = archive_root / "original-git.tar"
        self.agent = archive_root / "agent-git.tar"
        self.sealed = False
        self.verifier_open = False
        self.metadata_paths = [".git"]

    async def _exec(self, script: str, **params: object) -> dict[str, Any]:
        result = await self.environment.exec(
            python_command(
                script,
                {
                    "root": str(self.root),
                    "timeout": self.timeout_sec,
                    "metadata_paths": self.metadata_paths,
                    **params,
                },
            ),
            user="root",
            timeout_sec=self.timeout_sec + 30,
        )
        if result.return_code:
            atomic_write(
                self.archive_root / "transition-failure.json",
                canonical_bytes(
                    {
                        "return_code": result.return_code,
                        "stdout": result.stdout,
                        "stderr": result.stderr,
                    }
                ),
            )
            raise GitIsolationError(
                "Git visibility transition failed; no Agent may start"
            )
        return (
            json.loads(result.stdout) if result.stdout and result.stdout.strip() else {}
        )

    async def _capture(self, script: str, destination: Path) -> dict[str, Any]:
        remote = f"/tmp/evograph-git-{uuid4().hex}.tar"
        receipt = await self._exec(script, archive=remote)
        await self.environment.download_file(remote, destination)
        destination.chmod(0o600)
        with destination.open("rb") as stream:
            if (
                hashlib.file_digest(stream, "sha256").hexdigest()
                != receipt["archive_sha256"]
            ):
                raise GitIsolationError(
                    "Host Git archive failed integrity verification"
                )
        await self._exec(
            "import json,pathlib,sys; pathlib.Path(json.loads(sys.argv[1])['archive']).unlink()",
            archive=remote,
        )
        return receipt

    async def seal(self) -> dict[str, Any]:
        if self.sealed or self.original.exists():
            raise GitIsolationError("Git history may be sealed only once")
        self.archive_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.archive_root.chmod(0o700)
        receipt = await self._capture(_SEAL, self.original)
        self.metadata_paths = receipt["metadata_paths"]
        self.sealed = True
        atomic_write(self.archive_root / "receipt.json", canonical_bytes(receipt))
        return receipt

    async def _restore(self, source: Path) -> None:
        with source.open("rb") as stream:
            sha = hashlib.file_digest(stream, "sha256").hexdigest()
        remote = f"/tmp/evograph-git-{uuid4().hex}.tar"
        await self.environment.upload_file(source, remote)
        await self._exec(_IMPORT, archive=remote, sha256=sha)

    async def open_for_verifier(self) -> None:
        if not self.sealed or self.verifier_open:
            raise GitIsolationError("invalid transition into verifier Git visibility")
        await self._capture(_EXPORT, self.agent)
        await self._restore(self.original)
        self.verifier_open = True

    async def close_after_verifier(self) -> None:
        if not self.verifier_open:
            raise GitIsolationError("verifier Git visibility is not open")
        await self._restore(self.agent)
        self.verifier_open = False
