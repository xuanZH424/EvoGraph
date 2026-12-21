#!/usr/bin/env bash
set -euo pipefail

root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cli=(uv run --project "$root" --locked --no-dev)
if [[ -f "$root/.env" ]]; then
    cli+=(--env-file "$root/.env")
fi
cli+=(evograph)

usage() {
    cat <<'HELP'
Usage
  run_experiment.sh swesmith build-skill-bank [options]
  run_experiment.sh BENCHMARK VARIANT [options]
  run_experiment.sh --start DIR
  run_experiment.sh --resume DIR [--retry-failed-infrastructure]

Benchmarks
  swebench, swebenchpro

Variants
  full-evograph, wo-ehg, wo-scope-constrain, wo-history-aware-maintenance,
  wo-evolution-relation

Options
  --dataset DIR     Harbor tasks (default datasets/BENCHMARK in this checkout)
  --task-list FILE  Select tasks in benchmark order
  --output DIR      New job directory (default jobs/BENCHMARK_VARIANT)
  --skill-bank DIR  Override the Skill bank path in the experiment preset
  --prepare-only    Write DIR/config.json without starting the job

SWE-smith initialization writes to jobs/initialization by default.
Defaults are relative to the repository root. Paths passed as options are
relative to the calling directory. Set URLs and API keys in .env and model
names in configs/evograph-runtime.yaml before preparing.
HELP
}

fail() {
    printf '%s\n' "$1" >&2
    exit 2
}

case "${1:-}" in
    -h|--help) usage; exit 0 ;;
    --start|--resume)
        mode="$1"
        [[ $# -ge 2 && -n "$2" ]] || fail "Missing job directory for $mode"
        job="$2/config.json"
        shift 2
        args=()
        if [[ "$mode" == --resume ]]; then
            args+=(--resume)
            if [[ "${1:-}" == --retry-failed-infrastructure ]]; then
                args+=("$1")
                shift
            fi
        fi
        [[ $# == 0 ]] || fail "Unexpected argument for $mode: $1"
        [[ -f "$job" ]] || fail "Missing job configuration: $job"
        exec "${cli[@]}" job "$job" "${args[@]}"
        ;;
esac

[[ $# -ge 2 ]] || { usage >&2; exit 2; }
benchmark="$1"
variant="$2"
shift 2
output="$root/jobs/${benchmark}_${variant}"
preset="$root/configs/$benchmark/$variant.yaml"
[[ "$benchmark" =~ ^(swesmith|swebench|swebenchpro)$ ]] || fail "Unknown benchmark: $benchmark"
[[ "$variant" =~ ^[a-z0-9-]+$ && -f "$preset" ]] || fail "No $variant preset for $benchmark"
if [[ "$benchmark" == swesmith ]]; then
    output="$root/jobs/initialization"
fi

dataset="$root/datasets/$benchmark"
prepare_only=false
args=()
while (( $# )); do
    case "$1" in
        -h|--help) usage; exit 0 ;;
        --prepare-only) prepare_only=true; shift ;;
        --output|--dataset|--skill-bank|--task-list)
            [[ $# -ge 2 && "$2" != --* && ( -n "$2" || "$1" == --skill-bank ) ]] || fail "Missing value for $1"
            case "$1" in
                --output) output="$2" ;;
                --dataset) dataset="$2" ;;
                *) args+=("$1" "$2") ;;
            esac
            shift 2
            ;;
        *) fail "Unknown option: $1" ;;
    esac
done
prepare=("${cli[@]}" prepare-experiment "$preset" --dataset "$dataset" --output "$output" "${args[@]}")
if [[ "$prepare_only" == true ]]; then
    exec "${prepare[@]}"
fi
"${prepare[@]}" --quiet
exec "${cli[@]}" job "$output/config.json"
