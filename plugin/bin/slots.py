"""The factory's dev env: one treehouse slot, opened as a Herdr workspace, for the factory's whole life.

A repo has a pool when `treehouse status` lists a worktree and `herdr worktree list` works. `job env start` leases one
slot for the factory (lease holder `factory:<name>`) and opens it in Herdr as `   └ 🏭 <name> env` right after the
workspace of the pane that runs it and that workspace's children (Herdr's sidebar nests by label alone), with no dev
servers and no Claude. It only ever holds the local branch `factory/integration` (integration.py): `job` rebuilds it
and restarts the dev servers on it (start_servers: when the slot has a tmux-worktree.yaml and the tmux-worktrees
launcher is installed, the launcher adds them in its managed mode; stop_servers when no PR is ready). Gates, the tester
and the reviewers run in their job's worktree. `job env stop` returns it. It only ever uses a slot
treehouse listed as available and leased to it, so slots the owner works in (leased or in use) are never opened,
changed or returned. A job from before the env may still hold a slot of its own (`job.json` `slot`), which close_slot
returns when the job finishes; `job watch` returns leftover leases of finished or vanished jobs when they are clean and
pushed. Every return goes through shut: servers, then the root pane's agent, then the workspace, then treehouse.
"""

import json
import os
import shlex
import signal
import socket
import subprocess
import sys
from pathlib import Path

CHILD = "   └ "  # the env sits under the repo workspace, itself labelled `└ <repo>` under the owner's home workspace
HOLDS = {"ux", "ui"}  # a job with one of these reviewers gets the tester


class Failed(Exception):
    pass


def run(cmd, cwd, check=True, env=None):
    try:
        res = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, env=env and {**os.environ, **env})
    except FileNotFoundError as e:
        res = subprocess.CompletedProcess(cmd, 127, "", str(e))
    if check and res.returncode:
        raise Failed(f"`{shlex.join(cmd)}` failed: {(res.stderr or res.stdout).strip()}")
    return res


def herdr(repo, *args):
    """A herdr command's `result` JSON."""
    return json.loads(run(["herdr", *args], repo).stdout)["result"]


def same(a, b):
    return Path(a).resolve() == Path(b).resolve()


def parents():
    """Every process's parent pid, by pid."""
    lines = run(["ps", "-A", "-o", "pid=,ppid="], "/", check=False).stdout.splitlines()
    return dict(tuple(map(int, line.split())) for line in lines)


def ancestors():
    """This process's pid and its parents'."""
    parent = parents()
    pid, seen = os.getpid(), set()
    while pid and pid not in seen:
        seen.add(pid)
        pid = parent.get(pid)
    return seen


def own_pane(repo):
    """(the Herdr pane whose shell runs this process, None), or (None, why not). Asks Herdr instead of reading
    HERDR_PANE_ID, HERDR_TAB_ID and HERDR_WORKSPACE_ID, which keep a pane's old ids after it moves."""
    mine = ancestors()
    try:
        hits = [p for p in herdr(repo, "pane", "list")["panes"]
                if herdr(repo, "pane", "process-info", "--pane", p["pane_id"])["process_info"]["shell_pid"] in mine]
    except (Failed, ValueError, LookupError, TypeError) as e:
        return None, f"couldn't read Herdr's panes ({e})"
    if len(hits) != 1:
        return None, f"{len(hits)} Herdr panes run this process"
    return hits[0], None


def launcher():
    """The tmux-worktrees skill's Herdr launcher, or None when it isn't installed."""
    path = Path(os.environ.get("TMUX_WORKTREES_HERDR_SCRIPT")
                or Path.home() / ".claude" / "skills" / "tmux-worktrees" / "scripts" / "herdr-worktrees.sh")
    return path if path.is_file() else None


def pool(repo):
    """True when treehouse has a pool for the repo and Herdr is running."""
    status = run(["treehouse", "status"], repo, check=False)
    if status.returncode or "No worktrees in pool." in status.stdout + status.stderr:
        return False
    return run(["herdr", "worktree", "list", "--cwd", str(repo)], repo, check=False).returncode == 0


