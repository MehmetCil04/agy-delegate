#!/usr/bin/env python3
"""Cumulative usage log for agy-task.sh runs.

  agy-usage.py                      summary of all runs
  agy-usage.py --days 7             only the last 7 days
  agy-usage.py --repo myapp         only repos whose path contains "myapp"
  agy-usage.py --last 20            show the 20 most recent runs (default 10)

Internal: agy-task.sh calls `agy-usage.py --append RUN_DIR EXIT REPO MODE MODEL`.
Log file: $AGY_USAGE_LOG or ~/.local/share/agy-delegate/usage.jsonl (one JSON object per run).
Tokens are agy's own counts; no money figures, because the subscription price per token isn't known.
"""
import argparse
import collections
import datetime as dt
import json
import os
import sys

LOG = os.environ.get("AGY_USAGE_LOG") or os.path.expanduser("~/.local/share/agy-delegate/usage.jsonl")
EXIT_NAMES = {0: "ok", 10: "partial/failed", 11: "denied", 12: "error", 13: "ws-changed", 1: "precondition"}


def task_title(run_dir):
    try:
        with open(os.path.join(run_dir, "prompt.md"), encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    return line.lstrip("# ").strip()[:70]
    except OSError:
        pass
    return ""


def append(run_dir, code, repo, mode, model):
    try:
        with open(os.path.join(run_dir, "result.json"), encoding="utf-8") as f:
            res = json.loads(f.read().strip() or "{}")
    except (OSError, ValueError):
        res = {}
    u = res.get("usage") or {}
    rec = {
        "ts": dt.datetime.now().isoformat(timespec="seconds"),
        "repo": repo,
        "run_id": os.path.basename(run_dir.rstrip("/")),
        "mode": mode,
        "model": model,
        "exit": int(code),
        "status": res.get("status"),
        "seconds": round(res.get("duration_seconds") or 0, 1),
        "turns": res.get("num_turns"),
        "input_tokens": u.get("input_tokens", 0),
        "output_tokens": u.get("output_tokens", 0),
        "thinking_tokens": u.get("thinking_tokens", 0),
        "cache_read_tokens": u.get("cache_read_tokens", 0),
        "total_tokens": u.get("total_tokens", 0),
        "conversation_id": res.get("conversation_id"),
        "task": task_title(run_dir),
    }
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def fmt(n):
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def summary(days, repo_filter, last):
    if not os.path.exists(LOG):
        print(f"no runs logged yet ({LOG})")
        return
    rows = []
    with open(LOG, encoding="utf-8") as f:
        for line in f:
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    if days:
        since = dt.datetime.now() - dt.timedelta(days=days)
        rows = [r for r in rows if dt.datetime.fromisoformat(r["ts"]) >= since]
    if repo_filter:
        rows = [r for r in rows if repo_filter.lower() in (r.get("repo") or "").lower()]
    if not rows:
        print("no matching runs")
        return

    tot = sum(r["total_tokens"] for r in rows)
    wasted = sum(r["total_tokens"] for r in rows if r["exit"] != 0)
    secs = sum(r["seconds"] for r in rows)
    ok = sum(1 for r in rows if r["exit"] == 0)
    scope = f"last {days} days" if days else "all time"
    print(f"agy usage — {scope}{' — repo~' + repo_filter if repo_filter else ''}  ({LOG})")
    print(f"  runs: {len(rows)}  ok: {ok}  not ok: {len(rows) - ok}")
    print(f"  tokens: {fmt(tot)} total   (spent on runs that were not ok: {fmt(wasted)}, {100 * wasted / tot if tot else 0:.0f}%)")
    print(f"  worker time: {secs / 60:.1f} min   avg tokens per ok run: {fmt(sum(r['total_tokens'] for r in rows if r['exit'] == 0) // ok) if ok else '-'}")

    def group(key, label):
        g = collections.defaultdict(lambda: [0, 0])
        for r in rows:
            k = key(r)
            g[k][0] += 1
            g[k][1] += r["total_tokens"]
        print(f"\n  by {label}:")
        for k, (n, t) in sorted(g.items(), key=lambda kv: -kv[1][1]):
            print(f"    {fmt(t):>8}  {n:>3} runs  {k}")

    group(lambda r: os.path.basename(r.get("repo") or "?"), "repo")
    group(lambda r: f"{r['model']} ({r['mode']})", "model / mode")
    group(lambda r: EXIT_NAMES.get(r["exit"], str(r["exit"])), "result")
    group(lambda r: r["ts"][:10], "day")

    print(f"\n  last {min(last, len(rows))} runs:")
    for r in rows[-last:]:
        res = EXIT_NAMES.get(r["exit"], str(r["exit"]))
        print(f"    {r['ts'][5:16].replace('T', ' ')}  {fmt(r['total_tokens']):>7}  {r['seconds']:>5.0f}s  "
              f"{res:<14} {os.path.basename(r.get('repo') or '?'):<12} {r['task']}")


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "--append":
        append(*sys.argv[2:7])
        sys.exit(0)
    ap = argparse.ArgumentParser(description="Summarize agy-task.sh usage")
    ap.add_argument("--days", type=int, default=0)
    ap.add_argument("--repo", default="")
    ap.add_argument("--last", type=int, default=10)
    a = ap.parse_args()
    summary(a.days, a.repo, a.last)
