from pathlib import PurePosixPath

from evograph.benchmarks.base import StaticBenchmarkProfile, common_feedback_artifacts
from evograph.domain.task import NativeFeedbackArtifact, NativeVerifierContract


class SWEBenchProfile(StaticBenchmarkProfile):
    def __init__(self) -> None:
        super().__init__(
            profile_id="swebench",
            repository_root=PurePosixPath("/testbed"),
            history_policy="disabled",
            native_verifier=NativeVerifierContract(
                entrypoint=PurePosixPath("/tests/test.sh"),
                report_format="swebench_tests_status",
                repository_test_detail_source="report_tests_status",
                artifacts=(
                    *common_feedback_artifacts(),
                    NativeFeedbackArtifact(
                        artifact_id="native-test-report",
                        environment_path=PurePosixPath("/logs/verifier/report.json"),
                        format="swebench_report",
                    ),
                ),
            ),
        )
