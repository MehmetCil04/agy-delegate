---
name: agy-delegate
description: Delegate a well-specified, mechanically verifiable coding task (writing tests, boilerplate, mechanical refactors/migrations, docs, scaffolding) to the Antigravity CLI (agy, Gemini models) as a headless worker, then verify the result — so Claude's own quota goes to planning and review. Inside herdr the worker runs in a visible pane next to Claude. Use when the user says to give work to agy / Antigravity / "işçi", asks to delegate or offload, or when a planned subtask is large, self-contained and checkable by a command.
---

# agy-delegate: Claude plans and reviews, agy writes the code

There are three runners in `~/.claude/skills/agy-delegate/`. All take the same brief, the same `-a/-m/-t/-c/-D/-S` flags, print the same summary and use the same exit codes. Run any of them with `-h` for its full flag list.

- **`agy-acp.py`: the default for write and read-only (`-R`, `-d`) tasks.** It drives `agy acp` (Agent Client Protocol) and decides every permission request itself: allow list for commands, writes only inside `-C`, sandbox bypass always denied. Turn end, cancel and token counts come from the protocol, so there is no screen or transcript parsing. Inside herdr it opens a pane that tails `live.log` (`-q` off, `-k` keep). A write agy makes outside `-C` (or into `.git`) without asking can't be blocked, only detected: exit 13. It also returns evidence instead of claims: it **re-runs the verification command itself** in a bubblewrap sandbox (no network, `$HOME` read-only, credential dirs hidden, `.git` read-only) and that result decides the exit code; it prints the **diff itself** (`-L 200` lines by default, full `diff.patch` in the run dir); and it prints the worker's **`uncertainties`** as `?` lines.
- **`agy-herdr.py`** (fallback) runs an interactive agy TUI in a new herdr pane next to Claude. Use it only when the user wants to watch or step into agy's own UI. It has no runner verification, no printed diff, and a permission dialog stops the run (exit 11).
- **`agy-task.sh`** (fallback) runs headless `agy -p`. Use it if `agy acp` is unavailable. It has no runner verification and no printed diff either.

## 0. Setting up a new or empty project

When the user starts a project in a new or empty folder and wants this workflow, do the setup yourself. Don't ask the user to copy files.

1. **Understand the project.** Ask what it is, unless they already said. Then agree on the language and framework and a rough plan with them. An empty folder has no answers yet, so the plan comes first.
2. **Initialize git.** Run `git init -b main` and add a `.gitignore` that fits the stack. Include `.agy-runs/`, plus data, model and secret files if any.
3. **Write `CLAUDE.md`.** Copy `~/.claude/skills/agy-delegate/templates/CLAUDE.md` to the project root and fill in what is known now: the project description, the stack, and the delegation policy with the `-a` commands the stack needs. Mark unknown parts as `TODO` instead of guessing. Fill them in as the project takes shape, e.g. the test command once the test setup exists.
4. **Build a skeleton and test setup.** Create the minimal folder structure, a test runner, and one trivial passing test. Do this yourself because it's small, or delegate it if it's bigger. Without a verification command there is nothing to check agy's work against.
5. **Make the first commit**, with the user's OK. The wrapper refuses repos without a commit.
6. From then on, use the normal loop below for each work package.

## 1. Decide whether to delegate

Delegate only if **all** of these are true:
- The task is self-contained: a worker with no access to this conversation can do it from a written brief.
- Success can be checked by a command (tests, build, lint, type check) or by a short look at `--stat`.
- It is big enough to be worth it. Writing the brief and verifying costs roughly 1-3k Claude tokens, so anything you could do in a few small edits is cheaper to do yourself.

Don't delegate:
- Design decisions, or debugging with an unclear cause.
- Security-sensitive code.
- Anything that needs git operations, network access or secrets.
- Tasks whose spec you can't yet write down precisely. Plan first.

## 2. Preconditions

- Work inside a git repo that has at least one commit, with a clean tree. The wrapper refuses a dirty tree, so commit or stash first.
- Ask the user before creating a branch. Recommend `agy/<short-slug>` so the worker's output is isolated.
- Run one worker per working tree, and don't edit files yourself while it runs. For parallel workers use separate `git worktree`s.

