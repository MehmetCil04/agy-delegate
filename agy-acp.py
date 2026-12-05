#!/usr/bin/env python3
"""agy-acp.py — run one self-contained task with the Antigravity CLI (agy) over ACP (Agent Client
Protocol, `agy acp`), enforcing the permission policy in this client, then print the same compact,
machine-checkable summary as agy-task.sh / agy-herdr.py.

Usage: agy-acp.py [options] <task-file | ->
  -C DIR        working directory (git repo with >=1 commit; default: .)
  -a CMD        allow an extra shell command for the worker (repeatable), e.g. -a python3
  -m MODEL      agy model id (default: $AGY_MODEL or gemini-4-neon-medium); claude-* is refused
  -t DURATION   time limit: 90s, 15m, 1h (default: 15m); on expiry the turn is cancelled
  -c CONV_ID    continue an earlier worker session (fix-up rounds / follow-up questions)
  -D            allow a dirty working tree (write mode)
  -S            disable the terminal sandbox (not recommended)
  -R            read-only mode: plan mode, every file write denied, read-only command set,
                dirty tree allowed, workspace fingerprinted before/after (any change -> exit 13)
  -d DIFFARGS   with -R: save `git diff DIFFARGS` to the run dir and point the worker at it
  -q            inside herdr: don't open the live-log watch pane
  -k            inside herdr: keep the watch pane open after a successful run
  -v            also print the live trace to stderr
  -V CMD        verification command for the runner's own sandboxed re-run (default: taken from the
                brief's "## Verification command" / "Verification command: ..."); -V none skips it
  -L N          print at most N lines of the worker's diff (default 200; 0 = none; full diff.patch saved)

Safety policy (applied by this client to every ACP permission request; verified on agy 1.5.18):
  - agy runs as `agy acp --sandbox` in mode accept-edits (-R: plan). Never auto: auto runs
    commands and writes files outside the workspace without asking.
  - A command that sets BypassSandbox is ALWAYS denied. agy asks for it after a sandboxed command
    fails; the request looks like a normal one, and approving it runs the command unsandboxed.
  - Shell commands: every command in a pipeline / && / ; chain must be on the allow list
    (BASE set + -a); command substitution ($(...), backticks) is denied.
  - File writes the agent asks about: allowed only inside the working directory (not .git);
    all denied in -R. Reads outside the working directory (other than /usr) are denied.
  - Writes agy does WITHOUT asking (it does not ask for the workspace or temp dirs) can't be
    blocked by a client; they are detected from tool-call events. A write outside the working
    directory, or into .git, is a violation -> exit 13.

What the orchestrator gets back (write mode), so it judges evidence, not the worker's claims:
  - Runner verification: after the turn, the brief's "Verification command" (or -V CMD) is run
    again BY THIS SCRIPT inside bubblewrap: no network, own PID namespace, / and $HOME read-only,
    credential dirs (~/.ssh, ~/.config, ~/.gemini, ...) hidden, only the working directory
    writable (its .git read-only). Its result decides the exit code; the worker's own
    "verification" is shown only as a claim. -V none skips it.
  - The diff itself (vs the HEAD at start, incl. new files), first -L lines (default 200);
    the full patch is saved as diff.patch in the run dir.
  - The worker's "uncertainties": assumptions it made and what it did not verify.

Exit codes (same meaning as agy-task.sh):
  0  worker reported done, verification pass (runner re-run) or not_run, nothing denied
  10 worker reported partial or blocked, or verification fail (runner re-run decides)
  11 the client denied at least one request (see "DENIED" lines)
  12 agy error, timeout, or no parseable report
  13 a file was written where it must not be (read-only workspace changed, or a write outside
     the working directory)
  1  usage / precondition error
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import queue
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time

SKILL_DIR = os.path.dirname(os.path.realpath(__file__))
BASE_ALLOW = ["ls", "cat", "head", "tail", "wc", "grep", "find", "sort", "uniq", "diff", "echo", "pwd",
              "mkdir", "touch", "cp", "mv", "sed", "awk", "tr", "cut", "true", "test"]
RO_BASE_ALLOW = ["ls", "cat", "head", "tail", "wc", "grep", "find", "sort", "uniq", "diff", "echo", "pwd",
                 "tr", "cut", "true", "test"]
NOISE = ("__pycache__/", ".pyc", ".pytest_cache/", ".mypy_cache/", ".ruff_cache/", "node_modules/", ".DS_Store")
SEPARATORS = {";", "&&", "||", "|", "&", "|&", ";;", "\n"}
READ_OK_PREFIXES = ("/usr/",)
# Hidden from the runner's verification sandbox (tmpfs over dirs, /dev/null over files), if present.
SECRET_DIRS = (".ssh", ".gnupg", ".gemini", ".claude", ".config", ".aws", ".azure", ".docker", ".kube",
               ".password-store", ".local/share/keyrings", ".mozilla", ".pki", ".terraform.d")
SECRET_FILES = (".netrc", ".git-credentials", ".pypirc", ".npmrc", ".bash_history", ".zsh_history",
                ".python_history", ".pgpass")
VERIFY_LIMIT = 600


def die(msg, code=1):
    print(f"agy-acp: {msg}", file=sys.stderr)
    sys.exit(code)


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


def inside(path, root):
    try:
        return os.path.commonpath([os.path.realpath(path), root]) == root
    except ValueError:
        return False


def snapshot():
    """Fingerprint of the workspace: tracked changes + untracked file contents (.agy-runs is excluded)."""
    h = hashlib.sha1()
    h.update(git("status", "--porcelain=v1", "-uall", check=False).encode())
    h.update(git("diff", "HEAD", check=False).encode())
    for f in filter(None, git("ls-files", "-o", "--exclude-standard", "-z", check=False).split("\0")):
        try:
            with open(f, "rb") as fh:
                h.update(f.encode() + hashlib.sha1(fh.read()).digest())
        except OSError:
            h.update(f.encode())
    return h.hexdigest()


# ---------- permission policy ----------

def command_heads(cmdline):
    """The program name of every command in a shell line, or None if the line can't be judged."""
    if "$(" in cmdline or "`" in cmdline or "<(" in cmdline or ">(" in cmdline:
        return None
    lex = shlex.shlex(cmdline.replace("\n", " ; "), posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    try:
        toks = list(lex)
    except ValueError:
        return None
    heads, expect = [], True
    for t in toks:
        if t in SEPARATORS:
            expect = True
            continue
        if t in ("(", ")", "{", "}"):
            return None  # subshells / groups: not judged, denied
        if expect:
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", t):
                continue  # VAR=value prefix
            if t == "rtk":
                continue  # the rtk hook prefix
            heads.append(t)
            expect = False
    return heads


def command_allowed(head, allowed):
    for a in allowed:
        if head == a or ("/" not in a and os.path.basename(head) == a):
            return True
    return False


def tool_paths(tc):
    paths = [l.get("path") for l in tc.get("locations") or [] if l.get("path")]
    raw = tc.get("rawInput") or tc.get("args") or {}
    for k in ("Path", "TargetFile", "AbsolutePath", "FilePath", "DirectoryPath", "SearchPath"):
        if isinstance(raw.get(k), str):
            paths.append(raw[k])
    return sorted(set(paths))


def decide(tc, workdir, allowed, readonly, sandbox):
    """(allow, reason) for one ACP session/request_permission tool call."""
    raw = tc.get("rawInput") or tc.get("args") or {}
    kind, name = tc.get("kind"), tc.get("name")
    if raw.get("BypassSandbox"):
        return False, "sandbox bypass requested (always denied)"
    if kind == "execute" or name == "run_command":
        cmd = raw.get("CommandLine") or tc.get("title") or ""
        heads = command_heads(cmd)
        if heads is None:
            return False, "command substitution / subshell not allowed"
        bad = [h for h in heads if not command_allowed(h, allowed)]
        if bad or not heads:
            return False, "not on the allow list: " + (", ".join(bad) or "(empty command)")
        return True, "allow list" + ("" if sandbox else " (UNSANDBOXED)")
    paths = tool_paths(tc)
    if kind in ("edit", "delete", "move") or (name or "").startswith(("write", "edit", "delete", "move")):
        if readonly:
            return False, "read-only run: file writes are denied"
        if not paths:
            return False, "file write without a path"
        out = [p for p in paths if not inside(p, workdir) or inside(p, os.path.join(workdir, ".git"))]
        if out:
            return False, "write outside the working directory: " + ", ".join(out)
        return True, "write inside the working directory"
    if kind in ("read", "search"):
        out = [p for p in paths if not inside(p, workdir) and not os.path.realpath(p).startswith(READ_OK_PREFIXES)]
        if out:
            return False, "read outside the working directory: " + ", ".join(out)
        return True, "read inside the working directory or /usr"
    if kind == "fetch":
        return True, "web fetch/search"
    return False, f"unknown tool kind {kind!r} ({name})"


# ---------- ACP client ----------

class Worker:
    def __init__(self, workdir, run_dir, sandbox, policy, echo):
        self.run_dir, self.policy, self.echo, self.workdir = run_dir, policy, echo, workdir
        cmd = ["agy", "acp"] + (["--sandbox"] if sandbox else [])
        self.stderr = open(os.path.join(run_dir, "stderr.log"), "w")
        self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.stderr,
                                  cwd=workdir, text=True, bufsize=1)
        self.events = open(os.path.join(run_dir, "events.jsonl"), "w", encoding="utf-8")
        self.live = open(os.path.join(run_dir, "live.log"), "w", encoding="utf-8")
        self.lock = threading.Lock()
        self.nid, self.pending = 0, {}
        self.text, self.denied, self.violations, self.tools = [], [], [], {}
        self.dead = False
        threading.Thread(target=self._reader, daemon=True).start()

    def out(self, msg):
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        self.live.write(line + "\n")
        self.live.flush()
        if self.echo:
            print(line, file=sys.stderr, flush=True)

    def _send(self, m):
        with self.lock:
            self.events.write(json.dumps({"dir": "->", "msg": m}, ensure_ascii=False) + "\n")
            self.events.flush()
            try:
                self.p.stdin.write(json.dumps(m) + "\n")
                self.p.stdin.flush()
            except (BrokenPipeError, ValueError):
                self.dead = True

    def notify(self, method, params):
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def request(self, method, params, timeout=120):
        with self.lock:
            self.nid += 1
            i, q = self.nid, queue.Queue()
            self.pending[i] = q
        self._send({"jsonrpc": "2.0", "id": i, "method": method, "params": params})
        try:
            return q.get(timeout=timeout)
        except queue.Empty:
            self.pending.pop(i, None)
            return {"error": {"message": "TIMEOUT"}}

    def _reader(self):
        for line in self.p.stdout:
            try:
                m = json.loads(line)
            except ValueError:
                continue
            with self.lock:
                self.events.write(json.dumps({"dir": "<-", "msg": m}, ensure_ascii=False) + "\n")
                self.events.flush()
            if "method" in m and "id" in m:
                self._on_request(m)
            elif "method" in m:
                self._on_update(m.get("params", {}).get("update", {}))
            elif m.get("id") in self.pending:
                self.pending.pop(m["id"]).put(m)
        self.dead = True
        for q in list(self.pending.values()):
            q.put({"error": {"message": "agy exited"}})

    def _on_request(self, m):
        method, params = m["method"], m.get("params", {})
        if method == "session/request_permission":
            tc = params.get("toolCall", {})
            ok, reason = self.policy(tc)
            want = "allow_once" if ok else "reject_once"
            opt = next((o for o in params.get("options", []) if o.get("kind") == want), None)
            outcome = {"outcome": "selected", "optionId": opt["optionId"]} if opt else {"outcome": "cancelled"}
            self.out(f"PERMISSION {'ALLOW' if ok else 'DENY '} {tc.get('title')!r}  ({reason})")
            if not ok:
                self.denied.append({"tool": tc.get("name"), "title": tc.get("title"), "reason": reason})
            self._send({"jsonrpc": "2.0", "id": m["id"], "result": {"outcome": outcome}})
        else:  # fs/* and terminal/* are not advertised; refuse anything else
            self.out(f"agent request {method} refused (not supported)")
            self._send({"jsonrpc": "2.0", "id": m["id"], "error": {"code": -32601, "message": "not supported"}})

    def _on_update(self, u):
        k = u.get("sessionUpdate")
        if k == "agent_message_chunk":
            self.text.append((u.get("content") or {}).get("text", ""))
        elif k == "tool_call":
            tid = u.get("toolCallId")
            self.tools[tid] = u
            self.out(f">> {u.get('name')}: {u.get('title')}")
            self._check_unasked(u)
        elif k == "tool_call_update" and u.get("status") in ("completed", "failed"):
            tc = self.tools.get(u.get("toolCallId"), {})
            self.out(f"<< {tc.get('name') or u.get('title')} {u.get('status')}")
            res = (u.get("rawOutput") or {}).get("output") if isinstance(u.get("rawOutput"), dict) else None
            if res:
                boiler = ("Created At:", "Completed At:", "Command output:", "A pre-tool hook changed")
                kept = [ln for ln in str(res).splitlines() if ln.strip() and not ln.startswith(boiler)]
                for ln in kept[:6]:
                    self.out("     | " + ln[:200])

    def _check_unasked(self, tc):
        """Writes agy makes without asking can't be stopped here, only recorded."""
        kind, name = tc.get("kind"), tc.get("name") or ""
        if kind in ("edit", "delete", "move") or name.startswith(("write", "edit", "delete", "move")):
            git_dir = os.path.join(self.workdir, ".git")
            out = [p for p in tool_paths(tc) if not inside(p, self.workdir) or inside(p, git_dir)]
            if out:
                self.violations.append({"tool": name, "paths": out, "status": tc.get("status")})
                self.out(f"VIOLATION write outside the working directory or into .git: {', '.join(out)}")

    def close(self):
        try:
            self.p.terminate()
            self.p.wait(timeout=10)
        except Exception:
            self.p.kill()


