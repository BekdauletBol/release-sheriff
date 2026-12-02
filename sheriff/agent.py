"""Release Sheriff: an OpenMinion agent that finds the commit that broke a release and
proves the fix by replaying the requests that actually failed.

    python -m sheriff investigate work/incident/incident.json
    python -m sheriff investigate work/incident/incident.json --approve local-branches
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from typing import Literal

from pydantic import BaseModel, Field

from openminion import Agent, AgentOutputValidationError, ProviderError, subagent

from .tools import Case, build_tools, run_bisect

PROVIDERS = {
    # provider id -> (OpenMinion provider, provider_config_overrides)
    "gemini": ("openai", {"api_key_env": "GEMINI_API_KEY", "api_key": "",
                          "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
                          "model": "gemini-2.5-flash"}),
    "groq": ("groq", {"model": "openai/gpt-oss-120b"}),
    "openrouter": ("openrouter", {"model": "google/gemini-2.5-flash"}),
    "ollama": ("ollama", {"model": "qwen2.5:7b"}),
    "cortensor": ("cortensor", {}),
    "echo": ("echo", {}),  # plumbing check only: no model, no tool calls
}

EVIDENCE_TOOLS = ["incident_overview", "list_changes", "replay_bisect", "show_commit", "read_file"]
FIX_TOOLS = ["read_file", "propose_fix", "prove_fix", "prepare_revert"]
NEXT_STEP = {"proven_fix": "Review and merge the proven fix branch, then deploy.",
             "proven_revert": "Review and merge the proven revert branch, then deploy.",
             "external_cause": "Do not roll back; check the external dependency and its status page.",
             "not_proven": "Escalate to the service owner with this report."}

# Kept under ~850 characters: OpenMinion truncates longer instructions (openminion#811).
INSTRUCTIONS = """You are Release Sheriff, on call for one service. An alert fired right after a deploy.
Use the tools; never guess.
- replay_bisect replays the real failed requests on each release. Trust it.
- If it says not_caused_by_commits: report an external cause; blame, patch and revert nothing.
- If it names a first bad commit: show_commit it, read_file the changed file, then propose_fix
  one exact find/replace and prove_fix the branch. If not proven, try one corrected fix; if that
  fails, prepare_revert the commit and prove_fix that branch.
- A fix is proven only when prove_fix returned "proven": true.
End with a short factual summary: verdict, culprit and author, evidence numbers, proven branch,
next step for a human."""


class IncidentReport(BaseModel):
    verdict: Literal["proven_fix", "proven_revert", "external_cause", "not_proven"]
    culprit_commit: str = ""
    culprit_subject: str = ""
    culprit_author: str = ""
    proven_branch: str = ""
    evidence: list[str] = Field(default_factory=list)
    next_step: str = ""


REPORT_INSTRUCTIONS = """Return ONLY a JSON object, no prose, no code fence:
{"verdict": "proven_fix" | "proven_revert" | "external_cause" | "not_proven",
 "culprit_commit": "", "culprit_subject": "", "culprit_author": "", "proven_branch": "",
 "evidence": ["3 to 5 short factual bullets with numbers"], "next_step": "one sentence for the on-call human"}