def available(repo):
    """The slots `treehouse status` lists as available."""
    rows = (line.split(None, 2) for line in run(["treehouse", "status"], repo, check=False).stdout.splitlines())
    return [os.path.expanduser(r[2].strip()) for r in rows if len(r) == 3 and r[1] == "available"]


def leased(repo):
    """(path, holder) for each slot `treehouse status` lists as leased; holder is None when it shows none."""
    found = []
    for line in run(["treehouse", "status"], repo, check=False).stdout.splitlines():
        r = line.split(None, 2)
        if len(r) == 3 and r[1] == "leased":
            path, _, held = r[2].partition("  (held by ")
            found.append((os.path.expanduser(path.strip()), held.rstrip(")").strip() or None))
    return found


def lease(repo, holder):
    """(slot path, None), or (None, why not). Only a slot that was available: any other is left leased and untouched,
    because `treehouse return` would kill the processes in it."""
    free = available(repo)
    if not free:
        return None, "no available treehouse slot"
    res = run(["treehouse", "get", "--lease", "--lease-holder", holder], repo, check=False)
    path = res.stdout.strip()
    if res.returncode or not path:
        return None, f"no free treehouse slot ({(res.stderr or res.stdout).strip() or f'exit {res.returncode}'})"
    if not any(same(path, p) for p in free):
        return None, f"treehouse leased slot {path}, which wasn't available, so it was left alone"
    return path, None


def ui_job(job):
    """True when the job's reviewers include ux or ui: the tester runs for it."""
    return bool(HOLDS & set((job.get("agents") or {}).get("reviewers") or ()))


def depth(label):
    """How deep Herdr's sidebar shows a workspace: the column of its └, or -1 at the top level."""
    return label.find("└")


def api(repo, method, params):
    """One call on the Herdr session's socket API, for what the CLI lacks (workspace.move)."""
    session = os.environ.get("HERDR_SESSION") or "default"
    sessions = json.loads(run(["herdr", "session", "list", "--json"], repo).stdout)["sessions"]
    path = next((s["socket_path"] for s in sessions if s["name"] == session), None)
    if not path:
        raise Failed(f"no Herdr session {session}")
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(5)
        sock.connect(path)
        sock.sendall((json.dumps({"id": "factory", "method": method, "params": params}) + "\n").encode())
        reply = json.loads(sock.makefile().readline())
    if "error" in reply:
        raise Failed(f"herdr {method} failed: {reply['error']}")


def place(repo, workspace, parent):
    """Moves workspace to right after parent and parent's children, where the sidebar shows it nested."""
    others = [w for w in herdr(repo, "workspace", "list")["workspaces"] if w["workspace_id"] != workspace]
    i = [w["workspace_id"] for w in others].index(parent)
    top = depth(others[i].get("label") or "")
    i += 1
    while i < len(others) and depth(others[i].get("label") or "") > top:
        i += 1
    api(repo, "workspace.move", {"workspace_id": workspace, "insert_index": i})


def open_env(repo, path, name):
    """Opens the slot in Herdr as the factory's env, with no dev servers and no Claude; returns the workspace id.
    Raises Failed when a step fails."""
    me, why = own_pane(repo)
    if why:
        print(f"{why}, so the env {path} opens under the repo's Herdr workspace", file=sys.stderr)
    parent = ["--workspace", me["workspace_id"]] if me else ["--cwd", str(repo)]
    workspace = herdr(repo, "worktree", "open", *parent, "--path", path, "--label", f"{CHILD}🏭 {name} env",
                      "--no-focus")["workspace"]["workspace_id"]
    if me:
        try:
            place(repo, workspace, me["workspace_id"])
        except (Failed, OSError, ValueError, LookupError, TypeError) as e:  # only the sidebar order; the env still works
            print(f"couldn't place the env {path} under its repo workspace ({e})", file=sys.stderr)
    return workspace


