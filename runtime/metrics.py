"""Per-agent usage metrics: capture, persist, and aggregate.

Each agent run produces one metric record (which agent/skill ran, its model,
verdict, real token counts, cost and duration). Records live in pipeline state
(reducer-accumulated) and are mirrored to ``docs/{issue}/METRICS.json``. The
dashboard reads those files back and aggregates them across all pipelines.

All numbers originate from ``claude -p --output-format json`` via
:class:`runtime.claude_runner.Usage`; a mock/usage-less run degrades to a
zero-cost record rather than fabricating figures.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .agent_loader import AGENT_FILE
from .state import now_iso

if TYPE_CHECKING:  # avoid importing the runner bridge at module load
    from .claude_runner import Usage

METRICS_FILE = "METRICS.json"

# Numeric fields summed when aggregating a set of records.
_SUM_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_creation_tokens",
    "total_tokens",
    "uncached_input_tokens",
    "attempts",
    "unpriced_calls",
    "unmeasured_calls",
    "compiler_calls",
    "duration_ms",
    "num_turns",
)


def build_metric(node: str, status: str, usage: "Usage | None", iteration: int) -> dict[str, Any]:
    """One metric record for a single agent run."""
    from .claude_runner import Usage  # lazy: avoid a circular import

    u = usage or Usage()
    total_tokens = u.input_tokens + u.output_tokens
    return {
        "usage_version": 2,
        "node": node,
        "agent": AGENT_FILE.get(node, node),
        "provider": u.provider or "unknown",
        "model": u.model,
        "status": status,
        "iteration": iteration,
        "input_tokens": u.input_tokens,
        "output_tokens": u.output_tokens,
        "cache_read_tokens": u.cache_read_tokens,
        "cache_creation_tokens": u.cache_creation_tokens,
        "total_tokens": total_tokens,
        "uncached_input_tokens": u.input_tokens - u.cache_read_tokens,
        "cost_usd": round(u.cost_usd, 6) if u.cost_usd is not None else None,
        "attempts": u.attempts,
        "unpriced_calls": u.unpriced_calls,
        "unmeasured_calls": u.unmeasured_calls,
        "compiler_calls": u.compiler_calls,
        "compiler_outcome": u.compiler_outcome,
        "capsule_offered": u.capsule_offered,
        "duration_ms": u.duration_ms,
        "num_turns": u.num_turns,
        "timestamp": now_iso(),
    }


def write_metrics(metrics: list[dict[str, Any]], docs_dir: Path) -> Path:
    """Mirror the full metric list for one issue to METRICS.json."""
    docs_dir.mkdir(parents=True, exist_ok=True)
    target = docs_dir / METRICS_FILE
    target.write_text(json.dumps(metrics, indent=2) + "\n", encoding="utf-8")
    return target


def load_metrics(docs_dir: Path) -> list[dict[str, Any]]:
    """Read one issue's METRICS.json, tolerating a missing/corrupt file."""
    path = docs_dir / METRICS_FILE
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []
    return data if isinstance(data, list) else []


def _phase_of(docs_dir: Path) -> str | None:
    state = docs_dir / "STATE.json"
    if not state.is_file():
        return None
    try:
        return json.loads(state.read_text(encoding="utf-8")).get("phase")
    except (json.JSONDecodeError, OSError):
        return None


def collect_all(docs_root: Path) -> dict[str, list[dict[str, Any]]]:
    """Map ``issue -> records`` for every pipeline under ``docs/`` with metrics."""
    out: dict[str, list[dict[str, Any]]] = {}
    if not docs_root.is_dir():
        return out
    for child in sorted(docs_root.iterdir()):
        if child.is_dir():
            records = load_metrics(child)
            if records:
                out[child.name] = records
    return out


def _zero_totals() -> dict[str, int | float | None]:
    return {**dict.fromkeys(_SUM_FIELDS, 0), "cost_usd": None}


def _normalize_legacy(record: dict[str, Any]) -> dict[str, Any]:
    if record.get("usage_version") == 2:
        return record
    provider = record.get("provider")
    input_tokens = record.get("input_tokens", 0)
    cached = record.get("cache_read_tokens", 0)
    writes = record.get("cache_creation_tokens", 0)
    if provider == "claude":
        input_tokens += cached + writes
    cost = record.get("cost_usd")
    if provider in ("codex", "claude") and not cost:
        cost = None
    return {**record, "input_tokens": input_tokens, "cost_usd": cost,
            "total_tokens": input_tokens + record.get("output_tokens", 0),
            "uncached_input_tokens": max(0, input_tokens - cached),
            "unpriced_calls": int(cost is None and provider in ("codex", "claude"))}


