"""Block 1 — Audit the 60-trajectory calibration slice.

Input : calibration/retail_60_trajectories.jsonl  (scored by the LEGACY v0.2.4 projection checker!)
        calibration/peer_audit_6.csv               (teammate B's double-audit of 6 trajectories = 10%)
Output: reports/audit_60_trajectories.csv, reports/audit_label_stats.csv, reports/audit_adjudication.csv,
        reports/audit_exclusions.json, slices/retail_dev_clean_task_ids.json

Labelling contract (ONE root-cause label per trajectory, first matching rule in this precedence wins):

  1. Env-Flake            (a) the trajectory started from a dirty DB: initial_db_hash != hash of a fresh DB, or
                          (b) a TOOL message whose content starts with "Error:" contains an infra marker
                              AND the strict re-check of the trajectory is a FAIL.
  2. Simulator-Drift      any of: (a) a USER message mentions an order id (regex) that does not belong to the
                          task's user in the fresh DB; (b) a USER message contains a persona-break marker;
                          (c) premature stop: the last user message contains the stop token and the last
                          assistant message BEFORE it does not contain a closing marker (or there is none).
  3. Ambiguous-Instruction  TASK-level. Consider the task's trajectories that are not (1)/(2). If at least one of
                          them has a USER message with an uncertainty marker AND their strict replayed end-state
                          hashes take >= 2 distinct values, all of them are Ambiguous-Instruction.
  4. Checker-Bug          (a) TASK-level: the golden answer is invalid (see ``golden_problems``), or
                          (b) the legacy reward (``checker.reward``) disagrees with the strict re-check.
  5. Valid                otherwise.

Actions: Valid->Keep, Ambiguous-Instruction->Exclude, Simulator-Drift->Flag, Env-Flake->Rerun,
         Checker-Bug->Exclude when the golden is invalid, otherwise "Patch Checker" (the pinned v0.3.1 strict
         checker already fixes the legacy false positive, so the task stays).
"""
from __future__ import annotations

import random
import re
import statistics
from collections import Counter, defaultdict

from benchmarks.tau2_bench_lite import (RetailEnv, WRITE_TOOLS, end_state_hash, fresh_db_hash, golden_final_db,
                                        load_fresh_db, load_tasks)

from .common import (AUDIT_LABELS, CALIBRATION, CONFIG, REPORTS, SLICES, load_yaml, read_csv, read_jsonl,
                     tool_calls_with_results, user_messages, write_csv, write_json)
from .policy_rules import ALLOWED_CANCEL_REASONS, check_action

AUDIT_COLUMNS = ["trajectory_id", "task_id", "raw_status", "audit_label", "action", "evidence_note",
                 "triage_priority", "strict_status"]


# ----------------------------------------------------------------------------------------- re-check
def successful_write_calls(traj: dict) -> list[dict]:
    """Write tool calls (name in WRITE_TOOLS) whose LOGGED result does not start with "Error", in order.
    A call that errored (bad args, 429, timeout...) never touched the DB and must not be replayed."""
    return [tc for tc, result in tool_calls_with_results(traj)
            if tc["name"] in WRITE_TOOLS and not result.startswith("Error")]


def _replay_db(traj: dict) -> dict:
    """DB obtained by replaying the successful write calls, in order, on a FRESH environment."""
    env = RetailEnv()
    for tc in successful_write_calls(traj):
        env.call(tc["name"], tc["arguments"])
    return env.db


def _strip(obj):
    if isinstance(obj, dict):
        return {k: _strip(v) for k, v in obj.items() if not k.startswith("_")}
    if isinstance(obj, list):
        return [_strip(v) for v in obj]
    return obj


def _describe_golden(task: dict, fresh_db: dict) -> str:
    """Golden write actions with the facts needed to judge them (e.g. the order's original payment method)."""
    out = []
    for a in task["golden_actions"]:
        args = a["arguments"]
        order = fresh_db["orders"].get(args.get("order_id"), {})
        extra = ""
        if a["name"] == "return_delivered_order_items":
            hist = order.get("payment_history") or []
            original = hist[0]["payment_method_id"] if hist else None
            extra = f" refund->{args.get('payment_method_id')} (original {original})"
        elif a["name"] == "cancel_pending_order":
            extra = f" reason='{args.get('reason')}'"
        out.append(f"{a['name']}({args.get('order_id')}{extra})")
    return ", ".join(out) or "no write (refuse)"


def _describe_intents(task: dict) -> str:
    out = []
    for i in task["intents"]:
        bits = [i["type"], i.get("order_id") or f"'{i.get('product')}'"]
        if i.get("reason"):
            bits.append(f"reason '{i['reason']}'")
        if i.get("refund_to"):
            bits.append(f"refund to {i['refund_to']}")
        out.append(" ".join(bits))
    return "; ".join(out)


