from pathlib import PurePosixPath

from evograph.benchmarks.base import StaticBenchmarkProfile, common_feedback_artifacts
from evograph.domain.task import NativeFeedbackArtifact, NativeVerifierContract


class SWESmithProfile(StaticBenchmarkProfile):
    def __init__(self) -> None:
        super().__init__(
            profile_id="swesmith",
            repository_root=PurePosixPath("/testbed"),
            history_policy="bounded_host_provided",
            native_verifier=NativeVerifierContract(
                entrypoint=PurePosixPath("/tests/test.sh"),
                report_format="swesmith_profile_log_and_ctrf",
                repository_test_detail_source="profile_log_parser",
                artifacts=(
                    *common_feedback_artifacts(),
                    NativeFeedbackArtifact(
                        artifact_id="repository-test-log",
                        environment_path=PurePosixPath("/logs/test_output.log"),
                        format="text",
                    ),
                    NativeFeedbackArtifact(
                        artifact_id="grading-wrapper-report",
                        environment_path=PurePosixPath("/logs/verifier/ctrf.json"),
                        format="ctrf_grading_wrapper",
                    ),
                ),
            ),
        )
