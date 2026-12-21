from __future__ import annotations

import hashlib
import json
import shlex
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Protocol, Self
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import Field, model_validator

from evograph.domain.base import ContractModel, EnvironmentPath, NonEmptyStr, Sha256
from evograph.runtime.transport import EnvironmentResult

SUPPORTED_CLI_VERSION = "2.1.229"
REQUIRED_FLAGS = (
    "--tools",
    "--setting-sources",
    "--strict-mcp-config",
    "--mcp-config",
    "--plugin-dir",
    "--session-id",
    "--output-format",
)


class ClaudeInstallationSpec(ContractModel):
    """An exact, content-pinned native binary, supplied by file or HTTPS URL."""

    version: NonEmptyStr = SUPPORTED_CLI_VERSION
    executable_path: EnvironmentPath = PurePosixPath(
        "/opt/evograph/claude/2.1.229/claude"
    )
    sha256: Sha256 | None = None
    source: str = "pinned_binary"
    source_path: Path | None = None
    download_url: str | None = None
    timeout_sec: Annotated[int, Field(strict=True, gt=0)] = 180

    @model_validator(mode="after")
    def exact_source(self) -> Self:
        if self.source not in {"npm", "pinned_binary"}:
            raise ValueError("installation source must be npm or pinned_binary")
        if self.source == "npm" and (
            self.source_path is not None or self.download_url is not None
        ):
            raise ValueError("npm installation cannot upload or download a raw binary")
        if self.source == "pinned_binary" and (
            (self.source_path is None) == (self.download_url is None)
            or self.sha256 is None
        ):
            raise ValueError("choose exactly one local binary or HTTPS download URL")
        if self.version != SUPPORTED_CLI_VERSION:
            raise ValueError(
                "CLI version has not passed the native isolation capability probe"
            )
        if self.download_url is not None:
            url = urlsplit(self.download_url)
            if (
                url.scheme != "https"
                or not url.hostname
                or url.username
                or url.password
                or url.query
                or url.fragment
            ):
                raise ValueError(
                    "download URL must be HTTPS without embedded credentials or query"
                )
        if self.executable_path.is_relative_to(
            "/testbed"
        ) or self.executable_path.is_relative_to("/app"):
            raise ValueError("install the native binary outside benchmark repositories")
        return self


class InstallationReceipt(ContractModel):
    version: NonEmptyStr
    executable_path: EnvironmentPath
    sha256: Sha256
    node_before: str | None
    node_after: str | None
    npm_before: str | None
    npm_after: str | None
    node_version_before: str | None = None
    node_version_after: str | None = None
    npm_version_before: str | None = None
    npm_version_after: str | None = None
    required_flags: tuple[str, ...]


class InstallationEnvironment(Protocol):
    async def exec(
        self,
        command: str,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout_sec: int | None = None,
        user: str | int | None = None,
    ) -> EnvironmentResult: ...

    async def upload_file(self, source_path: Path | str, target_path: str) -> Any: ...


class ClaudeInstallationError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        stage: str = "source",
        result: EnvironmentResult | None = None,
    ):
        super().__init__(message)
        self.diagnostic = {
            "stage": stage,
            "return_code": result.return_code if result else None,
            "stdout": result.stdout if result else None,
            "stderr": result.stderr if result else None,
        }


def python_command(script: str, arguments: dict[str, object]) -> str:
    return shlex.join(["python3", "-c", script, json.dumps(arguments)])


_PREPARE = r"""
import json, os, pathlib, shutil, subprocess, sys
def version(name):
    path=shutil.which(name)
    if not path:return None
    try:
        result=subprocess.run([path,'--version'],capture_output=True,text=True,timeout=10,check=True)
        return result.stdout.strip()[:128]
    except (subprocess.SubprocessError,OSError):return None
p = json.loads(sys.argv[1]); dst=pathlib.Path(p['executable'])
for entry in (dst, *dst.parents):
    if entry.is_symlink(): raise ValueError('symlink in executable path')
dst.parent.mkdir(parents=True, exist_ok=True)
print(json.dumps({'node':shutil.which('node'), 'npm':shutil.which('npm'),'node_version':version('node'),'npm_version':version('npm')}))
"""

