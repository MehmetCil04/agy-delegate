#!/usr/bin/env python3
"""agy-herdr.py — run one self-contained coding task with an INTERACTIVE Antigravity CLI (agy)
in a fresh herdr pane next to Claude, so the user can watch it live, then print the same compact,
machine-checkable summary as agy-task.sh.

Usage: agy-herdr.py [options] <task-file | ->
  -C DIR        working directory (git repo with >=1 commit; default: .)
  -a CMD        allow an extra shell command for the worker (repeatable), e.g. -a python3
  -m MODEL      agy model (default: $AGY_MODEL or gemini-4-neon-medium)
  -t DURATION   time limit: 90s, 15m, 1h (default: 15m)
  -c CONV_ID    continue an earlier worker conversation (fix-up rounds; usually with -D)
  -D            allow a dirty working tree
  -S            disable the terminal sandbox (not recommended)
  -P PANE       herdr pane to split the worker pane from (default: $HERDR_PANE_ID)
  -k            keep the worker pane open after a successful run (it is always kept otherwise)
  -J RUN_DIR    re-join a run that stopped at a permission prompt or timed out: wait again, then collect

Why: on agy 1.5.x, herdr's own agent-state detection does not recognise agy (it falls back to
"idle"), so `herdr agent wait` cannot tell when the worker is done. This script instead follows
agy's own transcript (~/.gemini/antigravity-cli/brain/<conv>/.system_generated/logs/transcript.jsonl):
the turn is over when the last step is a MODEL PLANNER_RESPONSE with status DONE and no tool calls.
Token counts come from the same transcript.

Exit codes (same meaning as agy-task.sh):
  0  worker reported done, verification pass or not_run
  10 worker reported partial or blocked, or verification fail
  11 the worker is waiting at a permission/question dialog in its pane (pane kept; approve or
     deny there, then re-join with -J RUN_DIR)
  12 timeout, agy error, or no parseable report (pane kept; -J RUN_DIR to wait longer)
  1  usage / precondition error
"""
import argparse
import datetime as dt
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time

SKILL_DIR = os.path.dirname(os.path.realpath(__file__))
BRAIN = os.path.expanduser("~/.gemini/antigravity-cli/brain")
# Same base command sets as agy-task.sh. No git, no rm, no network tools.
BASE_ALLOW = ["ls", "cat", "head", "tail", "wc", "grep", "find", "sort", "uniq", "diff", "echo", "pwd",
              "mkdir", "touch", "cp", "mv", "sed", "awk", "tr", "cut", "true", "test"]
NOISE = ("__pycache__/", ".pyc", ".pytest_cache/", ".mypy_cache/", ".ruff_cache/", "node_modules/", ".DS_Store")
POLL = 3


def die(msg, code=1):
    print(f"agy-herdr: {msg}", file=sys.stderr)
    sys.exit(code)


def log(msg):
    print(f"agy-herdr: {msg}", file=sys.stderr, flush=True)


def run(cmd, check=True, **kw):
    p = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if check and p.returncode != 0:
        die(f"{' '.join(cmd[:4])} failed: {(p.stderr or p.stdout).strip()[:500]}")
    return p


def git(*args, check=True):
    return run(["git", *args], check=check).stdout


def parse_duration(s):
    m = re.fullmatch(r"(\d+)([smh]?)", s)
    if not m:
        die(f"bad duration: {s}")
    return int(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600}[m.group(2)]


def extract_json(txt):
    """The whole text if it is a JSON object, else the last complete top-level object in it."""
    txt = (txt or "").strip()
    try:
        v = json.loads(txt)
        return v if isinstance(v, dict) else None
    except ValueError:
        pass
    dec, found, i = json.JSONDecoder(), None, txt.find("{")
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


# ---------- herdr ----------

def screen(pane, lines=40):
    p = run(["herdr", "pane", "read", pane, "--source", "visible", "--lines", str(lines)], check=False)
    return p.stdout if p.returncode == 0 else ""


def bottom(text, n):
    return [l for l in text.splitlines() if l.strip()][-n:]


def dialog_open(text):
    # agy dialogs (permission / question / trust) end with a "↑/↓ Navigate · ..." hint row.
    return any("navigate" in l.lower() for l in bottom(text, 3))


def pane_alive(pane):
    return run(["herdr", "pane", "get", pane], check=False).returncode == 0


# ---------- transcript ----------

def transcript_path(conv, full=False):
    return os.path.join(BRAIN, conv, ".system_generated", "logs",
                        "transcript_full.jsonl" if full else "transcript.jsonl")


def read_steps(conv, full=False):
    try:
        with open(transcript_path(conv, full), encoding="utf-8", errors="replace") as f:
            out = []
            for line in f:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass  # a line still being written
            return out
    except OSError:
        return []


