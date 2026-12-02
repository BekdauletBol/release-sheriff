# Release Sheriff

**An OpenMinion agent for the worst minute of a deploy.** An alert fires right after a release that shipped several commits. Release Sheriff finds the commit that broke it and writes a fix or a revert. It **proves** that fix by replaying the requests that actually failed in production. If the failures started before the deploy, it says so and changes nothing.

Built for Cortensor Hackathon #5 with the [OpenMinion](https://github.com/openminion/openminion) 0.1 Python SDK.

## What it does

```
alert ─► incident_overview ─► list_changes ─► replay_bisect ─┬─ "not caused by commits" ─► report external cause, touch nothing
                                                             └─ first bad commit ─► show_commit / read_file
                                                                   ─► propose_fix   (operator approval) ─► prove_fix
                                                                   └► prepare_revert (operator approval) ─► prove_fix
                                                                   ─► report-writer subagent (typed IncidentReport)
                                                                   ─► checked against the tool ledger ─► status-writer subagent
```

- **Replay bisect.** Each release in `previous..deployed` starts in its own git worktree on a free port. The recorded failed requests are replayed against it. Binary search finds the first commit where they fail. If they already fail on the previous release, the cause is outside the code change (an outage, data or config).
- **Proof, not opinion.** A candidate branch is *proven* only if every failed request now answers exactly like the previous release (same status and body), and every request from a healthy sample keeps its answer.
- **Human in the loop.** The two tools that write to the repository (`propose_fix`, `prepare_revert`) are plain `@tool`s, so OpenMinion's action policy asks the operator before each call. The CLI asks at the terminal. CI pre-approves only local branches. Read-only tools are declared `min_scope="READ_ONLY", idempotent=True` and run without a prompt.
- **The model can't overclaim.** Every tool result goes to a ledger. If the model calls a fix "proven" that `prove_fix` did not prove, or names a culprit that the bisect did not find, the report is corrected and the correction is shown.

## Quick start

```bash
pip install -r requirements.txt
python demo/build_demo.py work/train            # a release train: 3 commits, one bad
export GEMINI_API_KEY=...                       # or --provider groq / openrouter / ollama / cortensor
python -m sheriff investigate work/train/incident/incident.json
```

`build_demo.py` creates a small shop API in a real git repo (`v1.0`, then three commits tagged `v1.1`). It deploys `v1.1` and sends sample traffic. It records only the requests that really failed (`failed.jsonl`), a healthy sample (`healthy.jsonl`) and the server's error log. With `--outage`, the payment provider is down and no commit is to blame.

To use it on your own service, write an `incident.json` like the demo's: `repo`, `previous`, `deployed`, `start` (a command with `{port}`), `health`, plus the paths to the failed requests, the healthy requests and the error log.

## OpenMinion SDK workflow

The agent runs in **two phases on one OpenMinion session** (`session_id="sheriff:<service>"`), then hands off to two subagents:

1. **Evidence phase** – `Agent(tools=…, forced_tools=EVIDENCE_TOOLS)`: `incident_overview`, `list_changes`, `replay_bisect`, `show_commit`, `read_file`. If the phase ends without a bisect, it runs once more on the same session, and then, if still needed, with `forced_tools=["replay_bisect"]`.
2. **Fix phase** – only when the bisect blames a commit – `forced_tools=FIX_TOOLS`: `read_file`, `propose_fix`, `prove_fix`, `prepare_revert`.
3. **report-writer** – `subagent(..., output_type=IncidentReport)` drafts the typed report. The verdict, culprit and proven branch are then taken from the **tool ledger**, not from the model.
4. **status-writer** – `subagent(..., tools=[])` writes three lines for non-engineers.

## Building blocks tested

| Building block | What we used | Worked? |
|---|---|---|
| `@tool` + `min_scope="READ_ONLY", idempotent=True` | 6 read-only tools | ✅ ran without prompts |
| plain `@tool` (write) + `approval_callback` | `propose_fix`, `prepare_revert` | ✅ every call reached the callback; CI policy approves only local branches, `--approve deny` blocks them |
| `config_path` + per-agent `provider_config_overrides` | Gemini through the OpenAI-compatible adapter | ✅ |
| `forced_tools` | phase boundaries | ✅ made phase 1 reliable; ⚠️ see findings: it restricts the entry decision, later steps can still use other allowed tools |
| sessions (`session_id`) | both phases and the subagents share one session | ✅ |
| `subagent(output_type=…)` | typed `IncidentReport` | ⚠️ works only when the instructions spell out the JSON; the schema is not sent to the model |
| `subagent(tools=[])` | status update | ⚠️ sometimes answers with tool calls written as text |
| `ProviderError` | rate limits on the free tier | ✅ clear `RATE_LIMITED` code; we retry once after 40 s |
| turn `stats` | LLM calls, tool calls, tokens in every report | ✅ |

## Live results

All runs are public GitHub Actions jobs using a real model: Gemini `gemini-flash-lite-latest` through OpenMinion's OpenAI-compatible adapter, on the free tier. `scripts/eval.py` repeats both incidents and records every outcome.

