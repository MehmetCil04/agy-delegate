#!/usr/bin/env bash
# agy-task.sh — run one self-contained task with the Antigravity CLI (agy) as a
# headless worker, then print a compact, machine-checkable summary.
#
# Usage: agy-task.sh [options] <task-file | ->
#   -C DIR        working directory (must be a git repo with >=1 commit; default: .)
#   -a CMD        allow an extra shell command for the worker (repeatable), e.g. -a pytest -a npm
#   -m MODEL      agy model (default: $AGY_MODEL or gemini-4-neon-medium)
#   -t DURATION   time limit, agy syntax (default: 15m)
#   -c CONV_ID    continue an earlier worker conversation (for fix-up rounds)
#   -D            allow a dirty working tree (diff will then mix in your own changes)
#   -S            disable the terminal sandbox (not recommended)
#   -v            also print the live trace to stderr (for running by hand in a terminal)
#
# Read-only mode (review / research / second opinion — the worker changes nothing):
#   -R            agy plan mode + file writes denied + read-only command set; a dirty tree is
#                 allowed, and the workspace is fingerprinted before/after (any change -> exit 13)
#   -d DIFFARGS   with -R: save `git diff DIFFARGS` (e.g. "HEAD", "main...feature", "HEAD~3")
#                 to the run dir and point the worker at it, so it needs no git access
#
# Every run writes <repo>/.agy-runs/<run-id>/live.log — `tail -f` it (or run agy-watch.sh)
# to watch the worker's commands, file edits and replies as they happen.
#
# Exit codes:
#   0  worker reported done, verification pass or not_run, no denied actions
#   10 worker reported partial or blocked, or verification fail
#   11 worker hit denied commands (add them with -a if they are safe)
#   12 agy error, timeout, or unparseable report
#   13 (read-only mode) the workspace changed during the run
#   1  usage / precondition error
set -uo pipefail

SKILL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCHEMA="$SKILL_DIR/report.schema.json"
REVIEW_SCHEMA="$SKILL_DIR/review.schema.json"

WORKDIR="."
MODEL="${AGY_MODEL:-gemini-4-neon-medium}"
TIMEOUT="15m"
CONV=""
ALLOW_DIRTY=0
SANDBOX=1
ECHO=0
READONLY=0
REVIEW_DIFF=""
EXTRA_ALLOW=()

# Read-only / file-shaping commands the worker always gets. No git, no rm, no network tools.
BASE_ALLOW=(ls cat head tail wc grep find sort uniq diff echo pwd mkdir touch cp mv sed awk tr cut true test)
# Read-only mode: nothing that can create, move or edit files.
RO_BASE_ALLOW=(ls cat head tail wc grep find sort uniq diff echo pwd tr cut true test)

die() { echo "agy-task: $*" >&2; exit 1; }

# Append this run to the cumulative usage log (see agy-usage.py). Never fails the run.
log_usage() {
  python3 "$SKILL_DIR/agy-usage.py" --append "$RUN_DIR" "$1" "$REPO_ROOT" \
    "$([ "$READONLY" -eq 1 ] && echo read-only || echo write)" "$MODEL" 2>/dev/null || true
}

while getopts ":C:a:m:t:c:d:DSRvh" opt; do
  case "$opt" in
    C) WORKDIR="$OPTARG" ;;
    a) EXTRA_ALLOW+=("$OPTARG") ;;
    m) MODEL="$OPTARG" ;;
    t) TIMEOUT="$OPTARG" ;;
    c) CONV="$OPTARG" ;;
    D) ALLOW_DIRTY=1 ;;
    S) SANDBOX=0 ;;
    R) READONLY=1 ;;
    d) REVIEW_DIFF="$OPTARG" ;;
    v) ECHO=1 ;;
    h) sed -n '2,32p' "$0"; exit 0 ;;
    :) die "-$OPTARG needs a value" ;;
    *) die "unknown option -$OPTARG (see -h)" ;;
  esac