def find_new_conv(before, marker):
    """The conversation created after launch whose transcript mentions this run's marker."""
    for d in sorted(set(os.listdir(BRAIN)) - before) if os.path.isdir(BRAIN) else []:
        try:
            with open(transcript_path(d), encoding="utf-8", errors="replace") as f:
                if marker in f.read():
                    return d
        except OSError:
            continue
    return None


def turn_done(steps, start):
    """True when, after our prompt, the last step is a finished model reply without tool calls."""
    new = [s for s in steps if s.get("step_index", -1) >= start]
    if not any(s.get("type") == "USER_INPUT" for s in new):
        return False
    last = new[-1]
    return (last.get("source") == "MODEL" and last.get("type") == "PLANNER_RESPONSE"
            and last.get("status") == "DONE" and not last.get("tool_calls"))


# ---------- main phases ----------

def launch(a, workdir, run_dir, task):
    anchor = a.P or os.environ.get("HERDR_PANE_ID")
    if not anchor:
        die("not inside herdr (no $HERDR_PANE_ID); pass -P PANE or use agy-task.sh")

    allowed = BASE_ALLOW + a.a
    if any(os.path.basename(c).startswith("python") for c in allowed) and "pytest" not in allowed:
        allowed.append("pytest")  # rtk rewrites "python3 -m pytest" to "rtk pytest"
    rules = [r for c in allowed for r in (f"command({c})", f"command(rtk {c})")]
    settings_path = os.path.join(run_dir, "settings.json")
    with open(settings_path, "w") as f:
        json.dump({"permissions": {"allow": rules}}, f)

    run_id = os.path.basename(run_dir)
    keys = ", ".join(json.load(open(os.path.join(SKILL_DIR, "report.schema.json")))["required"])
    prompt = f"""{task}

---
## Worker protocol (from the orchestrator — follow exactly)
- Run marker: {run_id}
- You are an unattended worker. Nobody will answer questions: make reasonable assumptions and list them in "uncertainties".
- Work only inside: {workdir}
- Do NOT run git commands. The orchestrator handles version control.
- Only these shell commands are permitted: {' '.join(allowed)}
  Do not try any other command. If you need one, stop and report status "blocked", naming it in "blockers".
- Keep changes strictly scoped to the task. Do not refactor, reformat or touch unrelated files.
- If the task gives a verification command, run it before finishing and report the result honestly.
- Your final message must be ONLY one JSON object, no prose and no code fence, with exactly these keys:
  {keys}
  status: "done" | "partial" | "blocked"; verification: "pass" | "fail" | "not_run";
  files_changed: paths relative to the working directory; verification_output: last ~20 lines; blockers: list of strings.
"""
    prompt_path = os.path.join(run_dir, "prompt.md")
    with open(prompt_path, "w", encoding="utf-8") as f:
        f.write(prompt)

    before = set(os.listdir(BRAIN)) if os.path.isdir(BRAIN) else set()
    start = len(read_steps(a.c)) if a.c else 0

    p = run(["herdr", "pane", "split", anchor, "--direction", "right", "--cwd", workdir])
    pane = json.loads(p.stdout)["result"]["pane"]["pane_id"]
    name = "agy-" + run_id.replace("-", "")[-12:]
    # accept-edits: file edits are auto-approved, but every shell command is checked against the
    # allow rules and anything unlisted opens a permission dialog (-> exit 11). The default
    # interactive Auto mode would instead run any command it judges "safe" (verified: whoami ran
    # with no allow rule), so the allow list would not be enforced.
    agy_args = ["--model", a.m, "--mode", "accept-edits", "--settings", settings_path]
    if not a.S:
        agy_args.append("--sandbox")
    if a.c:
        agy_args += ["--conversation", a.c]
    # Returns agent_not_ready while the trust dialog is shown; that is handled below.
    run(["herdr", "agent", "start", name, "--kind", "agy", "--pane", pane, "--", *agy_args], check=False)

    # Wait for the idle prompt. The trust dialog is only accepted for the -C directory itself.
    deadline, trusted = time.time() + 90, False
    while True:
        s = screen(pane, 20).lower()
        if "do you trust the contents of this project" in s and not trusted:
            run(["herdr", "pane", "send-keys", pane, "Enter"], check=False)
            trusted = True
        elif any("? for shortcuts" in l for l in bottom(s, 2)):
            break
        if time.time() > deadline:
            die(f"agy did not reach its prompt in pane {pane} within 90s", 12)
        time.sleep(1)

    run(["herdr", "pane", "send-text", pane,
         f"Read the file {prompt_path} and carry out the task in it exactly."])
    run(["herdr", "pane", "send-keys", pane, "Enter"])

    state = {"pane": pane, "name": name, "conv": a.c, "start": start, "before": sorted(before),
             "workdir": workdir, "model": a.m, "t0": time.time(), "base": git("rev-parse", "HEAD").strip()}
    save_state(run_dir, state)
    return state


