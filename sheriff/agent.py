"""Release Sheriff: an OpenMinion agent that finds the commit that broke a release and
proves the fix by replaying the requests that actually failed.

    python -m sheriff investigate work/incident/incident.json
    python -m sheriff investigate work/incident/incident.json --approve local-branches
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Literal

from pydantic import BaseModel, Field

from openminion import Agent, AgentOutputValidationError, ProviderError, subagent

from .tools import Case, build_tools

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

INSTRUCTIONS = """You are Release Sheriff, the on-call engineer for one service.
An alert fired right after a deploy. Find out whether a commit in that deploy caused it,
and get a fix that is PROVEN by replay. Work in this order:

1. incident_overview, then list_changes.
2. replay_bisect. It replays the real failed requests on every release; trust it over guesses.
   - verdict "not_caused_by_commits": the failures happen before these commits too. Do not
     blame, revert or patch anything. Report an external cause and stop.
   - verdict "first_bad": show_commit on that commit and read_file on the file it changed.
3. Prefer a minimal forward fix: propose_fix with an exact find/replace on the deployed file,
   then prove_fix on the branch it returns. If it is not proven, read the evidence and try
   ONE corrected propose_fix. If that still fails, prepare_revert the first bad commit and
   prove_fix that branch.
4. Never call a fix proven unless prove_fix returned "proven": true for that branch.

Finish with a short incident summary: the verdict, the culprit commit and author (if any),
the evidence (bisect table, error signature, replay counts), the proven branch, and what a
human should do next. Be concise and factual."""


class IncidentReport(BaseModel):
    verdict: Literal["proven_fix", "proven_revert", "external_cause", "not_proven"]
    culprit_commit: str = ""
    culprit_subject: str = ""
    culprit_author: str = ""
    proven_branch: str = ""
    evidence: list[str] = Field(default_factory=list)
    next_step: str = ""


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
    try:
        with Agent(name="release-sheriff", config_path=config_path, instructions=INSTRUCTIONS,
                   tools=build_tools(case), session_id=session) as agent:
            run = agent.run(f"ALERT for {case.incident['service']}: {case.incident['alert']}. Investigate.",
                            approval_callback=approval_policy(approve, approvals), timeout_seconds=900)
            print("\n--- investigator ---\n" + (run.text or ""), file=sys.stderr)
            reporter = subagent(agent, name="report-writer", output_type=IncidentReport, tools=[], timeout_seconds=180,
                                instructions="Turn the investigation below into the IncidentReport JSON. Use only facts it states.")
            try:
                report = reporter.run(f"Investigation:\n{run.text}\n\nTool results (ground truth):\n"
                                      + json.dumps(case.ledger, ensure_ascii=False)[:12000]).output
            except AgentOutputValidationError as exc:
                print(f"report-writer returned invalid JSON: {exc.raw_text[:300]}", file=sys.stderr)
                report = IncidentReport(verdict="not_proven", next_step="Read the investigator transcript.")
            report, notes = check_against_ledger(report, case)
            writer = subagent(agent, name="status-writer", tools=[], timeout_seconds=120,
                              instructions="Write a 3-line status update for non-engineers. No jargon, no commit hashes.")
            status = writer.run(report.model_dump_json()).text
            stats = dict(getattr(run, "stats", None) or {})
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
            json.dump({"report": report.model_dump(), "notes": notes, "approvals": approvals,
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
