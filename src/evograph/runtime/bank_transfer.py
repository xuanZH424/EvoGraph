from __future__ import annotations

import asyncio
import hashlib
import json
import os
import posixpath
import shutil
import tarfile
from pathlib import Path, PurePosixPath
from uuid import uuid4

from evograph.claude.installation import python_command
from evograph.claude.session import SessionSpec
from evograph.knowledge.io import atomic_write, canonical_bytes
from evograph.knowledge.workspace import MaintenanceWorkspace
from evograph.runtime.transport import ArtifactTransport, _tree_manifest

_GRANT = r"""
import json,os,pathlib,pwd,grp,sys
p=json.loads(sys.argv[1]);root=pathlib.Path(p['root']);out=root/'output'
uid=pwd.getpwnam(p['user']).pw_uid;gid=grp.getgrnam(p['group']).gr_gid
if uid==0:raise ValueError('editor must not be root')
if root.is_symlink() or out.is_symlink():raise ValueError('invalid bank root')
for directory,dirs,files in os.walk(out,followlinks=False):
    for path in [pathlib.Path(directory),*[pathlib.Path(directory)/v for v in files]]:
        if path.is_symlink():continue
        mode=path.stat().st_mode
        os.chown(path,uid,gid);path.chmod(0o755 if path.is_dir() or mode & 0o111 else 0o644)
"""
_EXPORT = r"""
import hashlib,json,os,pathlib,stat,sys,tarfile
p=json.loads(sys.argv[1]);root=pathlib.Path(p['root']);out=root/'output';archive=pathlib.Path(p['archive'])
if root.is_symlink() or out.is_symlink() or not out.is_dir():raise ValueError('invalid bank output')
def within(path,boundary):
    try:path.relative_to(boundary);return True
    except ValueError:return False
def fingerprint(path):
    h=hashlib.sha256();n=0
    with path.open('rb') as f:
        for chunk in iter(lambda:f.read(1024*1024),b''):h.update(chunk);n+=len(chunk)
    return h.hexdigest(),n
entries=[];output_bytes=0;output_entries=0
for directory,dirs,files in os.walk(root,followlinks=False):
    for name in dirs+files:
        path=pathlib.Path(directory)/name;mode=path.lstat().st_mode
        item={'path':path.relative_to(root).as_posix()}
        if stat.S_ISLNK(mode):
            target=os.readlink(path)
            if pathlib.Path(target).is_absolute() or not within(path.resolve(strict=True),root):raise ValueError('unsafe bank link')
            item.update(kind='symlink',target=target)
        elif stat.S_ISDIR(mode):item.update(kind='directory')
        elif stat.S_ISREG(mode):
            sha,size=fingerprint(path);item.update(kind='file',digest=sha,size=size,executable=bool(mode & 0o111))
            if within(path,out):output_bytes+=size
        else:raise ValueError('special file in bank')
        if within(path,out):output_entries+=1
        if output_bytes>p['max_bytes'] or output_entries>p['max_entries']:raise ValueError('bank output exceeds configured transfer bounds')
        entries.append(item)
with tarfile.open(archive,'w',dereference=False) as tar:tar.add(out,arcname='output',recursive=True)
archive.chmod(0o600)
sha,size=fingerprint(archive)
print(json.dumps({'entries':sorted(entries,key=lambda x:x['path']),'sha256':sha,'archive_bytes':size}))
"""