def save_state(run_dir, state):
    with open(os.path.join(run_dir, "state.json"), "w") as f:
        json.dump(state, f)


def wait(run_dir, state, limit):
    pane, run_id = state["pane"], os.path.basename(run_dir)
    deadline, stable, idle, last_len = time.time() + limit, 0, 0, -1
    while time.time() < deadline:
        if not state["conv"]:
            state["conv"] = find_new_conv(set(state["before"]), run_id)
            if state["conv"]:
                save_state(run_dir, state)
        s = screen(pane, 40)
        if state["conv"]:
            steps = read_steps(state["conv"])
            if turn_done(steps, state["start"]):
                stable += 1
                if stable >= 2:  # unchanged over two polls: the turn really ended
                    return "done"
            else:
                stable = 0
                # Back at its idle prompt with no final reply and no transcript progress: the turn
                # was interrupted (e.g. Esc on a dialog) and the worker is waiting for new input.
                at_prompt = any("? for shortcuts" in l for l in bottom(s, 2))
                started = any(x.get("type") == "USER_INPUT" and x.get("step_index", -1) >= state["start"]
                              for x in steps)
                idle = idle + 1 if at_prompt and started and len(steps) == last_len else 0
                if idle >= 4:
                    return "stopped"
            last_len = len(steps)
        if dialog_open(s):
            with open(os.path.join(run_dir, "dialog.txt"), "w") as f:
                f.write(s)
            return "dialog"
        if not pane_alive(pane):
            return "pane-gone"
        time.sleep(POLL)
    return "timeout"


def collect(run_dir, state, outcome, keep):
    workdir, conv, start = state["workdir"], state["conv"], state["start"]
    lines = [f"run_dir: {run_dir}", f"pane: {state['pane']}   (agent name {state['name']})"]

    def finish(code):
        if code == 0 and not keep:
            run(["herdr", "pane", "close", state["pane"]], check=False)
        elif pane_alive(state["pane"]):
            lines.append(f"pane {state['pane']} kept open")
        print("\n".join(lines))
        subprocess.run([sys.executable, os.path.join(SKILL_DIR, "agy-usage.py"), "--append", run_dir,
                        str(code), git("rev-parse", "--show-toplevel").strip(), "herdr", state["model"]],
                       capture_output=True)
        sys.exit(code)

    steps = [s for s in read_steps(conv) if s.get("step_index", -1) >= start] if conv else []
    model_steps = [s for s in steps if s.get("type") == "PLANNER_RESPONSE"]
    usage = {k: sum(s.get(k) or 0 for s in model_steps)
             for k in ("input_tokens", "output_tokens", "thinking_tokens", "cache_read_tokens")}
    usage["total_tokens"] = usage["input_tokens"] + usage["output_tokens"]
    seconds = round(time.time() - state["t0"])
    lines.append(f"conversation_id: {conv}  (pass with -c for a fix-up round)")
    lines.append(f"model_calls: {len(model_steps)}  seconds: {seconds}  tokens: {usage['total_tokens']}"
                 f" (in {usage['input_tokens']}, out {usage['output_tokens']}, cache_read {usage['cache_read_tokens']})")

    response = ""
    if outcome == "done":
        last = steps[-1]
        response = last.get("content") or ""
        if "content" in (last.get("truncated_fields") or []):
            full = {s.get("step_index"): s for s in read_steps(conv, full=True)}
            response = (full.get(last.get("step_index")) or {}).get("content") or response
    with open(os.path.join(run_dir, "result.json"), "w", encoding="utf-8") as f:
        json.dump({"conversation_id": conv, "status": outcome.upper(), "num_turns": len(model_steps),
                   "duration_seconds": seconds, "usage": usage, "response": response}, f, ensure_ascii=False)

    os.chdir(workdir)
    base = state["base"]
    changed = git("diff", "--name-only", base, check=False).split("\n")
    untracked = git("ls-files", "--others", "--exclude-standard", check=False).split("\n")
    actual = sorted(set(filter(None, changed + untracked)))
    lines.append("actual_changes: " + (", ".join(actual) if actual else "(none)"))
    stat = git("diff", "--stat", base, check=False).strip()
    if stat:
        lines.append("diffstat (tracked files):\n" + stat)

    if outcome == "dialog":
        lines.append("WORKER IS WAITING AT A DIALOG in its pane:\n" + "\n".join(bottom(open(os.path.join(run_dir, "dialog.txt")).read(), 12)))
        lines.append(f"RESULT: blocked at a dialog. Approve/deny in pane {state['pane']} (or ask the user), "
                     f"then: agy-herdr.py -J {run_dir}")
        finish(11)
    if outcome == "stopped":
        lines.append("RESULT: worker stopped at its prompt without a final report (turn interrupted?). "
                     f"Continue with a fix-up round: agy-herdr.py -C {workdir} -D -c {conv} ...")
        finish(12)
    if outcome != "done":
        lines.append(f"RESULT: {outcome}" + (f". Re-join with: agy-herdr.py -J {run_dir}" if outcome == "timeout" else ""))
        finish(12)

    report = extract_json(response)
    if report is None:
        lines.append("RESULT: no valid report from worker. response head: " + repr(response[:500]))
        finish(12)
    if not response.strip().startswith("{"):
        lines.append("note: report JSON extracted from surrounding text")
    lines.append("report: " + json.dumps(report, ensure_ascii=False, indent=2))
    claimed = set(report.get("files_changed") or [])
    unclaimed = sorted(f for f in set(actual) - claimed if not any(n in f for n in NOISE))
    missing = sorted(claimed - set(actual))
    if unclaimed:
        lines.append("WARN changed but not reported: " + ", ".join(unclaimed))
    if missing:
        lines.append("WARN reported but not actually changed: " + ", ".join(missing))
    st, ver = report.get("status"), report.get("verification")
    if st != "done" or ver == "fail":
        lines.append(f"RESULT: worker status={st}, verification={ver}")
        finish(10)
    lines.append(f"RESULT: done, verification={ver}")
    finish(0)