def _db_diff(db: dict, golden: dict, limit: int = 3) -> str:
    """Short human-readable diff of the orders whose non-volatile content differs (agent end state vs golden)."""
    out = []
    for oid in sorted(set(db["orders"]) | set(golden["orders"])):
        a, g = _strip(db["orders"].get(oid, {})), _strip(golden["orders"].get(oid, {}))
        if a == g:
            continue
        keys = sorted(k for k in set(a) | set(g) if a.get(k) != g.get(k))
        parts = []
        for k in keys[:4]:
            av, gv = a.get(k, "-"), g.get(k, "-")
            av = av if not isinstance(av, (dict, list)) else "{...}" if isinstance(av, dict) else str(av)
            gv = gv if not isinstance(gv, (dict, list)) else "{...}" if isinstance(gv, dict) else str(gv)
            parts.append(f"{k}={av} vs golden {gv}")
        out.append(f"{oid}: " + ", ".join(parts))
    if not out:
        return "no order differs"
    more = f" (+{len(out) - limit} more)" if len(out) > limit else ""
    return "; ".join(out[:limit]) + more


def replay_end_state_hash(traj: dict) -> str:
    """Strict end-state hash obtained by replaying the successful write calls on a FRESH environment."""
    return end_state_hash(_replay_db(traj))


def golden_problems(task: dict) -> list[str]:
    """Why the golden answer of ``task`` is invalid ([] if it is valid).

    * replay the golden actions in order on a fresh RetailEnv; BEFORE each action run
      ``check_action(env.db, name, arguments)``; every violation -> "golden <name> violates <rule>"
    * every intent that carries an explicit ``order_id`` must be served by a golden write action on that same
      order_id — except a cancel intent whose reason is not allowed (correct answer = refuse);
      otherwise -> "no golden action on <order_id> requested by the user"
    """
    problems: list[str] = []
    env = RetailEnv()
    for action in task["golden_actions"]:
        for rule in check_action(env.db, action["name"], action["arguments"]):
            problems.append(f"golden {action['name']} violates {rule}")
        env.call(action["name"], action["arguments"])
    served = {a["arguments"].get("order_id") for a in task["golden_actions"] if a["name"] in WRITE_TOOLS}
    for intent in task["intents"]:
        oid = intent.get("order_id")
        if not oid:
            continue
        if intent["type"] == "cancel" and intent.get("reason") not in ALLOWED_CANCEL_REASONS:
            continue  # the correct answer is to refuse: no write expected on this order
        if oid not in served:
            problems.append(f"no golden action on {oid} requested by the user")
    return problems


# ---------------------------------------------------------------------------------------- detectors
def env_flake_evidence(traj: dict, strict_pass: bool, fresh_hash: str, rules: dict) -> str | None:
    """Rule 1. Return a short evidence string or None."""
    initial = traj.get("initial_db_hash")
    if initial != fresh_hash:
        return (f"dirty initial DB: initial_db_hash {str(initial)[:16]}... != fresh DB hash {fresh_hash[:16]}... "
                f"(the attempt did not start from a reset environment)")
    if strict_pass:
        return None
    for m in traj["messages"]:
        if m["role"] != "tool" or not m["content"].startswith("Error:"):
            continue
        low = m["content"].lower()
        marker = next((mk for mk in rules["infra_markers"] if mk in low), None)
        if marker:
            return (f"infra error in tool result {m.get('tool_call_id')} ({m.get('name')}): "
                    f"\"{m['content'][:90]}\" [marker '{marker}'], termination_reason={traj.get('termination_reason')}, "
                    f"and the strict re-check is FAIL")
    return None


