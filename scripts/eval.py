"""Repeat both demo incidents N times with a real model and record every outcome.

    python scripts/eval.py --reps 3 --out eval/results.json
"""
import argparse
import json
import os
import statistics
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCENARIOS = {
    # name: (build flags, accepted verdicts, expected culprit subject)
    "release_train": ([], {"proven_fix", "proven_revert"}, "perf: index product prices by id"),
    "provider_outage": (["--outage"], {"external_cause"}, ""),
}


def run_one(name, rep, work):
    flags, ok_verdicts, culprit = SCENARIOS[name]
    wd = os.path.join(work, f"{name}-{rep}")
    subprocess.run([sys.executable, os.path.join(ROOT, "demo", "build_demo.py"), wd, *flags], check=True, capture_output=True)
    out = os.path.join(work, "reports", f"{name}-{rep}.md")
    t0 = time.time()
    proc = subprocess.run([sys.executable, "-m", "sheriff", "investigate", os.path.join(wd, "incident", "incident.json"),
                           "--approve", "local-branches", "--session", f"eval-{name}-{rep}", "--out", out],
                          cwd=ROOT, capture_output=True, text=True)
    row = {"scenario": name, "rep": rep, "seconds": round(time.time() - t0, 1), "exit": proc.returncode,
           "rate_limited": "RATE_LIMITED" in proc.stderr or " 429" in proc.stderr}
    js = os.path.splitext(out)[0] + ".json"
    if os.path.exists(js):
        data = json.load(open(js))
        rep_ = data["report"]
        row.update(verdict=rep_["verdict"], culprit=rep_["culprit_subject"], branch=rep_["proven_branch"],
                   tools=[e["tool"] for e in data["ledger"]], llm_calls=data.get("stats", {}).get("llm_calls"),
                   notes=data["notes"])
        row["correct"] = rep_["verdict"] in ok_verdicts and (not culprit or rep_["culprit_subject"] == culprit)
    else:
        row.update(verdict="error", correct=False, error=proc.stderr[-400:])
    print(json.dumps(row), flush=True)
    return row


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--reps", type=int, default=3)
    p.add_argument("--pause", type=float, default=30, help="seconds between runs (free-tier rate limits)")
    p.add_argument("--out", default="eval/results.json")
    p.add_argument("--work", default="work/eval")
    a = p.parse_args()
    rows = []
    for rep in range(a.reps):
        for name in SCENARIOS:
            if rows:
                time.sleep(a.pause)
            rows.append(run_one(name, rep, a.work))
    summary = {"model": os.environ.get("SHERIFF_MODEL", ""), "provider": os.environ.get("SHERIFF_PROVIDER", "gemini"),
               "run_at": time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime()), "correct": sum(r["correct"] for r in rows),
               "rate_limited": sum(r["rate_limited"] and not r["correct"] for r in rows),
               "total": len(rows), "median_seconds": statistics.median(r["seconds"] for r in rows), "runs": rows}
    os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
    json.dump(summary, open(a.out, "w"), indent=1)
    lines = [f"### Eval: {summary['correct']}/{summary['total']} correct ({summary['provider']} {summary['model']}, "
             f"median {summary['median_seconds']} s; {summary['rate_limited']} failed on provider rate limits)", "", "| scenario | rep | verdict | correct | s | tools |", "|---|---|---|---|---|---|"]
    lines += [f"| {r['scenario']} | {r['rep']} | {r['verdict']} | {'✅' if r['correct'] else '❌'} | {r['seconds']} | "
              f"{' → '.join(r.get('tools', []))} |" for r in rows]
    print("\n".join(lines))
    summ = os.environ.get("GITHUB_STEP_SUMMARY")
    if summ:
        open(summ, "a").write("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