done
shift $((OPTIND - 1))
[ $# -eq 1 ] || die "give exactly one task file, or - for stdin (see -h)"
[ -n "$REVIEW_DIFF" ] && [ "$READONLY" -eq 0 ] && die "-d only works together with -R"

command -v agy >/dev/null || die "agy not found in PATH"
command -v python3 >/dev/null || die "python3 not found"

if [ "$1" = "-" ]; then TASK="$(cat)"; else [ -f "$1" ] || die "task file not found: $1"; TASK="$(cat "$1")"; fi
[ -n "${TASK//[[:space:]]/}" ] || die "task is empty"

# Use the physical path: agy resolves symlinks in its permission checks, so a workspace opened
# through a symlinked path (e.g. ~/Desktop -> /media/...) makes every file write look out of
# workspace and get denied.
cd "$WORKDIR" || die "cannot cd to $WORKDIR"
WORKDIR="$(pwd -P)"
cd "$WORKDIR" || die "cannot cd to $WORKDIR"
git rev-parse --is-inside-work-tree >/dev/null 2>&1 || die "$WORKDIR is not a git repo (git init + one commit first)"
git rev-parse --verify -q HEAD >/dev/null || die "repo has no commits yet; make an initial commit so the worker's diff can be isolated"
REPO_ROOT="$(git rev-parse --show-toplevel)"

# Keep run logs out of git without touching the project's .gitignore.
EXCLUDE="$(git rev-parse --git-path info/exclude)"
mkdir -p "$(dirname "$EXCLUDE")"
grep -qxF '.agy-runs/' "$EXCLUDE" 2>/dev/null || echo '.agy-runs/' >> "$EXCLUDE"

if [ "$READONLY" -eq 0 ] && [ "$ALLOW_DIRTY" -eq 0 ] && [ -n "$(git status --porcelain)" ]; then
  die "working tree is dirty; commit or stash first (or pass -D)"
fi
BASE_COMMIT="$(git rev-parse HEAD)"

# Fingerprint of the whole workspace state (tracked changes + untracked file contents).
# .agy-runs/ is git-excluded, so the run's own logs don't count.
snapshot() {
  { git status --porcelain=v1 -uall; git diff HEAD; git ls-files -o --exclude-standard -z | xargs -0 -r sha1sum; } 2>/dev/null \
    | sha1sum | cut -d' ' -f1
}

# Build the permission rules. The rtk hook rewrites "cmd ..." to "rtk cmd ..." before
# agy checks permissions, so every command needs both forms. Read-only mode also denies the
# file-write tools explicitly: headless agy's default Auto mode approves writes on its own.
if [ "$READONLY" -eq 1 ]; then ALLOWED=("${RO_BASE_ALLOW[@]}" "${EXTRA_ALLOW[@]}"); else ALLOWED=("${BASE_ALLOW[@]}" "${EXTRA_ALLOW[@]}"); fi
SETTINGS="$(python3 - "$READONLY" "${ALLOWED[@]}" <<'PY'
import json, os, sys
readonly, cmds = sys.argv[1] == "1", sys.argv[2:]
# rtk rewrites "python3 -m pytest ..." to "rtk pytest ...", dropping the interpreter name,
# so allowing an interpreter must also allow pytest or test runs get denied.
if any(os.path.basename(c).startswith("python") for c in cmds) and "pytest" not in cmds:
    cmds.append("pytest")
rules = []
for c in cmds:
    rules += [f"command({c})", f"command(rtk {c})"]
perms = {"allow": rules}
if readonly:
    perms["deny"] = ["write_file", "write_file(*)", "edit_file", "edit_file(*)"]
print(json.dumps({"permissions": perms}))
PY
)"

RUN_ID="$(date +%Y%m%d-%H%M%S)-$$"
RUN_DIR="$REPO_ROOT/.agy-runs/$RUN_ID"
mkdir -p "$RUN_DIR"

