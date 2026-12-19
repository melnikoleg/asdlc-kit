"""Metric capture, persistence, and aggregation."""

from __future__ import annotations

from runtime.claude_runner import Usage
from runtime.metrics import (
    build_metric,
    collect_all,
    economics_lines,
    load_metrics,
    summarize,
    write_metrics,
)


def test_build_metric_from_usage():
    u = Usage(input_tokens=100, output_tokens=40, cache_read_tokens=5, cost_usd=0.02,
              duration_ms=3000, num_turns=2, model="claude-x")
    m = build_metric("developer", "APPROVED", u, iteration=1)
    assert m["node"] == "developer"
    assert m["agent"] == "developer-agent"
    assert m["model"] == "claude-x"
    assert m["total_tokens"] == 140
    assert m["cost_usd"] == 0.02
    assert m["iteration"] == 1


def test_build_metric_handles_missing_usage():
    m = build_metric("product", "FAILED", None, iteration=0)
    assert m["total_tokens"] == 0
    assert m["cost_usd"] is None
    assert m["agent"] == "product-agent"


def test_write_and_load_roundtrip(tmp_path):
    metrics = [build_metric("product", "APPROVED", Usage(input_tokens=1), 0)]
    write_metrics(metrics, tmp_path)
    assert load_metrics(tmp_path) == metrics


def test_load_missing_or_corrupt_is_empty(tmp_path):
    assert load_metrics(tmp_path) == []
    (tmp_path / "METRICS.json").write_text("not json{")
    assert load_metrics(tmp_path) == []


def test_collect_all_and_summarize(tmp_path):
    docs = tmp_path / "docs"
    (docs / "feat-a").mkdir(parents=True)
    (docs / "feat-b").mkdir(parents=True)
    write_metrics(
        [
            build_metric("product", "APPROVED", Usage(input_tokens=100, output_tokens=50, cost_usd=0.01), 0),
            build_metric("developer", "APPROVED", Usage(input_tokens=200, output_tokens=80, cost_usd=0.03), 0),
        ],
        docs / "feat-a",
    )
    write_metrics(
        [build_metric("developer", "NEEDS_FIX", Usage(input_tokens=50, output_tokens=20, cost_usd=0.005), 1)],
        docs / "feat-b",
    )

    all_metrics = collect_all(docs)
    assert set(all_metrics) == {"feat-a", "feat-b"}

    summary = summarize(all_metrics, docs)
    assert summary["totals"]["runs"] == 3
    assert summary["totals"]["total_tokens"] == 100 + 50 + 200 + 80 + 50 + 20
    assert summary["totals"]["cost_usd"] == 0.045

    # developer ran in both pipelines -> aggregated and ranked first by tokens.
    by_agent = {r["agent"]: r for r in summary["by_agent"]}
    assert by_agent["developer-agent"]["runs"] == 2
    assert by_agent["developer-agent"]["total_tokens"] == 200 + 80 + 50 + 20
    assert summary["by_agent"][0]["agent"] == "developer-agent"


def test_collect_all_missing_docs_dir(tmp_path):
    assert collect_all(tmp_path / "nope") == {}


def test_economics_lines_reports_cost_and_mix():
    metrics = [
        build_metric("planner", "APPROVED", Usage(input_tokens=100, output_tokens=50, cost_usd=0.08, model="claude-opus-4-8"), 0),
        build_metric("developer", "APPROVED", Usage(input_tokens=300, output_tokens=100, cost_usd=0.02, model="claude-sonnet-4-6"), 0),
    ]
    block = "\n".join(economics_lines(metrics))
    assert "Total cost: $0.1000" in block
    assert "Total tokens: 550" in block
    # per-agent model mix is visible
    assert "planner-agent" in block and "claude-opus-4-8" in block
    assert "developer-agent" in block and "claude-sonnet-4-6" in block
    # developer has more tokens -> ranked first
    assert block.index("developer-agent") < block.index("planner-agent")


def test_economics_lines_empty():
    assert economics_lines([]) == ["- (no usage metrics captured — mock or usage-less run)"]


def test_cache_tokens_are_comparable_and_legacy_rows_are_normalized():
    from runtime.claude_runner import _usage_from_payload

    claude = _usage_from_payload({"usage": {
        "input_tokens": 10, "cache_read_input_tokens": 80,
        "cache_creation_input_tokens": 10, "output_tokens": 5,
    }, "total_cost_usd": 0.01}, "claude")
    codex = Usage(input_tokens=100, cache_read_tokens=80, output_tokens=5,
                  provider="codex", attempts=1, unpriced_calls=1)
    records = [build_metric("developer", "APPROVED", usage, 0) for usage in (claude, codex)]
    assert [record["total_tokens"] for record in records] == [105, 105]
    assert [record["uncached_input_tokens"] for record in records] == [20, 20]
    assert records[1]["cost_usd"] is None

    legacy = {key: value for key, value in records[0].items() if key != "usage_version"}
    legacy.update(input_tokens=10, total_tokens=15)
    totals = summarize({"issue": [legacy, records[1]]})["totals"]
    assert totals["total_tokens"] == 210
    assert totals["cost_usd"] == 0.01
    assert totals["unpriced_calls"] == 1