## 3. Write the brief

Write the brief to a temp file in your scratchpad. The worker sees only the brief, not this conversation, so include everything it needs:

```markdown
# Task: <one line>

## Context
<What the project is, the relevant files and what they do, the language/framework/version, conventions to follow. Name exact paths.>

## What to do
<Concrete steps. Exact file paths to create or modify. Function signatures if relevant.>

## Do not
<Files or areas that are off-limits. No new dependencies unless stated. What to do if a bug is found, e.g. "mark the test xfail, don't fix src".>

## Acceptance criteria
- <Checkable bullet>
- <Which files may change; nothing else>

## Verification command
<One command, e.g. python3 -m pytest -q tests/test_x.py>
```

The wrapper appends a protocol to every brief, so you don't repeat it. The protocol tells the worker: no git, the allowed commands, stay in scope, run the verification command, and answer with a JSON report.

## 4. Run

```bash
# default (inside or outside herdr); add -R [-d DIFFARGS] for read-only
~/.claude/skills/agy-delegate/agy-acp.py -C <repo-dir> -a <cmd> [-a <cmd> ...] [-m <model>] [-t 8m] [-V CMD|none] [-L N] <brief.md>
# fallback, inside herdr ($HERDR_ENV set): the worker gets its own visible pane
~/.claude/skills/agy-delegate/agy-herdr.py -C <repo-dir> -a <cmd> [-a <cmd> ...] [-m <model>] [-t 8m] <brief.md>
# fallback, headless agy -p
~/.claude/skills/agy-delegate/agy-task.sh  -C <repo-dir> -a <cmd> [-a <cmd> ...] [-m <model>] [-t 8m] <brief.md>
```

### How agy-herdr.py works

1. It splits a pane off Claude's pane (`$HERDR_PANE_ID`, or `-P PANE`).
2. It starts `agy --mode accept-edits --sandbox --settings <allow rules>` in that pane. It accepts agy's "trust this folder" dialog for the `-C` directory only. That adds the directory to `trustedWorkspaces` in `~/.gemini/antigravity-cli/settings.json` for good.
3. It tells agy to read `<run_dir>/prompt.md`, which holds the brief plus the worker protocol.
4. It follows agy's own transcript to tell when the worker is done: `~/.gemini/antigravity-cli/brain/<conv>/.system_generated/logs/transcript.jsonl`.
5. It runs the same git-based change and scope checks as `agy-task.sh`.
6. It closes the pane on success. It keeps the pane open on any failure, so the user can see what happened.

Herdr-only outcomes:
- **exit 11: the worker is waiting at a permission dialog in its pane.** Its last lines are printed. Approve the command only if it is safe and needed, by choosing "1. Yes" in the pane, or ask the user. Then run `agy-herdr.py -J <run_dir>` to wait again and collect the result. Denying the command, with "No, cancel" or Esc, interrupts the worker's turn. `-J` then exits 12 with "stopped without a final report". Continue with a fix-up round (`-c`) that says the command is not available.
- **exit 12, timeout:** `-J <run_dir> -t 10m` waits longer. The pane is still running.

Measured 2026-11-27 (agy 1.5.18, gemini-3.8-flash-medium, same two tasks, single samples):
- A fresh agy session's first call is about 11k input tokens (agy's own system prompt and tools); the worker protocol adds about 400.
- Each further model call adds at least about 2.5k. Cost and wall time follow the number of steps, not the brief length.
- A follow-up with `-c` costs about a third of a fresh session (15k vs 39-49k), the same as typing it into an open agy session.
- So: send related follow-ups with `-c`, and name exact paths in the brief so the worker doesn't explore.

- **`-a`**: allow the commands the verification needs, e.g. `-a python3 -a pytest`, `-a npm -a npx -a node`, `-a cargo`, `-a go`, `-a flutter -a dart`.
  - Never add `git`, `rm`, `curl`, `wget`, `ssh`, `sudo` or `xargs`.
  - The base set (read and file-shaping tools like `ls`, `cat`, `grep`, `sed`, `mkdir`) is always included.
