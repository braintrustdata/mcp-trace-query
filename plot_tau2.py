import argparse
import json
import math
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.ticker import FuncFormatter, MaxNLocator

NAMES = {"braintrust": "Braintrust", "langfuse": "Langfuse", "langsmith": "LangSmith", "datadog": "Datadog"}
AGENTS = {"codex": "Codex", "claude": "Claude Code", "pi": "Pi", "antigravity": "Antigravity"}
METRICS = [
    ("spend_per_correct_usd", "Model spend per correct answer", lambda value: f"${value:.2f}"),
    ("model_spend_usd", "Total model spend", lambda value: f"${value:.2f}"),
    ("model_tokens", "Total model tokens", lambda value: f"{value / 1e6:.2f}M"),
    ("mcp_calls", "Total MCP calls", lambda value: f"{value:,.0f}"),
    ("mcp_response_bytes", "Bytes fetched", lambda value: f"{value / 1e6:.2f} MB"),
    ("median_seconds", "Median runtime per question", lambda value: f"{value:.1f}s"),
]


def render(rows, output):
    agents = [agent for agent in AGENTS if any(row["agent"] == agent for row in rows)]
    if not agents:
        raise ValueError("No benchmark summaries to plot")
    if len({(row["agent"], row["source"]) for row in rows}) != len(rows):
        raise ValueError("Provide one summary per agent and platform")
    figure, axes = plt.subplots(len(METRICS), len(agents), figsize=(7.3 * len(agents), 16), squeeze=False)
    figure.patch.set_facecolor("white")
    figure.suptitle("Cost/task benchmarking", x=0.09, y=0.985, ha="left", fontsize=23, color="#151a2a")
    table = ["| Agent | Model | Platform | Passed | Cost/correct answer | Spend | Tokens | MCP calls | Bytes fetched | Median runtime |",
             "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for column, agent in enumerate(agents):
        subset = [row for row in rows if row["agent"] == agent]
        if any(row["source"] not in NAMES for row in subset):
            raise ValueError("Unknown platform in benchmark summaries")
        models = sorted({model for row in subset for model in row.get("models", [])})
        if not models:
            raise ValueError(f"Missing recorded model for {agent}; regenerate summaries with tau2_report.py")
        modes = sorted({row.get("code_mode", "unrecorded") for row in subset})
        label = f"{AGENTS[agent]} · {', '.join(models)} · Code Mode {', '.join(modes)}"
        axes[0, column].text(0, 1.42, label, transform=axes[0, column].transAxes, fontsize=12, color="#3321ff")
        baseline = next((row for row in subset if row["source"] == "braintrust"), None)
        for metric_index, (metric, title, formatter) in enumerate(METRICS):
            axis = axes[metric_index, column]
            ordered = sorted(subset, key=lambda row: row[metric] if row[metric] is not None else math.inf)
            values = [row[metric] for row in ordered]
            if any(value is not None and (not math.isfinite(value) or value < 0) for value in values) or (metric != "spend_per_correct_usd" and any(value is None for value in values)):
                raise ValueError(f"Missing or negative metric {metric}")
            maximum = max((value for value in values if value is not None), default=1) or 1
            bars = axis.barh(range(len(ordered)), [value if value is not None else math.nan for value in values], height=0.48,
                             color=["#3321ff" if row["source"] == "braintrust" else "#d9dce5" for row in ordered])
            for bar, row in zip(bars, ordered):
                y = bar.get_y() + bar.get_height() / 2
                x = (row[metric] or 0) + maximum * 0.025
                axis.text(x, y, formatter(row[metric]) if row[metric] is not None else "n/a", va="center", fontsize=10, color="#252a38")
                if baseline and row["source"] != "braintrust" and baseline[metric] is not None and baseline[metric] > 0 and row[metric] is not None:
                    change = (row[metric] / baseline[metric] - 1) * 100
                    axis.text(1.0, y, f"{change:+,.0f}%", transform=axis.get_yaxis_transform(),
                              va="center", ha="right", fontsize=10, color="#dfa6a6" if change > 0 else "#618277")
            axis.set_title(title, loc="left", fontsize=12, pad=15, color="#151a2a")
            axis.set_yticks(range(len(ordered)), [NAMES[row["source"]] for row in ordered])
            axis.invert_yaxis()
            axis.set_xlim(0, maximum * 1.8)
            axis.xaxis.set_major_locator(MaxNLocator(3))
            axis.xaxis.set_major_formatter(FuncFormatter(lambda value, _position, format_value=formatter: format_value(value)))
            axis.grid(axis="x", color="#eff0f4", linewidth=0.6)
            axis.set_axisbelow(True)
            axis.tick_params(axis="both", length=0, labelsize=9, colors="#697184")
            axis.tick_params(axis="y", pad=8)
            axis.spines[["top", "right", "left", "bottom"]].set_visible(False)
        for row in sorted(subset, key=lambda row: row["model_spend_usd"]):
            values = [formatter(row[metric]) if row[metric] is not None else "n/a" for metric, _, formatter in METRICS]
            table.append(f"| {AGENTS[agent]} | {', '.join(row['models'])} | {NAMES[row['source']]} | "
                         f"{row['correct']}/{row['attempts']} | {' | '.join(values)} |")
        passed = " · ".join(f"{NAMES[row['source']]} {row['correct']}/{row['attempts']}" for row in subset)
        axes[-1, column].text(0, -0.5, "Passed: " + passed, transform=axes[-1, column].transAxes,
                              fontsize=8, color="#697184", wrap=True)
    figure.subplots_adjust(left=0.09, right=0.97, top=0.9, bottom=0.08, hspace=0.95, wspace=0.46)
    output.parent.mkdir(parents=True, exist_ok=True)
    figure.savefig(output, dpi=180, facecolor="white")
    plt.close(figure)
    output.with_suffix(".md").write_text("\n".join(table) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Create a static benchmark chart and Markdown comparison table from tau2_report.py JSONL.")
    parser.add_argument("summaries", nargs="+", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    rows = [json.loads(line) for path in args.summaries for line in path.read_text().splitlines() if line.strip()]
    render(rows, args.output)
