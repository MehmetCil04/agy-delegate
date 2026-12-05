#!/usr/bin/env python3
"""Stand-in for bubblewrap: ignores the sandbox options and runs the command after "--" in the
--chdir directory. Lets the tests reach agy-acp.py's verification re-run on any Linux machine.
It is NOT a sandbox; the real isolation is bwrap's job and is not tested here."""
import os
import sys

args = sys.argv[1:]
cmd = args[args.index("--") + 1:]
if "--chdir" in args:
    os.chdir(args[args.index("--chdir") + 1])
os.execvp(cmd[0], cmd)
