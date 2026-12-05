"""agy-acp.py end to end over ACP, with the fake agy and a fake bwrap. Checks every exit code."""
import json
import os

from conftest import report

RUN = "agy-acp.py"
BRIEF_WITH_CHECK = "# Task\nCreate ok.txt.\n\n## Verification command\n```\ntest -f ok.txt\n```\n"


def permissions(env):
    return {e["permission"]: e["answer"] for e in env.agy_log() if "permission" in e}


def test_0_done_no_verification_command(env):
    env.set(response=report(files=["new.py"]), write=[["new.py", "x = 1\n"]])
    code, out = env.run(RUN, "-V", "none")
    assert code == 0, out
    assert "RESULT: done, verification=pass (worker's claim only, no command to re-run)" in out
    assert "+x = 1" in out  # the diff is shown


def test_session_setup(env):
    env.set(response=report())
    env.run(RUN, "-V", "none")
    calls = [e for e in env.agy_log() if "request" in e]
    assert [c["request"] for c in calls] == ["initialize", "session/new", "session/set_mode", "session/set_model",
                                             "session/prompt"]
    assert calls[2]["params"]["modeId"] == "accept-edits"
    assert env.agy_log()[0]["argv"] == ["acp", "--sandbox"]
    prompt = calls[4]["params"]["prompt"][0]["text"]
    assert "Add a function." in prompt and "Worker protocol" in prompt


def test_0_runner_re_runs_the_verification(env):
    env.brief(BRIEF_WITH_CHECK)
    env.set(response=report(files=["ok.txt"]), write=[["ok.txt", "ok\n"]])
    code, out = env.run(RUN)
    assert code == 0, out
    assert "runner verification: PASS" in out
    assert "re-run by runner in sandbox" in out


def test_10_runner_re_run_fails_although_worker_claims_pass(env):
    env.brief(BRIEF_WITH_CHECK)
    env.set(response=report(verification="pass"))  # claims pass, but never created ok.txt
    code, out = env.run(RUN)
    assert code == 10, out
    assert "runner verification: FAIL" in out
    assert "WARN worker claimed pass, but the runner's re-run FAILED" in out


def test_note_when_runner_passes_but_worker_said_not_run(env):
    env.brief(BRIEF_WITH_CHECK)
    env.set(response=report(verification="not_run", files=["ok.txt"]), write=[["ok.txt", "ok\n"]])
    code, out = env.run(RUN)
    assert code == 0, out
    assert "the runner's re-run passes" in out


def test_10_partial(env):
    env.set(response=report(status="partial", blockers=["ran out of ideas"]))
    code, out = env.run(RUN, "-V", "none")
    assert code == 10, out
    assert "! blocker: ran out of ideas" in out


def test_11_denied_command(env):
    env.set(response=report(), tools=[{"name": "run_command", "kind": "execute", "title": "rm -rf build",
                                       "rawInput": {"CommandLine": "rm -rf build"}, "ask": True}])
    code, out = env.run(RUN, "-V", "none")
    assert code == 11, out
    assert "DENIED: 'rm -rf build'" in out
    assert permissions(env) == {"rm -rf build": "no"}


def test_allowed_command_is_approved(env):
    env.set(response=report(), tools=[{"name": "run_command", "kind": "execute", "title": "pytest -q",
                                       "rawInput": {"CommandLine": "pytest -q"}, "ask": True}])
    code, out = env.run(RUN, "-a", "pytest", "-V", "none")
    assert code == 0, out
    assert permissions(env) == {"pytest -q": "yes"}


def test_11_sandbox_bypass_request(env):
    env.set(response=report(), tools=[{"name": "run_command", "kind": "execute", "title": "ls",
                                       "rawInput": {"CommandLine": "ls", "BypassSandbox": True}, "ask": True}])
    code, out = env.run(RUN, "-V", "none")
    assert code == 11, out
    assert "sandbox bypass" in out


