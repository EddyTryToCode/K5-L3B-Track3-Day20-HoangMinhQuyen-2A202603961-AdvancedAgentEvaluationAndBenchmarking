"""Block 2 — Replicate & OFAT gap attribution.

Run 0 (Local) team harness / local sim / team model
Run 1         REF harness  / local sim / team model     Δ_Harness   = Run1 - Run0
Run 2         ref harness  / REF sim   / team model     Δ_Simulator = Run2 - Run1
Run 3 (Ref)   ref harness  / ref sim   / REF model      Δ_Model     = Run3 - Run2

All four runs MUST use the same task-id file, the same n_trials and finish without hitting the budget cap,
otherwise the attribution is not causal. Scores are computed on integer PASS COUNTS (final attempt of every
(task, trial)), so that Δs add up EXACTLY to the gap — never on rounded floats.
"""
from __future__ import annotations

import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

from eval_runner import run as run_eval  # noqa: E402

from .common import REPORTS, RUNS, SLICES, read_jsonl, write_csv  # noqa: E402

FACTORS = ("harness", "simulator", "model")
DELTA_NAMES = {"harness": "Δ_Harness", "simulator": "Δ_Simulator", "model": "Δ_Model"}
OFAT_COLUMNS = ["run", "harness", "simulator", "model", "changed_factor", "task_set_sha256", "trials", "passes",
                "pass_1", "delta_passes", "delta_pass_1", "attribution"]


def build_ofat_plan(local: dict | None = None, ref: dict | None = None) -> list[dict]:
    """Return the 4 run configs. Each item: {"run": str, "harness", "simulator", "model", "changed_factor"}.
    Run names: "Run 0 (Local)", "Run 1", "Run 2", "Run 3 (Ref)". ``changed_factor`` is None for Run 0, then the
    factor switched from local to ref, in FACTORS order."""
    local = local or {"harness": "team", "simulator": "local", "model": "team"}
    ref = ref or {"harness": "ref", "simulator": "ref", "model": "ref"}
    plan = [{"run": "Run 0 (Local)", **{f: local[f] for f in FACTORS}, "changed_factor": None}]
    current = {f: local[f] for f in FACTORS}
    for i, factor in enumerate(FACTORS, start=1):
        current = {**current, factor: ref[factor]}
        name = f"Run {i} (Ref)" if i == len(FACTORS) else f"Run {i}"
        plan.append({"run": name, **current, "changed_factor": factor})
    return plan


def validate_ofat_plan(plan: list[dict]) -> list[str]:
    """Return problems (empty == valid OFAT). A valid plan:
      * has len(FACTORS) + 1 runs and Run 0 has changed_factor None;
      * between run i-1 and run i EXACTLY one of FACTORS differs, and it equals plan[i]["changed_factor"];
      * every factor is changed exactly once (so the last run differs from Run 0 in every factor)."""
    problems: list[str] = []
    if len(plan) != len(FACTORS) + 1:
        problems.append(f"plan has {len(plan)} runs, expected {len(FACTORS) + 1}")
    if not plan:
        return problems
    if plan[0].get("changed_factor") is not None:
        problems.append(f"{plan[0].get('run')}: Run 0 must have changed_factor None")
    for prev, cur in zip(plan, plan[1:]):
        diff = [f for f in FACTORS if prev.get(f) != cur.get(f)]
        if len(diff) != 1:
            problems.append(f"{cur.get('run')}: {len(diff)} factors changed vs {prev.get('run')} {diff} "
                            f"(confounded: exactly one must change)")
        elif diff[0] != cur.get("changed_factor"):
            problems.append(f"{cur.get('run')}: factor '{diff[0]}' changed but changed_factor says "
                            f"{cur.get('changed_factor')!r}")
    changed = [p.get("changed_factor") for p in plan[1:]]
    for f in FACTORS:
        if changed.count(f) != 1:
            problems.append(f"factor '{f}' is changed {changed.count(f)} times (must be exactly once)")
    if len(plan) > 1:
        same = [f for f in FACTORS if plan[-1].get(f) == plan[0].get(f)]
        if same:
            problems.append(f"last run still equals Run 0 on {same}: the plan does not reach the reference config")
    return problems