def root_pane(repo, workspace):
    return herdr(repo, "pane", "list", "--workspace", workspace)["panes"][0]


def start_servers(repo, env):
    """Starts the env's dev servers with the tmux-worktrees launcher; False when the slot has no tmux-worktree.yaml or
    the launcher isn't installed. Raises Failed when the launcher fails."""
    script, path = launcher(), env["path"]
    if not script or not (Path(path) / "tmux-worktree.yaml").is_file():
        return False
    root = root_pane(repo, env["workspace_id"])
    # The launcher reads the yaml and adds one pane per service, on the slot's offset ports.
    run(["bash", str(script), path], path, env={
        "HERDR_WT_MODE": "managed", "HERDR_WT_SESSION": os.environ.get("HERDR_SESSION") or "default",
        "HERDR_WT_WORKSPACE_ID": env["workspace_id"], "HERDR_WT_TAB_ID": root["tab_id"],
        "HERDR_WT_MAIN_PANE_ID": root["pane_id"]})
    return True


def stop_servers(repo, workspace):
    """Closes every pane of the env's workspace but its root, which are the servers the launcher added."""
    for pane in herdr(repo, "pane", "list", "--workspace", workspace)["panes"][1:]:
        run(["herdr", "pane", "close", pane["pane_id"]], repo)


def end_agent(repo, workspace):
    """SIGTERMs the descendants of the root pane's shell: a legacy job's Claude, or anything else started there."""
    root = root_pane(repo, workspace)["pane_id"]
    shell = herdr(repo, "pane", "process-info", "--pane", root)["process_info"]["shell_pid"]
    parent, mine = parents(), {shell}
    while True:
        more = {pid for pid, ppid in parent.items() if ppid in mine} - mine
        if not more:
            break
        mine |= more
    for pid in mine - {shell}:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass  # it already ended


def shut(repo, path, workspace=None):
    """Stops the slot's servers, ends the agent in its root pane, closes its Herdr workspace (all skipped without a
    workspace id), then returns it to treehouse. Each step runs even when one before failed: the owner may have closed
    the workspace already. A note when the return failed, else None."""
    if workspace:
        for step in (stop_servers, end_agent):
            try:
                step(repo, workspace)
            except (Failed, ValueError, LookupError, TypeError) as e:
                print(f"slot {path}: {step.__name__} failed ({e})", file=sys.stderr)
        run(["herdr", "workspace", "close", workspace], repo, check=False)
    returned = run(["treehouse", "return", path], repo, check=False)
    if returned.returncode:
        return f"slot {path} wasn't returned to treehouse: {(returned.stderr or returned.stdout).strip()}"
    return None


def release(repo, path):
    """After a failed open: returns the slot. A note on what happened."""
    note = shut(repo, path)
    return f"; {note}" if note else "; returned it"


def unsaved(path):
    """Why the slot holds work that returning it would lose, or None when it is clean and its HEAD is on origin."""
    status = run(["git", "status", "--porcelain"], path, check=False)
    if status.returncode:
        return f"git status failed there ({(status.stderr or status.stdout).strip()})"
    if status.stdout.strip():
        return "it has uncommitted changes"
    pushed = run(["git", "branch", "-r", "--contains", "HEAD"], path, check=False)
    if pushed.returncode or not pushed.stdout.strip():
        return "its HEAD isn't on origin"
    return None


def close_slot(repo, slot, branch=None):
    """Shuts the slot (servers, agent, workspace, then treehouse return) and deletes a legacy job's branch.
    Returns a note to log when it kept the slot or couldn't return it, else None."""
    path = slot["path"]
    status = run(["git", "status", "--porcelain"], path, check=False)
    if status.returncode:
        return f"slot {path} kept open: git status failed there ({(status.stderr or status.stdout).strip()})"
    if status.stdout.strip():
        return f"slot {path} kept open: it has uncommitted changes"
    run(["git", "switch", "--detach"], path)
    note = shut(repo, path, slot.get("workspace_id"))
    if branch:
        run(["git", "branch", "-D", branch], repo, check=False)
    return note