# ---------- evidence for the orchestrator ----------

def verification_command(task):
    """The brief's verification command: the lines under a '## Verification command' heading, or the
    rest of an inline 'Verification command: ...' line. None if absent or 'none'."""
    lines, cmd, grab = task.splitlines(), [], False
    for ln in lines:
        s = ln.strip()
        if grab:
            if s.startswith("#"):
                break
            if s and not s.startswith("```"):
                cmd.append(s)
            continue
        if re.fullmatch(r"#+\s*verification command:?", s, re.I):
            grab = True
            continue
        m = re.match(r"verification command:\s*(.+)", s, re.I)
        if m:
            cmd = [m.group(1)]
            break
    cmd = [c[1:-1] if len(c) > 1 and c[0] == c[-1] == "`" else c for c in cmd]
    text = "\n".join(c for c in cmd if c)
    if not text or text.lower().rstrip(".") in ("none", "n/a", "-", "no"):
        return None
    return text


def sandbox_argv(workdir):
    """bubblewrap: / read-only, no network, own PID/IPC namespaces, secrets hidden, workdir writable,
    its .git read-only (a test must not be able to plant a git hook that later runs unsandboxed)."""
    home = os.path.expanduser("~")
    argv = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
            "--unshare-net", "--unshare-pid", "--unshare-ipc", "--die-with-parent", "--new-session"]
    for d in SECRET_DIRS:
        p = os.path.join(home, d)
        if os.path.isdir(p) and not inside(workdir, os.path.realpath(p)):
            argv += ["--tmpfs", p]
    for f in SECRET_FILES:
        p = os.path.join(home, f)
        if os.path.isfile(p):
            argv += ["--ro-bind", "/dev/null", p]
    argv += ["--bind", workdir, workdir]
    git_dir = git("rev-parse", "--absolute-git-dir", check=False).strip()
    if git_dir and inside(git_dir, workdir):
        argv += ["--ro-bind", git_dir, git_dir]
    return argv + ["--chdir", workdir, "--"]