def _accumulate(into: dict[str, Any], record: dict[str, Any]) -> None:
    into["runs"] += 1
    for field in _SUM_FIELDS:
        into[field] += record.get(field, 0) or 0
    if record.get("cost_usd") is not None:
        into["cost_usd"] = (into["cost_usd"] or 0) + record["cost_usd"]


def _fmt_cost(value: float | None) -> str:
    return "unknown" if value is None else f"${value:.4f}"


def economics_lines(metrics: list[dict[str, Any]]) -> list[str]:
    """Render a "Model Economics" markdown block from one issue's metric records.

    Surfaces the article's headline — cost varies with the model mix — right in
    the readiness report: totals plus a per-agent (agent | model | tokens | cost)
    table. Aggregation reuses the same accumulation as :func:`summarize`.
    """
    totals: dict[str, Any] = {"runs": 0, **_zero_totals()}
    by_agent: dict[str, dict[str, Any]] = {}
    models: dict[str, str] = {}
    for raw in metrics:
        rec = _normalize_legacy(raw)
        _accumulate(totals, rec)
        agent = rec.get("agent", rec.get("node", "unknown"))
        row = by_agent.setdefault(agent, {"agent": agent, "runs": 0, **_zero_totals()})
        _accumulate(row, rec)
        if rec.get("model"):
            models[agent] = rec["model"]

    if not metrics:
        return ["- (no usage metrics captured — mock or usage-less run)"]

    lines = [
        f"- Total cost: {_fmt_cost(totals['cost_usd'])}",
        f"- Total tokens: {totals['total_tokens']:,}",
        f"- Agent runs: {totals['runs']}",
        "",
        "| Agent | Model | Tokens | Cost |",
        "|-------|-------|--------|------|",
    ]
    if totals["unpriced_calls"]:
        lines.insert(3, f"- Calls without verified USD cost: {totals['unpriced_calls']}.")
    for row in sorted(by_agent.values(), key=lambda r: r["total_tokens"], reverse=True):
        agent = row["agent"]
        lines.append(
            f"| {agent} | {models.get(agent, '—')} | "
            f"{row['total_tokens']:,} | {_fmt_cost(row['cost_usd'])} |"
        )
    return lines


def summarize(all_metrics: dict[str, list[dict[str, Any]]], docs_root: Path | None = None) -> dict[str, Any]:
    """Aggregate raw records into the shape the dashboard renders.

    Returns totals, a per-agent breakdown (sorted by token spend), a per-issue
    breakdown, and a flat newest-first run list.
    """
    totals: dict[str, Any] = {"runs": 0, **_zero_totals()}
    by_agent: dict[str, dict[str, Any]] = {}
    by_issue: list[dict[str, Any]] = []
    runs: list[dict[str, Any]] = []

    for issue, records in all_metrics.items():
        issue_row: dict[str, Any] = {"issue": issue, "runs": 0, **_zero_totals()}
        if docs_root is not None:
            issue_row["phase"] = _phase_of(docs_root / issue)
        for raw in records:
            rec = _normalize_legacy(raw)
            _accumulate(totals, rec)
            _accumulate(issue_row, rec)
            agent = rec.get("agent", rec.get("node", "unknown"))
            row = by_agent.setdefault(agent, {"agent": agent, "runs": 0, **_zero_totals()})
            _accumulate(row, rec)
            runs.append({"issue": issue, **rec})
        by_issue.append(issue_row)

    for row in list(by_agent.values()) + by_issue + [totals]:
        if row["cost_usd"] is not None:
            row["cost_usd"] = round(row["cost_usd"], 6)

    return {
        "generated_at": now_iso(),
        "totals": totals,
        "by_agent": sorted(by_agent.values(), key=lambda r: r["total_tokens"], reverse=True),
        "by_issue": sorted(by_issue, key=lambda r: r["total_tokens"], reverse=True),
        "runs": sorted(runs, key=lambda r: r.get("timestamp", ""), reverse=True),
    }
