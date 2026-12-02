# Lessons from our other agents, checked on Wisp (2026-12-02)

The agent kit's ledger (`~/active/tools/agent-kit/knowledge/lessons-applied.md`) collects every harness lesson
learned in our agents (agent kit, WorkMate, my-agent, OpenSand, Fledge, polyagent). Each one that applies to Wisp's
four-tool CLI was **probed through the real `wisp --print`** against the scripted local model
(`tests/baseline/_model.py`) before anything was changed. Tests: `tests/baseline/test_kit_lessons.py`.

| Lesson (source) | Probe on Wisp before | Now | Guarded by |
|---|---|---|---|
| Write tools must not change `.git` in any case, or files other programs run later (kit, polyagent 009) | `.GIT/config`, `.git/HEAD`, `.envrc`, `.vscode`, `.claude`, `.wisp`, `.agent`, `.husky` all written | refused (`pathsec.is_harness_write_target`) | K1 |
| Repo config must not run host code when the harness calls git (my-version) | planted `core.fsmonitor` ran | harness git gets fsmonitor off, hooks off, pager cat (`wisp/git_safety.py`) | K2 |
| The agent's shell is non-interactive (kit) | no PAGER / GIT_TERMINAL_PROMPT set | PAGER, GIT_PAGER=cat, GIT_TERMINAL_PROMPT=0, GIT_EDITOR=true | K2 |
| Output cut at the token limit is not complete (commonplace, my-version) | `ok: true` for a cut reply; the check was unreachable | recoverable error naming the limit | K5 |
| Secrets do not reach disk (WorkMate) | key in `.agent/logs` (also a file name), `wisp.db` messages, audit log | scrubbed structurally before writing | K6 |
| `write_file` does not replace a file never read (my-version) | unread `calc.py` clobbered | **owed**: tried in `_execute_tool`; it ran after the approval prompt and broke the converge loop's whole-file attempts. Needs the check before approval and a refusal status the prompt does not call final | — |
| Shell env carries no secrets (kit, my-version) | already stripped | unchanged | existing tests |
| Empty model reply is not "done" (wisp O-10) | already an error after 3 attempts | unchanged | existing tests |
| `.env` and secret-looking output redacted for the model | already redacted | JSON-escape bug fixed | `tests/gates/test_secrets.py` |
| FIFO / special file does not freeze the harness (kit round 6) | refused, "Not a file" | unchanged | — |
| A change after the last check is unverified (kit) | harness note added | unchanged | existing tests |
| Tool-call ids unique when the provider sends none (fledge L19) | unique ids generated | unchanged | — |
| Central cap on tool results (kit) | read_file and bash output capped | unchanged | — |
| Repeat guard counts successes too (my-version) | R5 nudges once; 12 identical `ls` still ran (bounded by the iteration budget) | **owed** | — |

Not applicable to the four-tool CLI today: engine/ACP lessons (WorkMate engines, kept processes), browser layer,
memory promotion (Wisp's memory layer is in the `wisp-memory` worktree), eval champions.
