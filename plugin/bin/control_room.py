"""Log in to the factory control room, and push a job's changed files to it.

The one machine credential is an account API key (made on the control room's API
keys tab, or by `login_key`), saved mode 600 in ~/.config/software-factory/credentials.
`login_key` (`job login`) runs the control room's device login: it prints a code,
opens the approval page in the browser, and saves the account key, scoped to this
repo's project, in {"<url>": {"projects": {"<owner>/<repo>": "<key>"}}}; `job login
--wait` polls again. Each save keeps everything else in the file; an old
{"<url>": "<key>"} entry moves to "key".

Pushing is optional: it runs only when config.json has `control_room` and a key
is found. The sources are tried in order: the saved key for this repo's project,
then the URL's single key ("key", or an old string entry). Nothing else (no
environment variable, no factory/.env, no saved GitHub token) is ever read.
When the control room answers 401, the same request is retried with the next
source. A failed push warns and never fails the factory; the next push retries.

With a control room and an agent roster, the factory also routes issues: the
roster (`GET /push/<project>/agents`) says which agent each issue's labels pick;
an agent's type names the role agent (`agents/<type>.md` in this plugin) that
builds its issues, on the agent's model when it sets one. The role agents
installed here say which agents this machine runs, and a claim
(`/push/<project>/claims/<n>`) keeps two machines off the same issue. Each
machine also reports the types it runs (`PUT /push/<project>/machines`), which
the control room's Agents tab shows as "Runs on".

Each check also files the project's due scheduled runs (`file_due`): the control
room lists them (`POST /push/<project>/schedules/due`) with the issue's title,
body and labels filled in, and the machine claims each run create-only
(`PUT .../schedules/<id>/runs/<period>`), so two machines never file one run
twice. The winner files the issue with `gh issue create` and records its number
(`PATCH`), or the failure. A run whose previous issue is still open is recorded
as skipped and commented on instead, and a schedule the control room paused
after three needs-human runs gets a comment on the last one. Nothing here ever
stops the check.
"""

import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections import namedtuple
from pathlib import Path

SKIP = {".lock", ".keepalive", ".pushed.json"}
CREDENTIALS = Path(".config/software-factory/credentials")
PENDING = Path(".config/software-factory/login-pending")  # the device code of the login in progress, mode 600
WAIT = 60  # seconds one `job login` call polls before it returns "still waiting"
RELEASE = {"merged", "rejected", "needs-human"}  # a job in these stages gives up its claim
KEEPALIVE_EVERY = 300  # seconds between claim renewals while a job's agents run
ACTIVE_WITHIN = 600  # an agent counts as running when its transcript was written this recently
KEEPALIVE_CAP = 4 * 3600  # seconds after which one keepalive loop stops regardless
ROLE = re.compile(r"[a-z0-9-]{1,32}")
STEPS = {"intake", "spec-writer", "approver", "tester"}  # pipeline step agents, never roles; nor is any reviewer-*
MODELS = {"haiku", "sonnet", "opus"}


def project_from_url(url):
    m = re.search(r"[:/]([^/:]+)/([^/]+?)(?:\.git)?/?$", url.strip())
    return f"{m[1]}/{m[2]}".lower() if m else None


def origin_project(repo):
    res = subprocess.run(["git", "remote", "get-url", "origin"], cwd=repo, capture_output=True, text=True)
    return project_from_url(res.stdout)