def final_attempts(records: list[dict]) -> dict[tuple[str, int], dict]:
    """{(task_id, trial): record of the LAST attempt (highest attempt index)} — earlier attempts are retries."""
    out: dict[tuple[str, int], dict] = {}
    for r in records:
        key = (r["task_id"], r["trial"])
        if key not in out or r["attempt"] > out[key]["attempt"]:
            out[key] = r
    return out


def score(records: list[dict]) -> tuple[int, int]:
    """(passes, trials) over final attempts; a trial whose final attempt is 'error' counts as a failure."""
    fin = final_attempts(records)
    return sum(r["status"] == "pass" for r in fin.values()), len(fin)


def run_ofat(task_ids_file: Path, n_trials: int, budget_per_run: float, out_root: Path,
             plan: list[dict] | None = None) -> list[dict]:
    """Execute the plan with eval_runner.run (benchmark tau2-bench-retail) — one sub-directory per run named
    ``run{i}_h-<harness>_s-<sim>_m-<model>`` — and return
    [{**plan_item, "summary": summary_dict, "records": records}, ...].

    Raise ValueError if the plan is invalid, if any run stopped early (budget), or if the runs do not cover the
    IDENTICAL set of (task_id, trial) pairs (compare the sets from the logs, not only the summaries)."""
    plan = plan or build_ofat_plan()
    problems = validate_ofat_plan(plan)
    if problems:
        raise ValueError("invalid OFAT plan: " + "; ".join(problems))
    results = []
    for i, p in enumerate(plan):
        out_dir = Path(out_root) / f"run{i}_h-{p['harness']}_s-{p['simulator']}_m-{p['model']}"
        summary = run_eval("tau2-bench-retail", task_ids_file, n_trials, budget_per_run, out_dir,
                           harness=p["harness"], simulator=p["simulator"], model=p["model"])
        if summary["stopped_early"]:
            raise ValueError(f"{p['run']} hit the budget cap ({summary['spent_usd']} USD): attribution not causal")
        records = read_jsonl(out_dir / "results.jsonl")
        results.append({**p, "summary": summary, "records": records})
    pairs = [set(final_attempts(r["records"])) for r in results]
    for r, s in zip(results[1:], pairs[1:]):
        if s != pairs[0]:
            raise ValueError(f"{r['run']} does not cover the same (task_id, trial) pairs as Run 0 "
                             f"({len(s ^ pairs[0])} pairs differ)")
    shas = {r["summary"]["task_set_sha256"] for r in results}
    if len(shas) != 1:
        raise ValueError(f"OFAT runs used different task sets: {sorted(shas)}")
    return results


def attribution_table(results: list[dict], reference: dict) -> list[dict]:
    """Rows (keys = OFAT_COLUMNS) for the 4 runs, then 3 summary rows whose ``run`` is
    "Gap (Run 3 - Run 0)", "Reference (GV)" and "Replication residual (Ref - Run 3)".

    Per run: trials, passes, pass_1 = passes / trials (round 4); for Run i>0 delta_passes = passes_i - passes_{i-1},
    delta_pass_1 = delta_passes / trials (round 4) and attribution = DELTA_NAMES[changed_factor]; Run 0 leaves the
    delta columns empty. The Gap row carries delta_passes = passes_3 - passes_0 (+ delta_pass_1).
    The Reference row carries reference["passes"], reference["trials"], reference["pass_1"].
    The residual row carries delta_passes = reference passes - passes_3 (+ delta_pass_1).
    Raise AssertionError if sum(run deltas) != gap (integers!) or if the trials/task_set differ from the reference.
    """
    rows: list[dict] = []
    prev_passes = None
    for r in results:
        passes, trials = score(r["records"])
        sha = r["summary"]["task_set_sha256"]
        assert trials == reference["trials"], f"{r['run']}: {trials} trials != reference {reference['trials']}"
        assert sha == reference["task_set_sha256"], f"{r['run']}: task set {sha[:12]} differs from the reference"
        row = {"run": r["run"], "harness": r["harness"], "simulator": r["simulator"], "model": r["model"],
               "changed_factor": r["changed_factor"], "task_set_sha256": sha, "trials": trials, "passes": passes,
               "pass_1": round(passes / trials, 4)}
        if prev_passes is not None:
            d = passes - prev_passes
            row.update({"delta_passes": d, "delta_pass_1": round(d / trials, 4),
                        "attribution": DELTA_NAMES[r["changed_factor"]]})
        rows.append(row)
        prev_passes = passes
    trials = rows[0]["trials"]
    gap = rows[-1]["passes"] - rows[0]["passes"]
    assert sum(r["delta_passes"] for r in rows[1:]) == gap, "OFAT deltas do not add up to the gap"
    residual = reference["passes"] - rows[-1]["passes"]
    rows.append({"run": "Gap (Run 3 - Run 0)", "trials": trials, "delta_passes": gap,
                 "delta_pass_1": round(gap / trials, 4)})
    rows.append({"run": "Reference (GV)", "harness": reference.get("config", {}).get("harness", ""),
                 "simulator": reference.get("config", {}).get("simulator", ""),
                 "model": reference.get("config", {}).get("model", ""),
                 "task_set_sha256": reference["task_set_sha256"], "trials": reference["trials"],
                 "passes": reference["passes"], "pass_1": reference["pass_1"]})
    rows.append({"run": "Replication residual (Ref - Run 3)", "trials": trials, "delta_passes": residual,
                 "delta_pass_1": round(residual / trials, 4)})
    return rows


