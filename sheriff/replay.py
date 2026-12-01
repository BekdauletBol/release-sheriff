"""Replay proof: start a git revision in its own worktree and replay recorded requests.

Adapted from shoko_prove.py (https://github.com/BekdauletBol/shoko, same author).
Standard library only. Each release runs on a free port in a temporary worktree;
the caller's checkout is never touched.
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

VOLATILE = {"trace_id", "request_id", "timestamp"}


def git(repo: str, *args: str) -> str:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=True).stdout.strip()


def load_requests(path: str) -> list[dict]:
    with open(path) as f:
        return [json.loads(line) for line in f if line.strip()]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _strip(data, volatile=VOLATILE):
    if isinstance(data, dict):
        return {k: _strip(v, volatile) for k, v in data.items() if k not in volatile}
    if isinstance(data, list):
        return [_strip(x, volatile) for x in data]
    return data


def _send(port: int, req: dict, timeout: float) -> tuple[int, object]:
    url = f"http://127.0.0.1:{port}{req['path']}"
    if req.get("query"):
        url += "?" + urllib.parse.urlencode(req["query"])
    data = json.dumps(req["body"]).encode() if "body" in req else None
    r = urllib.request.Request(url, data=data, method=req.get("method", "GET"), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read()
    except OSError as exc:
        return 599, type(exc).__name__
    try:
        return status, _strip(json.loads(raw))
    except ValueError:
        return status, raw.decode(errors="replace")[:200]


@dataclass
class Replay:
    rev: str
    sha: str
    error: str | None = None
    results: list[tuple[int, object]] = field(default_factory=list)

    def failed(self) -> list[int]:
        return [i for i, (status, _) in enumerate(self.results) if status >= 500]


def run_release(repo: str, rev: str, requests: list[dict], start: str, health: str = "/health",
                boot_timeout: float = 20, timeout: float = 5) -> Replay:
    """Check out `rev` in a temporary worktree, start it, replay `requests`, stop it."""
    sha = git(repo, "rev-parse", rev)
    path = tempfile.mkdtemp(prefix=f"sheriff-{sha[:7]}-")
    git(repo, "worktree", "add", "-q", "--detach", path, sha)
    port = _free_port()
    proc = subprocess.Popen(shlex.split(start.format(port=port)), cwd=path, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, text=True, env=dict(os.environ, PORT=str(port)))
    rep = Replay(rev=rev, sha=sha)
    try:
        deadline = time.time() + boot_timeout
        while True:
            if proc.poll() is not None:
                rep.error = "exited during startup: " + (proc.stderr.read() or "")[-600:]
                return rep
            try:
                if _send(port, {"method": "GET", "path": health}, 1)[0] < 500:
                    break
            except OSError:
                pass
            if time.time() > deadline:
                rep.error = f"not healthy after {boot_timeout:.0f}s"
                return rep
            time.sleep(0.2)
        rep.results = [_send(port, r, timeout) for r in requests]
        return rep
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        subprocess.run(["git", "-C", repo, "worktree", "remove", "--force", path], capture_output=True)
        shutil.rmtree(path, ignore_errors=True)


def bisect(repo: str, good: str, bad: str, requests: list[dict], start: str, health: str = "/health") -> dict:
    """Find the first commit in good..bad where the recorded requests start failing.

    Returns {"verdict": "first_bad" | "not_caused_by_commits" | "does_not_reproduce" | "error", ...}
    with every probed release and how many failed requests it reproduced.
    """
    commits = git(repo, "rev-list", "--reverse", f"{good}..{bad}").split()
    if not commits:
        return {"verdict": "error", "detail": f"no commits between {good} and {bad}"}
    n = len(requests)
    base = run_release(repo, good, requests, start, health)
    if base.error:
        return {"verdict": "error", "detail": f"{good} does not start: {base.error}"}
    probes = [{"commit": base.sha[:7], "subject": git(repo, "show", "-s", "--format=%s", base.sha),
               "reproduced": len(base.failed()), "of": n}]
    if len(base.failed()) > n / 2:
        return {"verdict": "not_caused_by_commits", "probes": probes,
                "detail": f"{len(base.failed())}/{n} requests already fail on {good}, before any of these commits: "
                          "the cause is outside this code change (an external dependency, data or config)."}
    need = max(2, -(-n // 4))

    def is_bad(i: int) -> bool:
        rep = run_release(repo, commits[i], requests, start, health)
        k = n if rep.error else len(rep.failed())
        probes.append({"commit": rep.sha[:7], "subject": git(repo, "show", "-s", "--format=%s", rep.sha),
                       "reproduced": k, "of": n, **({"error": rep.error[:200]} if rep.error else {})})
        return k >= need

    lo, hi = 0, len(commits) - 1
    if not is_bad(hi):
        return {"verdict": "does_not_reproduce", "probes": probes,
                "detail": f"the requests do not fail on {bad} when replayed in isolation"}
    while lo < hi:
        mid = (lo + hi) // 2
        if is_bad(mid):
            hi = mid
        else:
            lo = mid + 1
    first = commits[lo]
    return {"verdict": "first_bad", "first_bad": first[:7],
            "first_bad_full": first,
            "subject": git(repo, "show", "-s", "--format=%s", first),
            "author": git(repo, "show", "-s", "--format=%an", first),
            "commits_in_release": len(commits), "releases_started": len(probes), "probes": probes}


def verify(repo: str, good: str, candidate: str, failed: list[dict], healthy: list[dict], start: str,
           health: str = "/health") -> dict:
    """A candidate is proven when every failed request now answers exactly like the last good
    release and every healthy request keeps its answer."""
    reqs = failed + healthy
    base = run_release(repo, good, reqs, start, health)
    if base.error:
        return {"proven": False, "detail": f"{good} does not start: {base.error}"}
    cand = run_release(repo, candidate, reqs, start, health)
    if cand.error:
        return {"proven": False, "candidate": cand.sha[:7], "detail": f"candidate does not start: {cand.error}"}
    rows, fixed, kept = [], 0, 0
    for i, req in enumerate(reqs):
        same = base.results[i] == cand.results[i]
        if i < len(failed):
            fixed += same
        else:
            kept += same
        if not same or i < 5:
            rows.append({"request": f"{req.get('method', 'GET')} {req['path']}", "kind": "failed" if i < len(failed) else "healthy",
                         "good": base.results[i][0], "candidate": cand.results[i][0], "match": same})
    proven = fixed == len(failed) and kept == len(healthy) and len(failed) > 0
    return {"proven": proven, "candidate": cand.sha[:7], "good": base.sha[:7],
            "failed_fixed": f"{fixed}/{len(failed)}", "healthy_unchanged": f"{kept}/{len(healthy)}",
            "rows": rows[:12]}
