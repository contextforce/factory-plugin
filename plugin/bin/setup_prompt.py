"""Setup prompts: the plain text in a roster agent's Setup, read by Claude Code (bin/job) and Hermes machines.

Only two line forms act: `install skill <name> from github.com/<owner>/<repo>[/<path>]` and
`needs MCP server(s) <a>, <b>`. Every other line is guidance, shown and never run, and nothing fetched is run.
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import control_room  # sibling module in the plugin's bin/

INSTALL = re.compile(r"(?i:install\s+skill)\s+(\S+)\s+(?i:from)\s+(?i:(?:https://)?github\.com)/(\S+)")
MCP = re.compile(r"(?i:needs\s+mcp\s+servers?)\s+(.+)")
SKILL = re.compile(r"[a-z0-9-]{1,32}")
OWNER = re.compile(r"[A-Za-z0-9-]{1,39}")
REPO = re.compile(r"[A-Za-z0-9._-]{1,100}")
SEGMENT = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*")
MCP_NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")
MARKER = ".factory-source"
TIMEOUT = 120


def _skill(m):
    """The skill an `install skill` match names, or None when any part fails its check."""
    name, parts = m[1], m[2].removesuffix("/").split("/")
    if not SKILL.fullmatch(name) or name == "factory" or len(parts) < 2:
        return None
    owner, repo, path = parts[0], parts[1], parts[2:]
    if not OWNER.fullmatch(owner) or not REPO.fullmatch(repo) or repo in {".", ".."}:
        return None
    if not all(SEGMENT.fullmatch(p) for p in path):
        return None
    return {"name": name, "owner": owner, "repo": repo, "path": "/".join(path)}


def _mcp(m):
    """The MCP server names a `needs MCP servers` match lists, or None when any fails its check."""
    names = re.split(r"\s*,\s*(?:and\s+)?|\s+and\s+", m[1].strip())
    return names if all(MCP_NAME.fullmatch(n) for n in names) else None


def parse(text):
    """{"skills": [{name, owner, repo, path}], "mcp": [names], "guidance": [lines]} from a Setup's text."""
    out = {"skills": [], "mcp": [], "guidance": []}
    for raw in (text if isinstance(text, str) else "").splitlines():
        line = raw.replace("`", "").strip()
        line = line[2:].strip() if line[:2] in {"- ", "* "} else line
        if not line:
            continue
        install, mcp = INSTALL.fullmatch(line), MCP.fullmatch(line)
        skill = install and _skill(install)
        names = mcp and _mcp(mcp)
        if skill and all(s["name"] != skill["name"] for s in out["skills"]):
            out["skills"].append(skill)
        elif names:
            out["mcp"] += [n for n in dict.fromkeys(names) if n not in out["mcp"]]
        else:
            out["guidance"].append(raw.strip())
    return out


def _warn(message):
    print(f"setup: {message}", file=sys.stderr)


def _source(skill):
    return "/".join(p for p in (skill["owner"], skill["repo"], skill["path"]) if p)