def plot_waterfall(rows: list[dict], path: Path) -> None:
    """Waterfall: Run 0 total bar, one floating bar per Δ (blue = gain, red = loss), Run 3 total bar,
    dashed line at the reference score. Values are pass^1 in [0, 1]."""
    runs = [r for r in rows if r["run"].startswith("Run")]
    ref = next(r for r in rows if r["run"] == "Reference (GV)")
    ink, ink2, grid, gain, loss, total = "#191919", "#666666", "#e6e6e6", "#257de0", "#ec4647", "#8a8a8a"
    labels, bottoms, heights, colors, texts = [], [], [], [], []
    labels.append("Run 0\n(Local)")
    bottoms.append(0)
    heights.append(runs[0]["pass_1"])
    colors.append(total)
    texts.append(f"{runs[0]['pass_1']:.2f}")
    level = runs[0]["passes"]
    trials = runs[0]["trials"]
    for r in runs[1:]:
        d = r["delta_passes"]
        start = level / trials
        level += d
        labels.append(r["attribution"].replace("Δ_", "Δ "))
        bottoms.append(min(start, level / trials))
        heights.append(abs(d) / trials)
        colors.append(gain if d >= 0 else loss)
        texts.append(f"{d / trials:+.2f}")
    labels.append("Run 3\n(Ref)")
    bottoms.append(0)
    heights.append(runs[-1]["pass_1"])
    colors.append(total)
    texts.append(f"{runs[-1]['pass_1']:.2f}")

    fig, ax = plt.subplots(figsize=(7.5, 4.2), dpi=150)
    x = range(len(labels))
    ax.bar(x, heights, bottom=bottoms, color=colors, width=0.55, edgecolor="white", linewidth=2)
    for i, (b, h, t) in enumerate(zip(bottoms, heights, texts)):
        ax.text(i, b + h + 0.015, t, ha="center", va="bottom", fontsize=9, color=ink)
    lv = runs[0]["pass_1"]
    for i, r in enumerate(runs[1:], start=1):
        ax.plot([i - 1 + 0.275, i - 0.275], [lv, lv], color=ink2, linewidth=0.8)
        lv = r["pass_1"]
    ax.plot([len(runs) - 1 + 0.275, len(runs) - 0.275], [lv, lv], color=ink2, linewidth=0.8)
    ax.axhline(ref["pass_1"], color=ink2, linestyle="--", linewidth=1)
    ax.text(-0.4, ref["pass_1"] + 0.012, f"GV reference {ref['pass_1']:.2f}", ha="left", va="bottom",
            fontsize=8, color=ink2)
    ax.set_xticks(list(x), labels, fontsize=9, color=ink)
    ax.set_ylim(0, 1.08)
    ax.set_ylabel("pass^1 (same task ids, final attempts)", fontsize=9, color=ink2)
    ax.set_title("OFAT gap attribution — tau2-bench-lite retail", fontsize=11, color=ink, loc="left")
    ax.yaxis.grid(True, color=grid, linewidth=0.8)
    ax.set_axisbelow(True)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color(grid)
    from matplotlib.patches import Patch
    handles = [Patch(color=total, label="absolute score"), Patch(color=gain, label="gain (Δ > 0)")]
    if any(r["delta_passes"] < 0 for r in runs[1:]):
        handles.append(Patch(color=loss, label="loss (Δ < 0)"))
    ax.legend(handles=handles, frameon=False, fontsize=8, loc="upper center", bbox_to_anchor=(0.5, -0.14),
              ncol=len(handles))
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path)
    plt.close(fig)


