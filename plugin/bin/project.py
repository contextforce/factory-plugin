"""Find the project the factory scripts work on: the main checkout of the git
repository around the working directory, even when run from a job worktree.
"""

import contextlib
import fcntl
import functools
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import control_room  # sibling module in the plugin's bin/

STATES = Path.home() / ".config" / "software-factory" / "factories"  # <owner>/<repo>/<name>.json: each factory's state


def root(cwd=None):
    # --git-common-dir is the main checkout's .git from a worktree too; --show-toplevel isn't
    res = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                         cwd=cwd, capture_output=True, text=True)
    if res.returncode != 0:
        sys.exit(f"{Path(sys.argv[0]).name}: not inside a git repository ({Path(cwd or '.').resolve()})")
    return Path(res.stdout.strip()).resolve().parent


TYPES = {"simple": "main", "staged": "dev"}


def base(config):
    """The branch jobs branch from and merge into: project_type's, else an older config's base_branch, else main."""
    kind = config.get("project_type")
    if kind is None:
        return config.get("base_branch", "main")
    if kind not in TYPES:
        sys.exit(f"{Path(sys.argv[0]).name}: factory/config.json project_type is {kind!r}; use \"simple\" or \"staged\"")
    return TYPES[kind]


def name():
    """This factory's name: FACTORY_NAME, else default. It names files, a launchd label and claims, so it is checked."""
    n = os.environ.get("FACTORY_NAME") or "default"
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", n):
        sys.exit(f"{Path(sys.argv[0]).name}: FACTORY_NAME {n!r} isn't 1 to 32 letters, digits, _ or -")
    return n


@functools.cache
def _project(repo):
    return control_room.origin_project(repo) or f"local/{Path(repo).name}"


def state_dir(repo):
    """The folder of this repo's factory state files: STATES/<owner>/<repo>, or STATES/local/<folder> without an origin."""
    return STATES / _project(repo)


def read_state(repo):
    """This factory's state ({} before it has any): its env, Herdr pane, watcher fingerprint and claude -p pid."""
    try:
        data = json.loads((state_dir(repo) / f"{name()}.json").read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


@contextlib.contextmanager
def state(repo):
    """This factory's state to change, locked; written back when the block ends without an exception."""
    folder = state_dir(repo)
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / f".{name()}.lock", "w") as lock:  # hidden, so ports() counts only the state files
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = read_state(repo)
        yield data
        tmp = folder / f".{name()}.tmp"
        tmp.write_text(json.dumps(data, indent=2) + "\n")
        tmp.replace(folder / f"{name()}.json")


def ports(repo, config):
    """The env's three ports (tester, reviewer-ux, reviewer-ui): base + step * k, +1 and +2, with k this factory's
    number in ls order of the state folder's files, from 1."""
    files = sorted(p.name for p in state_dir(repo).glob("*.json"))
    k = files.index(f"{name()}.json") + 1 if f"{name()}.json" in files else len(files) + 1
    first = config["ports"]["base"] + config["ports"]["step"] * k
    return first, first + 1, first + 2
