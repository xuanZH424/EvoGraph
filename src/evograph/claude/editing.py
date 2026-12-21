from typing import override

from evograph.claude.learning import LearningRunner
from evograph.claude.session import SessionSpec


class EditingRunner(LearningRunner):
    @override
    def parameters(self, spec: SessionSpec) -> dict[str, object]:
        if (
            spec.role != "edit"
            or spec.expected_outputs
            or len(spec.access_manifest.write_paths) != 1
        ):
            raise ValueError(
                "editor requires exactly one output directory, without model-authored receipts"
            )
        allowed = [f"Read(/{path}/**)" for path in spec.access_manifest.read_paths]
        allowed += [f"Edit(/{path}/**)" for path in spec.access_manifest.write_paths]
        denied = [
            f"{tool}(/{path}/**)"
            for tool in ("Read", "Edit", "Glob", "Grep")
            for path in spec.access_manifest.denied_paths
        ]
        denied += [f"Edit(/{spec.cwd}/**)"]
        return self.session_parameters(spec, allowed, denied)
