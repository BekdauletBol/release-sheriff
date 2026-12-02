"""Tests that need no model: the replay proof, the tools and the ledger check."""
import json
import os
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from sheriff.agent import IncidentReport, check_against_ledger  # noqa: E402
from sheriff.tools import Case, build_tools  # noqa: E402


def build(tmp_path, *flags):
    work = tmp_path / "work"
    subprocess.run([sys.executable, os.path.join(ROOT, "demo", "build_demo.py"), str(work), *flags],
                   check=True, capture_output=True)
    return Case.load(str(work / "incident" / "incident.json"))


def tools_by_name(case):
    return {getattr(t, "__name__", None) or t.name: t for t in build_tools(case)}


def call(tool, **kw):
    fn = getattr(tool, "__wrapped__", tool)
    return json.loads(fn(**kw))


@pytest.fixture
def train(tmp_path):
    return build(tmp_path)


def test_bisect_finds_the_bad_commit(train):
    t = tools_by_name(train)
    res = call(t["replay_bisect"])
    assert res["verdict"] == "first_bad"
    assert res["subject"] == "perf: index product prices by id"
    assert res["releases_started"] <= 4


def test_fallback_bisect_is_recorded_as_run_by_sheriff(train):
    from sheriff.tools import run_bisect

    res = json.loads(run_bisect(train, {"run_by": "sheriff"}))
    assert res["verdict"] == "first_bad"
    assert train.ledger[-1]["args"] == {"run_by": "sheriff"}
    assert train.bisect_result()["subject"] == "perf: index product prices by id"


def test_status_update_drops_tool_calls_written_as_text():
    from sheriff.agent import plain_lines

    text = '"expected_revision": 0,\n"objective": "Merge sheriff/fix-2",\n"objective_kind": "verbatim",'
    assert plain_lines(text, "fallback") == "fallback"
    assert plain_lines("Checkout is failing.\ntask_update(x=1)", "fb") == "Checkout is failing."
    assert plain_lines('action="start",\nexpected_revision=0,\nNote: fixed.', "fb") == "Note: fixed."


def test_outage_is_not_blamed_on_a_commit(tmp_path):
    case = build(tmp_path, "--outage")
    res = call(tools_by_name(case)["replay_bisect"])
    assert res["verdict"] == "not_caused_by_commits"


def test_revert_is_proven_and_a_wrong_fix_is_not(train):
    t = tools_by_name(train)
    first = call(t["replay_bisect"])["first_bad"]
    rev = call(t["prepare_revert"], commit=first)
    assert call(t["prove_fix"], branch=rev["branch"])["proven"] is True
    bad = call(t["propose_fix"], title="noop", file="app.py", find="# hot items first", replace="# all items")
    assert call(t["prove_fix"], branch=bad["branch"])["proven"] is False


def test_forward_fix_is_proven(train):
    t = tools_by_name(train)
    fix = call(t["propose_fix"], title="index every product", file="app.py",
               find="for p in PRODUCTS[:20]}", replace="for p in PRODUCTS}")
    res = call(t["prove_fix"], branch=fix["branch"])
    assert res["proven"] is True, res


def test_unknown_branch_and_ambiguous_edit_are_refused(train):
    t = tools_by_name(train)
    assert call(t["prove_fix"], branch="main")["proven"] is False
    assert "error" in call(t["propose_fix"], title="x", file="app.py", find="def ", replace="def  ")


def test_ledger_overrides_unproven_claims(train):
    t = tools_by_name(train)
    call(t["replay_bisect"])
    fix = call(t["propose_fix"], title="noop", file="app.py", find="# hot items first", replace="# all")
    call(t["prove_fix"], branch=fix["branch"])
    claimed = IncidentReport(verdict="proven_fix", proven_branch=fix["branch"], culprit_commit="deadbee")
    report, notes = check_against_ledger(claimed, train)
    assert report.verdict == "not_proven"
    assert report.culprit_subject == "perf: index product prices by id"
    assert len(notes) == 2


def test_error_log_signature_points_at_the_line(train):
    res = call(tools_by_name(train)["incident_overview"])
    sig = res["error_signatures"][0]
    assert "TypeError" in sig["signature"] and "app.py" in sig["innermost_frame"]
