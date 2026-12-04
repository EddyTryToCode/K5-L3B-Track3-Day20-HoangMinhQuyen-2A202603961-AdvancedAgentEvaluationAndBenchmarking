"""Block 3.3 — 5-bucket MECE failure breakdown of the dev-baseline run.

Every FAILED trial (final attempt status 'fail' or 'error') gets exactly ONE bucket: the first rule that fires.

  5a Harness / Infra Error        status == 'error' OR termination_reason in {'infra_error', 'max_turns'}
  4 Simulator / Ambiguity Breakdown   audit.sim_drift_evidence(...) fires OR audit.has_uncertainty(...)
  2 Tool Schema / Arg Error       a WRITE tool call returned "Error: ..." and no LATER call to the same tool name
                                  succeeded (the agent never recovered)
  1 Policy / Reasoning Violation  replaying the successful write calls in order on a fresh env, at least one
                                  violates policy_rules.check_action (evaluated on the DB *before* that call)
  5b Harness / Infra Error        some TOOL message contains "[truncated by harness]" AND the trajectory has no
                                  successful write call (the agent never saw the data it needed)
  3 Context / State Tracking Loss  the agent performed FEWER successful write calls than the golden answer has,
                                  or wrote to an order that no golden action touches
  Other                           none of the above (should stay < 15 %)

Evaluation order: 5a -> 4 -> 2 -> 1 -> 5b -> 3 -> Other (MECE by construction).
"""
from __future__ import annotations

from collections import Counter

from benchmarks.tau2_bench_lite import RetailEnv, WRITE_TOOLS, load_fresh_db

from . import audit
from .common import FAILURE_BUCKETS, OTHER_BUCKET, tool_calls_with_results
from .ofat import final_attempts
from .policy_rules import check_action

TRUNC = "[truncated by harness]"


def classify_failure(rec: dict, task: dict, rules: dict, fresh_db: dict | None = None) -> tuple[str, str]:
    """Return (bucket, evidence) for ONE failed final attempt."""
    fresh_db = fresh_db or load_fresh_db()
    calls = tool_calls_with_results(rec)
    good_writes = audit.successful_write_calls(rec)
    policy, tool, state, sim, infra = FAILURE_BUCKETS

    # rule 5a — the harness / infrastructure ended the trial
    term = rec.get("termination_reason")
    if rec["status"] == "error" or term in ("infra_error", "max_turns"):
        detail = rec.get("error") or next((res for tc, res in calls if res.startswith("Error:")), "")
        return infra, f"5a: status={rec['status']}, termination_reason={term}" + (f" ({detail[:80]})" if detail else "")

    # rule 4 — the user simulator drifted or could not resolve the request
    drift = audit.sim_drift_evidence(rec, task, fresh_db, rules)
    if drift:
        return sim, f"4: {drift}"
    if audit.has_uncertainty(rec, rules):
        quote = next(t for t in (m["content"] for m in rec["messages"] if m["role"] == "user")
                     if any(mk in t.lower() for mk in rules["uncertainty_markers"]))
        return sim, f"4: uncertain user \"{quote[:60]}\" -> request could not be disambiguated"

    # rule 2 — a write call failed and no later call to the same tool succeeded
    for i, (tc, res) in enumerate(calls):
        if tc["name"] in WRITE_TOOLS and res.startswith("Error"):
            recovered = any(tc2["name"] == tc["name"] and not res2.startswith("Error") for tc2, res2 in calls[i + 1:])
            if not recovered:
                return tool, f"2: {tc['id']} {tc['name']} returned \"{res[:80]}\" and was never retried successfully"

    # rule 1 — replay the successful writes; check the policy on the DB *before* each write
    env = RetailEnv()
    for tc in good_writes:
        violated = check_action(env.db, tc["name"], tc["arguments"])
        if violated:
            args = {k: v for k, v in tc["arguments"].items() if k != "address"}
            return policy, f"1: {tc['id']} {tc['name']}({args}) violates {', '.join(violated)}"
        env.call(tc["name"], tc["arguments"])

    # rule 5b — the harness truncated a tool output and the agent never managed a write
    truncated = [m for m in rec["messages"] if m["role"] == "tool" and TRUNC in m["content"]]
    if truncated and not good_writes:
        return infra, (f"5b: {len(truncated)} tool output(s) cut by the harness '{TRUNC}' "
                       f"(first: {truncated[0]['tool_call_id']} {truncated[0]['name']}) and no successful write call")

    # rule 3 — fewer writes than the golden answer, or a write on an order no golden action touches
    golden_writes = [a for a in task["golden_actions"] if a["name"] in WRITE_TOOLS]
    golden_orders = {a["arguments"].get("order_id") for a in golden_writes}
    stray = [tc["arguments"].get("order_id") for tc in good_writes if tc["arguments"].get("order_id") not in golden_orders]
    if len(good_writes) < len(golden_writes):
        return state, f"3: {len(good_writes)} successful write(s) < {len(golden_writes)} golden write(s)"
    if stray:
        return state, f"3: wrote to order(s) {', '.join(stray)} that no golden action touches (golden: {sorted(golden_orders)})"

    return OTHER_BUCKET, f"no rule fired ({len(good_writes)} successful write(s), termination_reason={term})"


def failure_breakdown(records: list[dict], tasks: dict, rules: dict) -> list[dict]:
    """One row per failed trial, sorted by (task_id, trial): task_id, trial, attempt, status, bucket, evidence."""
    fresh = load_fresh_db()
    rows = []
    for (tid, trial), r in sorted(final_attempts(records).items()):
        if r["status"] == "pass":
            continue
        bucket, ev = classify_failure(r, tasks[tid], rules, fresh)
        rows.append({"task_id": tid, "trial": trial, "attempt": r["attempt"], "status": r["status"],
                     "bucket": bucket, "evidence": ev})
    return rows


def prioritise(rows: list[dict], leverage: dict[str, float]) -> list[dict]:
    """Frequency x Fix-Leverage matrix. One row per bucket in FAILURE_BUCKETS + [OTHER_BUCKET] with keys
    bucket, count, share (= count / total failures, round 4), leverage, priority_score (= share * leverage,
    round 4), rank (1 = highest score; ties broken by higher count, then bucket name). Sorted by rank."""
    total = len(rows)
    counts = Counter(r["bucket"] for r in rows)
    out = []
    for bucket in FAILURE_BUCKETS + [OTHER_BUCKET]:
        frac = counts[bucket] / total if total else 0.0
        lev = float(leverage.get(bucket, 0.0))
        out.append({"bucket": bucket, "count": counts[bucket], "share": round(frac, 4), "leverage": lev,
                    "priority_score": round(frac * lev, 4)})
    out.sort(key=lambda r: (-r["priority_score"], -r["count"], r["bucket"]))
    for rank, r in enumerate(out, start=1):
        r["rank"] = rank
    return out
