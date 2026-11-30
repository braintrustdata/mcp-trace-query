# MCP cost-per-task benchmark

Reproduce the main benchmark from [Why we measure cost per task in agent observability](https://braintrust.dev/blog/optimizing-cost-per-task-in-our-mcp): Codex and Claude Code answering the same 20 questions over 4,000 τ²-bench traces through Braintrust, Langfuse, LangSmith, and Datadog MCPs.

You need your own observability accounts and authenticated agent CLIs. You can run any subset of the four platforms. Imports and agent runs may incur charges in your accounts.

## 1. Install

Use Linux or macOS with Python 3.11+, Node 22+, [uv](https://docs.astral.sh/uv/), and pnpm. Claude Code also requires tmux (`brew install tmux` on macOS, or your Linux package manager).

```bash
git clone https://github.com/braintrustdata/mcp-trace-query.git
cd mcp-trace-query
uv sync --locked --python 3.11
pnpm install --frozen-lockfile
```

The benchmark used Codex 0.169.1 with GPT-6.2 Sol at `xhigh` and Code Mode enabled, and Claude Code 2.1.332 with Opus 5.5 at `xhigh` and direct MCP tools. Install those CLI versions if available, then sign in:

```bash
pnpm add -g @openai/codex@0.169.1
pnpm add -g @anthropic-ai/claude-code@2.1.332
codex login
claude
```

Finish Claude's sign-in and initial setup, then exit it. Your agent accounts need access to the models above. The runners use those model settings and record the installed CLI versions. Hosted services and models can change, so your results may differ from the post.

## 2. Download and prepare the data

```bash
uv run python download_dataset.py data/exports
uv run python tau2_cohort.py data/exports data/fixture-4000 --traces 4000
anchor="$(uv run python -c 'from datetime import datetime,timedelta,timezone; print((datetime.now(timezone.utc)-timedelta(days=1)).isoformat())')"
NODE_OPTIONS=--max-old-space-size=4096 pnpm fixture data/exports data/fixture-4000 "$anchor" prepare
printf '%s\n' "$anchor" > data/fixture-4000/anchor.txt
export TAU2_MCP_FIXTURE_DIR="$PWD/data/fixture-4000"
```

The download is about 604 MB. It verifies the pinned [public τ²-bench exports](https://github.com/sierra-research/tau2-bench/tree/768f3d8fe8528b4f32a5096f9ed008ae50f48ead/data/tau2/results/final) against [dataset.json](dataset.json), then generates the 4,000-trace, 133,062-span fixture, questions, and answer keys. The upstream dataset is subject to its own licensing terms.

The anchor shifts timestamps into a recent window that hosted services can ingest. Use the same saved anchor for every platform. Generated data and results need additional disk space and are excluded from Git.

## 3. Configure your accounts

```bash
umask 077
cp .env.example .env
```

Fill `.env` with credentials for the platforms you want to test. Use dedicated benchmark projects and applications. Then load the configuration:

```bash
set -a
source .env
set +a
export TAU2_MCP_FIXTURE_DIR="$PWD/data/fixture-4000"
anchor="$(cat "$TAU2_MCP_FIXTURE_DIR/anchor.txt")"
```

## 4. Seed your platforms

Run only the commands for the platforms you selected.

### Braintrust

Set `BRAINTRUST_API_KEY`, `BRAINTRUST_ORG_NAME`, `BRAINTRUST_API_URL`, and `TAU2_BRAINTRUST_MCP_URL` for the same organization and region. Defaults use the hosted US endpoints. The command creates a new project and waits for all spans to become queryable.

```bash
NODE_OPTIONS=--max-old-space-size=4096 pnpm fixture data/exports "$TAU2_MCP_FIXTURE_DIR" "$anchor" braintrust
```

### Langfuse

Run Langfuse 4.72.0 locally, the version used in the original benchmark. Create an empty project and set `LANGFUSE_HOST_URL`, `LANGFUSE_PUBLIC_KEY`, and `LANGFUSE_SECRET_KEY` for that instance. Keep the project dedicated to this fixture. The command uploads the spans and waits for indexing.

```bash
NODE_OPTIONS=--max-old-space-size=4096 pnpm fixture data/exports "$TAU2_MCP_FIXTURE_DIR" "$anchor" langfuse
```

The example configuration uses `http://localhost:3000` and bearer authentication for the local MCP. Update `LANGFUSE_HOST_URL` and `TAU2_LANGFUSE_MCP_URL` if your instance uses a different port.

### LangSmith

Set `TAU2_LANGSMITH_API_KEY`, your regional `TAU2_LANGSMITH_API_URL`, and a unique `TAU2_LANGSMITH_PROJECT`. Set `TAU2_LANGSMITH_WORKSPACE_ID` if your key can access multiple workspaces. The key needs permission to create projects, configure base retention, ingest traces, and query runs.

```bash
uv run python tau2_seed_langsmith.py probe
uv run python tau2_seed_langsmith.py full
```

### Datadog

Enable Agent Observability. Set `TAU2_DATADOG_API_KEY`, `TAU2_DATADOG_APP_KEY`, your account's `TAU2_DATADOG_SITE`, and a unique `TAU2_DATADOG_APP`. The application key needs permission to search Agent Observability data.

```bash
uv run python tau2_seed_datadog.py smoke
uv run python tau2_seed_datadog.py full
uv run python tau2_verify_datadog.py
```

LangSmith and Datadog save import progress. Keep the fixture directory and destination names when resuming them. Braintrust creates a new project on each seed attempt. After an interrupted Langfuse import, retry with an empty project. Each successful import writes a platform manifest used by the agent runner.

## 5. Run the benchmark

First check one seeded platform and run one question:

```bash
uv run python run_benchmark.py codex --fixture "$TAU2_MCP_FIXTURE_DIR" \
  --output artifacts/codex-smoke --sources braintrust --cases no-connection-spend --check
uv run python run_benchmark.py codex --fixture "$TAU2_MCP_FIXTURE_DIR" \
  --output artifacts/codex-smoke --sources braintrust --cases no-connection-spend
```

Replace `braintrust` with any seeded platform. `--check` checks the manifests, CLI, and MCP connection without running a model.

For the full comparison, set `sources` to your seeded platforms and run both agents:

```bash
sources=braintrust,langfuse,langsmith,datadog
uv run python run_benchmark.py codex --fixture "$TAU2_MCP_FIXTURE_DIR" \
  --output artifacts/codex-4000 --sources "$sources"
uv run python run_benchmark.py claude --fixture "$TAU2_MCP_FIXTURE_DIR" \
  --output artifacts/claude-4000 --sources "$sources"
```

Each question starts a fresh agent session with the selected platform's native MCP tools. Answers are scored against the public exports. The refund-attribution scorer explicitly excludes three manually reviewed cases where the denial concerned a different reservation; the same exclusions apply to every platform. Results and transcripts stay local. Repeating the same command resumes saved attempts; use a new output directory for a fresh run.

## 6. Generate the comparison

```bash
uv run python tau2_report.py codex "$TAU2_MCP_FIXTURE_DIR/cohort.json" \
  artifacts/codex-4000 --sources "$sources" > artifacts/codex-summary.jsonl
uv run python tau2_report.py claude "$TAU2_MCP_FIXTURE_DIR/cohort.json" \
  artifacts/claude-4000 --sources "$sources" > artifacts/claude-summary.jsonl
uv run python plot_tau2.py artifacts/codex-summary.jsonl artifacts/claude-summary.jsonl \
  --output artifacts/comparison.png
```

Open `artifacts/comparison.png` for the static chart and `artifacts/comparison.md` for the table. Use an `.svg` filename to generate a vector chart.

The comparison reports correct answers, model spend per correct answer, total model spend including failed answers, tokens, MCP calls, response bytes, and median runtime per question. Spend uses the benchmark's per-token pricing assumptions. MB means decimal megabytes.

If a run reports incomplete usage or response-byte accounting, check your CLI version. For Codex builds that store Code Mode payloads in rollout files, set `CODEX_ROLLOUT_TRACE_ROOT` before running or pass `--codex-rollouts` when reporting.

## License

Copyright © 2026 Braintrust Data, Inc. Licensed under [Creative Commons Attribution-NonCommercial-ShareAlike 4.0 International](LICENSE).

When sharing or adapting this material, credit Braintrust, link to this repository and the license, and indicate your changes. Commercial use requires separate permission from Braintrust. Adaptations must use the same license. The public τ²-bench dataset retains its own upstream license.