if [ "$READONLY" -eq 1 ]; then
  DIFF_NOTE=""
  if [ -n "$REVIEW_DIFF" ]; then
    # shellcheck disable=SC2086  # DIFFARGS is intentionally word-split (e.g. "main...feature -- src/")
    git diff $REVIEW_DIFF > "$RUN_DIR/review.diff" 2>"$RUN_DIR/review.diff.err" \
      || die "git diff $REVIEW_DIFF failed: $(cat "$RUN_DIR/review.diff.err")"
    [ -s "$RUN_DIR/review.diff" ] || die "git diff $REVIEW_DIFF is empty — nothing to review"
    DIFF_NOTE="- The change under review is the unified diff in: $RUN_DIR/review.diff  (git diff $REVIEW_DIFF). Read it first; open the surrounding source files as needed."
  fi
  PROMPT="$(cat <<EOF
$TASK

---
## Reviewer protocol (from the orchestrator — follow exactly)
- You are a headless, READ-ONLY reviewer/researcher. Do not create, edit, move or delete any file. File-write tools are disabled.
- Nobody can answer questions: answer as best you can and put remaining doubts in "open_questions".
- Work only inside: $WORKDIR
$DIFF_NOTE
- Do NOT run git commands.
- Only these shell commands are permitted: ${ALLOWED[*]}
  Any other command is denied and ends your turn without an answer — so don't try others.
- Be concrete: every finding needs a file, a line (0 if not applicable) and evidence (quoted code, command output, or reasoning). Don't pad with style nitpicks; report what matters. If you find nothing significant, say so.
- Do not write a plan or ask for approval. Answer directly in the final JSON required by the schema.
EOF
)"
  BEFORE_SNAP="$(snapshot)"
else
PROMPT="$(cat <<EOF
$TASK

---
## Worker protocol (from the orchestrator — follow exactly)
- You are a headless worker. Nobody can answer questions: make reasonable assumptions and list them in "uncertainties".
- Work only inside: $WORKDIR
- Do NOT run git commands. The orchestrator handles version control.
- Only these shell commands are permitted: ${ALLOWED[*]}
  Any other command will be denied. If you need one, stop and report status "blocked", naming it in "blockers".
- Keep changes strictly scoped to the task. Do not refactor, reformat or touch unrelated files.
- If the task gives a verification command, run it before finishing and report the result honestly.
- Your final answer must be only the JSON report required by the schema.
EOF
)"
fi
printf '%s\n' "$PROMPT" > "$RUN_DIR/prompt.md"

if [ "$READONLY" -eq 1 ]; then
  ARGS=(-p "$PROMPT" --output-format stream-json --json-schema "$REVIEW_SCHEMA" --mode plan)
else
  ARGS=(-p "$PROMPT" --output-format stream-json --json-schema "$SCHEMA" --mode accept-edits)
fi
ARGS+=(--model "$MODEL" --print-timeout "$TIMEOUT" --settings "$SETTINGS")
[ "$SANDBOX" -eq 1 ] && ARGS+=(--sandbox)
[ -n "$CONV" ] && ARGS+=(--conversation "$CONV")

echo "agy-task: run $RUN_ID | $([ $READONLY -eq 1 ] && echo READ-ONLY || echo write) | model $MODEL | timeout $TIMEOUT | sandbox $([ $SANDBOX -eq 1 ] && echo on || echo OFF)${CONV:+ | continuing $CONV}" >&2

# Outer guard in case agy ignores --print-timeout: parse e.g. 15m / 90s / 1h, add 2 minutes.
OUTER="$(python3 -c '
import re,sys
m=re.fullmatch(r"(\d+)([smh]?)",sys.argv[1])
print(int(m.group(1))*{"":1,"s":1,"m":60,"h":3600}[m.group(2)]+120 if m else 3600)' "$TIMEOUT")"

: > "$RUN_DIR/result.json"
echo "agy-task: watch live with: tail -f $RUN_DIR/live.log" >&2
timeout "$OUTER" agy "${ARGS[@]}" 2> "$RUN_DIR/stderr.log" \
  | python3 -u "$SKILL_DIR/agy-stream.py" "$RUN_DIR" $([ "$ECHO" -eq 1 ] && echo --echo)