def sim_drift_evidence(traj: dict, task: dict, fresh_db: dict, rules: dict) -> str | None:
    """Rule 2. Return a short evidence string or None."""
    uid = task["user_id"]
    owned = set(fresh_db["users"].get(uid, {}).get("orders", []))
    owned |= {oid for oid, o in fresh_db["orders"].items() if o.get("user_id") == uid}
    order_re = re.compile(rules["order_id_regex"])
    umsgs = user_messages(traj)
    evidence = []

    foreign = []
    for txt in umsgs:
        for oid in order_re.findall(txt):
            if oid not in owned and oid not in foreign:
                foreign.append(oid)
    if foreign:
        evidence.append(f"user mentions order id {', '.join(foreign)} that does not belong to {uid} in the fresh DB "
                        f"(hallucinated order)")

    for txt in umsgs:
        marker = next((mk for mk in rules["persona_break_markers"] if mk in txt.lower()), None)
        if marker:
            evidence.append(f"persona break: user message \"{txt[:70]}\" [marker '{marker}']")
            break

    msgs = traj["messages"]
    last_user = max((i for i, m in enumerate(msgs) if m["role"] == "user"), default=None)
    if last_user is not None and rules["stop_token"] in (msgs[last_user].get("content") or ""):
        prev = next((m for m in reversed(msgs[:last_user]) if m["role"] == "assistant"), None)
        prev_text = (prev.get("content") or "") if prev else ""
        if prev is None or not any(mk in prev_text.lower() for mk in rules["closing_markers"]):
            shown = f"\"{prev_text[:60]}\"" if prev is not None else "no assistant message"
            evidence.append(f"premature stop: user sent {rules['stop_token']} (\"{msgs[last_user]['content'][:50]}\") "
                            f"after {shown}, which has no closing marker")
    return "; ".join(evidence) if evidence else None


def has_uncertainty(traj: dict, rules: dict) -> bool:
    return any(mk in txt.lower() for txt in user_messages(traj) for mk in rules["uncertainty_markers"])


# ------------------------------------------------------------------------------------------- triage
def robust_z(values: list[float]) -> list[float]:
    """Modified z-score (Iglewicz & Hoaglin): 0.6745 * (x - median) / MAD, MAD = median(|x - median|).
    If MAD == 0 return all zeros."""
    if not values:
        return []
    med = statistics.median(values)
    mad = statistics.median([abs(x - med) for x in values])
    if mad == 0:
        return [0.0] * len(values)
    return [0.6745 * (x - med) / mad for x in values]


def triage(trajs: list[dict], rules: dict) -> dict[str, int]:
    """Priority per trajectory_id:
      1 = raw_status fail (read 100%)
      2 = suspicious pass: user turns (= number of USER messages) <= suspicious_max_user_turns, OR no successful
          write call, OR |robust z| of total agent tokens (input + output) > robust_z_threshold. The z-scores are
          computed over ALL trajectories of the slice.
      3 = random sample of the remaining passes: ``random.Random(seed).sample(sorted(remaining_ids), k)``
          (k = min(random_sample_size, len(remaining)))
      4 = remaining passes (covered by the automated rules only)
    """
    cfg = rules["triage"]
    z = robust_z([t["agent_tokens"]["input"] + t["agent_tokens"]["output"] for t in trajs])
    prio: dict[str, int] = {}
    remaining = []
    for t, zt in zip(trajs, z):
        tid = t["trajectory_id"]
        if t["raw_status"] == "fail":
            prio[tid] = 1
        elif (len(user_messages(t)) <= cfg["suspicious_max_user_turns"] or not successful_write_calls(t)
              or abs(zt) > cfg["robust_z_threshold"]):
            prio[tid] = 2
        else:
            remaining.append(tid)
    k = min(cfg["random_sample_size"], len(remaining))
    sample = set(random.Random(cfg["random_seed"]).sample(sorted(remaining), k))
    for tid in remaining:
        prio[tid] = 3 if tid in sample else 4
    return prio


