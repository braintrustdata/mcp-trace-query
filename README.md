# MCP cost-per-task benchmark

Run 20 trace investigations over the same 4,000 τ²-bench conversations using your own observability accounts. This repo covers two evaluations:

| Evaluation | Agent and tool access | Platforms |
| --- | --- | --- |
| [Why we measure cost per task](https://www.braintrust.dev/blog/optimizing-cost-per-task-in-our-mcp) | Codex with Code Mode and Claude Code with direct MCP | Braintrust, LangSmith, Langfuse, Datadog |
| [Gemini 4 Neon in Pi and Antigravity](https://www.braintrust.dev/evals/gemini-4-neon-trace-investigations) | Pi with Code Mode and Antigravity with direct MCP | Braintrust for Pi. All four platforms for Antigravity. |

Choose the agents and platforms you want to run. Imports and model calls may incur charges.

## 1. Install

Use Linux or macOS with Python 3.11+, Node 22+, [uv](https://docs.astral.sh/uv/), and pnpm. Claude Code also requires tmux (`brew install tmux` on macOS, or your Linux package manager).

```bash
git clone https://github.com/braintrustdata/mcp-trace-query.git
cd mcp-trace-query
uv sync --locked --python 3.11
pnpm install --frozen-lockfile
```

### Codex and Claude Code

The benchmark used Codex 0.169.1 with GPT-6.2 Sol at `xhigh` and Code Mode enabled, and Claude Code 2.1.332 with Opus 5.5 at `xhigh` and direct MCP tools. Install those CLI versions if available, then sign in:

```bash
pnpm add -g @openai/codex@0.169.1
pnpm add -g @anthropic-ai/claude-code@2.1.332
codex login
claude
```

Finish Claude's sign-in and initial setup, then exit it. Your agent accounts need access to the models above. The runners use those model settings and record the installed CLI versions. Hosted services and models can change, so your results may differ from the post.

### Pi and Antigravity

Install Pi 1.7.0 with `pnpm add -g @earendil-works/pi-coding-agent@1.7.0` and install [Antigravity CLI](https://antigravity.google/docs/install/) **1.5.21** for your OS. Check the versions with `pi --version` and `agy --version`. The [pinned release manifest](https://github.com/Homebrew/homebrew-cask/blob/a10b2c9aad10acb326525ae853533b70bc2ebf21/Casks/a/antigravity-cli.rb) lists the release artifacts and checksums. Use a Gemini API key with access to Gemini 4 Neon and add it to `GEMINI_API_KEY` in the environment file in step 3.

Use a clean Antigravity profile with no personal plugins or global MCP servers. The runner creates a fresh workspace for each question and configures the selected platform there. Pi gets a fresh profile for each question.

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

For the original Codex and Claude Code comparison, set `sources` to your seeded platforms and run both agents:

```bash
sources=braintrust,langfuse,langsmith,datadog
uv run python run_benchmark.py codex --fixture "$TAU2_MCP_FIXTURE_DIR" \
  --output artifacts/codex-4000 --sources "$sources"
uv run python run_benchmark.py claude --fixture "$TAU2_MCP_FIXTURE_DIR" \
  --output artifacts/claude-4000 --sources "$sources"
```

Each question starts a fresh agent session with the selected platform's native MCP tools. Answers are scored against the public exports. The refund-attribution scorer explicitly excludes three manually reviewed cases where the denial concerned a different reservation; the same exclusions apply to every platform. Results and transcripts stay local. Repeating the same command resumes saved attempts; use a new output directory for a fresh run.

### Run Gemini 4 Neon

Use the same seeded fixture, questions, and scorer. This runner independently implements the published settings. Both harnesses use `xhigh` reasoning. Pi calls the Braintrust MCP from JavaScript in Code Mode. Antigravity calls each platform’s MCP directly.

```bash
uv run python run_benchmark.py pi --fixture "$TAU2_MCP_FIXTURE_DIR" \
  --sources braintrust --output artifacts/pi-4000 --check
uv run python run_benchmark.py pi --fixture "$TAU2_MCP_FIXTURE_DIR" \
  --sources braintrust --output artifacts/pi-4000
uv run python run_benchmark.py antigravity --fixture "$TAU2_MCP_FIXTURE_DIR" \
  --sources braintrust --output artifacts/antigravity-4000
```

For the four-platform Antigravity run, use `--sources braintrust,langsmith,langfuse,datadog` with a fresh output directory. For a single-question smoke test, add `--cases no-connection-spend` and give it its own output directory. A local relay limits each session to the selected platform’s benchmark tools and measures calls and response content bytes.

Neon spend uses the evaluation’s rates per million tokens: $3 for uncached input, $0.15 for cached input, and $15 for output. Total tokens include cache reads. The scorer checks the submitted answer even if the executor reported an error. Failed answers still contribute their usage to total spend. The article links the original attempts, including four replacements used for the Antigravity totals. A fresh run makes one attempt per question and can produce different answers and usage.

## 6. Generate the comparison

```bash
uv run python tau2_report.py codex "$TAU2_MCP_FIXTURE_DIR/cohort.json" \
  artifacts/codex-4000 --sources "$sources" > artifacts/codex-summary.jsonl
uv run python tau2_report.py claude "$TAU2_MCP_FIXTURE_DIR/cohort.json" \
  artifacts/claude-4000 --sources "$sources" > artifacts/claude-summary.jsonl
uv run python plot_tau2.py artifacts/codex-summary.jsonl artifacts/claude-summary.jsonl \
  --output artifacts/comparison.png
```

For the two Neon runs on Braintrust:

```bash
for agent in pi antigravity; do
  uv run python tau2_report.py "$agent" "$TAU2_MCP_FIXTURE_DIR/cohort.json" \
    "artifacts/$agent-4000" --sources braintrust > "artifacts/$agent-summary.jsonl"
done
uv run python plot_tau2.py artifacts/pi-summary.jsonl artifacts/antigravity-summary.jsonl \
  --output artifacts/neon.png
```

Pass the same `--sources` and `--cases` you used for the run when generating its summary. You can also pass summaries from all four harnesses to the plotting command.

Open `artifacts/comparison.png` for the static chart and `artifacts/comparison.md` for the table. Use an `.svg` filename to generate a vector chart.

The comparison reports correct answers, model spend per correct answer, total model spend including failed answers, tokens, MCP calls, response bytes, and median runtime per question. Spend uses the benchmark's per-token pricing assumptions. MB means decimal megabytes.

If a run reports incomplete usage or response-byte accounting, check your CLI version. For Codex builds that store Code Mode payloads in rollout files, set `CODEX_ROLLOUT_TRACE_ROOT` before running or pass `--codex-rollouts` when reporting.

## License

Copyright © 2026 Braintrust Data, Inc. Licensed under [Creative Commons Attribution-NonCommercial-ShareAlike 4.0 International](LICENSE).

When sharing or adapting this material, credit Braintrust, link to this repository and the license, and indicate your changes. Commercial use requires separate permission from Braintrust. Adaptations must use the same license. The public τ²-bench dataset retains its own upstream license.