AGY_EXIT=${PIPESTATUS[0]}

if [ "$READONLY" -eq 1 ]; then
  AFTER_SNAP="$(snapshot)"
  git status --porcelain=v1 -uall > "$RUN_DIR/status-after.txt" 2>/dev/null
  python3 - "$RUN_DIR" "$AGY_EXIT" "$([ "$BEFORE_SNAP" = "$AFTER_SNAP" ] && echo same || echo CHANGED)" <<'PY'
import json, os, sys
def extract_json(txt):
    """Return the dict in txt: the whole text if it is JSON, else the last complete
    top-level JSON object embedded in surrounding prose or ``` fences."""
    txt = txt.strip()
    try:
        v = json.loads(txt)
        return v if isinstance(v, dict) else None
    except Exception:
        pass
    dec, found = json.JSONDecoder(), None
    i = txt.find("{")
    while i != -1:
        try:
            v, end = dec.raw_decode(txt, i)
        except ValueError:
            i = txt.find("{", i + 1)
            continue
        if isinstance(v, dict):
            found = v
        i = txt.find("{", end)
    return found
run_dir, agy_exit, ws = sys.argv[1], int(sys.argv[2]), sys.argv[3]
rd = lambda n: open(os.path.join(run_dir, n), encoding="utf-8", errors="replace").read()
lines = [f"run_dir: {run_dir}", "mode: READ-ONLY"]
def finish(code):
    print("\n".join(lines)); sys.exit(code)
if ws == "CHANGED":
    lines.append("WORKSPACE CHANGED during a read-only run! git status now:\n" + rd("status-after.txt").strip())
try:
    res = json.loads(rd("result.json").strip())
except Exception:
    lines.append(f"RESULT: agy failed (exit {agy_exit}, no JSON). stderr tail:\n" + (rd("stderr.log").strip()[-1500:] or "(empty)"))
    finish(13 if ws == "CHANGED" else 12)
usage = res.get("usage") or {}
lines.append(f"conversation_id: {res.get('conversation_id')}  (pass with -c -R for a follow-up question)")
lines.append(f"agy_status: {res.get('status')}  seconds: {round(res.get('duration_seconds') or 0)}  tokens: {usage.get('total_tokens')}")
denied = res.get("denied_actions") or []
if denied:
    lines.append("DENIED: " + json.dumps(denied) + "  (see stderr.log / live.log for which one)")
resp, rep = res.get("response"), None
if isinstance(resp, dict):
    rep = resp
elif isinstance(resp, str) and resp.strip():
    txt = resp.strip()
    rep = extract_json(txt)
    if rep is None:
        lines.append("raw answer (not JSON): " + txt[:3000])
    elif not txt.startswith("{"):
        lines.append("note: answer JSON extracted from surrounding text")
if ws == "CHANGED":
    finish(13)
if rep is None:
    lines.append("RESULT: no valid answer from reviewer")
    finish(11 if denied else 12)
lines.append(f"confidence: {rep.get('confidence')}")
lines.append("answer:\n" + str(rep.get("answer", "")).strip())
for f in rep.get("findings") or []:
    loc = f"{f.get('file')}:{f.get('line')}" if f.get("line") else str(f.get("file"))
    lines.append(f"- [{f.get('severity')}] {loc} — {f.get('issue')}\n    evidence: {f.get('evidence')}")
for q in rep.get("open_questions") or []:
    lines.append(f"? {q}")
lines.append(f"RESULT: answered, {len(rep.get('findings') or [])} finding(s), workspace unchanged")
finish(0)
PY
  CODE=$?
  log_usage "$CODE"
  exit "$CODE"
fi