def install(skill, skills_dir, run=subprocess.run):
    """Installs or updates one parsed skill at <skills_dir>/<name> from its source's HEAD; True when it is in place.
    Any failure warns on stderr and leaves an existing copy as it is."""
    name, skills_dir = skill["name"], Path(skills_dir)
    dest, url = skills_dir / name, f"https://github.com/{skill['owner']}/{skill['repo']}.git"
    if dest.exists() and not (dest / MARKER).is_file():
        _warn(f"skill {name}: {dest} was installed by hand; leaving it as it is")
        return False
    kw = {"capture_output": True, "text": True, "timeout": TIMEOUT, "env": {**os.environ, "GIT_TERMINAL_PROMPT": "0"}}
    try:
        res = run(["git", "ls-remote", url, "HEAD"], **kw)
        sha = res.stdout.split()[0] if res.returncode == 0 and res.stdout.split() else None
        if not sha:
            _warn(f"skill {name}: can't read the HEAD of {url}")
            return False
        want = f"{_source(skill)}@{sha}"
        if (dest / MARKER).is_file() and (dest / MARKER).read_text().strip() == want:
            return True
        with tempfile.TemporaryDirectory() as tmp:
            clone = Path(tmp) / "clone"
            res = run(["git", "clone", "--depth", "1", "--no-recurse-submodules", url, str(clone)], **kw)
            if res.returncode:
                _warn(f"skill {name}: git clone {url} failed")
                return False
            segments = skill["path"].split("/") if skill["path"] else []
            src = clone.joinpath(*segments)
            if not src.resolve().is_relative_to(clone.resolve()):
                _warn(f"skill {name}: {skill['path']} is outside the repo")
                return False
            if not (src / "SKILL.md").is_file():
                _warn(f"skill {name}: {_source(skill)} has no SKILL.md")
                return False
            # Each folder on the way down to the skill, and everything under it (os.walk never follows a link).
            if any(clone.joinpath(*segments[:i]).is_symlink() for i in range(1, len(segments) + 1)) or any(
                    os.path.islink(os.path.join(d, f)) for d, dirs, files in os.walk(src) for f in dirs + files):
                _warn(f"skill {name}: {_source(skill)} holds a symlink; refusing it")
                return False
            new, old = skills_dir / f".{name}.factory-new", skills_dir / f".{name}.factory-old"
            skills_dir.mkdir(parents=True, exist_ok=True)
            for d in (new, old):
                shutil.rmtree(d, ignore_errors=True)
            shutil.copytree(src, new, ignore=shutil.ignore_patterns(".git"))
            (new / MARKER).write_text(want + "\n")
            if dest.exists():
                dest.rename(old)
            try:
                new.rename(dest)
            except OSError:
                if old.exists():
                    old.rename(dest)
                raise
            shutil.rmtree(old, ignore_errors=True)
    except (OSError, subprocess.SubprocessError) as e:
        _warn(f"skill {name}: {e}")
        return False
    print(f"setup: installed skill {name} from {want}", file=sys.stderr)
    return True


def roster_types(agents):
    """The roster's types, sorted."""
    return sorted({a["type"] for a in agents if isinstance(a.get("type"), str)})


def missing(agent_type, agents, can_run, skills_dir, mcp_names):
    """Why this machine isn't set up for a roster type, or None when it is."""
    if not control_room.ROLE.fullmatch(agent_type):
        return "not a role name (a-z, 0-9 and -)"
    if not can_run(agent_type):
        return f"no agent or skill named {agent_type} here"
    for a in agents:
        if a.get("type") != agent_type:
            continue
        setup = parse(a.get("setup"))
        for s in setup["skills"]:
            if not (Path(skills_dir) / s["name"] / "SKILL.md").is_file():
                return f"skill {s['name']} for {a['name']} is not installed"
        for m in setup["mcp"]:
            if m not in mcp_names:
                return f"MCP server {m} for {a['name']} is missing"
    return None


def ready_types(agents, can_run, skills_dir, mcp_names):
    """The roster types this machine is set up for: it can run them, and every agent of the type has the skills and
    MCP servers its Setup names."""
    return {t for t in roster_types(agents) if missing(t, agents, can_run, skills_dir, mcp_names) is None}


def apply(agents, candidate, skills_dir, mcp_names, out, run=subprocess.run):
    """Installs the skills named in the Setup of every agent of a candidate type, and writes each missing MCP server
    and guidance line to `out`. A type is a candidate when candidate(type) is true or its Setup installs a skill named
    after it, so a fresh machine can pick up a new type."""
    setups = [(a, parse(a.get("setup"))) for a in agents if isinstance(a.get("type"), str)
              and control_room.ROLE.fullmatch(a["type"])]
    named = {a["type"] for a, setup in setups if any(s["name"] == a["type"] for s in setup["skills"])}
    done = {}
    for a, setup in setups:
        if a["type"] not in named and not candidate(a["type"]):
            continue
        for s in setup["skills"]:
            if s["name"] in done:
                if done[s["name"]] != _source(s):
                    print(f"setup for {a['name']}: skill {s['name']} already comes from {done[s['name']]}", file=out)
                continue
            done[s["name"]] = _source(s)
            install(s, skills_dir, run)
        for m in setup["mcp"]:
            if m not in mcp_names:
                print(f"missing MCP server {m} for {a['name']}", file=out)
        for line in setup["guidance"]:
            print(f"setup guidance for {a['name']}: {line}", file=out)
