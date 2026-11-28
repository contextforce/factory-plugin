"""The dev env's integration branch: `factory/integration` = origin/<base> plus every ready PR's branch.

Plain git, run in the env checkout. Only the local branch `factory/integration` is ever reset; it is never pushed, and
a job branch or the base is never reset, deleted or pushed. A branch that conflicts is aborted and left out, never
resolved.
"""

import subprocess

BRANCH = "factory/integration"


class Failed(Exception):
    pass


def git(env, *args, check=True):
    res = subprocess.run(["git", *args], cwd=env, capture_output=True, text=True)
    if check and res.returncode:
        raise Failed(f"`git {' '.join(args)}` failed: {(res.stderr or res.stdout).strip()}")
    return res


def snapshot(env, base, branches):
    """Fetches, then {"base": origin/<base>'s head, "ready": {branch: head}} for the branches that exist on origin."""
    git(env, "fetch", "origin")
    ready = {}
    for b in branches:
        res = git(env, "rev-parse", "--verify", "-q", f"origin/{b}", check=False)
        if res.returncode == 0:
            ready[b] = res.stdout.strip()
    return {"base": git(env, "rev-parse", f"origin/{base}").stdout.strip(), "ready": ready}


def rebuild(env, base, snap):
    """Rebuilds the branch from origin/<base> and each ready branch in order. (warning, None) without changing
    anything when the env has uncommitted changes, else (None, {"commit", "conflicts": {branch: {"files",
    "branch_head", "base_head"}}})."""
    if git(env, "status", "--porcelain").stdout.strip():
        return f"the dev env {env} has uncommitted changes, so its integration branch wasn't rebuilt", None
    git(env, "switch", "-C", BRANCH, f"origin/{base}")
    conflicts = {}
    for branch, head in snap["ready"].items():
        if git(env, "merge", "--no-edit", f"origin/{branch}", check=False).returncode:
            files = git(env, "diff", "--name-only", "--diff-filter=U").stdout.split()
            git(env, "merge", "--abort")
            conflicts[branch] = {"files": files, "branch_head": head, "base_head": snap["base"]}
    return None, {"commit": git(env, "rev-parse", "HEAD").stdout.strip(), "conflicts": conflicts}