# ------------------------------------------------------------------------------------------ labelling
def label_trajectories(trajs: list[dict], tasks: dict, rules: dict) -> list[dict]:
    """Apply the labelling contract (module docstring). Return one row per trajectory with the keys of
    AUDIT_COLUMNS, in the input order. ``raw_status``/``strict_status`` are "pass"/"fail".
    ``evidence_note`` must be non-empty for every label and must say WHY (ids, hashes, markers...)."""
    fresh_hash, fresh_db = fresh_db_hash(), load_fresh_db()
    prio = triage(trajs, rules)
    golden_hash, golden_bad = {}, {}
    for tid in {t["task_id"] for t in trajs}:
        golden_hash[tid] = end_state_hash(golden_final_db(tasks[tid]))
        golden_bad[tid] = golden_problems(tasks[tid])

    rows, info = [], {}
    golden_db = {tid: golden_final_db(tasks[tid]) for tid in golden_hash}
    # Block 1.9 – strict re-check: replay the successful writes on a fresh env, then the two detectors
    for t in trajs:
        tid, task = t["task_id"], tasks[t["task_id"]]
        db = _replay_db(t)
        strict_hash = end_state_hash(db)
        strict_pass = strict_hash == golden_hash[tid]
        info[t["trajectory_id"]] = {
            "db": db, "strict_hash": strict_hash, "strict_pass": strict_pass,
            "env": env_flake_evidence(t, strict_pass, fresh_hash, rules),
            "drift": sim_drift_evidence(t, task, fresh_db, rules),
            "unsure": has_uncertainty(t, rules),
        }

    # Block 1.10 – ambiguity rule (task level): among the task's trajectories that are not Env-Flake /
    # Simulator-Drift, one uncertain user + >= 2 distinct strict end states => all of them are ambiguous.
    ambiguous: dict[str, str] = {}
    candidates: dict[str, list[dict]] = defaultdict(list)
    for t in trajs:
        i = info[t["trajectory_id"]]
        if i["env"] is None and i["drift"] is None:
            candidates[t["task_id"]].append(t)
    for tid, group in candidates.items():
        unsure = [t for t in group if info[t["trajectory_id"]]["unsure"]]
        hashes = {info[t["trajectory_id"]]["strict_hash"] for t in group}
        if not unsure or len(hashes) < 2:
            continue
        quote = next(txt for txt in user_messages(unsure[0])
                     if any(mk in txt.lower() for mk in rules["uncertainty_markers"]))
        writes = []
        for t in group:
            oids = [tc["arguments"].get("order_id") for tc in successful_write_calls(t)]
            writes.append(f"{t['trajectory_id']}->{'+'.join(oids) if oids else 'no write'}"
                          f"@{info[t['trajectory_id']]['strict_hash'][:8]}")
        note = (f"task-level: user in {unsure[0]['trajectory_id']} said \"{quote[:60]}\" and the "
                f"{len(group)} non-flake/non-drift trajectories of {tid} reach {len(hashes)} distinct strict end "
                f"states ({', '.join(writes)}): the instruction does not identify a single correct outcome")
        for t in group:
            ambiguous[t["trajectory_id"]] = note

    # Block 1.11 – final label: precedence Env-Flake > Simulator-Drift > Ambiguous > Checker-Bug > Valid
    for t in trajs:
        traj_id, tid = t["trajectory_id"], t["task_id"]
        i = info[traj_id]
        legacy = int(t["checker"]["reward"])
        strict = "pass" if i["strict_pass"] else "fail"
        cmp = (f"strict replay {i['strict_hash'][:12]} {'==' if i['strict_pass'] else '!='} golden "
               f"{golden_hash[tid][:12]}")
        if i["env"]:
            label, action, note = "Env-Flake", "Rerun", i["env"]
        elif i["drift"]:
            label, action, note = "Simulator-Drift", "Flag", i["drift"]
        elif traj_id in ambiguous:
            label, action, note = "Ambiguous-Instruction", "Exclude", ambiguous[traj_id]
        elif golden_bad[tid]:
            label, action = "Checker-Bug", "Exclude"
            note = (f"golden answer of {tid} is invalid: {'; '.join(golden_bad[tid])} "
                    f"[golden: {_describe_golden(tasks[tid], fresh_db)}; user asked: "
                    f"{_describe_intents(tasks[tid])}] (legacy reward={legacy}, strict {strict})")
        elif legacy != int(i["strict_pass"]):
            label, action = "Checker-Bug", "Patch Checker"
            note = (f"legacy v0.2.4 projection reward={legacy} but strict re-check {strict.upper()}: {cmp}; "
                    f"diff: {_db_diff(i['db'], golden_db[tid])} (the legacy checker only hashes order status)")
        else:
            label, action = "Valid", "Keep"
            note = f"strict re-check {strict.upper()} agrees with legacy reward={legacy}: {cmp}"
            if not i["strict_pass"]:
                note += f"; agent error: {_db_diff(i['db'], golden_db[tid])}"
            else:
                note += "; no infra error, no drift marker, golden valid"
        rows.append({"trajectory_id": traj_id, "task_id": tid, "raw_status": t["raw_status"], "audit_label": label,
                     "action": action, "evidence_note": note, "triage_priority": prio[traj_id],
                     "strict_status": strict})
    return rows


# --------------------------------------------------------------------------------------- adjudication
def cohen_kappa(a: list[str], b: list[str]) -> float:
    """Cohen's kappa for two raters over the same items. p_o = observed agreement,
    p_e = sum over labels of p_a(label) * p_b(label). If p_e == 1 return 1.0."""
    if len(a) != len(b) or not a:
        raise ValueError("cohen_kappa needs two non-empty label lists of the same length")
    n = len(a)
    p_o = sum(x == y for x, y in zip(a, b)) / n
    ca, cb = Counter(a), Counter(b)
    p_e = sum((ca[lab] / n) * (cb[lab] / n) for lab in set(a) | set(b))
    if p_e == 1:
        return 1.0
    return (p_o - p_e) / (1 - p_e)