def unpack_output(archive: Path, destination: Path) -> None:
    if destination.exists() or destination.is_symlink():
        raise ValueError("download destination already exists")
    destination.mkdir(parents=True)
    with tarfile.open(archive) as tar:
        members = tar.getmembers()
        names = set()
        links = set()
        for member in members:
            path = PurePosixPath(member.name)
            if (
                path.is_absolute()
                or ".." in path.parts
                or not path.parts
                or path.parts[0] != "output"
                or str(path) in names
                or not (member.isfile() or member.isdir() or member.issym())
            ):
                raise ValueError("unsafe bank archive member")
            names.add(str(path))
            if member.issym():
                target = PurePosixPath(member.linkname)
                resolved = PurePosixPath(posixpath.normpath(str(path.parent / target)))
                if target.is_absolute() or not resolved.is_relative_to("output"):
                    raise ValueError("bank archive link escapes output")
                links.add(str(path))
        for member in members:
            path = PurePosixPath(member.name)
            if any(str(parent) in links for parent in path.parents):
                raise ValueError("bank archive member traverses a link")
            if str(path) == "output" and not member.isdir():
                raise ValueError("bank archive output is not a directory")
        for member in members:
            target = destination / member.name
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                source = tar.extractfile(member)
                if source is None:
                    raise ValueError("archive file has no content")
                with source, target.open("xb") as output:
                    shutil.copyfileobj(source, output)
                target.chmod(0o755 if member.mode & 0o111 else 0o644)
        for member in members:
            if member.issym():
                target = destination / member.name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.symlink_to(member.linkname)
    _tree_manifest(destination / "output")


class OutputTreeTransfer:
    def __init__(self, transport: ArtifactTransport, root: Path, remote: PurePosixPath):
        self.transport, self.root, self.remote = transport, root, remote
        self.before = _tree_manifest(root)

    async def _exec(self, script, payload):
        result = await self.transport.environment.exec(
            python_command(script, {"root": str(self.remote), **payload}),
            user="root",
            timeout_sec=self.transport.timeout_sec,
        )
        if result.return_code:
            raise ValueError("bank transfer failed: " + (result.stderr or "")[-2000:])
        return (
            json.loads(result.stdout) if result.stdout and result.stdout.strip() else {}
        )

    async def publish(self, spec: SessionSpec) -> None:
        await self.transport.upload_tree(self.root, self.remote)
        await self._exec(_GRANT, {"user": spec.user, "group": spec.group})

    async def collect(
        self, archive_root: Path, *, max_bytes: int, max_entries: int
    ) -> None:
        archive_root.mkdir(parents=True, exist_ok=True)
        remote_archive = self.remote.parent / (".editor-output-" + uuid4().hex + ".tar")
        archive = archive_root / "output.tar"
        try:
            receipt = await self._exec(
                _EXPORT,
                {
                    "archive": str(remote_archive),
                    "max_bytes": max_bytes,
                    "max_entries": max_entries,
                },
            )

            def readonly(entries):
                return [
                    e
                    for e in entries
                    if e["path"] != "output" and not e["path"].startswith("output/")
                ]

            if readonly(receipt["entries"]) != readonly(self.before):
                raise ValueError("read-only bank input/history/context changed")
            await asyncio.wait_for(
                self.transport.environment.download_file(str(remote_archive), archive),
                self.transport.timeout_sec,
            )
            with archive.open("rb") as stream:
                if (
                    hashlib.file_digest(stream, "sha256").hexdigest()
                    != receipt["sha256"]
                ):
                    raise ValueError("output archive changed during transfer")
            if archive.stat().st_size != receipt["archive_bytes"]:
                raise ValueError("output archive size mismatch")
            staging = archive_root / "download"
            unpack_output(archive, staging)
            expected = [
                dict(e, path=e["path"][7:])
                for e in receipt["entries"]
                if e["path"].startswith("output/")
            ]
            if _tree_manifest(staging / "output") != expected:
                raise ValueError("downloaded output differs from environment tree")
            shutil.rmtree(self.root / "output")
            os.rename(staging / "output", self.root / "output")
            atomic_write(archive_root / "transfer.json", canonical_bytes(receipt))
        finally:
            await self._exec(
                'import json,pathlib,sys; pathlib.Path(json.loads(sys.argv[1])["archive"]).unlink(missing_ok=True)',
                {"archive": str(remote_archive)},
            )


class BankTransfer(OutputTreeTransfer):
    def __init__(self, transport: ArtifactTransport, workspace: MaintenanceWorkspace):
        self.workspace = workspace
        super().__init__(
            transport, workspace.root, workspace.manifest.paths.bank_input.parent
        )