def runner_verify(cmd, workdir, run_dir):
    """Re-run the verification command in the sandbox. Returns (result, exit_code, tail):
    result is pass | fail | timeout | unavailable."""
    if not shutil.which("bwrap"):
        return "unavailable", None, "bwrap not installed"
    argv = sandbox_argv(workdir)
    env = dict(os.environ, TMPDIR="/tmp", PYTHONDONTWRITEBYTECODE="1")
    probe = subprocess.run(argv + ["true"], capture_output=True, text=True, env=env)
    if probe.returncode != 0:
        return "unavailable", None, "bwrap failed to start: " + (probe.stderr or probe.stdout).strip()[:300]
    try:
        p = subprocess.run(argv + ["bash", "-c", "set -o pipefail\n" + cmd], capture_output=True, text=True,
                           env=env, timeout=VERIFY_LIMIT)
        out, rc, res = p.stdout + p.stderr, p.returncode, ("pass" if p.returncode == 0 else "fail")
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or b"").decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        rc, res = None, "timeout"
    with open(os.path.join(run_dir, "verify.log"), "w", encoding="utf-8") as f:
        f.write(f"$ {cmd}\n{out}\n[exit {rc}]\n")
    return res, rc, "\n".join(l for l in out.splitlines() if l.strip())[-4000:]


