from pathlib import Path

from evograph.knowledge.packages import inspect_frontmatter, without_repository_scope
from evograph.methods.policy import MethodVariant


def finalize_package(source: Path, variant: MethodVariant) -> None:
    if variant == "no_repository_scope":
        inspect_frontmatter(source, repository_scope=False)
        path = source / "SKILL.md"
        original = path.read_bytes()
        normalized = without_repository_scope(original)
        if normalized != original:
            path.write_bytes(normalized)


def finalize_output(output: Path, variant: MethodVariant) -> None:
    if variant == "no_repository_scope":
        for package in output.iterdir():
            if package.is_symlink() or not package.is_dir():
                raise ValueError("output entries must be actual package directories")
            finalize_package(package, variant)