| Run | What | Result |
|---|---|---|
| [#4](https://github.com/BekdauletBol/release-sheriff/actions/runs/46749343126) | both incidents once | release train: **proven fix** (31/31 failed requests fixed, 29/29 healthy unchanged); outage: **external cause**, nothing touched |
| [#5](https://github.com/BekdauletBol/release-sheriff/actions/runs/46750449279) | eval, 3 × 2 incidents | verdict right **6/6** (3 proven fixes, 3 external causes). The strict check passed 5/6: in one run the report-writer reworded the culprit's commit subject. Since then the culprit always comes from the bisect ledger. |
| [#6](https://github.com/BekdauletBol/release-sheriff/actions/runs/46752519116) | eval after that change | 2/2 completed runs correct (in one, the agent made two fix attempts before the proof passed). The other 4 hit the free-tier daily quota (HTTP 429) and are not counted. |
| [#7](https://github.com/BekdauletBol/release-sheriff/actions/runs/46849811249) | eval, quota reset | **5/6**, none lost to rate limits. 3/3 proven fixes, 2/3 external causes. One outage run ended `not_proven`: in 8 LLM calls over three asks, including one with `forced_tools=["replay_bisect"]`, the model never called a tool. |
| [#8](https://github.com/BekdauletBol/release-sheriff/actions/runs/46853258319) | eval after the fallback below | **6/6**, median 27 s. In 1 of 6 runs the model again made no tool call, so Sheriff ran the bisect itself and the report says so. In 2 outage runs the report-writer said `not_proven`, and the ledger corrected it to `external_cause`. |

Median time per incident: 27–76 s across evals, including the sandboxes started for the bisect and the proofs.

**No-tool-call fallback.** The bisect is deterministic, so the model is not needed to run it. If the model has not called `replay_bisect` after three asks, Sheriff runs it directly, records it in the ledger as `run_by: sheriff`, and adds a line to the report. The fix phase still belongs to the model, and every fix still has to pass `prove_fix`. If the fix phase ends without a `prove_fix` call (live run #10: the model claimed a fix it never made, and the ledger reported `not_proven`), Sheriff asks once more. Live run [#11](https://github.com/BekdauletBol/release-sheriff/actions/runs/46857198343) after these changes: proven fix (31/31, 29/29) and external cause.

## What we learned (feedback for OpenMinion)

Every item comes from a real run of this project. Where an issue already existed, we link it instead of filing a duplicate.

1. **Profile `name` must equal its key: new bug, filed as [openminion#922](https://github.com/openminion/openminion/issues/922).** With `{"agents": {"main": {"name": "Release Bot"}}}` the config loads, but the first `Agent.run()` fails with `Unknown agent profile 'Release Bot'`. The cause: `services/runtime/ingress/requests.py` passes `agent_profile.name` where the profile key is expected. **Fix with a regression test: [openminion#923](https://github.com/openminion/openminion/pull/923).**
2. **`AgentRunResult.text` starts with `"<default profile name>: "`**, for subagents too (`subagent(name="child-agent")` → `"main: …"`). Related to [#567](https://github.com/openminion/openminion/issues/567). We strip it in `clean()`.
3. **`output_type` is a parser, not a contract.** The schema never reaches the model ([#853](https://github.com/openminion/openminion/issues/853)). Our first report-writer replies were prose. Spelling out the JSON in `instructions` fixed it, and the verdict comes from the ledger anyway.
4. **The first turn of a fresh session often makes no tool calls.** With flash-lite, phase 1 often ended with 0 tool calls, both with and without `forced_tools`: the model answered OpenMinion's task-context protocol ("no task conditions to update") instead. A second turn on the same session reliably called the tools, so the agent retries the evidence phase once. Related: [#909](https://github.com/openminion/openminion/issues/909).
5. **A subagent with `tools=[]` sometimes writes tool calls as text**, e.g. `task_update(expected_revision=0, …)` and once `exec.run(command="git checkout production && git merge … && git push")`. Nothing ran, because no tools were exposed. We drop such lines from the status update.
6. **`forced_tools` restricts the entry decision only, and does not force a call.** After a retry with `forced_tools=["replay_bisect"]`, the same turn went on to call `show_commit` and `read_file`. In eval #7 a turn with `forced_tools=["replay_bisect"]` made no tool call at all. That is why the bisect has a deterministic fallback.
7. **Long instructions are truncated** ([#811](https://github.com/openminion/openminion/issues/811)), so ours are kept at about 720 characters.
8. **What worked well:** the read/write classification and `approval_callback` were exactly right. Read-only tools never prompted, and every write did. `ProviderError` codes made rate limits easy to handle. Turn `stats` showed the cost of each incident.

## Tests

`pytest -q` runs 9 tests that need no model. They cover:

- the bisect finding the bad commit;
- the fallback bisect being recorded as run by Sheriff;
- an outage not being blamed on a commit;
- a revert and a forward fix being proven;
- a wrong fix being rejected;
- an ambiguous edit being refused;
- the ledger correcting an overclaiming report;
- tool calls written as text being dropped from the status update.

## CI

`.github/workflows/sheriff.yml` runs the tests and then a **live, model-backed run of both demo incidents**. It uses the `GEMINI_API_KEY` repository secret and writes both reports to the job summary. A commit message containing `[eval]` runs `scripts/eval.py` (3 × 2 incidents) instead.

## Credits

The replay proof is adapted from [shoko_prove.py](https://github.com/BekdauletBol/shoko) (same author). Built with OpenMinion (Apache-2.0). Written with Claude as an AI coding assistant. MIT license.
