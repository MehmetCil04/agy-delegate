#!/usr/bin/env python3
"""Stand-in for the Antigravity CLI, so the wrappers can be tested without agy.

It plays back a scenario from the JSON file named by $FAKE_AGY_SCENARIO and records what it
saw in $FAKE_AGY_LOG (one JSON object per line).

  agy -p PROMPT --output-format stream-json ...   headless mode used by agy-task.sh
  agy acp [--sandbox]                              ACP JSON-RPC over stdio, used by agy-acp.py

Scenario keys (all optional):
  response     final answer: a dict (sent as JSON text), a string (sent as is) or null (no answer)
  status       headless result status (default "SUCCESS")
  denied       headless: denied_actions list
  crash        headless: exit with this code before any result event
  write        list of [path, content]: files the "worker" writes (relative to its cwd)
  tools        ACP: tool calls, each {name, kind, title, rawInput, locations, ask}; with ask=true the
               client is asked for permission and the answer is logged
  stop_reason  ACP: stopReason of the prompt (default "end_turn")
"""
import json
import os
import sys

SCENARIO = json.load(open(os.environ["FAKE_AGY_SCENARIO"], encoding="utf-8"))
LOG = os.environ.get("FAKE_AGY_LOG")


def log(**kw):
    if LOG:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(kw) + "\n")


def response_text():
    r = SCENARIO.get("response")
    if r is None:
        return ""
    return r if isinstance(r, str) else json.dumps(r)


def do_writes():
    for path, content in SCENARIO.get("write") or []:
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)


def headless(argv):
    log(mode="headless", argv=argv, cwd=os.getcwd())
    emit = lambda ev: print(json.dumps(ev), flush=True)
    emit({"event": "init", "conversation_id": "conv-1", "init": {"cwd": os.getcwd()}})
    emit({"event": "step_update", "step_update": {"step_type": "tool", "state": "ACTIVE", "tool_name": "run_command",
                                                  "tool_info": {"parameters": {"CommandLine": "ls"}}}})
    do_writes()
    if "crash" in SCENARIO:
        print("agy: internal error", file=sys.stderr)
        sys.exit(SCENARIO["crash"])
    emit({"event": "step_update", "step_update": {"step_type": "agent_response", "state": "DONE",
                                                  "text_delta": response_text(), "usage": {"total_tokens": 42}}})
    emit({"event": "result", "result": {
        "conversation_id": "conv-1", "status": SCENARIO.get("status", "SUCCESS"), "num_turns": 1,
        "duration_seconds": 1, "usage": {"total_tokens": 42},
        "response": SCENARIO["response"] if isinstance(SCENARIO.get("response"), dict) else response_text(),
        "denied_actions": SCENARIO.get("denied") or []}})


class Acp:
    SID = "0123abcd-0000-4000-8000-000000000001"

    def __init__(self):
        self.nid = 1000

    def send(self, m):
        sys.stdout.write(json.dumps(m) + "\n")
        sys.stdout.flush()

    def read(self):
        line = sys.stdin.readline()
        if not line:
            sys.exit(0)
        return json.loads(line)

    def update(self, u):
        self.send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": self.SID, "update": u}})

    def ask(self, tc):
        self.nid += 1
        self.send({"jsonrpc": "2.0", "id": self.nid, "method": "session/request_permission",
                   "params": {"sessionId": self.SID, "toolCall": tc,
                              "options": [{"optionId": "yes", "kind": "allow_once"},
                                          {"optionId": "no", "kind": "reject_once"}]}})
        while True:
            m = self.read()
            if m.get("id") == self.nid and "method" not in m:
                choice = ((m.get("result") or {}).get("outcome") or {}).get("optionId")
                log(permission=tc.get("title"), answer=choice)
                return choice == "yes"

    def prompt(self, req):
        for i, t in enumerate(SCENARIO.get("tools") or []):
            tc = {k: v for k, v in t.items() if k != "ask"}
            tc.update(toolCallId=f"t{i}", sessionUpdate="tool_call", status="pending")
            self.update(tc)
            ok = self.ask(tc) if t.get("ask") else True
            self.update({"sessionUpdate": "tool_call_update", "toolCallId": f"t{i}",
                         "status": "completed" if ok else "failed"})
        do_writes()
        text = response_text()
        if text:
            # split the answer into two chunks, as agy streams it
            for part in (text[: len(text) // 2], text[len(text) // 2:]):
                self.update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": part}})
        self.send({"jsonrpc": "2.0", "id": req["id"], "result": {
            "stopReason": SCENARIO.get("stop_reason", "end_turn"),
            "usage": {"inputTokens": 30, "outputTokens": 12, "thoughtTokens": 0, "cachedReadTokens": 0}}})

    def serve(self, argv):
        log(mode="acp", argv=argv, cwd=os.getcwd())
        while True:
            m = self.read()
            method, mid = m.get("method"), m.get("id")
            if mid is None:
                continue  # notifications (session/cancel)
            log(request=method, params=m.get("params"))
            if method == "initialize":
                self.send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}})
            elif method in ("session/new", "session/resume", "session/load"):
                self.send({"jsonrpc": "2.0", "id": mid, "result": {
                    "sessionId": self.SID,
                    "models": {"availableModels": [{"modelId": "gemini-4-neon-medium"}]}}})
            elif method == "session/prompt":
                self.prompt(m)
            else:
                self.send({"jsonrpc": "2.0", "id": mid, "result": {}})


if __name__ == "__main__":
    args = sys.argv[1:]
    if args[:1] == ["acp"]:
        Acp().serve(args)
    else:
        headless(args)