Use only facts present in the tool results you are given."""

STATUS_INSTRUCTIONS = """Write exactly three short plain-text lines for non-engineers: what happened, what was
done, what happens next. No jargon, no commit hashes, no JSON, no tool calls."""


def clean(text: str | None) -> str:
    """OpenMinion 0.1.24 prefixes every AgentRunResult.text with "<default agent name>: "
    (services/brain/post_execution/postprocess_response.py), even for subagents. Strip it."""
    return re.sub(r"^\s*sheriff:\s*", "", text or "")


PSEUDO_CALL = re.compile(r"^\s*[\w.]+\(.*\)\s*$")


# argument lines of a tool call written as text: '"objective": ...' (CI run #9), 'objective="..."' (run #10)
JSON_FIELD = re.compile(r'^\s*("[A-Za-z_]+"\s*:|[A-Za-z_]+\s*=)')


def plain_lines(text: str, fallback: str) -> str:
    """Drop lines that are tool calls written as text (OpenMinion 0.1.24 subagents with tools=[]
    sometimes answer with `task_update(...)` or `exec.run(...)` lines). Nothing here can execute them."""
    kept = [ln for ln in clean(text).splitlines() if ln.strip() and not PSEUDO_CALL.match(ln)
            and not JSON_FIELD.match(ln) and not ln.strip().startswith(("task_update", "{", "}", "```"))]
    return "\n".join(kept[:3]) if kept else fallback


def ledger_report(case: Case) -> IncidentReport:
    """The verdict, culprit and proven branch as the tool ledger shows them."""
    bis = case.bisect_result() or {}
    proofs = case.proofs()
    proven = [b for b, p in proofs.items() if p.get("proven")]
    fixes = [b for b in proven if proofs[b].get("kind") == "fix"]
    rep = IncidentReport(verdict="not_proven")
    if bis.get("verdict") == "not_caused_by_commits":
        rep.verdict = "external_cause"
    elif fixes or proven:
        rep.proven_branch = (fixes or proven)[-1]
        rep.verdict = "proven_fix" if fixes else "proven_revert"
    if bis.get("verdict") == "first_bad":
        rep.culprit_commit, rep.culprit_subject, rep.culprit_author = bis["first_bad"], bis["subject"], bis["author"]
    return rep


def run_with_retry(agent, message: str, **kw):
    """Free-tier providers rate-limit bursts; wait and retry once."""
    try:
        return agent.run(message, **kw)
    except ProviderError as exc:
        if "RATE" not in str(exc.code).upper():
            raise
        print(f"rate limited ({exc.code}); retrying in 40 s", file=sys.stderr)
        time.sleep(40)
        return agent.run(message, **kw)


def write_config(path: str, provider: str, model: str | None) -> None:
    om_provider, overrides = PROVIDERS[provider]
    overrides = dict(overrides)
    if model:
        overrides["model"] = model
    agent = {"name": "sheriff", "provider": om_provider, "default_channel": "console", "system_prompt": "", "thinking": ""}
    if overrides:
        agent["provider_config_overrides"] = {"temperature": 0.1, "timeout_seconds": 90, **overrides}
    config = {"default_agent": "sheriff", "agents": {"sheriff": agent}, "enabled_channels": ["console"]}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(config, f, indent=2)


def approval_policy(mode: str, log: list[dict]):
    """OpenMinion calls this before every tool the action policy wants confirmed."""
    local_branch_tools = {"propose_fix", "prepare_revert"}

    def decide(tool_name: str, args: dict, approval_id: str) -> bool:
        if mode == "local-branches":
            ok = tool_name in local_branch_tools
        elif mode == "deny":
            ok = False
        else:  # ask the human at the terminal
            shown = {k: (v[:120] + "…" if isinstance(v, str) and len(v) > 120 else v) for k, v in args.items()}
            answer = input(f"\nApprove {tool_name} {json.dumps(shown)}? [y/N] ").strip().lower()
            ok = answer in {"y", "yes"}
        log.append({"tool": tool_name, "args": {k: str(v)[:80] for k, v in args.items()}, "approved": ok})
        print(f"  approval: {tool_name} -> {'approved' if ok else 'denied'} ({mode})", file=sys.stderr)
        return ok

    return decide


def check_against_ledger(report: IncidentReport, case: Case) -> tuple[IncidentReport, list[str]]:
    """The model's report may only claim what the tools actually showed."""
    notes = []
    proofs = case.proofs()
    bis = case.bisect_result() or {}
    if report.verdict in ("proven_fix", "proven_revert"):
        proof = proofs.get(report.proven_branch)
        kind = "fix" if report.verdict == "proven_fix" else "revert"
        if not proof or not proof.get("proven") or proof.get("kind") != kind:
            proven = [b for b, p in proofs.items() if p.get("proven")]
            if proven:
                b = proven[-1]
                notes.append(f"corrected proven branch from {report.proven_branch!r} to {b!r} (ledger)")
                report.proven_branch = b
                report.verdict = "proven_fix" if proofs[b]["kind"] == "fix" else "proven_revert"
            else:
                notes.append(f"model claimed {report.verdict} but no prove_fix call returned proven: true")
                report.verdict, report.proven_branch = "not_proven", ""
    if report.verdict == "external_cause" and bis.get("verdict") not in ("not_caused_by_commits", None):
        notes.append(f"model claimed an external cause but the bisect verdict was {bis.get('verdict')}")
        report.verdict = "not_proven"
    if bis.get("verdict") == "first_bad" and report.culprit_commit[:7] != bis["first_bad"]:
        notes.append(f"culprit set to the bisect result {bis['first_bad']} (model said {report.culprit_commit!r})")
        report.culprit_commit, report.culprit_subject, report.culprit_author = bis["first_bad"], bis["subject"], bis["author"]
    return report, notes


