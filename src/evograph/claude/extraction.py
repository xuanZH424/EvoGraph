from typing import override

from evograph.claude.learning import LearningRunner
from evograph.claude.session import SessionSpec


class ExtractionRunner(LearningRunner):
    @override
    def parameters(self, spec: SessionSpec) -> dict[str, object]:
        if spec.role != "extract" or len(spec.expected_outputs) != 1:
            raise ValueError("extractor requires exactly one raw experience output")
        output = str(spec.expected_outputs[0])
        allowed = [f"Read(/{path}/**)" for path in spec.access_manifest.read_paths]
        allowed += [f"Edit(/{output})"]
        denied = [
            f"{tool}(/{path}/**)"
            for tool in ("Read", "Edit", "Glob", "Grep")
            for path in spec.access_manifest.denied_paths
        ]
        denied += [f"Edit(/{spec.cwd}/**)"]
        return self.session_parameters(spec, allowed, denied)
