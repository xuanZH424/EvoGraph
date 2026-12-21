from __future__ import annotations

import json
import re
from typing import Annotated, Any, Self

from pydantic import Field, StringConstraints, model_validator

from evograph.claude.installation import python_command
from evograph.domain.base import ContractModel
from evograph.runtime.transport import TransferEnvironment


class PinnedDependency(ContractModel):
    name: Annotated[
        str,
        StringConstraints(pattern=r"^(?:@[a-z0-9_.-]+/)?[A-Za-z0-9][A-Za-z0-9_.-]*$"),
    ]
    version: Annotated[
        str,
        StringConstraints(pattern=r"^[0-9][A-Za-z0-9.!+_-]*(?:\.[A-Za-z0-9!+_-]+)*$"),
    ]


def normalized_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


class DependencyPolicy(ContractModel):
    pypi: tuple[PinnedDependency, ...] = ()
    npm: tuple[PinnedDependency, ...] = ()
    protected_packages: tuple[str, ...] = ()
    python_executable: str = "python3"
    timeout_sec: int = Field(default=600, strict=True, gt=0)

    @model_validator(mode="after")
    def pinned_manifest(self) -> Self:
        if (self.pypi or self.npm) and not self.protected_packages:
            raise ValueError(
                "dependency downloads require the target project's protected package names"
            )
        denied = {normalized_name(n) for n in self.protected_packages}
        for items in (self.pypi, self.npm):
            names = [normalized_name(v.name) for v in items]
            if len(names) != len(set(names)):
                raise ValueError("a dependency name may have only one allowed version")
            if denied.intersection(names):
                raise ValueError("the target project's packages cannot be downloaded")
        if any(item.name.startswith("@") for item in self.pypi):
            raise ValueError("PyPI names cannot use npm scopes")
        exact_npm = r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
        if any(re.fullmatch(exact_npm, item.version) is None for item in self.npm):
            raise ValueError(
                "npm dependencies require an exact major.minor.patch version"
            )
        return self


_PREFETCH = r"""
import hashlib,json,os,pathlib,re,shutil,subprocess,sys
p=json.loads(sys.argv[1]); root=pathlib.Path('/evograph/dependencies');root.mkdir(parents=True,exist_ok=False)
env={k:v for k,v in os.environ.items() if not k.startswith(('PIP_','UV_','NPM_CONFIG_','npm_config_'))}
env['PIP_CONFIG_FILE']='/dev/null'
wheelhouse=root/'pypi';wheelhouse.mkdir()
npm=root/'npm';npm.mkdir()
user_config=root/'npm-user.rc';user_config.write_text('')
global_config=root/'npm-global.rc';global_config.write_text('')
def run(args):subprocess.run(args,cwd=root,env=env,check=True,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,timeout=p['timeout_sec'])
for item in p['pypi']:
    run([p['python_executable'],'-m','pip','download','--disable-pip-version-check','--no-deps','--only-binary=:all:','--index-url','https://pypi.org/simple','--dest',str(wheelhouse),item['name']+'=='+item['version']])
for item in p['npm']:
    run(['npm','--userconfig='+str(user_config),'--globalconfig='+str(global_config),'--registry=https://registry.npmjs.org','--cache',str(npm),'cache','add',item['name']+'@'+item['version']])
files=[]
for path in sorted(root.rglob('*')):
    if path.is_symlink():raise ValueError('dependency cache contains a symlink')
    if path.is_file():
        h=hashlib.sha256()
        with path.open('rb') as stream:
            for chunk in iter(lambda:stream.read(1024*1024),b''):h.update(chunk)
        sha=h.hexdigest()
        files.append({'path':str(path.relative_to(root)),'sha256':sha,'bytes':path.stat().st_size})
    path.chmod(0o755 if path.is_dir() else 0o644)
print(json.dumps({'pypi':p['pypi'],'npm':p['npm'],'files':files,'offline_only_for_agents':True}))
"""


async def prefetch_dependencies(
    environment: TransferEnvironment, policy: DependencyPolicy, *, repo_id: str
) -> dict[str, Any]:
    target = normalized_name(repo_id.split("/")[-1])
    if any(
        normalized_name(v.name).split("/")[-1] == target
        for v in (*policy.pypi, *policy.npm)
    ):
        raise ValueError("dependency list contains the target repository's own package")
    result = await environment.exec(
        python_command(_PREFETCH, policy.model_dump(mode="json")),
        user="root",
        timeout_sec=policy.timeout_sec + 30,
    )
    if result.return_code:
        raise RuntimeError("controlled dependency prefetch failed; no Agent may start")
    return json.loads(result.stdout or "{}")