# Collect what actually changed, independent of what the worker claims.
git diff --stat "$BASE_COMMIT" > "$RUN_DIR/diffstat.txt" 2>/dev/null
git diff --name-only "$BASE_COMMIT" > "$RUN_DIR/changed.txt" 2>/dev/null
git ls-files --others --exclude-standard > "$RUN_DIR/untracked.txt" 2>/dev/null

python3 - "$RUN_DIR" "$AGY_EXIT" <<'PY'
import json, os, sys
def extract_json(txt):
    """Return the dict in txt: the whole text if it is JSON, else the last complete
    top-level JSON object embedded in surrounding prose or ``` fences."""
    txt = txt.strip()
    try:
        v = json.loads(txt)
        return v if isinstance(v, dict) else None
    except Exception:
        pass
    dec, found = json.JSONDecoder(), None
    i = txt.find("{")
    while i != -1:
        try:
            v, end = dec.raw_decode(txt, i)
        except ValueError:
            i = txt.find("{", i + 1)
            continue
        if isinstance(v, dict):
            found = v
        i = txt.find("{", end)
    return found
run_dir, agy_exit = sys.argv[1], int(sys.argv[2])
rd = lambda n: open(os.path.join(run_dir, n), encoding="utf-8", errors="replace").read()

def finish(code, lines):
    print("\n".join(lines))
    sys.exit(code)

lines = [f"run_dir: {run_dir}"]
raw = rd("result.json").strip()
try:
    res = json.loads(raw)
except Exception:
    err = rd("stderr.log").strip()[-1500:]
    finish(12, lines + [f"RESULT: agy failed (exit {agy_exit}, no JSON). stderr tail:", err or "(empty)"])

usage = res.get("usage") or {}
lines.append(f"conversation_id: {res.get('conversation_id')}  (pass with -c for a fix-up round)")
lines.append(f"agy_status: {res.get('status')}  turns: {res.get('num_turns')}  "
             f"seconds: {round(res.get('duration_seconds') or 0)}  tokens: {usage.get('total_tokens')}")

denied = res.get("denied_actions") or []
report = None
resp = res.get("response")
if isinstance(resp, dict):
    report = resp
elif isinstance(resp, str) and resp.strip():
    txt = resp.strip()
    report = extract_json(txt)
    if report is not None and not txt.startswith("{"):
        lines.append("note: report JSON extracted from surrounding text")

actual = sorted(set(filter(None, rd("changed.txt").split("\n") + rd("untracked.txt").split("\n"))))
lines.append("actual_changes: " + (", ".join(actual) if actual else "(none)"))
diffstat = rd("diffstat.txt").strip()
if diffstat:
    lines.append("diffstat (tracked files):\n" + diffstat)

if denied:
    lines.append("DENIED: " + json.dumps(denied) + "  (stderr may name the command; see stderr.log)")

if report is None:
    lines.append("RESULT: no valid report from worker. response head: " + repr(str(resp)[:500]))
    finish(11 if denied else 12, lines)

lines.append("report: " + json.dumps(report, ensure_ascii=False, indent=2))
claimed = set(report.get("files_changed") or [])
# Build/test by-products the worker won't (and needn't) report.
NOISE = ("__pycache__/", ".pyc", ".pytest_cache/", ".mypy_cache/", ".ruff_cache/", "node_modules/", ".DS_Store")
unclaimed = sorted(f for f in set(actual) - claimed if not any(n in f for n in NOISE))
missing = sorted(claimed - set(actual))
if unclaimed:
    lines.append("WARN changed but not reported: " + ", ".join(unclaimed))
if missing:
    lines.append("WARN reported but not actually changed: " + ", ".join(missing))

st, ver = report.get("status"), report.get("verification")
if denied:
    code, verdict = 11, "denied commands"
elif st != "done" or ver == "fail":
    code, verdict = 10, f"worker status={st}, verification={ver}"
else:
    code, verdict = 0, f"done, verification={ver}"
lines.append(f"RESULT: {verdict}")
finish(code, lines)
PY
CODE=$?
log_usage "$CODE"
exit "$CODE"
