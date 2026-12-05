# agy-delegate

A [Claude Code](https://claude.com/claude-code) skill that hands well-specified coding tasks to the
**Antigravity CLI (`agy`, Gemini models)** as an unattended worker, and gives the results back to Claude
as **evidence, not claims**. Claude plans, writes the brief and reviews the result. agy writes the code.

```
 you ──► Claude ──brief──► agy-acp.py ──ACP (JSON-RPC/stdio)──► agy acp --sandbox
           ▲                  │  answers every permission request itself
           │                  │  re-runs the verification command in bubblewrap
           └── summary ◄──────┘  diff + worker's uncertainties + exit code
```

Good fits: writing tests, boilerplate, mechanical refactors and migrations, docs, scaffolding. In
general, anything a worker can do from a written brief and that a command can check.
Design decisions, unclear debugging and security-sensitive code stay with Claude.

## What Claude gets back

`agy-acp.py` prints a compact summary that ends with one `RESULT:` line, and exits with a fixed code:

```
actual_changes: tests/test_textutil.py, textutil.py
worker: status=done, claims verification=pass
summary: Added slugify(s) to textutil.py and 4 test cases ...
? Used ASCII [^a-z0-9]+ rather than Unicode str.isalnum()        <- worker's own uncertainties
diff vs 692cddbf53 (42 lines):                                    <- the actual diff, not a description
...
runner verification: FAIL (exit 1) `python3 -m pytest -q && ...`  <- re-run by the runner, not the worker
WARN worker claimed pass, but the runner's re-run FAILED
RESULT: worker status=done, verification=fail (re-run by runner in sandbox)
```

| exit | meaning |
|---|---|
| 0 | done, and the runner's re-run of the verification command passed (or there is none), nothing denied |
| 10 | worker reported partial/blocked, or the verification failed |
| 11 | the runner denied at least one permission request (`DENIED:` lines) |
| 12 | agy error, timeout, or no parseable report |
| 13 | a file was written where it must not be: outside the working directory, into `.git`, or anything in read-only mode |
| 1 | usage or precondition error |

## Safety model

agy runs with `agy acp --sandbox` in `accept-edits` mode (`plan` for read-only reviews). It never runs in
`auto` mode, because auto runs commands and writes files outside the workspace without asking. The runner
answers every ACP permission request using its own policy:

- **Sandbox bypass is always denied.** After a sandboxed command fails, agy retries it with
  `BypassSandbox: true`, under the same title as a normal request.
- **Shell commands:** every command in a `|` / `&&` / `;` chain must be on the allow list (a read-only
  base set plus `-a CMD`). `$(...)`, backticks and subshells are denied. `git`, `rm`, `curl` and the like
  are never on the list.
- **File writes:** writes agy asks about are allowed only inside the working directory, never into
  `.git`, and never in read-only mode. Reads outside the working directory are denied, except under `/usr`.
- **Verification re-run:** runs in bubblewrap with no network, its own PID namespace, `/` and `$HOME`
  read-only, credential dirs and files hidden (`~/.ssh`, `~/.config`, `~/.gemini`, `~/.netrc`, ...), and
  only the working directory writable, with its `.git` read-only so a test can't plant a git hook.

**Known limit:** agy doesn't ask before writing inside the workspace or temp dirs, and its file-write tool
is not covered by agy's own sandbox. A client can't block such writes, only detect them from tool-call
events. A write outside the working directory or into `.git` gives exit 13. Writes to `/tmp` or `~/.cache`
that agy makes without asking can't be detected by git.

## Requirements

- Claude Code
- Antigravity CLI (`agy`). Tested with 1.5.18.
- `git`, `python3` (3.8+), `bash`
- `bwrap` (bubblewrap), for the sandboxed verification re-run. This is **Linux only**. Without it the
  runner falls back to the worker's claim and prints a `WARN` line.
- Optional: [herdr](https://herdr.dev), a terminal workspace manager. Inside herdr the runner opens a
  side pane that shows the worker's live log.

## Install

```bash
git clone <this-repo-url> ~/.claude/skills/agy-delegate
```

Claude Code picks the skill up in the next session. Check that agy works on its own first
(`agy --version`, signed in).

## Usage

Ask Claude in plain language, for example "give the tests for this module to agy" or "have agy review
this diff". The skill tells Claude how to write the brief, which runner to call, and how to verify.

You can also call the runner yourself:

```bash
# write task: the brief is a markdown file with a "## Verification command" section
~/.claude/skills/agy-delegate/agy-acp.py -C path/to/repo -a python3 -m gemini-4-neon-medium brief.md

# follow-up in the same agy session (keeps context, about 1/3 of the cost of a fresh session)
~/.claude/skills/agy-delegate/agy-acp.py -C path/to/repo -D -c <conversation_id> -a python3 fixup.md

# read-only review of the last commit
~/.claude/skills/agy-delegate/agy-acp.py -C path/to/repo -R -d HEAD~1 review-question.md
```

Main flags: `-a CMD` allows a command (repeatable), `-m MODEL` sets the model, `-t 15m` sets a time limit,
`-c ID` continues a session, `-D` allows a dirty tree, `-R` is read-only, `-d DIFFARGS` sets the diff to
review, `-V CMD|none` overrides the verification command (use it to add hidden acceptance checks),
`-L N` sets how many diff lines to print, and `-q`/`-k` control the herdr pane. Run any runner with `-h`
for the full list.

The working directory must be a git repo with at least one commit and, in write mode, a clean tree.
`.agy-runs/` (per-run logs, `prompt.md`, `diff.patch`, `verify.log`, `result.json`) is added to
`.git/info/exclude` automatically.

## Files

| file | purpose |
|---|---|
| `SKILL.md` | instructions for Claude: when to delegate, the brief template, how to verify |
| `agy-acp.py` | default runner (ACP, permission policy, runner verification, diff, uncertainties) |
| `agy-herdr.py` | fallback: interactive agy TUI in a herdr pane |
| `agy-task.sh` | fallback: headless `agy -p` |
| `agy-usage.py` | per-run token log in `~/.local/share/agy-delegate/usage.jsonl` |
| `agy-watch.sh`, `agy-stream.py` | follow a run's live log |
| `report.schema.json`, `review.schema.json` | the worker's final JSON report |
| `templates/CLAUDE.md` | project `CLAUDE.md` template for this workflow (in Turkish) |
| `tests/` | pytest suite with a fake agy; runs in CI on every push and PR |
| `tools/check-known-behavior.py` | re-checks the headless "Known behavior" notes against the installed agy |

## Tests

```bash
pip install pytest
python3 -m pytest -q
```

The tests need no agy. They put a fake `agy` (`tests/fake_agy.py`) first on `PATH`. It plays back a
scenario, either as headless `agy -p` stream-json (for `agy-task.sh`) or as an ACP agent over stdio (for
`agy-acp.py`). The tests cover each exit code (0, 1, 10, 11, 12, 13): denied commands and sandbox-bypass
requests, an empty or broken report, a report wrapped in prose, writes outside the working directory or
into `.git`, a changed workspace in read-only mode, and a verification re-run that fails although the
worker claims it passed. A fake `bwrap` runs that re-run without a sandbox, so the sandbox itself is not
tested. `agy-herdr.py` needs herdr and is not covered. The end-to-end tests run on Linux (CI); on other
systems only the permission-policy unit tests run.

## Notes

- `claude-*` models offered inside agy are refused, because the point is to spend Gemini quota instead
  of Claude's.
- The behavior notes in `SKILL.md` ("Known behavior") were verified on Linux (agy 1.5.13 to 1.5.18).
  The headless permission notes were re-checked on agy 1.5.16 (Windows) on 2026-12-05. agy changes
  quickly, so after upgrading run `python3 tools/check-known-behavior.py` (8 short model calls on a
  cheap model; exit 1 means a note no longer holds).

## Status and roadmap

This project is still being developed. Planned work is tracked in [issues](https://github.com/MehmetCil04/agy-delegate/issues):

- [#2](https://github.com/MehmetCil04/agy-delegate/issues/2) Tests for the wrappers (exit codes, denied actions, report parsing) (done)
- [#1](https://github.com/MehmetCil04/agy-delegate/issues/1) Re-verify the "Known behavior" notes against the current agy version (headless notes re-checked on 1.5.16 with a script; latest release and Linux-only notes still open)

## License

MIT, see [LICENSE](LICENSE).
