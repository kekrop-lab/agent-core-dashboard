#!/usr/bin/env python3
"""Multi-repo miner/builder for the execution-report dashboard (agent-core #10).

Discovers every project of a GitLab group (default `kekrop-lab`, subgroups
included), walks each project's issues/tasks and their notes, extracts the fenced
```json blocks whose "schema" is "kekrop-task-report/1" (skipping "draft": true),
annotates each extracted record with the repo it came from, the GitLab
`issue_type` ("task" | "issue" | ...) of the item the report was posted on (#45,
never inside the foreign block itself), `issue_title` — the parent Issue's
title, or `null` when there is none or it is unresolvable (#70, same listing,
no extra API call) — and `state` ("opened" | "closed") of that same item (#103,
same listing, no extra API call) — and emits data.json.

Per project, the miner also counts the population it walks (#103): how many
task-typed (`issue_type == "task"`) records the `/issues` listing carried
(`tasks_walked`), and how many of those were kept because they carry a
non-draft `kekrop-task-report/1` block (`tasks_kept`) — a report-less Task is
counted here but never mined; nothing of its body enters `reports`. Both
counts are written into each `source.projects[]` entry alongside the existing
`reports` count (which counts every KEPT record regardless of `issue_type`,
so it can exceed `tasks_kept` when a report was posted on a non-Task item).
The static page (index.html) renders the dashboard client-side from that data.json
— the schema is designed to be mined, never the prose (kekrop-framework
repo_rules.md §6, #141/#143).

Ported from kekrop-framework `ci/dashboard/build.py` (#142) and generalised from a
single hardcoded project to group auto-discovery: a new repo appears on the
dashboard with ZERO config changes. The dashboard's own project is discovered too;
it carries no task reports and simply yields zero records — there is no
special-casing for it.

Standard library only (urllib/json/re) so the CI job needs no `pip install` and
runs on a bare `python:*-alpine` image. Configuration is by environment variable so
the same script runs in CI and locally:

  * base API URL  — DASHBOARD_API_URL (an explicit override that WINS over everything),
                    else CI_API_V4_URL, else GITLAB_API; falls back to
                    http://localhost:8929/api/v4 for local runs. The explicit override
                    exists because on this self-hosted stack CI_API_V4_URL is derived
                    from external_url (localhost:8929), which inside a job container
                    resolves to the container ITSELF — the reachable in-network base is
                    http://gitlab:8929/api/v4 (the gitlab_default alias), set as the
                    DASHBOARD_API_URL variable in .gitlab-ci.yml.
  * token         — DASHBOARD_API_TOKEN (the masked Reporter read_api GROUP access
                    token, CI variable of this project) or GITLAB_TOKEN for local
                    runs. CI_JOB_TOKEN cannot read notes, and a project-scoped token
                    cannot read the group's OTHER projects — hence a group token.
  * group         — DASHBOARD_GROUP, default "kekrop-lab" (URL-encoded when it is a
                    path rather than a numeric id).
  * output        — DASHBOARD_OUT, default: data.json beside this script. The small
                    version marker `data-version.json` (`pipeline_id`, `generated_at`)
                    is written into the same directory (MINE-OUT-7).
  * pipeline      — CI_PIPELINE_ID and CI_PIPELINE_URL (both predefined by GitLab CI,
                    present in every job automatically — no CI config needed).
                    Recorded verbatim into the envelope as `pipeline_id` (int) and
                    `pipeline_url` (str) so the page can show, and link to, the
                    pipeline that produced this data.json — `id` is the number
                    GitLab's own UI and pipeline URLs are built from, never `iid`
                    (#17, correcting #10's premise). Both an honest `null` outside a
                    CI job.
  * rebuild       — optional `rebuild` envelope block (#20) so index.html no longer
                    carries the "Refresh data" trigger coordinates as literals (a
                    credential that used to ship verbatim to the public mirror).
                    Populated from DASHBOARD_PUBLIC_API_URL (the BROWSER-reachable
                    API base — deliberately NOT DASHBOARD_API_URL above, which is the
                    in-network base and unreachable from a browser), CI_PROJECT_ID,
                    DASHBOARD_TRIGGER_TOKEN and, optionally, DASHBOARD_READ_TOKEN
                    (the page's status poll). Its `ref` is CI_DEFAULT_BRANCH,
                    `master` when unset or empty. Emitted only when
                    api_url/project_id/trigger_token are ALL present and non-empty —
                    never half-populated — so the key is simply absent until these
                    variables are provisioned.
  * state         — DASHBOARD_STATE, optional path of the state file of the
                    incremental mine. When set, the notes of an item that did not
                    change since the previous mine are not read again and its reports
                    come from the state; unset or empty, every mine is a full one and
                    no state is read or written. DASHBOARD_FULL_MINE (any non-empty
                    value) forces a full mine that still refreshes the state.
"""

