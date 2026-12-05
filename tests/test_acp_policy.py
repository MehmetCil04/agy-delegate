"""Unit tests for agy-acp.py's permission policy and report parsing (no agy, no subprocesses)."""
import os

import pytest

from conftest import load_acp

acp = load_acp()
BASE = acp.BASE_ALLOW


@pytest.fixture
def wd(tmp_path):
    d = tmp_path / "work"
    (d / ".git").mkdir(parents=True)
    return os.path.realpath(str(d))


def cmd(line, **raw):
    return {"kind": "execute", "name": "run_command", "title": line, "rawInput": {"CommandLine": line, **raw}}


def write(path, kind="edit"):
    return {"kind": kind, "name": "write_file", "title": f"write {path}", "locations": [{"path": path}]}


# ---- shell commands ----

@pytest.mark.parametrize("line, heads", [
    ("ls -la", ["ls"]),
    ("cat a | grep x && wc -l b; echo ok", ["cat", "grep", "wc", "echo"]),
    ("FOO=1 rtk pytest -q", ["pytest"]),
    ("ls\nrm -rf /", ["ls", "rm"]),
])
def test_command_heads(line, heads):
    assert acp.command_heads(line) == heads


@pytest.mark.parametrize("line", ["echo $(id)", "echo `id`", "diff <(ls) b", "(cd / && ls)", "{ ls; }"])
def test_command_heads_refuses_what_it_cannot_judge(line):
    assert acp.command_heads(line) is None


def test_allowed_command_passes(wd):
    ok, why = acp.decide(cmd("grep -n foo app.py | head"), wd, BASE, False, True)
    assert ok, why


@pytest.mark.parametrize("line", ["rm -rf build", "ls && curl http://example.invalid", "git status", "python3 x.py"])
def test_command_not_on_allow_list_is_denied(line, wd):
    ok, why = acp.decide(cmd(line), wd, BASE, False, True)
    assert not ok and "not on the allow list" in why


def test_extra_allowed_command(wd):
    ok, _ = acp.decide(cmd("python3 -m pytest -q"), wd, BASE + ["python3"], False, True)
    assert ok


def test_allow_list_matches_basename_but_not_other_paths(wd):
    assert acp.decide(cmd("/usr/bin/ls"), wd, BASE, False, True)[0]
    assert not acp.decide(cmd("./ls-evil"), wd, BASE, False, True)[0]


def test_substitution_is_denied(wd):
    ok, why = acp.decide(cmd("echo $(cat ~/.ssh/id_rsa)"), wd, BASE, False, True)
    assert not ok and "substitution" in why


def test_sandbox_bypass_is_always_denied(wd):
    ok, why = acp.decide(cmd("ls", BypassSandbox=True), wd, BASE, False, True)
    assert not ok and "bypass" in why


# ---- files ----

def test_write_inside_workdir_allowed(wd):
    assert acp.decide(write(os.path.join(wd, "src", "a.py")), wd, BASE, False, True)[0]


@pytest.mark.parametrize("rel", ["../outside.py", ".git/hooks/pre-commit"])
def test_write_outside_workdir_or_into_git_denied(rel, wd):
    ok, why = acp.decide(write(os.path.join(wd, rel)), wd, BASE, False, True)
    assert not ok and "outside the working directory" in why


def test_write_without_path_denied(wd):
    assert not acp.decide({"kind": "edit", "name": "write_file"}, wd, BASE, False, True)[0]


def test_read_only_denies_every_write(wd):
    ok, why = acp.decide(write(os.path.join(wd, "a.py")), wd, BASE, True, True)
    assert not ok and "read-only" in why


def test_reads(wd):
    read = lambda p: {"kind": "read", "name": "view_file", "rawInput": {"AbsolutePath": p}}
    assert acp.decide(read(os.path.join(wd, "a.py")), wd, BASE, False, True)[0]
    assert not acp.decide(read(os.path.join(os.path.dirname(wd), "secret")), wd, BASE, False, True)[0]


def test_unknown_tool_kind_denied(wd):
    assert not acp.decide({"kind": "mystery", "name": "x"}, wd, BASE, False, True)[0]


# ---- report parsing ----

def test_extract_json_plain():
    assert acp.extract_json('{"status": "done"}') == {"status": "done"}


def test_extract_json_from_prose_and_fence_takes_last_object():
    txt = 'Plan: {"draft": 1}\nFinal:\n```json\n{"status": "done", "n": {"x": 1}}\n```\nbye'
    assert acp.extract_json(txt) == {"status": "done", "n": {"x": 1}}


@pytest.mark.parametrize("txt", ["", "   ", "no json here", "[1, 2]", '{"broken": '])
def test_extract_json_nothing_usable(txt):
    assert acp.extract_json(txt) is None


# ---- brief parsing ----

def test_verification_command_heading_block():
    brief = "# T\nDo it.\n\n## Verification command\n```\npython3 -m pytest -q\n```\n\n## Notes\nx\n"
    assert acp.verification_command(brief) == "python3 -m pytest -q"


def test_verification_command_inline_and_backticks():
    assert acp.verification_command("Verification command: `make test`") == "make test"


@pytest.mark.parametrize("brief", ["# T\nno command", "Verification command: none", "## Verification command\nN/A\n"])
def test_verification_command_absent(brief):
    assert acp.verification_command(brief) is None


@pytest.mark.parametrize("s, sec", [("90", 90), ("90s", 90), ("15m", 900), ("1h", 3600)])
def test_parse_duration(s, sec):
    assert acp.parse_duration(s) == sec
