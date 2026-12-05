#!/usr/bin/env python3
"""Read agy --output-format stream-json from stdin and write, into RUN_DIR:
  events.jsonl  raw events
  live.log      human-readable trace (tail -f this to watch the worker)
  result.json   the final result object (same shape as --output-format json)
With --echo the trace is also printed to stderr (for manual terminal runs).
"""
import json
import sys
import time

run_dir = sys.argv[1]
echo = "--echo" in sys.argv[2:]

raw = open(f"{run_dir}/events.jsonl", "w", encoding="utf-8")
log = open(f"{run_dir}/live.log", "w", encoding="utf-8")


def out(msg):
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    log.write(line + "\n")
    log.flush()
    if echo:
        print(line, file=sys.stderr, flush=True)


def short(text, n):
    text = str(text).strip()
    return text if len(text) <= n else text[:n] + f" ... (+{len(text) - n} chars)"


def describe(info):
    p = info.get("parameters") or {}
    for key in ("CommandLine", "TargetFile", "AbsolutePath", "FilePath", "Path", "DirectoryPath", "SearchPath", "Query"):
        if key in p:
            return f"{key}={p[key]}"
    return short(json.dumps(p, ensure_ascii=False), 200)


tokens = 0
out(f"worker started (run dir: {run_dir})")
for line in sys.stdin:
    raw.write(line)
    raw.flush()
    try:
        ev = json.loads(line)
    except ValueError:
        out("non-JSON line: " + short(line, 200))
        continue
    kind = ev.get("event")
    if kind == "init":
        out(f"conversation {ev.get('conversation_id')} | cwd {(ev.get('init') or {}).get('cwd')}")
    elif kind == "step_update":
        s = ev.get("step_update") or {}
        stype, state = s.get("step_type"), s.get("state")
        tokens += (s.get("usage") or {}).get("total_tokens") or 0
        if stype == "tool":
            info = s.get("tool_info") or {}
            name = s.get("tool_name") or info.get("name")
            if state == "ACTIVE":
                out(f">> {name}: {describe(info)}")
            else:
                dur = s.get("duration_seconds")
                res = info.get("output")
                out(f"<< {name} {state} ({dur:.1f}s)" if dur else f"<< {name} {state}")
                if res:
                    boiler = ("A pre-tool hook changed", "Created At:", "Completed At:", "Command output:")
                    kept = [ln for ln in str(res).splitlines() if ln.strip() and not ln.startswith(boiler)]
                    for ln in short("\n".join(kept), 600).splitlines()[:8]:
                        out("     | " + ln)
        elif stype == "agent_response" and state == "DONE":
            text = s.get("text_delta")
            if text and text.strip():
                out("worker says: " + short(text, 400).replace("\n", " / "))
            out(f"   (tokens so far: {tokens})")
    elif kind == "result":
        r = ev.get("result") or {}
        with open(f"{run_dir}/result.json", "w", encoding="utf-8") as f:
            json.dump(r, f, ensure_ascii=False)
        denied = r.get("denied_actions")
        out(f"FINISHED status={r.get('status')} turns={r.get('num_turns')} "
            f"seconds={round(r.get('duration_seconds') or 0)} tokens={(r.get('usage') or {}).get('total_tokens')}"
            + (f" DENIED={json.dumps(denied)}" if denied else ""))
    else:
        out(f"{kind}: " + short(json.dumps(ev, ensure_ascii=False), 300))
out("stream closed")