from __future__ import annotations

import concurrent.futures
import datetime
import email.utils
import hashlib
import http.client
import json
import math
import os
import re
import socket
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

SCHEMA = "kekrop-task-report/1"
FENCE = re.compile(r"```json\s*\n(.*?)```", re.S)

# A temporary failure of one request is retried (MINE-ACC-10..13). Fixed on purpose,
# not configurable: one pause per retry, so len() is the number of retries.
RETRY_PAUSES = (2, 5, 15)
RETRY_STATUSES = frozenset({429, 502, 503, 504})
MAX_RETRY_AFTER = 60
# Causes that may pass by themselves. ConnectionError covers refused, reset and
# RemoteDisconnected; IncompleteRead and SSLEOFError are a connection closed in the
# middle of the answer or of the handshake; gaierror is name resolution.
# Anything else (a bad certificate, say) would fail the same way again.
TEMPORARY_ERRORS = (TimeoutError, ConnectionError, socket.gaierror, ssl.SSLEOFError,
                    http.client.IncompleteRead)

API = (os.environ.get("DASHBOARD_API_URL")
       or os.environ.get("CI_API_V4_URL")
       or os.environ.get("GITLAB_API")
       or "http://localhost:8929/api/v4").rstrip("/")
TOKEN = os.environ.get("DASHBOARD_API_TOKEN") or os.environ.get("GITLAB_TOKEN")
GROUP = os.environ.get("DASHBOARD_GROUP", "kekrop-lab")
# The number GitLab's own UI actually shows for a pipeline, and the one its web_url
# is built from, is the global `id` — NOT `iid`, the per-project counter task #10
# wrongly assumed was both (verified against the live instance 2026-08-14, #17).
# `.claude/publish-layout.md` does ban CI_PIPELINE_ID, but that ban is scoped to the
# pipeline segment of a computed PER-RUN PUBLISH PATH: there it expands to nothing
# inside `environment:name`. This is an ordinary script read, where the variable
# expands normally, so that ban does not apply here. Absent outside a CI job (e.g. a
# local mine): both stay an honest None rather than a guessed/fabricated value.
_PIPELINE_ID_RAW = os.environ.get("CI_PIPELINE_ID")
PIPELINE_ID = int(_PIPELINE_ID_RAW) if _PIPELINE_ID_RAW else None
PIPELINE_URL = os.environ.get("CI_PIPELINE_URL") or None
OUT = os.environ.get(
    "DASHBOARD_OUT",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "data.json"),
)
STATE = os.environ.get("DASHBOARD_STATE") or None
FULL_MINE = bool(os.environ.get("DASHBOARD_FULL_MINE"))
# GitLab does not move an item's `updated_at` when the item was already touched
# within the last minute, so only an item listed well after its last update is
# sure to move it on the next note change. Twice that minute, on the server's clock.
REUSE_MARGIN_SECONDS = 120
FULL_MINE_AGE_SECONDS = 7 * 24 * 60 * 60
# How far ahead of this runner's clock the last full mine may be recorded. Further
# ahead means a wrong clock, and its age would not reach 7 days for that much longer.
CLOCK_SKEW_SECONDS = 5 * 60