def commentary(rows: list[dict]) -> str:
    """One technical paragraph (English or Vietnamese) that MUST state:
      * Run 0 and Run 3 pass^1 and the total gap in percentage points;
      * every Δ with its sign and its share of the gap (in %);
      * the LARGEST layer (by |Δ|) and that fixing it is priority #1;
      * the replication residual vs the GV reference.
    The grader checks that the largest layer's name (Harness / Simulator / Model) appears in the sentence that
    contains "priority #1"."""
    runs = [r for r in rows if r["run"].startswith("Run")]
    gap_row = next(r for r in rows if r["run"].startswith("Gap"))
    ref = next(r for r in rows if r["run"] == "Reference (GV)")
    res = next(r for r in rows if r["run"].startswith("Replication residual"))
    trials, gap = runs[0]["trials"], gap_row["delta_passes"]

    def pp(passes: int) -> str:
        return f"{100 * passes / trials:+.1f} pp"

    def share(d: int) -> str:
        return f"{100 * d / gap:.1f}% of the gap" if gap else "n/a (zero gap)"

    deltas = [(r["attribution"], r["changed_factor"], r["delta_passes"]) for r in runs[1:]]
    parts = [f"{name} = {d:+d} passes ({pp(d)}, {share(d)})" for name, _, d in deltas]
    top_name, top_factor, top_d = max(deltas, key=lambda x: abs(x[2]))
    layer = top_factor.capitalize()
    r = res["delta_passes"]
    if r == 0:
        verdict = "so Run 3 reproduces the published reference exactly and the replication is validated"
    elif abs(r) <= 0.05 * trials:
        verdict = "small enough to be sampling noise, so the replication is accepted"
    else:
        verdict = "too large to be noise: the replication setup must be fixed before the deltas are trusted"
    return (
        f"On the same {trials} (task, trial) pairs (task_set {runs[0]['task_set_sha256'][:12]}), Run 0 (Local) scores "
        f"pass^1 = {runs[0]['pass_1']:.4f} ({runs[0]['passes']}/{trials}) and Run 3 (Ref) scores pass^1 = "
        f"{runs[-1]['pass_1']:.4f} ({runs[-1]['passes']}/{trials}), a total gap of {gap:+d} passes "
        f"({pp(gap)}). Switching one factor at a time in the order harness, simulator, model attributes it as "
        f"{'; '.join(parts)}, and these integer deltas add up exactly to the gap. "
        f"The {layer} layer is the largest ({top_name} = {top_d:+d} passes, {pp(top_d)}, {share(top_d)}), so "
        f"closing the {layer} gap is priority #1 for the next sprint. "
        f"The replication residual against the GV reference ({ref['passes']}/{ref['trials']}, pass^1 = "
        f"{float(ref['pass_1']):.4f}) is {res['delta_passes']:+d} passes ({pp(res['delta_passes'])}), {verdict}. "
        f"Note that OFAT deltas are path-dependent: an interaction between two layers is credited to the factor "
        f"switched later, so the ranking is valid for the harness -> simulator -> model order used here."
    )


def run_block2(n_trials: int = 2, budget_per_run: float = 15.0) -> dict:
    task_file = SLICES / "retail_dev_task_ids.json"
    reference = json.loads((SLICES / "reference_score.json").read_text())
    results = run_ofat(task_file, n_trials, budget_per_run, RUNS / "ofat")
    rows = attribution_table(results, reference)
    write_csv(REPORTS / "ofat_attribution.csv", rows, OFAT_COLUMNS)
    plot_waterfall(rows, REPORTS / "waterfall_gap.png")
    text = commentary(rows)
    (REPORTS / "ofat_commentary.md").write_text(text + "\n", encoding="utf-8")
    return {"rows": rows, "commentary": text}