def main():
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("-C", default=".")
    ap.add_argument("-a", action="append", default=[])
    ap.add_argument("-m", default=os.environ.get("AGY_MODEL", "gemini-4-neon-medium"))
    ap.add_argument("-t", default="15m")
    ap.add_argument("-c", default="")
    ap.add_argument("-D", action="store_true")
    ap.add_argument("-S", action="store_true")
    ap.add_argument("-P", default="")
    ap.add_argument("-k", action="store_true")
    ap.add_argument("-J", default="")
    ap.add_argument("-h", action="store_true")
    ap.add_argument("task", nargs="?")
    a = ap.parse_args()
    if a.h:
        print(__doc__)
        sys.exit(0)
    for tool in ("herdr", "agy", "git"):
        if not shutil.which(tool):
            die(f"{tool} not found in PATH")
    limit = parse_duration(a.t)

    if a.J:
        run_dir = os.path.realpath(a.J)
        try:
            state = json.load(open(os.path.join(run_dir, "state.json")))
        except (OSError, ValueError):
            die(f"no state.json in {run_dir}")
        log(f"re-joining run {os.path.basename(run_dir)} in pane {state['pane']}")
        collect(run_dir, state, wait(run_dir, state, limit), a.k)

    if not a.task:
        die("give exactly one task file, or - for stdin (see -h)")
    task = sys.stdin.read() if a.task == "-" else open(a.task, encoding="utf-8").read()
    if not task.strip():
        die("task is empty")

    # Physical path: agy resolves symlinks in its permission checks (see SKILL.md).
    try:
        os.chdir(a.C)
    except OSError:
        die(f"cannot cd to {a.C}")
    workdir = os.path.realpath(os.getcwd())
    os.chdir(workdir)
    if run(["git", "rev-parse", "--is-inside-work-tree"], check=False).returncode != 0:
        die(f"{workdir} is not a git repo (git init + one commit first)")
    if run(["git", "rev-parse", "--verify", "-q", "HEAD"], check=False).returncode != 0:
        die("repo has no commits yet; make an initial commit so the worker's diff can be isolated")
    root = git("rev-parse", "--show-toplevel").strip()
    exclude = git("rev-parse", "--git-path", "info/exclude").strip()
    os.makedirs(os.path.dirname(exclude), exist_ok=True)
    if ".agy-runs/" not in (open(exclude).read().split("\n") if os.path.exists(exclude) else []):
        with open(exclude, "a") as f:
            f.write(".agy-runs/\n")
    if not a.D and git("status", "--porcelain").strip():
        die("working tree is dirty; commit or stash first (or pass -D)")

    run_id = dt.datetime.now().strftime("%Y%m%d-%H%M%S") + f"-{os.getpid()}"
    run_dir = os.path.join(root, ".agy-runs", run_id)
    os.makedirs(run_dir)
    state = launch(a, workdir, run_dir, task)
    log(f"run {run_id} | herdr pane {state['pane']} | model {a.m} | timeout {a.t} | "
        f"sandbox {'OFF' if a.S else 'on'}{' | continuing ' + a.c if a.c else ''}")
    collect(run_dir, state, wait(run_dir, state, limit), a.k)


if __name__ == "__main__":
    main()