def worker_diff(base, actual, run_dir):
    """Unified diff vs the base commit, plus new untracked files; saved to diff.patch."""
    parts = [git("diff", base, check=False)]
    tracked = set(filter(None, git("diff", "--name-only", base, check=False).split("\n")))
    for f in actual:
        if f in tracked or any(n in f for n in NOISE) or not os.path.isfile(f):
            continue
        parts.append(run(["git", "diff", "--no-index", "--", "/dev/null", f], check=False).stdout)
    patch = "".join(parts)
    with open(os.path.join(run_dir, "diff.patch"), "w", encoding="utf-8") as fh:
        fh.write(patch)
    return patch


# ---------- main ----------

def build_prompt(task, workdir, allowed, readonly, diff_note, run_id):
    if readonly:
        keys = ", ".join(json.load(open(os.path.join(SKILL_DIR, "review.schema.json")))["required"])
        return f"""{task}

---
## Reviewer protocol (from the orchestrator — follow exactly)
- Run marker: {run_id}
- You are an unattended, READ-ONLY reviewer/researcher. Do not create, edit, move or delete any file; file writes are denied.
- Nobody can answer questions: answer as best you can and put remaining doubts in "open_questions".
- Work only inside: {workdir}
{diff_note}- Do NOT run git commands.
- Only these shell commands are permitted: {' '.join(allowed)}
  Any other command, and any request to run outside the sandbox, is denied — don't try them.
- Be concrete: every finding needs a file, a line (0 if not applicable) and evidence. Report what matters, no style nitpicks. If you find nothing significant, say so.
- Your final message must be ONLY one JSON object, no prose and no code fence, with exactly these keys:
  {keys}
  findings: list of {{file, line, severity ("high"|"medium"|"low"|"info"), issue, evidence}}; confidence: "high"|"medium"|"low"; open_questions: list of strings.
"""
    keys = ", ".join(json.load(open(os.path.join(SKILL_DIR, "report.schema.json")))["required"])
    return f"""{task}

---
## Worker protocol (from the orchestrator — follow exactly)
- Run marker: {run_id}
- You are an unattended worker. Nobody will answer questions: make reasonable assumptions and list them in "uncertainties".
- Work only inside: {workdir}
- Do NOT run git commands. The orchestrator handles version control.
- Only these shell commands are permitted: {' '.join(allowed)}
  Any other command, and any request to run outside the sandbox, is denied. If you need one, stop and report status "blocked", naming it in "blockers".
- Keep changes strictly scoped to the task. Do not refactor, reformat or touch unrelated files.
- If the task gives a verification command, run it before finishing and report the result honestly.
  The orchestrator re-runs it independently and reads your diff, so an inaccurate report is caught.
- Your final message must be ONLY one JSON object, no prose and no code fence, with exactly these keys:
  {keys}
  status: "done" | "partial" | "blocked"; verification: "pass" | "fail" | "not_run";
  files_changed: paths relative to the working directory; verification_output: last ~20 lines; blockers: list of strings;
  uncertainties: list of short strings — each assumption you made where the task was ambiguous, and anything you
  changed but could not verify (edge cases not covered by tests, behavior you guessed). Empty list only if there are none.
"""


