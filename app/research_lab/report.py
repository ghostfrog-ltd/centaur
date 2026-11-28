"""Read-only Research Lab report (CLI surface for lab evidence)."""

from __future__ import annotations

from typing import Any

from .storage import ResearchLabStore


def build_report(store: ResearchLabStore) -> dict[str, Any]:
    store.ensure_schema()
    run = store.latest_run()
    return {
        "evidence_label": "research_lab_replay_research_only",
        "latest_run": run,
        "ready_for_review": store.candidates_by_status(["ready_for_review"]),
        "shadow_candidates": store.candidates_by_status(["shadow_candidate"]),
        "recent_lockbox_failures": store.candidates_by_status(["lockbox_failed", "forward_failed"], limit=10),
        "paper_authority_note": "The lab never enables variants or approves paper; a human decides.",
    }


def render(report: dict[str, Any]) -> str:
    run = report.get("latest_run")
    if not run:
        return "Research Lab: no runs yet. Run `main.py --research-lab-run`."
    summary = dict(run.get("summary_json") or {})
    lines = [
        "Research Lab (research-only: no orders, no approvals)",
        f"  latest run   {run['run_id']} status={run['status']} trials={run['trials']} "
        f"survivors={run['survivors']} lockbox_tested={run['lockbox_tested']}",
    ]
    if summary.get("error"):
        lines.append(f"  error        {summary['error']}")
    for universe, data in (summary.get("universes") or {}).items():
        if data.get("status") != "ok":
            lines.append(f"  [{universe}] {data.get('status')}")
            continue
        lines.append(
            f"  [{universe}] data {data['data_start'][:10]}..{data['data_end'][:10]} | lockbox from "
            f"{data['lockbox_window'][0][:10]} | cost {data['cost_pct_round_trip']:.2f}%/trade | "
            f"{data['trials']} rules tried ({data['trials_counted_for_bar']} counted, needs daily t >= {data['required_daily_t']})"
        )
        lines.append(
            f"      rules positive after costs: {data['positive_after_cost_share']:.1%}; "
            f"survivors {data['survivors']}; lockbox tests {data['lockbox_tested']}"
            + (f"; lockbox data gaps {', '.join(data['lockbox_data_gaps'])} (lockbox tests paused)" if data.get("lockbox_data_gaps") else "")
        )
        best = data.get("best_rule") or {}
        if best:
            lines.append(f"      best rule: {best['rule']}")
            lines.append(f"        search {_fmt(best.get('search', {}))}")
            if best.get("reasons"):
                lines.append(f"        failed: {'; '.join(best['reasons'])}")
        for item in data.get("lockbox_results", []):
            lines.append(f"      lockbox {'PASS' if item['passed'] else 'fail'}: {item['rule']}")
            lines.append(f"        lockbox {_fmt(item['lockbox'])}" + (f" ({'; '.join(item['reasons'])})" if item["reasons"] else ""))
        for seed in data.get("seeds", []):
            verdict = "passes search" if seed["passed_search"] else "rejected"
            lines.append(f"      {seed['label']}: {verdict} | {_fmt(seed['search'])}")
    for title, key in (("Ready for human review", "ready_for_review"), ("Shadow candidates (forward watch)", "shadow_candidates")):
        rows = report.get(key) or []
        lines.append(f"  {title}: {len(rows)}")
        for row in rows:
            lines.append(f"    {row['fingerprint']} {row['description']}")
            lines.append(f"      lockbox {_fmt(row.get('lockbox_metrics_json') or {})}")
            lines.append(f"      forward {_fmt(row.get('forward_metrics_json') or {})}")
    return "\n".join(lines)


def _fmt(metrics: dict[str, Any]) -> str:
    if not metrics or not metrics.get("trades"):
        return "no trades"
    return (
        f"trades={metrics['trades']} avg_net={metrics['avg_net_pct']:+.3f}% win={metrics['win_rate']:.0%} "
        f"t={metrics['daily_t']:.2f} months+={metrics.get('positive_month_share', 0):.0%}"
        + (f" symbols+={metrics['positive_symbol_share']:.0%}" if "positive_symbol_share" in metrics else "")
    )
