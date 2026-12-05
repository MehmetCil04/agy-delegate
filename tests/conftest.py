import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HERE = os.path.dirname(os.path.abspath(__file__))
POSIX = os.name == "posix" and shutil.which("bash") is not None

posix_only = pytest.mark.skipif(not POSIX, reason="the runners are bash / POSIX tools (CI runs them on Linux)")


def load_acp():
    """agy-acp.py as a module (its file name has a dash, so no plain import)."""
    spec = importlib.util.spec_from_file_location("agy_acp", os.path.join(ROOT, "agy-acp.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _wrapper(path, target):
    with open(path, "w") as f:
        f.write(f'#!/bin/sh\nexec "{sys.executable}" "{target}" "$@"\n')
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


class Env:
    """A throw-away git repo plus a fake agy (and fake bwrap) first on PATH."""

    def __init__(self, tmp):
        self.tmp = tmp
        self.repo = os.path.realpath(os.path.join(tmp, "repo"))
        os.makedirs(self.repo)
        _git(self.repo, "init", "-q")
        with open(os.path.join(self.repo, "app.py"), "w") as f:
            f.write("print('hi')\n")
        _git(self.repo, "add", ".")
        _git(self.repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "init")

        self.bin = os.path.join(tmp, "bin")
        os.makedirs(self.bin)
        _wrapper(os.path.join(self.bin, "agy"), os.path.join(HERE, "fake_agy.py"))
        _wrapper(os.path.join(self.bin, "bwrap"), os.path.join(HERE, "fake_bwrap.py"))
        # agy-task.sh calls python3 by name: make it the interpreter running the tests
        with open(os.path.join(self.bin, "python3"), "w") as f:
            f.write(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        os.chmod(os.path.join(self.bin, "python3"), 0o755)

        self.scenario = os.path.join(tmp, "scenario.json")
        self.log = os.path.join(tmp, "agy.log")
        self.task = os.path.join(tmp, "task.md")
        with open(self.task, "w") as f:
            f.write("# Task\nAdd a function.\n")
        home = os.path.join(tmp, "home")
        os.makedirs(home)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("HERDR", "AGY_"))}
        self.env.update(PATH=self.bin + os.pathsep + os.environ.get("PATH", ""), HOME=home,
                        FAKE_AGY_SCENARIO=self.scenario, FAKE_AGY_LOG=self.log,
                        AGY_USAGE_LOG=os.path.join(tmp, "usage.jsonl"))

    def set(self, **scenario):
        with open(self.scenario, "w") as f:
            json.dump(scenario, f)

    def brief(self, text):
        with open(self.task, "w") as f:
            f.write(text)

    def run(self, runner, *args, task=None):
        cmd = [os.path.join(ROOT, runner), "-C", self.repo, *args, task or self.task]
        if runner.endswith(".sh"):
            cmd = ["bash"] + cmd
        else:
            cmd = [sys.executable] + cmd
        p = subprocess.run(cmd, capture_output=True, text=True, env=self.env, timeout=120)
        return p.returncode, p.stdout + p.stderr

    def agy_log(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log) as f:
            return [json.loads(l) for l in f if l.strip()]


@pytest.fixture
def env(tmp_path):
    if not POSIX:
        pytest.skip("the runners are bash / POSIX tools (CI runs them on Linux)")
    return Env(str(tmp_path))


def report(status="done", verification="pass", files=(), **extra):
    r = {"status": status, "summary": "did it", "files_changed": list(files), "verification": verification,
         "verification_output": "1 passed", "blockers": [], "uncertainties": []}
    r.update(extra)
    return r