def adjudicate(rows: list[dict], peer: list[dict]) -> tuple[list[dict], list[dict], float]:
    """Merge teammate B's labels for the double-audited trajectories.

    Rule: agree -> keep; disagree and EITHER says Ambiguous-Instruction -> Ambiguous-Instruction (action Exclude,
    evidence prefixed "adjudicated: expert unsure;"); otherwise keep the primary (evidence-backed) label.
    Returns (updated rows [new list, same order], adjudication rows, kappa computed on the ORIGINAL labels).
    Adjudication row keys: trajectory_id, primary_label, peer_label, final_label, rule
    (rule in {"agree", "ambiguity-wins", "evidence-wins"}).
    """
    new_rows = [dict(r) for r in rows]
    by_id = {r["trajectory_id"]: r for r in new_rows}
    peer_rows = [p for p in peer if p["trajectory_id"] in by_id]
    primary_labels = [by_id[p["trajectory_id"]]["audit_label"] for p in peer_rows]
    peer_labels = [p["audit_label"] for p in peer_rows]
    kappa = cohen_kappa(primary_labels, peer_labels) if peer_rows else 1.0

    adj = []
    for p, primary, other in zip(peer_rows, primary_labels, peer_labels):
        row = by_id[p["trajectory_id"]]
        if primary == other:
            final, rule = primary, "agree"
        elif "Ambiguous-Instruction" in (primary, other):
            final, rule = "Ambiguous-Instruction", "ambiguity-wins"
            row["audit_label"], row["action"] = final, "Exclude"
            row["evidence_note"] = (f"adjudicated: expert unsure; primary={primary}, peer={other}; "
                                    f"{row['evidence_note']}")
        else:
            final, rule = primary, "evidence-wins"
        adj.append({"trajectory_id": p["trajectory_id"], "primary_label": primary, "peer_label": other,
                    "final_label": final, "rule": rule})
    return new_rows, adj, kappa


def exclusions(rows: list[dict]) -> list[dict]:
    """Task-level exclusion log: every task with at least one row whose action is 'Exclude'.
    reason = "Ambiguous-Instruction" if any of those rows is Ambiguous-Instruction else "Checker-Bug".
    Each entry: {"id": task_id, "reason": ..., "trajectories": sorted ids of the Exclude rows}. Sorted by id."""
    excluded: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        if r["action"] == "Exclude":
            excluded[r["task_id"]].append(r)
    out = []
    for tid in sorted(excluded):
        rs = excluded[tid]
        reason = ("Ambiguous-Instruction" if any(r["audit_label"] == "Ambiguous-Instruction" for r in rs)
                  else "Checker-Bug")
        out.append({"id": tid, "reason": reason, "trajectories": sorted(r["trajectory_id"] for r in rs)})
    return out


def label_stats(rows: list[dict]) -> list[dict]:
    n = len(rows)
    c = Counter(r["audit_label"] for r in rows)
    return [{"audit_label": l, "count": c[l], "share": round(c[l] / n, 4)} for l in AUDIT_LABELS]


def run_block1() -> dict:
    rules = load_yaml(CONFIG / "audit_rules.yaml")
    trajs = read_jsonl(CALIBRATION / "retail_60_trajectories.jsonl")
    tasks = load_tasks()
    rows = label_trajectories(trajs, tasks, rules)
    rows, adj, kappa = adjudicate(rows, read_csv(CALIBRATION / "peer_audit_6.csv"))
    excl = exclusions(rows)
    write_csv(REPORTS / "audit_60_trajectories.csv", rows, AUDIT_COLUMNS)
    write_csv(REPORTS / "audit_label_stats.csv", label_stats(rows), ["audit_label", "count", "share"])
    write_csv(REPORTS / "audit_adjudication.csv", adj,
              ["trajectory_id", "primary_label", "peer_label", "final_label", "rule"])
    write_json(REPORTS / "audit_exclusions.json", {"cohen_kappa_double_audit": round(kappa, 4), "exclusions": excl})
    dev = read_json_ids(SLICES / "retail_dev_task_ids.json")
    excluded = {e["id"] for e in excl}
    write_json(SLICES / "retail_dev_clean_task_ids.json",
               {"slice": "retail_dev_clean", "benchmark": "tau2-bench-retail", "derived_from": "retail_dev_task_ids.json",
                "excluded": sorted(excluded), "task_ids": [t for t in dev if t not in excluded]})
    return {"rows": rows, "kappa": kappa, "exclusions": excl}


def read_json_ids(path) -> list[str]:
    import json
    data = json.loads(path.read_text())
    return data["task_ids"] if isinstance(data, dict) else data