def read_credentials(home):
    # A missing, unreadable or malformed file counts as empty.
    try:
        data = json.loads((home / CREDENTIALS).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def find_tokens(room, project, home):
    """The project's account keys from the credentials file, in the order to try them."""
    url = room["url"].rstrip("/")
    entries = [v for k, v in read_credentials(home).items() if k.rstrip("/") == url and v]

    def sources():
        for entry in entries:
            if isinstance(entry, dict) and isinstance(entry.get("projects"), dict):
                yield entry["projects"].get(project)
        for entry in entries:
            yield entry if isinstance(entry, str) else entry.get("key") if isinstance(entry, dict) else None
    seen = set()
    for token in sources():
        if isinstance(token, str) and token and token not in seen:
            seen.add(token)
            yield token


class Tokens:
    """The tokens find_tokens gives; `token` is the one to send, and next() moves past a refused one."""

    def __init__(self, tokens):
        self._rest = iter(tokens)
        self.token = next(self._rest, None)

    def next(self):
        """Moves to the next token; False, keeping the current one, when there is none."""
        token = next(self._rest, None)
        if token:
            self.token = token
        return bool(token)


def _send(opener, tokens, request):
    """opener(request(token)), retried with the next token on each 401; any other error, or the last 401, raises."""
    while True:
        try:
            return opener(request(tokens.token), timeout=10)
        except urllib.error.HTTPError as e:
            if e.code != 401 or not tokens.next():
                raise
            e.close()


def push(config, repo, job_dir, project=None, opener=urllib.request.urlopen, home=Path.home()):
    """True when every file it tried went through (or none needed sending), False when any failed, None when there is
    no control room or key."""
    # Runs in job's `finally`, so nothing may escape: an error here would replace the command's exit.
    try:
        return _push(config, repo, job_dir, project, opener, home)
    except Exception as e:
        print(f"control room: {e!r}", file=sys.stderr)
        return False


def _unfinished(job_json):
    """True when job.json holds a stage the control room may still need to hear about again."""
    try:
        stage = json.loads(job_json).get("stage")
    except (ValueError, AttributeError):
        return False
    return isinstance(stage, str) and stage not in ("merged", "rejected", "done")


def _push(config, repo, job_dir, project, opener, home):
    room = config.get("control_room")
    if not room:
        return None
    project = project or origin_project(repo)
    tokens = Tokens(find_tokens(room, project, home))
    if not tokens.token:
        return None
    if urllib.parse.urlsplit(room["url"]).scheme != "https":
        print("control room: url must be https, not uploading", file=sys.stderr)
        return False
    if not project:
        print("control room: no GitHub origin remote", file=sys.stderr)
        return False
    state_path = job_dir / ".pushed.json"
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    ok = True
    # Each file on its own: one that vanished or failed never stops the rest.
    for path in sorted(p for p in job_dir.rglob("*") if p.is_file() and not p.is_symlink()):
        if path.name in SKIP or path.suffix == ".tmp":
            continue
        rel = path.relative_to(job_dir).as_posix()
        url = f"{room['url'].rstrip('/')}/push/{project}/jobs/{job_dir.name}/{urllib.parse.quote(rel)}"
        try:
            st = path.stat()
            sig = f"{st.st_mtime_ns}:{st.st_size}"
            if state.get(rel) == sig and rel != "job.json":
                continue
            data = path.read_bytes()
            # An unfinished job's job.json goes every time, so the control room can't keep an older stage.
            if state.get(rel) == sig and not _unfinished(data):
                continue
            _send(opener, tokens, lambda token: urllib.request.Request(
                url, data=data, method="PUT", headers={"Authorization": f"Bearer {token}",
                                                       "Content-Type": "application/octet-stream"})).close()
        except urllib.error.HTTPError as e:
            e.close()
            print(f"control room: {e.code} for {job_dir.name}/{rel}", file=sys.stderr)
            if e.code != 413:  # too large never succeeds; anything else may, so retry next time
                ok = False
                continue
        except (urllib.error.URLError, OSError) as e:
            print(f"control room: {job_dir.name}/{rel}: {e}", file=sys.stderr)
            ok = False
            continue
        state[rel] = sig
    state_path.write_text(json.dumps(state, indent=2) + "\n")
    return ok


# ---- Agents and claims -----------------------------------------------------


class RoomError(Exception):
    pass


Room = namedtuple("Room", "url project tokens opener")


def assign(issue_labels, roster, queue_label):
    """The names of the roster agents an issue's labels pick; the default agents (with queue_label) when none do."""
    roles = set(issue_labels) - {queue_label}
    picked = [a["name"] for a in roster if roles & set(a["labels"])]
    return picked or [a["name"] for a in roster if queue_label in a["labels"]]


def installed_roles(agents_dir):
    """The role agents in a plugin's agents folder: its <role>.md stems, minus the pipeline step agents."""
    return {p.stem for p in Path(agents_dir).glob("*.md")
            if ROLE.fullmatch(p.stem) and p.stem not in STEPS and not p.stem.startswith("reviewer-")}


def local_agents(roster, roles, queue_label):
    """The roster agents whose type is a role installed here; the default agents when there are none."""
    return ([a["name"] for a in roster if isinstance(a.get("type"), str) and a["type"] in roles]
            or [a["name"] for a in roster if queue_label in a["labels"]])


def role(agent, issue_labels, roles, queue_label):
    """(role, model) when the issue picked the agent by a role label and its type is a role installed here, else (None, None)."""
    picked = set(agent["labels"]) & (set(issue_labels) - {queue_label})
    if not picked or not isinstance(agent.get("type"), str) or agent["type"] not in roles:
        return None, None
    return agent["type"], agent.get("model") if agent.get("model") in MODELS else None


def holder(claim):
    return f"{claim['holder']['agent']} ({claim['holder']['identity']})" if claim else "another holder"


def connect(config, repo, project=None, opener=urllib.request.urlopen, home=Path.home()):
    """The control room to call, None when none is configured or no token is found; RoomError when it can't be used."""
    room = config.get("control_room")
    if not room:
        return None
    project = project or origin_project(repo)
    tokens = Tokens(find_tokens(room, project, home))
    if not tokens.token:
        return None
    if urllib.parse.urlsplit(room["url"]).scheme != "https":
        raise RoomError("url must be https")
    if not project:
        raise RoomError("no GitHub origin remote")
    return Room(room["url"].rstrip("/"), project, tokens, opener)


def _call(room, method, path, body=None):
    """The parsed JSON answer (None when empty); a 409 returns its body as (409, body). Anything else raises RoomError."""
    def request(token):
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        return urllib.request.Request(f"{room.url}/push/{room.project}/{path}", method=method, headers=headers,
                                      data=None if body is None else json.dumps(body).encode())
    def parsed(text):
        try:
            return json.loads(text) if text else None
        except ValueError:
            raise RoomError(f"{method} {path}: unexpected answer from the control room")
    try:
        with _send(room.opener, room.tokens, request) as res:
            return parsed(res.read())
    except urllib.error.HTTPError as e:
        text = e.read() if e.code == 409 else None
        e.close()
        if text is None:
            raise RoomError(f"{method} {path}: the control room answered {e.code}")
        return 409, parsed(text)
    except urllib.error.URLError as e:
        raise RoomError(f"{method} {path}: can't reach the control room ({e.reason})")
    except OSError as e:
        raise RoomError(f"{method} {path}: can't reach the control room ({e})")


def roster(room):
    """The project's agents: dicts with name, type (its role), labels, model, setup and accounts."""
    res = _call(room, "GET", "agents")
    agents = res.get("agents") if isinstance(res, dict) else None
    if not isinstance(agents, list) or not all(isinstance(a, dict) and isinstance(a.get("name"), str)
                                               and isinstance(a.get("labels"), list) for a in agents):
        raise RoomError("GET agents: unexpected answer from the control room")
    return agents


def _claimed(res):
    ok = not isinstance(res, tuple)
    body = res if ok else res[1]
    return ok, body.get("claim") if isinstance(body, dict) else None


def claim(room, issue, agent):
    """(True, the stored claim), or (False, the holder's claim) when another holder has it. Also renews."""
    return _claimed(_call(room, "PUT", f"claims/{issue}", {"agent": agent}))


def lookup_claim(room, issue):
    """The issue's live claim, or None."""
    res = _call(room, "GET", f"claims/{issue}")
    if not isinstance(res, dict):
        raise RoomError(f"GET claims/{issue}: unexpected answer from the control room")
    return res.get("claim")


def release(room, issue, agent):
    """(True, None), or (False, the holder's claim) when the claim is someone else's."""
    return _claimed(_call(room, "DELETE", f"claims/{issue}", {"agent": agent}))


def machine_name():
    """This machine's name for reports: its hostname up to the first dot, with anything outside [A-Za-z0-9._-] as -."""
    return re.sub(r"[^A-Za-z0-9._-]", "-", socket.gethostname().split(".", 1)[0])[:64]


# The control room's rule for a roster label; a repo label it would refuse is left out of the report.
LABEL = re.compile(r"[A-Za-z0-9 :._/-]{1,50}")


def report(room, kind, types, gh=None, pushed=None):
    """Tells the control room this machine runs `types` as `kind` (claude-code or hermes), with the repo's GitHub label
    names, read with `gh(args)` as in file_due, for the Agents tab's suggestions, and `pushed`, its last complete push
    (UTC, YYYY-MM-DDTHH:MM:SSZ), when set. A failed label read sends the report without them; a failure only warns."""
    body = {"name": machine_name(), "kind": kind, "types": list(types)}
    if pushed:
        body["pushed"] = pushed
    if gh:
        try:
            names = [l["name"] for l in json.loads(gh(["label", "list", "--json", "name", "--limit", "200"]))]
            body["labels"] = [n for n in names if isinstance(n, str) and LABEL.fullmatch(n)]
        except Exception as e:  # noqa: BLE001 - any failed or unreadable read only drops the labels
            print(f"control room: can't read the repo's labels: {e}", file=sys.stderr)
    try:
        _call(room, "PUT", "machines", body)
    except RoomError as e:
        print(f"control room: can't report this machine: {e}", file=sys.stderr)


def stages(room):
    """Each job's stage as the control room shows it (GitHub's merged and closed verdicts applied), by job id."""
    res = _call(room, "GET", "stages")
    got = res.get("stages") if isinstance(res, dict) else None
    if not isinstance(got, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in got.items()):
        raise RoomError("GET stages: unexpected answer from the control room")
    return got


def file_due(room, gh, notify):
    """Files the project's due scheduled runs. `gh(args, stdin=None)` runs gh and returns its stdout, raising on
    failure; `notify(text)` tells the owner. Every error is printed to stderr; none stops the caller."""
    try:
        due = _call(room, "POST", "schedules/due")
        runs, paused = due.get("runs", []), due.get("paused", [])
    except (RoomError, AttributeError) as e:
        print(f"control room: can't list due schedules: {e}", file=sys.stderr)
        return
    for p in paused:
        text = (f'Schedule "{p["name"]}" is paused: its last three runs ended in needs-human. '
                "Resume it in the control room's Schedules tab.")
        try:
            gh(["issue", "comment", str(p["issue"]), "--body", text])
        except Exception as e:
            print(f"schedule {p['name']}: can't comment on #{p['issue']}: {e}", file=sys.stderr)
        notify(text)
    for run in runs:
        try:
            _file_run(room, gh, notify, run)
        except Exception as e:
            print(f"schedule {run.get('name')}: {run.get('period')}: {e}", file=sys.stderr)


def _file_run(room, gh, notify, run):
    path = f"schedules/{run['schedule']}/runs/{run['period']}"
    prev = run.get("previous_issue")
    if prev and json.loads(gh(["issue", "view", str(prev), "--json", "state"]))["state"] == "OPEN":
        if isinstance(_call(room, "PUT", path, {"skipped": f"#{prev} is still open"}), tuple):
            return  # another machine has this run
        text = f'Schedule "{run["name"]}" skipped {run["period"]} because this issue is still open.'
        gh(["issue", "comment", str(prev), "--body", text])
        notify(text)
        return
    if isinstance(_call(room, "PUT", path, {}), tuple):
        return
    for label in run["labels"]:
        # A typed agent name may not be a label yet; an existing label fails here and is left as it is.
        try:
            gh(["label", "create", "--", label])
        except Exception:
            pass
    args = ["issue", "create", "--title", run["title"]]
    for label in run["labels"]:
        args += ["--label", label]
    try:
        url = gh(args + ["--body-file", "-"], run["body"])
        m = re.search(r"/issues/(\d+)", url)
        if not m:
            raise ValueError(f"no issue URL in gh's output: {url.strip()[:200]}")
    except Exception as e:
        # Never retried: the issue may exist even though gh failed, and a run is filed at most once.
        first = re.sub(r"[\x00-\x1f\x7f]", " ", (str(e).strip().splitlines() or [""])[0]).strip()
        _call(room, "PATCH", path, {"failed": first[:500] or "gh issue create failed"})
        raise
    _call(room, "PATCH", path, {"issue": int(m[1])})


def keep_claim(config, repo, job_dir, project=None, opener=urllib.request.urlopen, home=Path.home()):
    """Renews the job's claim, or releases it once the job is merged, rejected or needs a human."""
    # Runs in job's `finally` like push: nothing may escape, a failure only warns.
    try:
        job = json.loads((job_dir / "job.json").read_text())
        agent = job.get("claim_agent") or job.get("claimed_by")  # older jobs claimed as the roster agent
    except (OSError, ValueError, AttributeError):
        return  # no job, so no claim
    if not agent:
        return
    done = "release" if job["stage"] in RELEASE else "renew"
    try:
        room = connect(config, repo, project, opener, home)
        if not room:
            raise RoomError("no control room token")
        ok, held = (release if done == "release" else claim)(room, job["issue"], agent)
        if not ok:
            print(f"control room: can't {done} the claim on issue #{job['issue']}: claimed by {holder(held)}", file=sys.stderr)
    except Exception as e:
        print(f"control room: can't {done} the claim on issue #{job['issue']}: {e}", file=sys.stderr)


def keepalive(config, repo, job_dir, active, project=None, opener=urllib.request.urlopen, home=Path.home(),
              sleep=time.sleep, clock=time.monotonic):
    """Renews the job's claim every KEEPALIVE_EVERY seconds while `active()` says one of its agents runs.

    Stops when the job has no claim or there is no control room token, the job moved to a RELEASE stage,
    no agent runs, another holder has the claim (409), or after KEEPALIVE_CAP seconds. Any other failure
    only warns and the next tick retries. Never raises, and never locks or writes the job.
    """
    start = clock()
    while True:
        sleep(KEEPALIVE_EVERY)
        try:
            job = json.loads((job_dir / "job.json").read_text())
            agent, issue, stage = job.get("claim_agent") or job.get("claimed_by"), job["issue"], job["stage"]
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return  # no job, so no claim
        if not agent:
            return
        try:
            room = connect(config, repo, project, opener, home)
            if not room or stage in RELEASE or not active() or clock() - start >= KEEPALIVE_CAP:
                return
            ok, held = claim(room, issue, agent)
            if not ok:
                print(f"control room: can't renew the claim on issue #{issue}: claimed by {holder(held)}", file=sys.stderr)
                return
        except Exception as e:
            print(f"control room: can't renew the claim on issue #{issue}: {e}", file=sys.stderr)


def _fail(message):
    print(f"factory login: {message}", file=sys.stderr)
    return 1


def _post(opener, url, body):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "Accept": "application/json"})
    with opener(req, timeout=10) as res:
        return json.loads(res.read())