- **Models**:
  - Optimize for the quality of what comes back, not for Gemini token spend.
  - `gemini-4-neon-medium`: the default. Neon is the strongest family.
  - `gemini-4-neon-high` / `-xhigh`: harder tasks and reviews.
  - `gemini-4-hydrogen-medium`: routine everyday tasks.
  - Don't pick `gemini-3.8-flash-*` to save tokens.
  - Never pick a `claude-*` model. That spends the same quota this skill exists to save.
- **Timing**:
  - Tasks that fit in about 8 minutes: run in the foreground with `-t 8m` and a Bash `timeout` of 600000.
  - Longer tasks: use `run_in_background: true` with `-t 20m` and wait for the completion notification. Don't poll.
- **Sandbox**: the terminal sandbox is on by default. Sandboxed commands can write only to the working directory, temp dirs and `~/.cache`, which git does not see. They can't see the rest of home (`~/.ssh` is hidden) or host processes. agy's own file-write tool is not sandboxed. Pass `-S` only if the user explicitly asks.

## 5. Read the result

The wrapper prints a compact summary:
- `conversation_id`
- token usage
- `actual_changes`: computed from git, not from the worker's claims
- the `--stat` output
- the worker's JSON report
- warnings if what changed and what was reported don't match
- a `RESULT:` line

Exit codes:

| exit | meaning | what to do |
|---|---|---|
| 0 | worker says done, verification pass/not_run, nothing denied | verify (step 6) |
| 10 | partial / blocked / verification fail | read `blockers` and `verification_output`, then do a fix-up round or re-scope |
| 11 | a command was denied | if it is safe and needed, re-run or fix up with `-a <cmd>`; otherwise rewrite the brief |
| 12 | agy error, timeout, or no parseable report | check `stderr.log` in `run_dir`. A timeout means the task is too big: split it |
| 1 | precondition failed (dirty tree, no commits, bad args) | fix and re-run |

Full logs are in `<repo>/.agy-runs/<run-id>/`: `prompt.md`, `live.log` (readable trace), `events.jsonl` (raw stream), `result.json`, `stderr.log` and the diff files. That directory is git-excluded automatically. `agy-herdr.py` writes `prompt.md`, `settings.json`, `state.json` (for `-J`), `result.json` and, on exit 11, `dialog.txt`. agy's own transcript replaces `live.log` and `events.jsonl`.

**The user can watch live.** With `agy-herdr.py`, the worker's pane already is the live view, so there's nothing to set up. With `agy-task.sh`, give the user this command before starting a run:

```bash
~/.claude/skills/agy-delegate/agy-watch.sh <repo-dir>
```

It follows the newest run's `live.log`: every command, file edit and reply from the worker. Don't `cat` `live.log` or `events.jsonl` yourself unless debugging, because that spends the tokens this skill saves.

## 6. Verify cheaply. Don't trust the report

1. **Don't trust the worker's "pass".** `agy-acp.py` re-runs the verification command itself (`runner verification:` line; `-V` adds hidden acceptance checks the worker never saw). With the other runners, run the verification command yourself.
2. **Read the `?` lines first.** They are the worker's own assumptions and unverified spots; that is where to look in the printed diff.
3. **Check scope.** `actual_changes` must match the files the brief allowed. Any extra file is a red flag.
4. **Spot-check, don't read everything.** Read the diff only for files where correctness isn't covered by the verification command, or where a warning or the diff size looks off. For generated tests, check that they assert real behavior rather than restating the implementation. Also check that nothing is skipped or xfailed without a reason.
5. If it's good, tell the user what was done, what you verified, and the token count. Commit only if the user asks.

## 7. Fix-up rounds

Send only the delta, continuing the same conversation so the worker keeps its context:

```bash
~/.claude/skills/agy-delegate/agy-acp.py -C <repo-dir> -D -c <conversation_id> -a <cmd> - <<'EOF'
Fix-up: <exactly what is wrong, with file:line or the failing test output, and what correct looks like>.
Verification command: <same command>
EOF
```

`-D` is needed here because the tree now contains the worker's uncommitted changes. `agy-herdr.py` takes the same `-D -c <conversation_id>` flags. It resumes the conversation in a new pane and counts only the new steps' tokens.