def test_11_denied_write_outside_when_asked(env, tmp_path):
    target = str(tmp_path / "elsewhere.txt")
    env.set(response=report(), tools=[{"name": "write_file", "kind": "edit", "title": "write elsewhere",
                                       "locations": [{"path": target}], "ask": True}])
    code, out = env.run(RUN, "-V", "none")
    # asked -> denied; the unasked-write check also records it, and that wins
    assert code == 13, out
    assert "outside the working directory" in out
    assert permissions(env) == {"write elsewhere": "no"}


def test_13_unasked_write_outside_the_workdir(env, tmp_path):
    target = str(tmp_path / "elsewhere.txt")
    env.set(response=report(), tools=[{"name": "write_file", "kind": "edit", "title": "write elsewhere",
                                       "locations": [{"path": target}]}])
    code, out = env.run(RUN, "-V", "none")
    assert code == 13, out
    assert "VIOLATION" in out and target in out


def test_13_unasked_write_into_dot_git(env):
    hook = os.path.join(env.repo, ".git", "hooks", "pre-commit")
    env.set(response=report(), tools=[{"name": "write_file", "kind": "edit", "title": "hook",
                                       "locations": [{"path": hook}]}])
    code, out = env.run(RUN, "-V", "none")
    assert code == 13, out
    assert "VIOLATION" in out


def test_12_empty_success_response(env):
    env.set(response=None)
    code, out = env.run(RUN, "-V", "none")
    assert code == 12, out
    assert "no valid report" in out


def test_12_broken_report(env):
    env.set(response="Done! {status: done}")
    assert env.run(RUN, "-V", "none")[0] == 12


def test_0_report_extracted_from_prose(env):
    env.set(response="All good.\n" + json.dumps(report()))
    code, out = env.run(RUN, "-V", "none")
    assert code == 0, out
    assert "note: report JSON extracted from surrounding text" in out


def test_12_turn_not_ended_normally(env):
    env.set(response=report(), stop_reason="refusal")
    code, out = env.run(RUN, "-V", "none")
    assert code == 12, out
    assert "RESULT: refusal" in out


def test_0_read_only_answer(env):
    env.set(response={"answer": "fine", "findings": [{"file": "app.py", "line": 1, "severity": "low",
                                                      "issue": "prints", "evidence": "print('hi')"}],
                      "confidence": "high", "open_questions": []})
    code, out = env.run(RUN, "-R")
    assert code == 0, out
    assert "1 finding(s), workspace unchanged" in out
    modes = [e["params"]["modeId"] for e in env.agy_log() if e.get("request") == "session/set_mode"]
    assert modes == ["plan"]


def test_11_read_only_write_request_denied(env):
    env.set(response={"answer": "a", "findings": [], "confidence": "low", "open_questions": []},
            tools=[{"name": "write_file", "kind": "edit", "title": "w",
                    "locations": [{"path": os.path.join(env.repo, "a.py")}], "ask": True}])
    code, out = env.run(RUN, "-R")
    assert code == 11, out
    assert "read-only run" in out


def test_13_read_only_workspace_changed(env):
    env.set(response={"answer": "a", "findings": [], "confidence": "low", "open_questions": []},
            write=[["oops.txt", "x\n"]])
    code, out = env.run(RUN, "-R")
    assert code == 13, out
    assert "WORKSPACE CHANGED" in out


def test_1_claude_model_refused(env):
    code, out = env.run(RUN, "-m", "claude-sonnet")
    assert code == 1 and "claude-*" in out


def test_1_dirty_tree(env):
    with open(os.path.join(env.repo, "app.py"), "a") as f:
        f.write("# dirty\n")
    code, out = env.run(RUN)
    assert code == 1 and "dirty" in out


def test_usage_log_entry(env):
    env.set(response=report())
    env.run(RUN, "-V", "none")
    with open(env.env["AGY_USAGE_LOG"]) as f:
        entry = json.loads(f.readline())
    assert entry["exit"] == 0 and entry["mode"] == "acp" and entry["total_tokens"] == 42