def _marker_path() -> str:
    """The version marker beside the data file (MINE-OUT-7)."""
    return os.path.join(os.path.dirname(os.path.abspath(OUT)), "data-version.json")


def _rebuild_block() -> dict | None:
    """The optional `rebuild` envelope block (#20), or None when it must be omitted.

    `ref` is the project's default branch (CI_DEFAULT_BRANCH), so the button of a
    clone whose default is not `master` triggers an existing branch; `master` when
    that variable is unset or empty.

    `api_url` is DASHBOARD_PUBLIC_API_URL — deliberately NOT the DASHBOARD_API_URL
    used above for the miner's own requests: that one is the in-network base
    (unreachable from a browser), this one is the base the "Refresh data" button's
    fetch actually runs against. Emitted only when api_url, project_id (from
    CI_PROJECT_ID) and trigger_token are ALL present and non-empty: a half-populated
    block would let index.html fire a POST that cannot possibly work. `read_token`
    alone missing never suppresses the block — the page uses it only for a
    best-effort status poll that degrades gracefully (falls back to time-based
    wording) when it's absent.
    """
    api_url = os.environ.get("DASHBOARD_PUBLIC_API_URL")
    project_id_raw = os.environ.get("CI_PROJECT_ID")
    trigger_token = os.environ.get("DASHBOARD_TRIGGER_TOKEN")
    if not api_url or not project_id_raw or not trigger_token:
        return None
    block = {
        "api_url": api_url,
        "project_id": int(project_id_raw),
        "trigger_token": trigger_token,
        "ref": os.environ.get("CI_DEFAULT_BRANCH") or "master",
    }
    read_token = os.environ.get("DASHBOARD_READ_TOKEN")
    if read_token:
        block["read_token"] = read_token
    return block


def _pause(seconds: float) -> None:
    """The wait before a retry; its own function so tests can replace it."""
    time.sleep(seconds)


def _retry_after(exc: urllib.error.HTTPError) -> float | None:
    """The Retry-After header as capped seconds, or None when absent or unreadable."""
    value = (exc.headers.get("Retry-After") or "").strip() if exc.headers else ""
    if not re.fullmatch(r"\d+(\.\d+)?", value):
        return None
    return min(float(value), MAX_RETRY_AFTER)


def _is_temporary(error: object) -> bool:
    """Whether the cause of a failed connection may pass by itself (MINE-ACC-10)."""
    if isinstance(error, TEMPORARY_ERRORS):
        return True
    # A status line cut off by a closed connection has no line end. A complete one
    # that is not HTTP (a wrong port, say) would come back the same.
    return (isinstance(error, http.client.BadStatusLine)
            and not error.line.endswith("\n"))


def _without_token(text: str) -> str:
    """Mask the token in text a server or a library worded (it may echo headers)."""
    return text.replace(TOKEN, "***") if TOKEN else text