def open_watch_pane(a, workdir, run_dir):
    anchor = os.environ.get("HERDR_PANE_ID")
    if a.q or not anchor or not shutil.which("herdr"):
        return None
    p = run(["herdr", "pane", "split", anchor, "--direction", "right", "--cwd", workdir, "--no-focus"], check=False)
    try:
        pane = json.loads(p.stdout)["result"]["pane"]["pane_id"]
    except (ValueError, KeyError, TypeError):
        return None
    run(["herdr", "pane", "run", pane, f"tail -n +1 -F {shlex.quote(os.path.join(run_dir, 'live.log'))}"], check=False)
    return pane


def main():
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("-C", default=".")
    ap.add_argument("-a", action="append", default=[])
    ap.add_argument("-m", default=os.environ.get("AGY_MODEL", "gemini-4-neon-medium"))
    ap.add_argument("-t", default="15m")
    ap.add_argument("-c", default="")
    ap.add_argument("-D", action="store_true")
    ap.add_argument("-S", action="store_true")
    ap.add_argument("-R", action="store_true")
    ap.add_argument("-d", default="")
    ap.add_argument("-q", action="store_true")
    ap.add_argument("-k", action="store_true")
    ap.add_argument("-v", action="store_true")
    ap.add_argument("-V", default="")
    ap.add_argument("-L", type=int, default=200)
    ap.add_argument("-h", action="store_true")
    ap.add_argument("task", nargs="?")
    a = ap.parse_args()
    if a.h:
        print(__doc__)
        sys.exit(0)
    if not a.task:
        die("give exactly one task file, or - for stdin (see -h)")
    if a.d and not a.R:
        die("-d only works together with -R")
    if a.m.startswith("claude"):
        die("claude-* models spend the quota this skill exists to save; pick a gemini model")
    for tool in ("agy", "git"):
        if not shutil.which(tool):
            die(f"{tool} not found in PATH")
    limit = parse_duration(a.t)
    task = sys.stdin.read() if a.task == "-" else open(a.task, encoding="utf-8").read()
    if not task.strip():
        die("task is empty")
    a.verify_cmd = None if a.V.strip().lower() == "none" else (a.V.strip() or verification_command(task))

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
    if not a.R and not a.D and git("status", "--porcelain").strip():
        die("working tree is dirty; commit or stash first (or pass -D)")
    base = git("rev-parse", "HEAD").strip()

    run_id = dt.datetime.now().strftime("%Y%m%d-%H%M%S") + f"-{os.getpid()}"
    run_dir = os.path.join(root, ".agy-runs", run_id)
    os.makedirs(run_dir)

    allowed = (RO_BASE_ALLOW if a.R else BASE_ALLOW) + a.a
    if any(os.path.basename(c).startswith("python") for c in allowed) and "pytest" not in allowed:
        allowed.append("pytest")  # rtk rewrites "python3 -m pytest" to "rtk pytest"
    diff_note = ""
    if a.d:
        diff = run(["git", "diff", *shlex.split(a.d)], check=False)
        if diff.returncode != 0:
            die(f"git diff {a.d} failed: {diff.stderr.strip()}")
        if not diff.stdout.strip():
            die(f"git diff {a.d} is empty — nothing to review")
        with open(os.path.join(run_dir, "review.diff"), "w") as f:
            f.write(diff.stdout)
        diff_note = (f"- The change under review is the unified diff in: {run_dir}/review.diff  (git diff {a.d}). "
                     "Read it first; open the surrounding source files as needed.\n")
    prompt = build_prompt(task, workdir, allowed, a.R, diff_note, run_id)
    with open(os.path.join(run_dir, "prompt.md"), "w", encoding="utf-8") as f:
        f.write(prompt)
    before = snapshot() if a.R else None

    sandbox = not a.S
    mode = "plan" if a.R else "accept-edits"
    print(f"agy-acp: run {run_id} | {'READ-ONLY' if a.R else 'write'} | model {a.m} | mode {mode} | timeout {a.t} | "
          f"sandbox {'on' if sandbox else 'OFF'}{' | continuing ' + a.c if a.c else ''}", file=sys.stderr)
    print(f"agy-acp: watch live with: tail -f {run_dir}/live.log", file=sys.stderr)
    pane = open_watch_pane(a, workdir, run_dir)

    w = Worker(workdir, run_dir, sandbox, lambda tc: decide(tc, workdir, allowed, a.R, sandbox), a.v)
    w.out(f"worker started | {'READ-ONLY' if a.R else 'write'} | model {a.m} | mode {mode} | sandbox {'on' if sandbox else 'OFF'}")
    t0 = time.time()
    lines = [f"run_dir: {run_dir}"] + (["mode: READ-ONLY"] if a.R else [])
    outcome, usage, sid = "error", {}, a.c

    def setup():
        r = w.request("initialize", {"protocolVersion": 1, "clientInfo": {"name": "agy-acp", "version": "1"},
                                     "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False},
                                                            "terminal": False}}, 60)
        if "error" in r:
            return f"initialize failed: {r['error']}"
        if a.c:
            r = w.request("session/resume", {"sessionId": a.c, "cwd": workdir, "mcpServers": []}, 90)
            if "error" in r:
                r = w.request("session/load", {"sessionId": a.c, "cwd": workdir, "mcpServers": []}, 90)
        else:
            r = w.request("session/new", {"cwd": workdir, "mcpServers": []}, 90)
        if "error" in r:
            return f"opening the session failed: {r['error']}"
        res = r.get("result") or {}
        models = [m.get("modelId") for m in (res.get("models") or {}).get("availableModels") or []]
        if models and a.m not in models:
            return f"model {a.m} not offered by agy; available: {', '.join(m for m in models if not m.startswith('claude'))}"
        s = res.get("sessionId") or a.c
        for meth, params in (("session/set_mode", {"sessionId": s, "modeId": mode}),
                             ("session/set_model", {"sessionId": s, "modelId": a.m})):
            r = w.request(meth, params, 60)
            if "error" in r:
                return f"{meth} failed: {r['error']}"
        return s

    s = setup()
    if not s or not re.fullmatch(r"[0-9a-fA-F-]{8,}", str(s)):
        lines.append(f"RESULT: agy setup failed: {s}. stderr tail:\n" + open(os.path.join(run_dir, "stderr.log")).read()[-1500:])
        w.close()
        finish(lines, 12, run_dir, root, a, pane, {}, sid, t0, "", w)
    sid = s
    w.out(f"session {sid}")

    resp_q = queue.Queue()
    threading.Thread(target=lambda: resp_q.put(w.request(
        "session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": prompt}]}, limit + 60)), daemon=True).start()
    try:
        r = resp_q.get(timeout=limit)
    except queue.Empty:
        w.out("TIME LIMIT reached, cancelling the turn")
        w.notify("session/cancel", {"sessionId": sid})
        try:
            r = resp_q.get(timeout=30)
        except queue.Empty:
            r = {"error": {"message": "no response after cancel"}}
        outcome = "timeout"
    res = r.get("result") or {}
    stop = res.get("stopReason")
    u = res.get("usage") or {}
    usage = {"input_tokens": u.get("inputTokens", 0), "output_tokens": u.get("outputTokens", 0),
             "thinking_tokens": u.get("thoughtTokens", 0), "cache_read_tokens": u.get("cachedReadTokens", 0)}
    # Same convention as agy-herdr.py: total = input + output; cache reads are listed separately.
    usage["total_tokens"] = usage["input_tokens"] + usage["output_tokens"]
    if outcome != "timeout":
        outcome = "done" if stop == "end_turn" else (stop or f"error: {(r.get('error') or {}).get('message')}")
    response = "".join(w.text)
    w.out(f"FINISHED stopReason={stop} tokens={usage['total_tokens']} (cache_read {usage['cache_read_tokens']})"
          + (f" DENIED={len(w.denied)}" if w.denied else "") + (f" VIOLATIONS={len(w.violations)}" if w.violations else ""))
    w.close()
    finish(lines, None, run_dir, root, a, pane, usage, sid, t0, response, w, outcome=outcome, base=base,
           before=before, stop=stop)


