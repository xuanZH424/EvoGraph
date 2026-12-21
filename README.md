# History-Aware and Scope-Constrained Skill Evolution for Coding Agents

EvoGraph helps a coding agent reuse what it learned from earlier tasks. Before each task, it retrieves Skills that apply across repositories or belong to the current repository. After the attempt, it uses the execution trace and test feedback to update the Skill bank.

The **Evolution History Graph (EHG)** connects Skill versions through revision, derivation, and consolidation. Earlier versions help the agent find relevant guidance and decide what to keep when editing a Skill. Only active versions are available for the coding agent to invoke.

## Setup

### 1. Create the environment

Use Linux with [uv](https://docs.astral.sh/uv/), Git, and Docker. The repository pins Python 3.13. Run all commands from the repository root in Bash.

```bash
uv sync --locked --no-dev
docker info
```

### 2. Configure the models

Set the agent and embedding model names in [configs/evograph-runtime.yaml](configs/evograph-runtime.yaml).

```yaml
model:
  base_url: ${ANTHROPIC_BASE_URL}
  model: your-agent-model
  api_key: ${ANTHROPIC_API_KEY}
  dummy_key: null
  reasoning_effort: high

embedding:
  endpoint: ${EMBEDDING_BASE_URL}
  model: your-embedding-model
  api_key: ${EMBEDDING_API_KEY}
```

### 3. Set service URLs and API keys

Copy [.env.example](.env.example) once and fill in all four values in the repository's `.env` file.

```bash
cp -n .env.example .env
```

- `ANTHROPIC_BASE_URL` and `ANTHROPIC_API_KEY` connect Claude Code to a service reachable from the task containers.
- `EMBEDDING_BASE_URL` must be the full OpenAI-compatible endpoint, including `/v1/embeddings`. Set its key in `EMBEDDING_API_KEY`.

## Quick Start

### 1. Prepare the datasets

```bash
uv run --project adapters/swesmith swesmith --seed 42 --limit 1000 --output-dir datasets/swesmith
uv run --project adapters/swebench swebench --output-dir datasets/swebench
uv run --project adapters/swebenchpro swebenchpro --output-dir datasets/swebenchpro
```

### 2. Build the initial Skill bank

```bash
bash run_experiment.sh swesmith build-skill-bank
```

### 3. Run experiments

Run one command per experiment. For SWE-bench Pro, replace `swebench` with `swebenchpro`.

```bash
# Full EvoGraph
bash run_experiment.sh swebench full-evograph

# Ablations
bash run_experiment.sh swebench wo-ehg
bash run_experiment.sh swebench wo-scope-constrain
bash run_experiment.sh swebench wo-history-aware-maintenance
bash run_experiment.sh swebench wo-evolution-relation
```

Results are saved in `jobs/<benchmark>_<variant>/result.json`. Use `--output DIR` for a new run.

To resume an interrupted run, pass its output directory to `--resume`.

```bash
bash run_experiment.sh --resume jobs/swebench_full-evograph
```

## Acknowledgments

EvoGraph builds on [Harbor](https://github.com/harbor-framework/harbor) ([Apache 2.0](LICENSE)).
