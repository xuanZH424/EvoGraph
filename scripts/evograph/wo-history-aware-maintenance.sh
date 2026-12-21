#!/usr/bin/env bash
set -euo pipefail

root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
if [[ "${1:-}" == -h || "${1:-}" == --help ]]; then
    echo "Usage: ${0##*/} BENCHMARK [options]"
    exec "$root/run_experiment.sh" --help
fi
benchmark="${1:?Specify a benchmark}"
shift
exec "$root/run_experiment.sh" "$benchmark" wo-history-aware-maintenance "$@"
