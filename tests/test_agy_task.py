"""agy-task.sh end to end, with the fake agy in place of the real one. Checks every exit code."""
import json
import os

from conftest import report

RUN = "agy-task.sh"


def test_0_done_and_verified(env):
    env.set(response=report(files=["new.py"]), write=[["new.py", "x = 1\n"]])
    code, out = env.run(RUN)
    assert code == 0, out
    assert "RESULT: done, verification=pass" in out
    assert "actual_changes: new.py" in out
    assert "WARN" not in out


def test_0_report_as_string_inside_prose(env):
    env.set(response="Here is my report:\n```json\n" + json.dumps(report()) + "\n```")
    code, out = env.run(RUN)
    assert code == 0, out
    assert "note: report JSON extracted from surrounding text" in out


def test_0_verification_not_run_counts_as_done(env):
    env.set(response=report(verification="not_run"))
    assert env.run(RUN)[0] == 0


def test_worker_gets_the_protocol_and_allow_list(env):
    env.set(response=report())
    env.run(RUN, "-a", "pytest")
    call = env.agy_log()[0]
    prompt = call["argv"][call["argv"].index("-p") + 1]
    assert "Add a function." in prompt and "Worker protocol" in prompt
    assert "pytest" in prompt.split("Only these shell commands are permitted:")[1].splitlines()[0]
    settings = json.loads(call["argv"][call["argv"].index("--settings") + 1])
    allow = settings["permissions"]["allow"]
    assert "command(pytest)" in allow and "command(rtk pytest)" in allow
    assert not any("git" in r for r in allow)
    assert "--sandbox" in call["argv"]


def test_unreported_change_is_flagged(env):
    env.set(response=report(files=[]), write=[["sneaky.py", "1\n"]])
    code, out = env.run(RUN)
    assert code == 0
    assert "WARN changed but not reported: sneaky.py" in out


def test_10_partial(env):
    env.set(response=report(status="partial"))
    code, out = env.run(RUN)
    assert code == 10, out
    assert "worker status=partial" in out


def test_10_blocked(env):
    env.set(response=report(status="blocked", blockers=["needs npm"]))
    assert env.run(RUN)[0] == 10


def test_10_verification_failed(env):
    env.set(response=report(verification="fail"))
    code, out = env.run(RUN)
    assert code == 10, out
    assert "verification=fail" in out


def test_11_denied_command(env):
    env.set(response=report(), denied=["run_command"])
    code, out = env.run(RUN)
    assert code == 11, out
    assert "DENIED" in out


def test_11_denied_and_no_report(env):
    env.set(response="", denied=["run_command"])
    assert env.run(RUN)[0] == 11


def test_12_empty_success_response(env):
    env.set(response="", status="SUCCESS")
    code, out = env.run(RUN)
    assert code == 12, out
    assert "no valid report" in out


def test_12_broken_report(env):
    env.set(response='I could not finish {"status": "done", ')
    assert env.run(RUN)[0] == 12


def test_12_agy_crash_without_result(env):
    env.set(crash=3)
    code, out = env.run(RUN)
    assert code == 12, out
    assert "agy failed" in out and "internal error" in out


def test_0_read_only_answer(env):
    env.set(response={"answer": "looks fine", "findings": [], "confidence": "high", "open_questions": []})
    code, out = env.run(RUN, "-R")
    assert code == 0, out
    assert "workspace unchanged" in out
    argv = env.agy_log()[0]["argv"]
    assert argv[argv.index("--mode") + 1] == "plan"
    deny = json.loads(argv[argv.index("--settings") + 1])["permissions"]["deny"]
    assert "write_file" in deny and "edit_file" in deny


def test_13_read_only_workspace_changed(env):
    env.set(response={"answer": "x", "findings": [], "confidence": "low", "open_questions": []},
            write=[["oops.txt", "changed\n"]])
    code, out = env.run(RUN, "-R")
    assert code == 13, out
    assert "WORKSPACE CHANGED" in out and "oops.txt" in out


def test_12_read_only_no_answer(env):
    env.set(response="")
    assert env.run(RUN, "-R")[0] == 12


def test_read_only_review_diff_is_saved(env):
    with open(os.path.join(env.repo, "app.py"), "a") as f:
        f.write("print('more')\n")
    env.set(response={"answer": "ok", "findings": [], "confidence": "high", "open_questions": []})
    code, out = env.run(RUN, "-R", "-d", "HEAD")
    assert code == 0, out
    runs = os.listdir(os.path.join(env.repo, ".agy-runs"))
    with open(os.path.join(env.repo, ".agy-runs", runs[0], "review.diff")) as f:
        assert "print('more')" in f.read()


def test_1_dirty_tree(env):
    with open(os.path.join(env.repo, "app.py"), "a") as f:
        f.write("# dirty\n")
    env.set(response=report())
    code, out = env.run(RUN)
    assert code == 1 and "dirty" in out
    assert env.agy_log() == []  # agy never started


def test_dirty_tree_allowed_with_D(env):
    with open(os.path.join(env.repo, "app.py"), "a") as f:
        f.write("# dirty\n")
    env.set(response=report(files=["app.py"]))
    assert env.run(RUN, "-D")[0] == 0


def test_1_not_a_git_repo(env, tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    env.repo = str(plain)
    env.set(response=report())
    code, out = env.run(RUN)
    assert code == 1 and "not a git repo" in out


def test_1_empty_task(env):
    env.brief("   \n")
    code, out = env.run(RUN)
    assert code == 1 and "task is empty" in out


def test_1_diff_needs_read_only(env):
    code, out = env.run(RUN, "-d", "HEAD")
    assert code == 1 and "-d only works together with -R" in out


def test_run_dir_and_usage_log(env):
    env.set(response=report())
    env.run(RUN)
    run_dir = os.path.join(env.repo, ".agy-runs")
    (rid,) = os.listdir(run_dir)
    files = set(os.listdir(os.path.join(run_dir, rid)))
    assert {"prompt.md", "events.jsonl", "live.log", "result.json"} <= files
    with open(os.path.join(env.repo, ".git", "info", "exclude")) as f:
        assert ".agy-runs/" in f.read().split("\n")
    with open(env.env["AGY_USAGE_LOG"]) as f:
        entry = json.loads(f.readline())
    assert entry["exit"] == 0 and entry["mode"] == "write" and entry["total_tokens"] == 42
