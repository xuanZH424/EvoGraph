import json
from pathlib import PurePosixPath

from evograph.benchmarks.base import StaticBenchmarkProfile, common_feedback_artifacts
from evograph.domain.task import NativeFeedbackArtifact, NativeVerifierContract


def decode_public_text(value: str) -> str:
    text = value.strip()
    for _ in range(3):
        if not text.startswith(('"', "[", "{")):
            break
        try:
            decoded = json.loads(text)
        except json.JSONDecodeError:
            break
        if isinstance(decoded, str):
            text = decoded.strip()
        elif isinstance(decoded, list):
            items = (
                decode_public_text(str(item)) for item in decoded if item is not None
            )
            return ", ".join(item for item in items if item)
        else:
            return str(decoded)
    return text


class SWEBenchProProfile(StaticBenchmarkProfile):
    def __init__(self) -> None:
        super().__init__(
            profile_id="swebenchpro",
            repository_root=PurePosixPath("/app"),
            history_policy="disabled",
            native_verifier=NativeVerifierContract(
                entrypoint=PurePosixPath("/tests/test.sh"),
                report_format="swebenchpro_tests_array",
                repository_test_detail_source="tests_array",
                artifacts=(
                    *common_feedback_artifacts(),
                    NativeFeedbackArtifact(
                        artifact_id="native-test-report",
                        environment_path=PurePosixPath("/logs/verifier/output.json"),
                        format="swebenchpro_test_results",
                    ),
                    NativeFeedbackArtifact(
                        artifact_id="repository-test-stdout",
                        environment_path=PurePosixPath(
                            "/logs/verifier/run-script-stdout.txt"
                        ),
                        format="text",
                    ),
                    NativeFeedbackArtifact(
                        artifact_id="repository-test-stderr",
                        environment_path=PurePosixPath(
                            "/logs/verifier/run-script-stderr.txt"
                        ),
                        format="text",
                    ),
                ),
            ),
        )