def _write_private(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    # Created 600 from the start, so the content is never readable by others, not even briefly.
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(data, indent=2) + "\n")
    os.replace(tmp, path)


def save_credentials(home, url, update):
    """Merges {"projects": {<project>: <key>}} into one URL's entry, keeping the rest of it
    (an old single key string moves to "key") and the other URLs' entries."""
    creds = read_credentials(home)
    entry = creds.get(url)
    entry = {"key": entry} if isinstance(entry, str) and entry else entry if isinstance(entry, dict) else {}
    if isinstance(entry.get("projects"), dict) and "projects" in update:
        update = {**update, "projects": {**entry["projects"], **update["projects"]}}
    creds[url] = {**entry, **update}
    _write_private(home / CREDENTIALS, creds)


def _room_url(config):
    """control_room.url without its trailing slash, and the error message when it is missing or not https."""
    url = (config.get("control_room") or {}).get("url")
    if not url:
        return None, "set control_room.url in factory/config.json first"
    if urllib.parse.urlsplit(url).scheme != "https":
        return None, "control_room.url must be https"
    return url.rstrip("/"), None


def login_key(config, repo, opener=urllib.request.urlopen, open_browser=webbrowser.open, sleep=time.sleep,
              home=Path.home(), machine=None, wait=False, budget=WAIT):
    """Control-room device login (`job login`); returns the exit status: 0 logged in, 2 still waiting, 1 failed.

    Polls for at most `budget` seconds, so no call blocks for the login's whole 10 minutes:
    `wait=True` (`job login --wait`) resumes the login in progress. Never prints the key or the device code.
    """
    url, error = _room_url(config)
    if error:
        return _fail(error)
    pending_path = home / PENDING
    try:
        if wait:
            try:
                pending = json.loads(pending_path.read_text())
            except (OSError, ValueError):
                pending = None
            if not isinstance(pending, dict) or pending.get("url") != url or "client_id" in pending:
                return _fail("no login in progress; run job login")
        else:
            project = origin_project(repo)
            if not project:
                return _fail("no GitHub origin remote")
            machine = (machine or socket.gethostname())[:64]
            start = _post(opener, f"{url}/api/device", {"project": project, "machine": machine})
            pending = {"url": url, "project": project, "device_code": start["device_code"],
                       "interval": start["interval"], "expires": time.time() + start["expires_in"]}
            _write_private(pending_path, pending)
            print(f"Your code: {start['user_code']}")
            print(f"Approve this login at {start['verification_uri']} and check the code matches.")
            try:
                open_browser(start["verification_uri"])
            except Exception:
                pass  # the printed URL is enough
        status, waited = "pending", 0
        while True:
            if time.time() >= pending["expires"]:
                status = "expired"
                break
            if waited >= budget:
                break
            sleep(pending["interval"])
            waited += pending["interval"]
            res = _post(opener, f"{url}/api/device/poll", {"device_code": pending["device_code"]})
            if res.get("status") in {"approved", "denied", "expired"}:
                status = res["status"]
                break
        key = res["key"] if status == "approved" else None
    except urllib.error.HTTPError as e:
        e.close()
        return _fail(f"the control room answered {e.code}")
    except urllib.error.URLError as e:
        return _fail(f"can't reach the control room ({e.reason})")
    except OSError as e:
        return _fail(f"can't reach the control room ({e})")
    except (ValueError, KeyError, TypeError, AttributeError):
        return _fail("unexpected answer from the control room")
    if status == "pending":
        print("Still waiting for approval. Approve in the browser, then run: job login --wait")
        return 2
    pending_path.unlink(missing_ok=True)
    if status != "approved":
        return _fail("the login was denied" if status == "denied" else "the login expired; run job login again")
    if not isinstance(key, str) or not key:
        return _fail("unexpected answer from the control room")
    try:
        save_credentials(home, url, {"projects": {pending["project"]: key}})
    except OSError as e:
        return _fail(f"can't save the key ({e.strerror})")
    print(f"Logged in to {url} for {pending['project']}.")
    return 0