Stop after 2 fix-up rounds. Then either do the remaining part yourself or split the task. Repeated failure usually means the brief was ambiguous. Report it to the user rather than looping.

## 8. Read-only mode: review, research, second opinion

Use `-R` when you want agy's analysis without any file changes. Read-only mode exists in `agy-acp.py` (preferred) and `agy-task.sh`, not in `agy-herdr.py`. `agy-task.sh` takes the same `-R`/`-d`/`-c` flags. It runs on a dirty tree, so only its before/after workspace fingerprint can show that the reviewer touched nothing. Typical cases:
- **A second-opinion code review** of a diff: yours, the worker's, or the user's.
- **Codebase research:** "where is X handled?", "what calls Y?", "summarize how Z works".
- **Digesting something large** (logs, long modules) when you only need conclusions.

These are worth it when reading the material yourself would cost many Claude tokens, because only the short answer comes back.

```bash
# review uncommitted changes (a dirty tree is fine in -R)
~/.claude/skills/agy-delegate/agy-acp.py -C <repo> -R -d HEAD -a python3 -t 8m - <<'EOF'
# Review: <what changed and why>
Review for correctness bugs and missing edge-case tests. Report only real issues.
EOF

# review a branch against main
... -R -d "main...feature-branch" ...

# research question, no diff
... -R - <<<"Where is the live-mode threshold applied, and can it be changed at runtime?"
```

- **`-d DIFFARGS`:** the wrapper writes `git diff DIFFARGS` to the run directory and points the worker at it, so the worker needs no git access.
- **Protection layers:** agy plan mode, explicit deny rules for `write_file` and `edit_file`, a read-only command set, the sandbox, and a workspace fingerprint taken before and after the run. If anything changed, the wrapper exits **13** and prints `git status`.
- **Output:** `answer`, `confidence`, and `findings` (each with severity, `file:line`, issue and evidence), plus `open_questions`.
- **Exit codes:** 0 answered, 11 denied command, 12 no answer, 13 workspace changed.
- **Web research works in `-R` with no extra permissions.** agy has `search_web` and `read_url_content` built in. Ask it to put each source URL in a finding (`file` = URL, `line` = 0, `severity` = info). Use this for version and license lookups, library comparisons, and reading long docs or changelogs. Verified 2026-11-20: PyQt6 and PySide6 versions and licenses were answered correctly with sources in 75 s and about 29k tokens. Spot-check one key fact before relying on it.
- **Documents** (README, user guides, reports, translations such as keeping `X.md` and `X.tr.md` in sync, slide text) are write-mode tasks. No test command can check prose, so the verification is: read the diff of a sample section yourself, or run a second `-R` pass asking agy to check the document against the code and sources.
- **Treat findings as leads, not facts.** Check each finding you plan to act on against the code before telling the user it's a bug.
- **Follow-up questions:** use `-R -c <conversation_id>` to ask in the same conversation.

## 9. Usage log

Every run is appended to `~/.local/share/agy-delegate/usage.jsonl`, across all projects. Each entry records the time, repo, mode, model, exit code, seconds, token counts and the task title.

When the user asks what delegation has cost, run `~/.claude/skills/agy-delegate/agy-usage.py`. It accepts `--days N`, `--repo NAME` and `--last N`.
- The summary shows totals by repo, model/mode, result and day.
- It also shows how many tokens went to runs that weren't ok. A high share of those means the briefs or permissions need work.
- Only token counts are logged, no money figures.

## Known behavior

Headless notes first verified 2026-11-20 on agy 1.5.13 (Linux) and re-checked 2026-12-05 on agy 1.5.16 (Windows) with `tools/check-known-behavior.py`. Run that script after every agy update; it covers the headless permission notes below (each probe is one short model call). The symlink, rtk, sandbox, herdr and ACP notes are not covered by it and were not re-checked.

