#!/usr/bin/env bash
set -euo pipefail

root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
if [[ "${1:-}" == -h || "${1:-}" == --help ]]; then
    cat <<'HELP'
Usage
  scripts/evograph/build_skill_bank.sh [--output DIR] [--dataset DIR] [--task-list FILE] [--prepare-only]

Run Full EvoGraph on the prepared SWE-smith dataset
(default datasets/swesmith, 1,000 Python tasks sampled with seed 42).
Preparation automatically pulls missing Docker images for the selected tasks.
For a custom output directory, pass --skill-bank DIR/skill-bank to the experiment.
Start or resume a prepared job with run_experiment.sh --start DIR or --resume DIR.
HELP
    exit 0
fi
exec "$root/run_experiment.sh" swesmith build-skill-bank "$@"
