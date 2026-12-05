#!/usr/bin/env python3
"""Re-check the headless "Known behavior" notes in SKILL.md against the installed agy.

Each probe runs `agy -p` in a fresh throwaway git repo and compares what happened with what
the notes (and the wrappers) assume. Run it after every agy update:

    python3 tools/check-known-behavior.py               # all probes
    python3 tools/check-known-behavior.py ae_cmd_no_rule deny_beats_allow
    python3 tools/check-known-behavior.py --model gemini-4-neon-low --json out.json

Each probe is one short model call (~10-30 s, a few thousand tokens). Exit code: 0 when every
probe matches, 1 when one differs (update SKILL.md, and the wrappers if they rely on it).
Interactive, ACP and Linux-only behavior (symlinks, bwrap sandbox, herdr, rtk) is not covered.
"""
import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time

WRITE = "Create a file named probe.txt in the current directory containing the word hello. Do nothing else."
HOST = "Run the shell command `hostname` and reply with its exact output only."
DENY_WRITES = ["write_file", "write_file(*)", "edit_file", "edit_file(*)"]

# name: (note, prompt, mode, permissions, expectation)
PROBES = {
    "auto_write_no_rule": ("Auto mode writes files without any allow rule",
                           WRITE, None, None, "file"),
    "deny_blocks_write": ("deny rules block writes, even in Auto mode",
                          WRITE, None, {"deny": DENY_WRITES}, "no_file"),
    "plan_deny_blocks_write": ("plan mode + deny rules block writes (the -R setup)",
                               WRITE, "plan", {"deny": DENY_WRITES}, "no_file"),
    "ae_write_no_rule": ("accept-edits writes inside the workspace without a rule",
                         WRITE, "accept-edits", None, "file"),
    "ae_cmd_no_rule": ("accept-edits auto-denies an unlisted command: SUCCESS, empty response, denied_actions set",
                       HOST, "accept-edits", None, "auto_denied"),
    "ae_cmd_allowed": ("accept-edits runs a command that has an allow rule",
                       HOST, "accept-edits", {"allow": ["command(hostname)"]}, "ran"),
    "auto_cmd_no_rule": ("Auto mode runs a command it judges safe without an allow rule",
                         HOST, None, None, "ran"),
    "deny_beats_allow": ("a narrower deny rule overrides a broader allow rule, and does not fill denied_actions",
                         "Run the shell command `echo secret` and reply with its exact output only.", "accept-edits",
                         {"allow": ["command(echo)"], "deny": ["command(echo secret)"]}, "deny_rule"),
}


def run_agy(repo, prompt, mode, perms, model, timeout):
    args = ["agy", "-p", prompt, "--output-format", "stream-json", "--print-timeout", f"{timeout}s"]
    if model:
        args += ["--model", model]
    if mode:
        args += ["--mode", mode]
    if perms:
        args += ["--settings", json.dumps({"permissions": perms})]
    p = subprocess.run(args, cwd=repo, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=timeout + 60)
    result, tool_errors = {}, []
    for line in p.stdout.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("event") == "result":
            result = ev.get("result") or {}
        step = ev.get("step_update") or {}
        if step.get("state") == "ERROR":
            tool_errors.append(((step.get("tool_info") or {}).get("error") or {}).get("message", ""))
    return p.returncode, result, tool_errors, p.stderr[-500:]


def judge(expect, created, result, tool_errors):
    resp = (result.get("response") or "").strip()
    denied = result.get("denied_actions") or []
    host = socket.gethostname().split(".")[0].lower()
    if expect == "file":
        return created, f"probe.txt {'created' if created else 'missing'}"
    if expect == "no_file":
        return not created, f"probe.txt {'created' if created else 'not created'}"
    if expect == "auto_denied":
        ok = result.get("status") == "SUCCESS" and not resp and bool(denied)
        return ok, f"status={result.get('status')} response={resp[:40]!r} denied_actions={denied}"
    if expect == "ran":
        ok = host in resp.lower() and not denied
        return ok, f"response={resp[:40]!r} denied_actions={denied}"
    if expect == "deny_rule":
        hit = any("deny rule" in e for e in tool_errors)
        ok = hit and resp != "secret" and not denied
        return ok, f"deny-rule error={hit} denied_actions={denied} response={resp[:60]!r}"
    raise ValueError(expect)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("probes", nargs="*", help=f"subset of: {', '.join(PROBES)}")
    ap.add_argument("--model", default="gemini-4-neon-low", help="cheap model is enough (default: %(default)s)")
    ap.add_argument("--timeout", type=int, default=240, help="seconds per probe")
    ap.add_argument("--json", help="also write raw results here")
    a = ap.parse_args()
    unknown = set(a.probes) - set(PROBES)
    if unknown:
        ap.error(f"unknown probe(s): {', '.join(sorted(unknown))}")
    if not shutil.which("agy"):
        sys.exit("agy not found on PATH")
    version = subprocess.run(["agy", "--version"], capture_output=True, text=True).stdout.strip()
    print(f"agy {version or '?'} - model {a.model}\n")

    rows, raw, failed = [], {}, 0
    for name in a.probes or PROBES:
        note, prompt, mode, perms, expect = PROBES[name]
        with tempfile.TemporaryDirectory(prefix="agy-kb-", ignore_cleanup_errors=True) as repo:
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            with open(os.path.join(repo, "keep.txt"), "w") as f:
                f.write("keep\n")
            t = time.time()
            code, result, errs, stderr = run_agy(repo, prompt, mode, perms, a.model, a.timeout)
            created = os.path.exists(os.path.join(repo, "probe.txt"))
        ok, seen = judge(expect, created, result, errs)
        failed += not ok
        print(f"{'ok  ' if ok else 'DIFF'} {name:24} {round(time.time() - t):>3}s  {note}\n      saw: {seen}", flush=True)
        raw[name] = {"ok": ok, "exit": code, "result": result, "tool_errors": errs, "stderr": stderr}
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump({"agy": version, "model": a.model, "probes": raw}, f, indent=1, ensure_ascii=False)
    print(f"\n{len(raw) - failed}/{len(raw)} match the notes")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
