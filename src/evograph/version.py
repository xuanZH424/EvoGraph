METHOD_VERSION = "0.2.0"
HARBOR_COMMIT = "623da23f7c1a894da758b00b075df0ba5a264ee7"
RUN_FORMAT_VERSION = "2"


def runtime_identity() -> dict[str, str]:
    return {
        "method_version": METHOD_VERSION,
        "harbor_commit": HARBOR_COMMIT,
        "run_format_version": RUN_FORMAT_VERSION,
    }
