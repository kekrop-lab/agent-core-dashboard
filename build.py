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
                    (unused by the page today; written now so a later poll-status
                    feature needs no second envelope change). Emitted only when
                    api_url/project_id/trigger_token are ALL present and non-empty —
                    never half-populated — so the key is simply absent until these
                    variables are provisioned.
"""

from __future__ import annotations

import concurrent.futures
import datetime
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

SCHEMA = "kekrop-task-report/1"
FENCE = re.compile(r"```json\s*\n(.*?)```", re.S)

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


def _rebuild_block() -> dict | None:
    """The optional `rebuild` envelope block (#20), or None when it must be omitted.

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
        "ref": "master",
    }
    read_token = os.environ.get("DASHBOARD_READ_TOKEN")
    if read_token:
        block["read_token"] = read_token
    return block


def _get(path: str, params: dict | None = None) -> tuple[list | dict, dict]:
    """GET {API}{path}; return (parsed-json, response-headers)."""
    url = f"{API}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url)
    if TOKEN:
        req.add_header("PRIVATE-TOKEN", TOKEN)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            body = resp.read().decode("utf-8")
            return json.loads(body), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        raise SystemExit(f"HTTP {exc.code} for {url}: {detail}") from exc
    except urllib.error.URLError as exc:
        # Connection refused / DNS failure — most likely a wrong API base (e.g. the
        # localhost-derived CI_API_V4_URL used from inside a job container, where the
        # reachable base is http://gitlab:8929/api/v4). Fail hard with a clear message.
        raise SystemExit(f"cannot reach {url}: {exc.reason}") from exc


def _paginate(path: str, params: dict) -> list:
    """Walk every page of a list endpoint via the X-Next-Page header."""
    out: list = []
    page = 1
    while True:
        params = {**params, "per_page": 100, "page": page}
        data, headers = _get(path, params)
        if not isinstance(data, list):
            raise SystemExit(f"expected a list from {path}, got {type(data)}")
        out.extend(data)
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


def discover_projects() -> list[dict]:
    """Every project of DASHBOARD_GROUP, subgroups included, newest-first-agnostic.

    This replaces the old single-project config: adding a repo to the group is the
    ONLY step needed to get it onto the dashboard. Projects with the Issues feature
    turned off are kept in the envelope but not mined — their /issues endpoint 403s,
    and one such project must not take the whole build down (the mine is otherwise
    strictly fail-fast: any other HTTP error aborts).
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


def mine_project(project: dict) -> tuple[list, int, int]:
    """Every non-draft report of one project, each annotated with its repo.

    Returns (reports, tasks_walked, tasks_kept) — the last two are the #103
    population counts: how many task-typed (`issue_type == "task"`) records the
    listing carried, and how many of those yielded at least one report. A
    report-less Task is counted in `tasks_walked` but never mined.
    """
    pid = project["id"]
    issues = _paginate(f"/projects/{pid}/issues", {"scope": "all", "state": "all"})
    print(f"{project['slug']}: scanning {len(issues)} issues/tasks", file=sys.stderr)

    # `issue_title` (#70) is the title of the record's own PARENT Issue (`issue: <iid>`
    # inside the foreign kekrop-task-report/1 block) — built from this same /issues
    # listing, never a second API call and never read from inside the foreign block
    # itself (raw-first holds: that schema is never extended). Honest `null` when the
    # record has no parent (`issue` is null) or the parent iid is not in this
    # project's own listing (deleted, or moved out of the project) — never an empty
    # string or a synthesized label.
    title_by_iid = {issue["iid"]: issue.get("title") for issue in issues}

    def _mine(issue: dict) -> list:
        notes = _paginate(f"/projects/{pid}/issues/{issue['iid']}/notes", {})
        found = _reports_from_notes(notes)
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
        return found

    # The notes fetch is one round-trip per item; do them concurrently so a
    # full mine of ~hundreds of items stays under a minute (each call is
    # independent and read-only).
    reports: list = []
    tasks_walked = 0
    tasks_kept = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        for issue, found in zip(issues, pool.map(_mine, issues)):
            reports.extend(found)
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

    projects = discover_projects()
    if not projects:
        # A successful listing with zero projects is a wrong/unreadable group, not an
        # empty dashboard. Stop before OUT is opened so nothing is published (MINE-DISC-7).
        raise SystemExit(
            f"group {GROUP} has no projects: GET {API}/groups/"
            f"{urllib.parse.quote(str(GROUP), safe='')}/projects returned an empty list"
        )
    print(f"discovered {len(projects)} project(s) in group {GROUP} at {API}", file=sys.stderr)

    reports: list = []
    source_projects: list[dict] = []
    for p in projects:
        if not p["issues_enabled"]:
            print(f"{p['slug']}: issues disabled — skipped", file=sys.stderr)
            found, tasks_walked, tasks_kept = [], 0, 0
        else:
            found, tasks_walked, tasks_kept = mine_project(p)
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
    marker_path = os.path.join(os.path.dirname(os.path.abspath(OUT)), "data-version.json")
    with open(marker_path, "w", encoding="utf-8") as fh:
        json.dump({"pipeline_id": payload["pipeline_id"],
                   "generated_at": payload["generated_at"]}, fh)
    print(f"wrote {len(reports)} report(s) from {len(projects)} project(s) -> {OUT}",
          file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