def _get(path: str, params: dict | None = None) -> tuple[list | dict, dict]:
    """GET {API}{path}; return (parsed-json, response-headers).

    A temporary failure is retried after each of RETRY_PAUSES; any failure that is
    left ends in SystemExit naming the URL, its __cause__ being the original error.
    """
    url = f"{API}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    # The trailing None marks the last attempt: there is no pause left to take.
    for attempt, pause in enumerate((*RETRY_PAUSES, None), start=1):
        try:
            req = urllib.request.Request(url)
            if TOKEN:
                req.add_header("PRIVATE-TOKEN", TOKEN)
            # The body is read inside the attempt: the connection can still time out
            # or break after the status line has arrived.
            with urllib.request.urlopen(req, timeout=60) as resp:
                body = resp.read()
                headers = dict(resp.headers)
            # A connection closed inside the headers reads as an empty body.
            if not body:
                raise ConnectionError("connection closed before the answer body")
            return json.loads(body.decode("utf-8")), headers
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read().decode("utf-8", "replace")
            except (OSError, http.client.HTTPException):
                # The status decides; a broken error body must not replace it.
                detail = "<response body unreadable>"
            exc.close()
            cause = exc
            message = f"HTTP {exc.code} for {url}: {_without_token(detail)}"
            reason = f"HTTP {exc.code}"
            temporary = exc.code in RETRY_STATUSES
            if temporary and pause is not None:
                asked = _retry_after(exc)
                pause = pause if asked is None else asked
        except (OSError, http.client.HTTPException) as exc:
            # urlopen wraps a failure to connect or send in URLError; a failure
            # while reading the answer arrives bare.
            root = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            cause = exc
            # Collapsed to one line: a BadStatusLine carries the server's line end.
            reason = _without_token(" ".join(str(root).split())) or type(root).__name__
            message = f"cannot reach {url}: {reason}"
            temporary = _is_temporary(root)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise SystemExit(f"unreadable answer from {url}: {exc}") from exc
        except ValueError as exc:
            # A malformed URL or header value. The error text is left out: for a
            # bad header value it quotes the token.
            raise SystemExit(f"cannot request {url}: malformed URL or header value "
                             f"({type(exc).__name__})") from exc
        if not temporary or pause is None:
            raise SystemExit(message) from cause
        # One write per line: the notes are fetched by 8 threads.
        sys.stderr.write(f"retry {attempt}/{len(RETRY_PAUSES)} in {pause:g} s "
                         f"for {url}: {reason}\n")
        _pause(pause)


def _paginate(path: str, params: dict, on_page=None) -> list:
    """Walk every page of a list endpoint via the X-Next-Page header.

    `on_page(entries, headers)`, when given, is called once for each page.
    """
    out: list = []
    page = 1
    while True:
        params = {**params, "per_page": 100, "page": page}
        data, headers = _get(path, params)
        if not isinstance(data, list):
            raise SystemExit(f"expected a list from {path}, got {type(data)}")
        out.extend(data)
        if on_page is not None:
            on_page(data, headers)
        nxt = headers.get("X-Next-Page") or headers.get("x-next-page") or ""
        if not nxt.strip():
            break
        page = int(nxt)
    return out


def _nested_obj(record: dict, field: str) -> dict:
    """Read record[field] as a dict, tolerating a foreign record where it is not.

    kekrop-task-report/1 is a foreign, unvalidated schema (raw-first: the miner
    reads it, never mutates or extends it — AGENTS.md Part 2 §1). A field that is
    documented as a nested JSON object (e.g. `timing`) can still arrive as some
    other JSON type from a malformed source comment; one such record must not take
    the whole group-wide mine down, the same reasoning already applied to a
    project with Issues disabled (discover_projects/mine_project). Prints a
    warning naming the offending record (repo slug + task) so the malformation is
    visible in the job log and can be chased to its source comment, and returns an
    empty dict so the caller degrades to "field absent" instead of crashing.
    """
    value = record.get(field)
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    repo_slug = (record.get("repo") or {}).get("slug") or "<unknown-repo>"
    task = record.get("task", "<unknown-task>")
    print(
        f"WARNING: {repo_slug} task {task}: field {field!r} expected an object, "
        f"found {type(value).__name__} ({value!r}) — treating as absent",
        file=sys.stderr,
    )
    return {}


def _reports_from_notes(notes: list) -> list:
    """Extract every non-draft kekrop-task-report/1 JSON block from an item's notes."""
    found = []
    for note in notes:
        for m in FENCE.finditer(note.get("body", "") or ""):
            raw = m.group(1).strip()
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict) or obj.get("schema") != SCHEMA:
                continue
            if obj.get("draft") is True:
                continue
            found.append(obj)
    return found


def _server_time(headers: dict) -> float | None:
    """The answer's `Date` header as epoch seconds, or None when it is not usable."""
    value = next((v for k, v in headers.items() if k.lower() == "date"), None)
    if not value:
        return None
    try:
        parsed = email.utils.parsedate_to_datetime(value)
        # Without a zone the value would be read as this machine's local time.
        return parsed.timestamp() if parsed.tzinfo else None
    except (TypeError, ValueError, OverflowError):
        return None