def finish(lines, code, run_dir, root, a, pane, usage, sid, t0, response, w, outcome="error", base=None,
           before=None, stop=None):
    seconds = round(time.time() - t0)
    with open(os.path.join(run_dir, "result.json"), "w", encoding="utf-8") as f:
        json.dump({"conversation_id": sid, "status": str(outcome).upper(), "stop_reason": stop, "num_turns": 1,
                   "duration_seconds": seconds, "usage": usage, "response": response,
                   "denied_actions": w.denied, "violations": w.violations}, f, ensure_ascii=False)

    def done(c):
        if pane:
            if c == 0 and not a.k:
                run(["herdr", "pane", "close", pane], check=False)
            else:
                lines.append(f"watch pane {pane} kept open")
        print("\n".join(lines))
        subprocess.run([sys.executable, os.path.join(SKILL_DIR, "agy-usage.py"), "--append", run_dir, str(c), root,
                        "acp-read-only" if a.R else "acp", a.m], capture_output=True)
        sys.exit(c)

    if code is not None:
        done(code)
    lines.append(f"conversation_id: {sid}  (pass with -c{' -R' if a.R else ''} for a "
                 f"{'follow-up question' if a.R else 'fix-up round'})")
    lines.append(f"stop_reason: {stop}  seconds: {seconds}  tokens: {usage.get('total_tokens')} (in "
                 f"{usage.get('input_tokens')}, out {usage.get('output_tokens')}, cache_read {usage.get('cache_read_tokens')})")
    for d in w.denied:
        lines.append(f"DENIED: {d['title']!r} — {d['reason']}")
    for v in w.violations:
        lines.append(f"VIOLATION: {v['tool']} wrote outside the working directory without asking: {', '.join(v['paths'])}")

    if a.R:
        changed = snapshot() != before
        if changed:
            lines.append("WORKSPACE CHANGED during a read-only run! git status now:\n"
                         + git("status", "--porcelain=v1", "-uall", check=False).strip())
        if changed or w.violations:
            done(13)
        if outcome != "done":
            lines.append(f"RESULT: {outcome}")
            done(12)
        rep = extract_json(response)
        if rep is None:
            lines.append("raw answer (not JSON): " + response.strip()[:3000])
            lines.append("RESULT: no valid answer from reviewer")
            done(11 if w.denied else 12)
        if not response.strip().startswith("{"):
            lines.append("note: answer JSON extracted from surrounding text")
        lines.append(f"confidence: {rep.get('confidence')}")
        lines.append("answer:\n" + str(rep.get("answer", "")).strip())
        for f in rep.get("findings") or []:
            loc = f"{f.get('file')}:{f.get('line')}" if f.get("line") else str(f.get("file"))
            lines.append(f"- [{f.get('severity')}] {loc} — {f.get('issue')}\n    evidence: {f.get('evidence')}")
        for q in rep.get("open_questions") or []:
            lines.append(f"? {q}")
        lines.append(f"RESULT: answered, {len(rep.get('findings') or [])} finding(s), workspace unchanged"
                     + (f", {len(w.denied)} request(s) denied" if w.denied else ""))
        done(11 if w.denied else 0)

    changed = git("diff", "--name-only", base, check=False).split("\n")
    untracked = git("ls-files", "--others", "--exclude-standard", check=False).split("\n")
    actual = sorted(set(filter(None, changed + untracked)))
    lines.append("actual_changes: " + (", ".join(actual) if actual else "(none)"))
    stat = git("diff", "--stat", base, check=False).strip()
    if stat:
        lines.append("diffstat (tracked files):\n" + stat)
    if w.violations:
        lines.append("RESULT: the worker wrote outside the working directory (see VIOLATION); check those paths")
        done(13)
    if outcome != "done":
        lines.append(f"RESULT: {outcome}" + (". The task is probably too big: split it, or raise -t" if outcome == "timeout" else ""))
        done(12)
    report = extract_json(response)
    if report is None:
        lines.append("RESULT: no valid report from worker. response head: " + repr(response[:500]))
        done(11 if w.denied else 12)
    if not response.strip().startswith("{"):
        lines.append("note: report JSON extracted from surrounding text")
    st, claim = report.get("status"), report.get("verification")
    claimed = set(report.get("files_changed") or [])
    lines.append(f"worker: status={st}, claims verification={claim}")
    lines.append("summary: " + " ".join(str(report.get("summary", "")).split()))
    for u in report.get("uncertainties") or []:
        lines.append(f"? {u}")
    if "uncertainties" not in report:
        lines.append("? (worker gave no uncertainties field)")
    for b in report.get("blockers") or []:
        lines.append(f"! blocker: {b}")
    unclaimed = sorted(f for f in set(actual) - claimed if not any(n in f for n in NOISE))
    missing = sorted(claimed - set(actual))
    if unclaimed:
        lines.append("WARN changed but not reported: " + ", ".join(unclaimed))
    if missing:
        lines.append("WARN reported but not actually changed: " + ", ".join(missing))

    # Evidence 1: the diff itself (computed before the re-run, so test caches don't show up).
    patch = worker_diff(base, actual, run_dir) if actual else ""
    if patch and a.L > 0:
        pl = patch.splitlines()
        lines.append(f"diff vs {base[:10]} ({len(pl)} lines"
                     + (f", first {a.L} shown; full: {run_dir}/diff.patch" if len(pl) > a.L else "") + "):")
        lines.extend(pl[:a.L])
    elif patch:
        lines.append(f"diff: {len(patch.splitlines())} lines in {run_dir}/diff.patch")

    # Evidence 2: re-run the verification command ourselves; the worker's claim is not evidence.
    ver, how = claim, "worker's claim only"
    if a.verify_cmd and st in ("done", "partial"):
        res, rc, tail = runner_verify(a.verify_cmd, os.getcwd(), run_dir)
        cmd1 = a.verify_cmd.replace("\n", " ; ")
        if res == "unavailable":
            lines.append(f"WARN runner verification unavailable ({tail}); using the worker's claim")
        else:
            ver, how = ("pass" if res == "pass" else "fail"), "re-run by runner in sandbox"
            tl = tail.splitlines()
            lines.append(f"runner verification: {res.upper()} (exit {rc}) `{cmd1}`")
            lines.extend("  | " + l for l in (tl[-3:] if res == "pass" else tl[-25:]))
            if claim == "pass" and ver == "fail":
                lines.append("WARN worker claimed pass, but the runner's re-run FAILED (log: verify.log)")
            elif claim != "pass" and ver == "pass":
                lines.append(f"note: worker said verification={claim}; the runner's re-run passes")
    elif not a.verify_cmd:
        lines.append("note: no verification command (brief has none, or -V none); nothing re-run")
        if claim == "pass":
            how = "worker's claim only, no command to re-run"
    if ver != "pass" and report.get("verification_output"):
        vo = str(report["verification_output"]).strip().splitlines()
        lines.append("worker's verification_output (tail):")
        lines.extend("  | " + l for l in vo[-10:])

    if w.denied:
        lines.append("RESULT: denied requests (see DENIED lines)")
        done(11)
    if st != "done" or ver == "fail":
        lines.append(f"RESULT: worker status={st}, verification={ver} ({how})")
        done(10)
    lines.append(f"RESULT: done, verification={ver} ({how})")
    done(0)


if __name__ == "__main__":
    main()
