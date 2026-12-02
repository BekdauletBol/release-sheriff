"""OpenMinion tools for one incident.

Read-only tools are declared `min_scope="READ_ONLY", idempotent=True`, so the
default OpenMinion action policy runs them without a prompt. The two tools that
write (a fix branch or a revert branch in the service's repository) are plain
`@tool`s, so OpenMinion asks the operator's approval callback before each call.

Every result is also written to `Case.ledger`. The final report is checked
against the ledger, never against the model's own words.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from collections import Counter
from dataclasses import dataclass, field

from openminion import tool

from . import replay

BOT = {"GIT_AUTHOR_NAME": "Release Sheriff", "GIT_AUTHOR_EMAIL": "sheriff@localhost",
       "GIT_COMMITTER_NAME": "Release Sheriff", "GIT_COMMITTER_EMAIL": "sheriff@localhost"}


@dataclass
class Case:
    incident: dict
    ledger: list[dict] = field(default_factory=list)
    branches: dict[str, str] = field(default_factory=dict)  # branch -> "fix" | "revert"

    @classmethod
    def load(cls, path: str) -> "Case":
        with open(path) as f:
            return cls(json.load(f))

    @property
    def repo(self) -> str:
        return self.incident["repo"]

    def record(self, tool_name: str, args: dict, result: dict) -> str:
        self.ledger.append({"tool": tool_name, "args": args, "result": result})
        return json.dumps(result, ensure_ascii=False)

    def failed(self) -> list[dict]:
        return replay.load_requests(self.incident["failed_requests"])

    def healthy(self) -> list[dict]:
        return replay.load_requests(self.incident["healthy_requests"])

    def proofs(self) -> dict[str, dict]:
        """branch -> latest prove_fix result."""
        return {e["args"]["branch"]: e["result"] for e in self.ledger if e["tool"] == "prove_fix"}

    def bisect_result(self) -> dict | None:
        found = [e["result"] for e in self.ledger if e["tool"] == "replay_bisect"]
        return found[-1] if found else None


def _error_signatures(log_path: str, top: int = 3) -> list[dict]:
    """Group the error log into exception signatures with the innermost frame."""
    with open(log_path) as f:
        lines = f.read().splitlines()
    sigs, i = Counter(), 0
    frames: dict[str, str] = {}
    while i < len(lines):
        m = re.match(r"ERROR (\S+ \S+): (\w+): (.*)", lines[i])
        if not m:
            i += 1
            continue
        where, exc = m.group(1), f"{m.group(2)}: {m.group(3)}"
        j, frame = i + 1, ""
        while j < len(lines) and not lines[j].startswith("ERROR "):
            fm = re.match(r'\s+File "([^"]+)", line (\d+), in (\S+)', lines[j])
            if fm and "<genexpr>" not in fm.group(3):
                code = lines[j + 1].strip() if j + 1 < len(lines) else ""
                frame = f"{os.path.basename(fm.group(1))}:{fm.group(2)} in {fm.group(3)}: {code}"
            j += 1
        key = f"{where} -> {exc}"
        sigs[key] += 1
        frames[key] = frame
        i = j
    return [{"signature": k, "count": c, "innermost_frame": frames[k]} for k, c in sigs.most_common(top)]


def run_bisect(case: Case, args: dict | None = None) -> str:
    """The replay bisect itself; the tool and the no-tool-call fallback both record it in the ledger."""
    inc = case.incident
    result = replay.bisect(case.repo, inc["previous"], inc["deployed"], case.failed(), inc["start"], inc["health"])
    result.pop("first_bad_full", None)
    return case.record("replay_bisect", args or {}, result)


def build_tools(case: Case) -> list:
    inc = case.incident

    @tool(min_scope="READ_ONLY", idempotent=True)
    def incident_overview() -> str:
        """Summarize the alert: which endpoints failed, with which status, and the top error
        signatures from the service's error log (exception, innermost stack frame, code line)."""
        failed = case.failed()
        by_endpoint = Counter(f"{r.get('method', 'GET')} {r['path']}" for r in failed)
        result = {
            "service": inc["service"], "alert": inc["alert"],
            "deployed_release": inc["deployed"], "previous_release": inc["previous"],
            "failed_requests": len(failed), "healthy_requests": len(case.healthy()),
            "failed_by_endpoint": dict(by_endpoint),
            "error_signatures": _error_signatures(inc["error_log"]),
            "example_failed_request": failed[0] if failed else None,
        }
        return case.record("incident_overview", {}, result)

    @tool(min_scope="READ_ONLY", idempotent=True)
    def list_changes() -> str:
        """List every commit shipped between the previous and the deployed release, oldest
        first, with author and changed files."""
        out = replay.git(case.repo, "log", "--reverse", "--format=%h|%an|%s", "--name-only",
                         f"{inc['previous']}..{inc['deployed']}")
        commits, cur = [], None
        for line in out.splitlines():
            if "|" in line and line.count("|") >= 2:
                sha, author, subject = line.split("|", 2)
                cur = {"commit": sha, "author": author, "subject": subject, "files": []}
                commits.append(cur)
            elif line.strip() and cur:
                cur["files"].append(line.strip())
        return case.record("list_changes", {}, {"range": f"{inc['previous']}..{inc['deployed']}", "commits": commits})

    @tool(min_scope="READ_ONLY", idempotent=True)
    def show_commit(commit: str) -> str:
        """Show one commit's message and diff (truncated to 4000 characters)."""
        if not re.fullmatch(r"[0-9a-fA-F]{4,40}|v[\w.]+", commit):
            return case.record("show_commit", {"commit": commit}, {"error": "expected a commit hash or a tag"})
        diff = replay.git(case.repo, "show", "--format=%h %s (%an)%n", commit)
        return case.record("show_commit", {"commit": commit}, {"diff": diff[:4000]})

    @tool(min_scope="READ_ONLY", idempotent=True)
    def read_file(path: str) -> str:
        """Read a file from the deployed release (truncated to 6000 characters)."""
        if ".." in path or path.startswith("/"):
            return case.record("read_file", {"path": path}, {"error": "path must be relative to the repository"})
        try:
            text = replay.git(case.repo, "show", f"{inc['deployed']}:{path}")
        except subprocess.CalledProcessError:
            return case.record("read_file", {"path": path}, {"error": "no such file in the deployed release"})
        return case.record("read_file", {"path": path}, {"path": path, "content": text[:6000]})

    @tool(min_scope="READ_ONLY", idempotent=True)
    def replay_bisect() -> str:
        """Replay the requests that failed in production against the previous release and the
        commits shipped since, each started in its own sandbox, and return the first commit
        where they start failing. If they already fail on the previous release, the cause is
        not in these commits."""
        return run_bisect(case)

    def _branch_from_deployed(branch: str, change) -> str:
        path = tempfile.mkdtemp(prefix="sheriff-branch-")
        replay.git(case.repo, "worktree", "add", "-q", "-B", branch, path, inc["deployed"])
        try:
            change(path)
            return replay.git(path, "rev-parse", "--short", "HEAD")
        finally:
            subprocess.run(["git", "-C", case.repo, "worktree", "remove", "--force", path], capture_output=True)

    @tool
    def propose_fix(title: str, file: str, find: str, replace: str) -> str:
        """Create a local branch from the deployed release with one exact edit: `find` must
        appear exactly once in `file` and is replaced by `replace`. Needs the operator's
        approval. Prove it with prove_fix before recommending it."""
        args = {"title": title, "file": file}
        if ".." in file or file.startswith("/"):
            return case.record("propose_fix", args, {"error": "file must be relative to the repository"})
        branch = f"sheriff/fix-{len([b for b, k in case.branches.items() if k == 'fix']) + 1}"

        def change(wt):
            target = os.path.join(wt, file)
            with open(target) as f:
                text = f.read()
            count = text.count(find)
            if count != 1:
                raise ValueError(f"`find` occurs {count} times in {file}; it must occur exactly once")
            with open(target, "w") as f:
                f.write(text.replace(find, replace))
            subprocess.run(["git", "-C", wt, "commit", "-q", "-am", f"fix: {title}"], check=True,
                           env=dict(os.environ, **BOT), capture_output=True)

        try:
            head = _branch_from_deployed(branch, change)
        except (ValueError, OSError, subprocess.CalledProcessError) as exc:
            return case.record("propose_fix", args, {"error": str(exc)})
        case.branches[branch] = "fix"
        return case.record("propose_fix", args, {"branch": branch, "commit": head})

    @tool
    def prepare_revert(commit: str) -> str:
        """Create a local branch from the deployed release that reverts one commit. Needs the
        operator's approval. Prove it with prove_fix before recommending it."""
        args = {"commit": commit}
        if not re.fullmatch(r"[0-9a-fA-F]{4,40}", commit):
            return case.record("prepare_revert", args, {"error": "expected a commit hash"})
        branch = f"sheriff/revert-{commit[:7]}"

        def change(wt):
            subprocess.run(["git", "-C", wt, "revert", "--no-edit", commit], check=True,
                           env=dict(os.environ, **BOT), capture_output=True, text=True)

        try:
            head = _branch_from_deployed(branch, change)
        except subprocess.CalledProcessError as exc:
            return case.record("prepare_revert", args, {"error": f"revert failed: {(exc.stderr or '')[-300:]}"})
        case.branches[branch] = "revert"
        return case.record("prepare_revert", args, {"branch": branch, "commit": head})

    @tool(min_scope="READ_ONLY", idempotent=True)
    def prove_fix(branch: str) -> str:
        """Prove a candidate branch: start it in a sandbox and replay every request that failed
        in production plus a sample of healthy ones. Proven only if every failed request now
        answers exactly like the previous release and every healthy request is unchanged."""
        if branch not in case.branches:
            return case.record("prove_fix", {"branch": branch},
                               {"proven": False, "error": "unknown branch; create it with propose_fix or prepare_revert"})
        result = replay.verify(case.repo, inc["previous"], branch, case.failed(), case.healthy(), inc["start"], inc["health"])
        result["kind"] = case.branches[branch]
        return case.record("prove_fix", {"branch": branch}, result)

    return [incident_overview, list_changes, show_commit, read_file, replay_bisect,
            propose_fix, prepare_revert, prove_fix]