def _add_stats(total: dict, run) -> None:
    for k, v in dict(getattr(run, "stats", None) or {}).items():
        if isinstance(v, (int, float)):
            total[k] = total.get(k, 0) + v


def default_evidence(case: Case) -> list[str]:
    out = []
    for e in case.ledger:
        r = e["result"]
        if e["tool"] == "incident_overview" and r.get("error_signatures"):
            sig = r["error_signatures"][0]
            out.append(f"{sig['count']}x {sig['signature']} at {sig['innermost_frame']}")
        if e["tool"] == "replay_bisect":
            out.append(r.get("detail") or f"bisect: first bad commit {r.get('first_bad')} ({r.get('subject')}), "
                       f"{r.get('releases_started')} releases started")
        if e["tool"] == "prove_fix" and "failed_fixed" in r:
            out.append(f"{e['args']['branch']}: failed fixed {r['failed_fixed']}, healthy unchanged {r['healthy_unchanged']}")
    return out


def to_markdown(report: IncidentReport, case: Case, notes: list[str], approvals: list[dict], status_update: str,
                stats: dict, seconds: float) -> str:
    icon = {"proven_fix": "✅", "proven_revert": "✅", "external_cause": "🌐", "not_proven": "❌"}[report.verdict]
    lines = [f"## {icon} Release Sheriff — {case.incident['service']}: `{report.verdict}`", "",
             f"> {case.incident['alert']}", ""]
    if report.culprit_commit:
        lines.append(f"**Culprit:** `{report.culprit_commit}` {report.culprit_subject} ({report.culprit_author})  ")
    if report.proven_branch:
        p = case.proofs()[report.proven_branch]
        lines.append(f"**Proven branch:** `{report.proven_branch}` — failed requests fixed {p['failed_fixed']}, "
                     f"healthy unchanged {p['healthy_unchanged']}  ")
    lines += [f"**Next step:** {report.next_step}", "", "**Evidence**", ""] + [f"- {e}" for e in report.evidence]
    bis = case.bisect_result()
    if bis and bis.get("probes"):
        lines += ["", "| release replayed | failed requests reproduced |", "|---|---|"]
        first = bis.get("first_bad")
        lines += [f"| `{p['commit']}` {p['subject']}{' ← first bad' if p['commit'] == first else ''} | {p['reproduced']}/{p['of']} |"
                  for p in bis["probes"]]
    proofs = case.proofs()
    if proofs:
        lines += ["", "| candidate branch | kind | failed fixed | healthy unchanged | proven |", "|---|---|---|---|---|"]
        lines += [f"| `{b}` | {p.get('kind')} | {p.get('failed_fixed', '-')} | {p.get('healthy_unchanged', '-')} | {'✅' if p.get('proven') else '❌'} |"
                  for b, p in proofs.items()]
    if approvals:
        lines += ["", "**Operator approvals**", ""] + [f"- `{a['tool']}` {a['args']}: {'approved' if a['approved'] else 'denied'}" for a in approvals]
    if notes:
        lines += ["", "**Checked against the tool ledger**", ""] + [f"- {n}" for n in notes]
    if status_update:
        lines += ["", "**Status update for stakeholders** (subagent)", "", status_update]
    calls = [e["tool"] for e in case.ledger]
    lines += ["", f"<sub>{len(calls)} tool calls: {' → '.join(calls)} · {seconds:.0f} s · LLM stats: {json.dumps(stats)}</sub>", ""]
    return "\n".join(lines)