- In headless mode, agy's default Auto mode approves file writes without any allow rule, and so does accept-edits inside the workspace. Read-only mode therefore relies on plan mode, explicit deny rules (which block writes in Auto and plan mode) and the fingerprint, not on the allow list. With writes denied, plan mode can't write its own plan artifact under `~/.gemini` either.
- A denied command ends the worker's turn with an empty answer. So in `-R`, grant up front everything the analysis needs, e.g. `-a python3` to run tests or probe behavior.
- If the rtk command-rewriting hook is installed, it rewrites `python3 -m pytest` to `rtk pytest`, dropping the interpreter name. The wrapper automatically allows `pytest` whenever a `python*` command is allowed. `.venv/bin/python -m pytest` is not rewritten.

- In **accept-edits** mode (what `agy-task.sh` uses), headless agy auto-denies any command without an allow rule, yet it still exits 0 with `"status": "SUCCESS"` and an empty response. The wrapper detects this through `denied_actions` and returns exit 11. In the default **Auto** mode, commands it judges safe (`hostname`, `mkdir`) run without an allow rule, so never delegate in Auto mode. In plan mode the worker writes a plan instead of running the command.
- Allow rules are command-prefix rules like `command(pytest)`. On 1.5.16 a narrower deny rule **does** override a broader allow rule (`deny: command(echo secret)` beat `allow: command(echo)`); on 1.5.13 it did not. Still keep the allow list small: safety comes from that, plus the sandbox and a clean git tree.
- A block by a deny rule does **not** appear in `denied_actions`. The tool call fails with a "deny rule" error and the worker carries on, usually explaining the block in its answer. So exit 11 only covers auto-denied commands; a write blocked by the `-R` deny rules shows up in the worker's text, and any write that got through is caught by the fingerprint.
- If installed, the rtk hook rewrites `cmd ...` to `rtk cmd ...` before permissions are checked. The wrappers accept both forms for every allowed command (harmless without rtk).
- agy resolves symlinks in its file-write permission checks. A workspace opened through a symlinked path (e.g. `~/Desktop` → `/mnt/data/...`) makes every write look out of workspace and get denied. The wrapper always `cd`s to the physical path (`pwd -P`).
- **Interactive agy and herdr (verified 2026-11-26, agy 1.5.18, herdr manifest 2026.10.05.1):**
  - herdr's agy state rules predate 1.5.x. `herdr agent explain` reports `rule: none` / `default_known_agent_idle_fallback`, and `herdr agent wait --until idle` missed a finished worker for 9 minutes. That's why `agy-herdr.py` reads agy's transcript instead.
  - Don't detect completion by matching a marker word on screen. Two separate failures happened: the marker matched inside the echoed prompt, and agy's markdown renderer turned `<<SON>>` into `<>`.
  - Interactive **Auto** mode runs any command it judges "safe" even without an allow rule (`whoami` ran). In **accept-edits** mode, allow rules from `--settings` are honoured and anything unlisted opens a dialog. Deny rules from `--settings` work in both modes.
  - Transcript lines carry `input_tokens`, `output_tokens` and `cache_read_tokens` per model step. Their sums matched the headless `usage` exactly.
- **Runner verification sandbox (`agy-acp.py`):** no network and a read-only `$HOME`, so a verification that downloads packages or writes outside the repo fails there. Then pass `-V none` and run it yourself. A fresh `/tmp` is mounted; caches like `.pytest_cache` may warn, which is harmless.
- **ACP (verified 2026-11-27, agy 1.5.18; `agy-acp.py` relies on these):**
  - `agy acp` takes `--sandbox` but not `--mode` or `--settings`. Mode and model are set per session (`session/set_mode`, `session/set_model`), and the allow list lives in the client.
  - Auto mode ran commands and wrote files outside the workspace without asking. accept-edits asks for every command and for file writes outside the workspace and temp dirs.
  - After a sandboxed command fails, agy retries it on its own with `BypassSandbox: true`. The permission request has the same title as a normal one, and approving it runs the command unsandboxed. `agy-acp.py` always denies it.
  - agy writes files itself even when the client advertises `fs` capabilities, so a client can't intercept writes it doesn't ask about.
  - A denied request still ends the turn with `end_turn`, so check `denied_actions`, not `stopReason`. `session/cancel` gives `cancelled`, and `session/resume` keeps the conversation.
- When a module default argument captures a global (`def f(kok=VERI_DIR)`), monkeypatching the global doesn't change the default. In test briefs, require explicit `kok=tmp_path` arguments.