def _item_time(value) -> float | None:
    """An item's `updated_at` as epoch seconds, or None when it is not usable."""
    if not isinstance(value, str):
        return None
    try:
        # Python 3.10's fromisoformat does not accept a trailing "Z".
        parsed = datetime.datetime.fromisoformat(re.sub(r"Z$", "+00:00", value))
    except ValueError:
        return None
    return parsed.timestamp() if parsed.tzinfo else None


def _reusable(entry: dict | None, issue: dict) -> bool:
    """Whether the state entry of an item still stands for its current notes."""
    if entry is None or entry["listed_at"] is None:
        return False
    updated_at = _item_time(issue.get("updated_at"))
    return (updated_at is not None
            and entry["updated_at"] == issue.get("updated_at")
            and entry["user_notes_count"] is not None
            and entry["user_notes_count"] == issue.get("user_notes_count")
            and entry["listed_at"] - updated_at >= REUSE_MARGIN_SECONDS)


def _build_hash() -> str:
    """Content hash of this script: another build may extract or store differently."""
    with open(os.path.abspath(__file__), "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def _is_time(value) -> bool:
    """A finite JSON number (json accepts NaN and Infinity, which compare wrongly)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _valid_entry(entry) -> bool:
    """Whether one item of the state has the shape mine_project gives it."""
    if not isinstance(entry, dict):
        return False
    if not {"updated_at", "user_notes_count", "listed_at", "reports"} <= entry.keys():
        return False
    return ((entry["listed_at"] is None or _is_time(entry["listed_at"]))
            and isinstance(entry["reports"], list)
            and all(isinstance(r, dict) and r.get("schema") == SCHEMA
                    for r in entry["reports"]))


def _load_state() -> tuple[dict | None, str]:
    """(state, "") when the state file can be used, else (None, the reason).

    The whole file is checked before any of it is used, so a broken one is never
    reused in part.
    """
    try:
        with open(STATE, encoding="utf-8") as fh:
            state = json.load(fh)
    except FileNotFoundError:
        return None, "is absent"
    except (OSError, ValueError, RecursionError) as exc:
        return None, f"is unreadable ({type(exc).__name__})"
    if not isinstance(state, dict):
        return None, "has another format"
    for key, current, what in (("build", _build_hash(), "build.py"),
                               ("api", API, "API base"),
                               ("group", GROUP, "group")):
        if key not in state:
            return None, "has another format"
        if state[key] != current:
            return None, f"was written for another {what}"
    projects = state.get("projects")
    if not (_is_time(state.get("full_mine_at"))
            and isinstance(projects, dict)
            and all(isinstance(items, dict) and all(map(_valid_entry, items.values()))
                    for items in projects.values())):
        return None, "has another format"
    return state, ""


def _previous_mine(now: float) -> tuple[dict, float]:
    """(entries to reuse by project id, time of the last full mine).

    For a full mine the entries are empty and the time is `now`; one line on
    standard error then says why the mine is full.
    """
    if FULL_MINE:
        reason = "DASHBOARD_FULL_MINE is set"
    else:
        state, problem = _load_state()
        if state is None:
            reason = f"state file {STATE} {problem}"
        elif now - state["full_mine_at"] > FULL_MINE_AGE_SECONDS:
            reason = "the last full mine is more than 7 days old"
        elif state["full_mine_at"] - now > CLOCK_SKEW_SECONDS:
            reason = f"state file {STATE} records a last full mine in the future"
        else:
            return state["projects"], state["full_mine_at"]
    print(f"full mine: {reason}", file=sys.stderr)
    return {}, now


def _write_state(projects: dict, full_mine_at: float) -> None:
    """Replace the state file atomically.

    A failure to write is a warning, not a failed mine: data.json is already
    complete at this point, and the previous state file stays as it was.
    """
    state = {"build": _build_hash(), "api": API, "group": GROUP,
             "full_mine_at": full_mine_at, "projects": projects}
    temp = None
    try:
        directory = os.path.dirname(os.path.abspath(STATE))
        os.makedirs(directory, exist_ok=True)
        fd, temp = tempfile.mkstemp(dir=directory, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        os.replace(temp, STATE)
    except OSError as exc:
        print(f"WARNING: cannot write state file {STATE}: {exc}", file=sys.stderr)
        if temp is not None and os.path.exists(temp):
            os.remove(temp)


def discover_projects() -> list[dict]:
    """Every project of DASHBOARD_GROUP, subgroups included, newest-first-agnostic.

    This replaces the old single-project config: adding a repo to the group is the
    ONLY step needed to get it onto the dashboard. Projects with the Issues feature
    turned off are kept in the envelope but not mined — their /issues endpoint 403s,
    and one such project must not take the whole build down (otherwise any HTTP error
    that `_get` does not retry away aborts the mine).
    """
    group = urllib.parse.quote(str(GROUP), safe="")
    try:
        raw = _paginate(f"/groups/{group}/projects", {"include_subgroups": "true"})
    except SystemExit as exc:
        # A personal (user) namespace 404s here exactly like a typo'd/inaccessible
        # group name would — GitLab's group-projects endpoint doesn't know about user
        # namespaces at all (task #13). Distinguish the two empirically instead of
        # guessing: a bare 404 whose name also matches a real username is a cloner
        # who put the dashboard under their own account, not a wrong/missing group.
        # Decide on the structured cause, not on `_get`'s message text: `_get()` raises
        # `SystemExit(...) from exc`, so the original HTTPError survives on
        # `.__cause__`, and that shape is stable even if `_get`'s wording changes.
        if isinstance(exc.__cause__, urllib.error.HTTPError) and exc.__cause__.code == 404:
            try:
                users, _ = _get("/users", {"username": GROUP})
            except SystemExit:
                # The /users lookup itself failed for its own reasons — surface the
                # original group-404 error, not this unrelated one, so the operator
                # still learns DASHBOARD_GROUP was the real problem.
                raise exc from exc
            if isinstance(users, list) and users:
                raise SystemExit(
                    f"{GROUP} is a user namespace, not a group — DASHBOARD_GROUP "
                    "must name a GROUP (put the dashboard project inside a group, "
                    "or point DASHBOARD_GROUP at one)"
                ) from exc
        raise
    projects = []
    for p in raw:
        projects.append({
            "id": p["id"],
            "slug": p["path_with_namespace"],
            "name": p.get("name") or p["path_with_namespace"],
            "web_url": p["web_url"],
            # `issues_enabled` is part of the group-projects payload, so this costs
            # no extra round-trip.
            "issues_enabled": bool(p.get("issues_enabled", True)),
        })
    # Stable order by slug so the envelope (and anything reading it) is deterministic.
    projects.sort(key=lambda p: p["slug"])
    return projects


def mine_project(project: dict, previous: dict, current: dict,
                 counts: dict) -> tuple[list, int, int]:
    """Every non-draft report of one project, each annotated with its repo.

    Returns (reports, tasks_walked, tasks_kept) — the last two are the #103
    population counts: how many task-typed (`issue_type == "task"`) records the
    listing carried, and how many of those yielded at least one report. A
    report-less Task is counted in `tasks_walked` but never mined.

    `previous` holds the state entries of this project by item iid, `current`
    receives the entries of the listed items, and `counts` adds up the items
    whose notes were "read" and those "reused".
    """
    pid = project["id"]
    listed_at: dict = {}

    def _note_listing(entries: list, headers: dict) -> None:
        when = _server_time(headers)
        for entry in entries:
            # An item repeated on a later page keeps its earlier, safer time.
            listed_at.setdefault(entry["iid"], when)

    issues = _paginate(f"/projects/{pid}/issues", {"scope": "all", "state": "all"},
                       **({"on_page": _note_listing} if STATE else {}))
    print(f"{project['slug']}: scanning {len(issues)} issues/tasks", file=sys.stderr)

    # `issue_title` (#70) is the title of the record's own PARENT Issue (`issue: <iid>`
    # inside the foreign kekrop-task-report/1 block) — built from this same /issues
    # listing, never a second API call and never read from inside the foreign block
    # itself (raw-first holds: that schema is never extended). Honest `null` when the
    # record has no parent (`issue` is null) or the parent iid is not in this
    # project's own listing (deleted, or moved out of the project) — never an empty
    # string or a synthesized label.
    title_by_iid = {issue["iid"]: issue.get("title") for issue in issues}

    def _mine(issue: dict) -> tuple[list, list, bool]:
        entry = previous.get(str(issue["iid"]))
        reused = _reusable(entry, issue)
        if reused:
            extracted = entry["reports"]
        else:
            notes = _paginate(f"/projects/{pid}/issues/{issue['iid']}/notes", {})
            extracted = _reports_from_notes(notes)
        # Annotate copies: the state keeps the reports as extracted.
        found = [dict(r) for r in extracted]
        # `issue_type` (#45) is the GitLab work-item type of the item the report's
        # comment was posted ON — read from the /issues listing itself, never from
        # inside the foreign kekrop-task-report/1 block (raw-first holds: that schema
        # is never extended). It lets the page tell a Task from an Issue that was
        # closed directly, without guessing from an absent value. `state` (#103,
        # "opened" | "closed") arrives in the same listing entry and is recorded the
        # same way, next to it.
        for r in found:
            r["issue_type"] = issue.get("issue_type")
            r["state"] = issue.get("state")
            parent_iid = r.get("issue")
            # MINE-ENV-6: only a real integer is looked up. bool is an int subclass
            # and True == 1 / 1.0 == 1 as dict keys (they would resolve Issue #1's
            # title), and a list/dict is an unhashable key (TypeError would abort
            # the whole mine). Any other non-null value keeps the record as mined,
            # gets a null title and a warning naming it.
            if parent_iid is None:
                r["issue_title"] = None
            elif isinstance(parent_iid, int) and not isinstance(parent_iid, bool):
                r["issue_title"] = title_by_iid.get(parent_iid)
            else:
                r["issue_title"] = None
                print(
                    f"WARNING: {project['slug']} task {r.get('task', '<unknown-task>')}: "
                    f"field 'issue' expected an integer, found "
                    f"{type(parent_iid).__name__} ({parent_iid!r}) — issue_title set to null",
                    file=sys.stderr,
                )
        return found, extracted, reused

    # The notes fetch is one round-trip per item; do them concurrently so a
    # full mine of ~hundreds of items stays under a minute (each call is
    # independent and read-only).
    reports: list = []
    tasks_walked = 0
    tasks_kept = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        for issue, (found, extracted, reused) in zip(issues, pool.map(_mine, issues)):
            reports.extend(found)
            counts["reused" if reused else "read"] += 1
            current[str(issue["iid"])] = {
                "updated_at": issue.get("updated_at"),
                "user_notes_count": issue.get("user_notes_count"),
                "listed_at": listed_at.get(issue["iid"]),
                "reports": extracted,
            }
            # Population accounting (#103): scoped to task-typed records only, per
            # the Task's own definition — an Issue closed directly (or any other
            # issue_type) is neither walked nor kept here, even though a report
            # found on one still lands in `reports` above (raw-first: the mine
            # itself is unchanged, only counted differently).
            if issue.get("issue_type") == "task":
                tasks_walked += 1
                if found:
                    tasks_kept += 1

    # The `repo` annotation is the MINER'S envelope around an untouched
    # kekrop-task-report/1 record (raw-first holds: the comment schema itself is not
    # extended). It is what makes iids unambiguous downstream — `task: 142` exists in
    # three different repos, so index.html keys every grouping and builds every link
    # from this annotation, never from a hardcoded base URL.
    annotation = {"id": project["id"], "slug": project["slug"], "web_url": project["web_url"]}
    for r in reports:
        r["repo"] = dict(annotation)
    return reports, tasks_walked, tasks_kept


def main() -> int:
    if not TOKEN:
        print("WARNING: no DASHBOARD_API_TOKEN / GITLAB_TOKEN set — "
              "unauthenticated request will likely 401.", file=sys.stderr)

    if STATE and os.path.realpath(STATE) in (os.path.realpath(OUT),
                                             os.path.realpath(_marker_path())):
        raise SystemExit(f"DASHBOARD_STATE must not name a published file: {STATE}")

    projects = discover_projects()
    if not projects:
        # A successful listing with zero projects is a wrong/unreadable group, not an
        # empty dashboard. Stop before OUT is opened so nothing is published (MINE-DISC-7).
        raise SystemExit(
            f"group {GROUP} has no projects: GET {API}/groups/"
            f"{urllib.parse.quote(str(GROUP), safe='')}/projects returned an empty list"
        )
    print(f"discovered {len(projects)} project(s) in group {GROUP} at {API}", file=sys.stderr)

    now = time.time()
    previous, full_mine_at = _previous_mine(now) if STATE else ({}, now)
    # Only listed items enter the new state, so gone items and projects drop out.
    state_projects: dict = {}
    counts = {"read": 0, "reused": 0}

    reports: list = []
    source_projects: list[dict] = []
    for p in projects:
        if not p["issues_enabled"]:
            print(f"{p['slug']}: issues disabled — skipped", file=sys.stderr)
            found, tasks_walked, tasks_kept = [], 0, 0
        else:
            key = str(p["id"])
            state_projects[key] = {}
            found, tasks_walked, tasks_kept = mine_project(
                p, previous.get(key, {}), state_projects[key], counts)
        reports.extend(found)
        source_projects.append({
            "id": p["id"],
            "slug": p["slug"],
            "name": p["name"],
            "web_url": p["web_url"],
            "issues_enabled": p["issues_enabled"],
            "reports": len(found),
            # Population counts (#103) — see mine_project()'s own docstring.
            "tasks_walked": tasks_walked,
            "tasks_kept": tasks_kept,
        })

    # Stable order: by close time, then repo, then task number. The repo key is part
    # of the sort now that the same task number can come from several repos.
    def _key(r):
        return (
            str(_nested_obj(r, "timing").get("closed") or ""),
            # `repo` is the miner's own envelope key (mine_project always sets it
            # to a dict), never foreign input, so it needs no tolerance helper.
            str((r.get("repo") or {}).get("slug") or ""),
            r.get("task") or 0,
        )

    reports.sort(key=_key)

    payload = {
        "generated_at": datetime.datetime.now(datetime.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z"),
        # `source` is the discovered project list plus the context it was discovered
        # in — the page shows it verbatim, so "which repos does this dashboard cover"
        # is answerable from data.json alone.
        "source": {"api": API, "group": GROUP, "projects": source_projects},
        # Whose result this is, and where to see it (#17): `id`/`url` are what
        # GitLab's own UI and pipeline links are built from — never claiming a value
        # the environment never gave it (both null outside CI).
        "pipeline_id": PIPELINE_ID,
        "pipeline_url": PIPELINE_URL,
        "count": len(reports),
        "reports": reports,
    }
    rebuild = _rebuild_block()
    if rebuild is not None:
        payload["rebuild"] = rebuild
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    # The version marker (MINE-OUT-7): a tiny file beside the data file repeating which run
    # produced it, so the page's rebuild wait can poll it instead of downloading the whole
    # data.json. Written AFTER the data file, from the same payload values, so it can never
    # name a run whose data was not written.
    with open(_marker_path(), "w", encoding="utf-8") as fh:
        json.dump({"pipeline_id": payload["pipeline_id"],
                   "generated_at": payload["generated_at"]}, fh)
    # Last, so that a mine that failed anywhere above leaves the old state.
    if STATE:
        _write_state(state_projects, full_mine_at)
    print(f"notes read for {counts['read']} item(s), reused for {counts['reused']}",
          file=sys.stderr)
    print(f"wrote {len(reports)} report(s) from {len(projects)} project(s) -> {OUT}",
          file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