def investigate(incident_path: str, config_path: str, approve: str, session_id: str | None, out: str | None) -> int:
    case = Case.load(incident_path)
    approvals: list[dict] = []
    t0 = time.time()
    session = session_id or f"sheriff:{case.incident['service']}"
    alert = f"ALERT for {case.incident['service']}: {case.incident['alert']}."
    stats: dict = {}

    def phase(tools: list[str], message: str):
        """One investigation phase. forced_tools limits the turn to this phase's tools."""
        with Agent(name="release-sheriff", config_path=config_path, instructions=INSTRUCTIONS,
                   tools=build_tools(case), forced_tools=tools, session_id=session) as agent:
            run = run_with_retry(agent, message, approval_callback=approval_policy(approve, approvals),
                                 timeout_seconds=600)
        _add_stats(stats, run)
        return clean(run.text)

    try:
        # Phase 1: evidence, with only the read-only evidence tools exposed.
        transcript = phase(EVIDENCE_TOOLS, f"{alert} Call incident_overview, list_changes and replay_bisect. If the "
                                           "bisect finds a first bad commit, call show_commit on it and read_file on the "
                                           "file it changed. Then summarize the evidence.")
        if case.bisect_result() is None:
            # Observed with small models: the first turn of a session often answers OpenMinion's task-context
            # protocol instead of calling tools. The second turn (task now set) calls them.
            print("phase 1 ended without replay_bisect; asking again", file=sys.stderr)
            transcript = phase(EVIDENCE_TOOLS, f"{alert} Use the tools now: incident_overview, list_changes, "
                                               "replay_bisect, then show_commit and read_file if a commit is blamed.")
        if case.bisect_result() is None:
            transcript = phase(["replay_bisect"], f"{alert} Call replay_bisect now and report its verdict.")
        if case.bisect_result() is None:
            # forced_tools limits which tools the model may pick; it does not make it pick one (eval #7).
            # The bisect is deterministic, so Sheriff runs it and says so in the report.
            print("the model never called replay_bisect; running it directly", file=sys.stderr)
            run_bisect(case, {"run_by": "sheriff"})
            transcript += "\n\nreplay_bisect (run by Sheriff): " + json.dumps(case.bisect_result())
        bis = case.bisect_result() or {}
        # Phase 2: fix, only when the bisect blamed a commit, with only the fix tools exposed.
        if bis.get("verdict") == "first_bad":
            transcript += "\n\n" + phase(FIX_TOOLS, (
                f"{alert} The replay bisect blamed commit {bis['first_bad']} ({bis['subject']}). Evidence so far:\n"
                f"{transcript[:3000]}\n\nWrite a minimal forward fix with propose_fix (exact find/replace in the "
                "deployed file), then prove_fix the branch it returns. If it is not proven, try one corrected fix; if "
                f"that fails too, prepare_revert {bis['first_bad']} and prove_fix that branch. Then summarize."))
            if not case.proofs():
                # Same failure mode as phase 1: a turn that ends without calling a tool (CI run #10).
                print("fix phase ended without prove_fix; asking again", file=sys.stderr)
                transcript += "\n\n" + phase(FIX_TOOLS, (
                    f"{alert} Use the tools now: propose_fix a minimal edit for {bis['first_bad']} or "
                    f"prepare_revert {bis['first_bad']}, then prove_fix the branch it returns."))
        print("\n--- investigator ---\n" + transcript, file=sys.stderr)

        truth = ledger_report(case)
        with Agent(name="release-sheriff", config_path=config_path, session_id=session, tools=[]) as parent:
            reporter = subagent(parent, name="report-writer", output_type=IncidentReport, tools=[], timeout_seconds=180,
                                instructions=REPORT_INSTRUCTIONS)
            try:
                drafted = run_with_retry(reporter, f"Investigation summary:\n{transcript}\n\nTool results:\n"
                                         + json.dumps(case.ledger, ensure_ascii=False)[:12000]).output
                report, notes = check_against_ledger(drafted, case)
            except AgentOutputValidationError as exc:
                print(f"report-writer returned invalid JSON: {clean(exc.raw_text)[:300]}", file=sys.stderr)
                report, notes = truth.model_copy(), ["report-writer reply was not valid JSON; report built from the tool ledger"]
            if (report.verdict, report.proven_branch) != (truth.verdict, truth.proven_branch):
                notes.append(f"report-writer said {report.verdict!r}/{report.proven_branch!r}; ledger says "
                             f"{truth.verdict!r}/{truth.proven_branch!r} (ledger wins)")
                report.verdict, report.proven_branch = truth.verdict, truth.proven_branch
            report.culprit_commit, report.culprit_subject, report.culprit_author = (
                truth.culprit_commit, truth.culprit_subject, truth.culprit_author)
            if any(e["tool"] == "replay_bisect" and e["args"].get("run_by") == "sheriff" for e in case.ledger):
                notes.append("the model did not call replay_bisect after three requests; Sheriff ran it directly")
            if not report.evidence:
                report.evidence = default_evidence(case)
            if not report.next_step:
                report.next_step = NEXT_STEP[report.verdict]
            writer = subagent(parent, name="status-writer", tools=[], timeout_seconds=120, instructions=STATUS_INSTRUCTIONS)
            plain = (f"Service {case.incident['service']}: {case.incident['alert']}. "
                     f"Outcome: {report.verdict.replace('_', ' ')}. Next: {report.next_step}")
            status = plain_lines(run_with_retry(writer, plain).text, plain)
    except ProviderError as exc:
        print(f"provider failed: {exc.code}: {exc.message}", file=sys.stderr)
        return 3
    md = to_markdown(report, case, notes, approvals, status, stats, time.time() - t0)
    print(md)
    if out:
        os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
        with open(out, "w") as f:
            f.write(md)
        with open(os.path.splitext(out)[0] + ".json", "w") as f:
            json.dump({"report": report.model_dump(), "notes": notes, "approvals": approvals, "stats": stats,
                       "ledger": case.ledger, "seconds": round(time.time() - t0, 1)}, f, indent=1, ensure_ascii=False)
    return 0 if report.verdict != "not_proven" else 1


def main() -> int:
    p = argparse.ArgumentParser(prog="sheriff", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    inv = sub.add_parser("investigate", help="investigate one incident")
    inv.add_argument("incident", help="incident.json written by demo/build_demo.py (or your own)")
    inv.add_argument("--provider", default=os.environ.get("SHERIFF_PROVIDER", "gemini"), choices=sorted(PROVIDERS))
    inv.add_argument("--model", default=os.environ.get("SHERIFF_MODEL"))
    inv.add_argument("--approve", default="ask", choices=["ask", "local-branches", "deny"],
                     help="ask: prompt at the terminal; local-branches: auto-approve only creating local fix/revert branches")
    inv.add_argument("--session", help="OpenMinion session id (default: sheriff:<service>)")
    inv.add_argument("--out", help="write the Markdown report here (and a .json with the tool ledger)")
    args = p.parse_args()
    home = os.environ.setdefault("OPENMINION_HOME", os.path.abspath(".sheriff"))
    os.environ.setdefault("OPENMINION_DATA_ROOT", os.path.join(home, ".openminion"))
    config = os.path.join(home, "agents.json")
    write_config(config, args.provider, args.model)
    return investigate(args.incident, config, args.approve, args.session, args.out)