_INSTALL = r"""
import hashlib, json, os, pathlib, shutil, stat, subprocess, sys, tempfile, urllib.request
p=json.loads(sys.argv[1]); tmp=pathlib.Path(p['temporary']); dst=pathlib.Path(p['executable'])
try:
    if p['url']:
        request=urllib.request.Request(p['url'], headers={'User-Agent':'EvoGraph/1'})
        with urllib.request.urlopen(request, timeout=p['timeout']) as response, tmp.open('xb') as stream:
            if not response.geturl().startswith('https://'): raise ValueError('insecure redirect')
            shutil.copyfileobj(response,stream)
    if tmp.is_symlink() or not tmp.is_file(): raise ValueError('native binary missing')
    h=hashlib.sha256()
    with tmp.open('rb') as stream:
        for block in iter(lambda:stream.read(1024*1024),b''): h.update(block)
    if p['sha256'] and h.hexdigest()!=p['sha256']: raise ValueError('native binary digest mismatch')
    if os.geteuid()!=0: raise ValueError('native installation requires root administrator')
    for parent in (dst.parent,*dst.parent.parents):
        info=parent.lstat()
        if stat.S_ISLNK(info.st_mode) or info.st_uid!=0 or info.st_mode & 0o022:
            raise ValueError('native installation directory is not protected')
    os.chown(tmp,0,0)
    tmp.chmod(0o755)
    env={'PATH':os.environ.get('PATH','/usr/bin:/bin'), 'HOME':'/tmp',
         'DISABLE_AUTOUPDATER':'1','CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC':'1'}
    version=subprocess.run([str(tmp),'--version'],capture_output=True,text=True,env=env,check=True,timeout=30).stdout.strip()
    if version != p['version']+' (Claude Code)': raise ValueError('native binary version mismatch')
    with tempfile.TemporaryFile(mode='w+b') as help_output:
        subprocess.run([str(tmp),'--help'],stdout=help_output,stderr=subprocess.PIPE,env=env,check=True,timeout=30)
        help_output.seek(0);help_text=help_output.read().decode('utf-8')
    if any(flag not in help_text for flag in p['flags']): raise ValueError('native CLI lacks required options')
    os.replace(tmp,dst)
    print(json.dumps({'version':p['version'],'executable_path':str(dst),'sha256':h.hexdigest(),
         'node_before':p['before']['node'],'node_after':shutil.which('node'),
         'npm_before':p['before']['npm'],'npm_after':shutil.which('npm'),
         'node_version_before':p['before']['node_version'],'node_version_after':None,
         'npm_version_before':p['before']['npm_version'],'npm_version_after':None,'required_flags':p['flags']}))
finally:
    if tmp.exists() and not tmp.is_symlink(): tmp.unlink()
"""


async def install_claude(
    environment: InstallationEnvironment,
    spec: ClaudeInstallationSpec,
    *,
    admin_user: str = "root",
) -> InstallationReceipt:
    if spec.source_path is not None:
        if not spec.source_path.is_file():
            raise ClaudeInstallationError("configured native binary does not exist")
        with spec.source_path.open("rb") as stream:
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
        if actual != spec.sha256:
            raise ClaudeInstallationError("local native binary digest mismatch")
    result = await environment.exec(
        python_command(_PREPARE, {"executable": str(spec.executable_path)}),
        user=admin_user,
        timeout_sec=spec.timeout_sec,
    )
    if result.return_code:
        raise ClaudeInstallationError(
            "cannot prepare the native installation directory",
            stage="prepare",
            result=result,
        )
    before = json.loads(result.stdout or "{}")
    temporary = str(spec.executable_path.parent / f".claude-{uuid4().hex}.tmp")
    if spec.source == "npm":
        from evograph.claude.npm import PREREQUISITES

        result = await environment.exec(
            PREREQUISITES,
            user=admin_user,
            env={"DEBIAN_FRONTEND": "noninteractive"},
            timeout_sec=spec.timeout_sec,
        )
        if result.return_code:
            raise ClaudeInstallationError(
                "native installation prerequisites failed",
                stage="prerequisites",
                result=result,
            )
        script = Path(__file__).with_name("install_claude_code.sh").read_text()
        result = await environment.exec(
            "bash -c " + shlex.quote(script),
            user=admin_user,
            env={
                "CLAUDE_CODE_VERSION": spec.version,
                "CLAUDE_CODE_INSTALL_DIR": str(spec.executable_path.parent),
                "DISABLE_AUTOUPDATER": "1",
            },
            timeout_sec=spec.timeout_sec,
        )
        if result.return_code:
            raise ClaudeInstallationError(
                "official npm native installation failed", stage="npm", result=result
            )
        result = await environment.exec(
            shlex.join(
                ["mv", "--", str(spec.executable_path.parent / "claude"), temporary]
            ),
            user=admin_user,
            timeout_sec=spec.timeout_sec,
        )
        if result.return_code:
            raise ClaudeInstallationError(
                "cannot stage installed native executable",
                stage="npm_stage",
                result=result,
            )
    if spec.source_path is not None:
        await environment.upload_file(spec.source_path, temporary)
    result = await environment.exec(
        python_command(
            _INSTALL,
            {
                "temporary": temporary,
                "executable": str(spec.executable_path),
                "url": spec.download_url,
                "sha256": spec.sha256,
                "version": spec.version,
                "flags": list(REQUIRED_FLAGS),
                "timeout": spec.timeout_sec,
                "before": before,
            },
        ),
        user=admin_user,
        timeout_sec=spec.timeout_sec,
    )
    if result.return_code:
        raise ClaudeInstallationError(
            "native binary installation or capability verification failed",
            stage="validate_binary",
            result=result,
        )
    receipt = InstallationReceipt.model_validate_json(result.stdout or "")
    observed_after = await environment.exec(
        python_command(_PREPARE, {"executable": str(spec.executable_path)}),
        user=admin_user,
        timeout_sec=spec.timeout_sec,
    )
    if observed_after.return_code:
        raise ClaudeInstallationError(
            "cannot verify project toolchain after installation",
            stage="observe_toolchain",
            result=observed_after,
        )
    after = json.loads(observed_after.stdout or "{}")
    receipt = receipt.model_copy(
        update={
            "node_after": after["node"],
            "npm_after": after["npm"],
            "node_version_after": after["node_version"],
            "npm_version_after": after["npm_version"],
        }
    )
    if (receipt.node_before, receipt.npm_before) != (
        receipt.node_after,
        receipt.npm_after,
    ):
        raise ClaudeInstallationError(
            "native installation changed the project Node toolchain"
        )
    if (receipt.node_version_before, receipt.npm_version_before) != (
        receipt.node_version_after,
        receipt.npm_version_after,
    ):
        raise ClaudeInstallationError(
            "native installation changed the project Node version"
        )
    return receipt
