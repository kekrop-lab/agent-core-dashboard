#!/usr/bin/env python3
"""Post-mine assertion over a built data.json — the gate that makes CI green mean something.

`build.py` can technically finish "successfully" and still leave a useless file: a mine
that discovered nothing (bad/absent DASHBOARD_API_TOKEN, wrong group), or records without
the `repo` annotation the page needs to disambiguate per-project iids (#10 D3). Publishing
that would be a silent false success, so both the MR smoke job and the master `pages` job
run this check and hard-fail on it.

Usage: python ci/check_data.py <path-to-data.json>
Standard library only, same constraint as build.py (bare python:*-alpine image).
"""

from __future__ import annotations

import json
import os
import sys

# This repository's own project path — the boundary the asymmetric malformed-
# report check below (#79) uses to decide "our regression" vs. "someone else's
# tracker". GitLab CI always sets CI_PROJECT_PATH for a job running in this
# project's own pipeline; the literal is the fallback for a local run outside
# CI, and is this project's own coordinate (project_params.md §1), not a guess.
SELF_PROJECT_PATH = os.environ.get("CI_PROJECT_PATH") or "kekrop-lab/dashboards/dashboard"

# Mirrors index.html's MINED_FIELD_SPEC/malformedFields() exactly — the
# identical rule, stated once per language and referenced from both sites
# (Task #79's own requirement), never re-derived independently. A type
# disagreement with the vendored schema
# (.claude/tooling/mcp-gitlab/schemas/kekrop-task-report-1.schema.json) for a
# mined field — a prose string where the schema declares an array/object —
# makes the record malformed. `null` is never flagged for a nullable field:
# it is the schema's own honest absence, not a defect. Neither is an ABSENT
# key: dict.get() already returns None for one, same as an explicit null, and
# none of the five nullable fields is in the schema's own `required` list —
# an older report predating one of them simply omits the key, which is not a
# schema violation either.
MINED_FIELD_SPEC = [
    ("pipelines", "array", True),
    ("dispatches", "array", False),
    ("timing", "object", True),
    ("review", "object", True),
    ("qa", "object", True),
    ("code", "object", True),
]


def malformed_fields(report: dict) -> list[str]:
    bad = []
    for key, kind, nullable in MINED_FIELD_SPEC:
        value = report.get(key)
        if nullable and value is None:
            continue
        ok = isinstance(value, list) if kind == "array" else isinstance(value, dict)
        if not ok:
            bad.append(key)
    return bad


def fail(msg: str) -> None:
    print(f"ERROR: {msg}", file=sys.stderr)
    raise SystemExit(1)


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        fail("usage: check_data.py <path-to-data.json>")
    path = argv[1]

    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except OSError as exc:
        fail(f"cannot read {path}: {exc}")
    except (ValueError, RecursionError) as exc:
        # ValueError covers JSONDecodeError, UnicodeDecodeError (bytes that are not
        # UTF-8) and the interpreter's integer-digit limit on a huge number literal;
        # RecursionError is a deeply nested array/object. All are "text that does not
        # parse" and must end in an ERROR line, never a traceback (DCHK-32).
        fail(f"{path} is not valid JSON: {exc}")

    if not isinstance(data, dict):
        fail(f"{path}: expected a JSON object at the root, got {type(data).__name__}")
    if not data.get("generated_at"):
        fail(f"{path}: missing 'generated_at'")

    # `pipeline_id`/`pipeline_url` (#17) must always be present as keys — an honest
    # null (local mine, CI_PIPELINE_ID/CI_PIPELINE_URL unset) is fine; a MISSING key
    # means build.py regressed and stopped writing the field at all.
    if "pipeline_id" not in data:
        fail(f"{path}: missing 'pipeline_id' key (must be present, null when "
             f"CI_PIPELINE_ID was unset)")
    pipeline_id = data.get("pipeline_id")
    # bool is an int subclass in Python; `true`/`false` is not a pipeline id.
    if pipeline_id is not None and (not isinstance(pipeline_id, int)
                                    or isinstance(pipeline_id, bool)):
        fail(f"{path}: pipeline_id must be an int or null, got "
             f"{type(pipeline_id).__name__}")
    if "pipeline_url" not in data:
        fail(f"{path}: missing 'pipeline_url' key (must be present, null when "
             f"CI_PIPELINE_URL was unset)")
    pipeline_url = data.get("pipeline_url")
    if pipeline_url is not None and not isinstance(pipeline_url, str):
        fail(f"{path}: pipeline_url must be a string or null, got "
             f"{type(pipeline_url).__name__}")

    # `rebuild` (#20) is optional — absent on the normal instance today (the CI
    # variables it comes from are not provisioned yet, task #22) and on every local
    # mine. When present it must be fully populated: build.py only ever emits it
    # whole (never half-filled), so anything less here is a miner regression, not a
    # legitimate partial state.
    if "rebuild" in data:
        rebuild = data.get("rebuild")
        if not isinstance(rebuild, dict):
            fail(f"{path}: 'rebuild' must be an object, got {type(rebuild).__name__}")
        for key in ("api_url", "trigger_token", "ref"):
            val = rebuild.get(key)
            if not isinstance(val, str) or not val:
                fail(f"{path}: rebuild.{key} must be a non-empty string")
        project_id = rebuild.get("project_id")
        if not isinstance(project_id, int) or isinstance(project_id, bool) or not project_id:
            fail(f"{path}: rebuild.project_id must be a non-empty (non-zero) int, "
                 f"got {project_id!r}")
        # `read_token` is the one OPTIONAL key (#20 Direction) — its absence is fine,
        # but QA found that a PRESENT-but-malformed value (empty string, null, an
        # int, a bool) slipped through unchecked: "optional" governs whether the key
        # may be missing, never what shape it may take once it IS there. Left
        # unchecked, a future miner regression that ever wrote a broken read_token
        # would reach the page silently, exactly the "half-populated must never
        # reach the page" failure mode #20's Acceptance already rules out for the
        # four required keys above.
        if "read_token" in rebuild:
            read_token = rebuild.get("read_token")
            if not isinstance(read_token, str) or not read_token:
                fail(f"{path}: rebuild.read_token, when present, must be a "
                     f"non-empty string, got {read_token!r}")

    # DCHK-32: every container is shape-checked before it is read, so a wrong shape is
    # an ERROR line and never an AttributeError/TypeError traceback. An ABSENT source
    # keeps falling through to the source.projects message below (DCHK-14).
    source = data.get("source", {})
    if not isinstance(source, dict):
        fail(f"{path}: 'source' must be an object, got {type(source).__name__}")
    projects = source.get("projects")
    # An empty project list means discovery itself failed (auth, group path, or a
    # group that really has no projects) — the dashboard would render an empty page
    # while the pipeline stayed green. That is exactly the false success to catch.
    if not isinstance(projects, list) or not projects:
        fail(f"{path}: source.projects is empty — group discovery found nothing")

    # `tasks_walked`/`tasks_kept` (#103) — the population build.py walked per
    # project vs. how many of those task-typed records were kept because they
    # carry a report. Both must be present, non-negative ints, and kept <= walked
    # — a missing or zeroed count would let the page silently state an empty
    # population instead of failing the job (AGENTS.md Part 2 §1).
    for i, p in enumerate(projects):
        if not isinstance(p, dict):
            fail(f"{path}: source.projects[{i}] must be an object, got {type(p).__name__}")
        # DCHK-33: slug is a grouping key below, so a list/object (unhashable) or any
        # other non-string must never get that far. `id` is optional here (the
        # counters facts never required it) but, once present, must be the int
        # build.py copies from the API (bool is an int subclass and is not an id).
        slug = p.get("slug")
        if not isinstance(slug, str) or not slug:
            fail(f"{path}: source.projects[{i}].slug must be a non-empty string, "
                 f"got {type(slug).__name__}")
        if "id" in p and (not isinstance(p["id"], int) or isinstance(p["id"], bool)):
            fail(f"{path}: source.projects[{i}] ({slug!r}) id must be an integer, "
                 f"got {type(p['id']).__name__}")
        for key in ("tasks_walked", "tasks_kept"):
            if key not in p:
                fail(f"{path}: source.projects[{slug!r}] has no {key!r} key")
            value = p.get(key)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                fail(f"{path}: source.projects[{slug!r}].{key} must be a "
                     f"non-negative int, got {value!r}")
        walked = p.get("tasks_walked")
        kept = p.get("tasks_kept")
        if kept > walked:
            fail(f"{path}: source.projects[{slug!r}]: tasks_kept={kept} exceeds "
                 f"tasks_walked={walked}")

    reports = data.get("reports")
    if not isinstance(reports, list):
        fail(f"{path}: 'reports' must be a list")
    if data.get("count") != len(reports):
        fail(f"{path}: count={data.get('count')} disagrees with len(reports)={len(reports)}")

    # The `repo` annotation is load-bearing: without it index.html cannot tell three
    # different #142 apart, nor build a correct task/MR link (#10 D3). A record missing
    # it is a miner bug, not a data quirk — fail rather than render ambiguous links.
    for i, r in enumerate(reports):
        if not isinstance(r, dict):
            fail(f"{path}: reports[{i}] must be an object, got {type(r).__name__}")
        task = r.get("task")
        # An ABSENT repo keeps the "no repo annotation" message below (DCHK-20); a
        # present one of the wrong shape (null included) is a shape error (DCHK-32).
        repo = r.get("repo", {})
        if not isinstance(repo, dict):
            fail(f"{path}: reports[{i}] (task {task}) repo must be an object, "
                 f"got {type(repo).__name__}")
        missing = [k for k in ("id", "slug", "web_url") if not repo.get(k)]
        if missing:
            fail(f"{path}: reports[{i}] (task {task}) "
                 f"has no repo annotation ({', '.join(missing)} missing)")
        # DCHK-33: the types the miner writes. A truthy value can still be a list,
        # which would crash the slug grouping below.
        repo_id = repo["id"]
        if not isinstance(repo_id, int) or isinstance(repo_id, bool):
            fail(f"{path}: reports[{i}] (task {task}) repo.id must be an integer, "
                 f"got {type(repo_id).__name__}")
        for key in ("slug", "web_url"):
            if not isinstance(repo[key], str):
                fail(f"{path}: reports[{i}] (task {task}) repo.{key} must be a "
                     f"non-empty string, got {type(repo[key]).__name__}")

    # `issue_type` (#45) is the miner's own envelope field — the GitLab work-item
    # type ("task" | "issue" | ...) of the item the report was posted on, never taken
    # from inside the foreign kekrop-task-report/1 block. It must be present as a KEY
    # on every record (build.py always sets it, even to None it would never actually
    # get from the live API) so the page's "Tasks only" trend panel can distinguish a
    # genuine Task from an Issue closed directly, rather than an absent field reading
    # as "Task" by default. A MISSING key means build.py regressed and stopped
    # writing the field at all.
    for i, r in enumerate(reports):
        if "issue_type" not in (r or {}):
            fail(f"{path}: reports[{i}] (task {(r or {}).get('task')}) "
                 f"has no 'issue_type' key")
        issue_type = (r or {}).get("issue_type")
        if issue_type is not None and not isinstance(issue_type, str):
            fail(f"{path}: reports[{i}] (task {(r or {}).get('task')}) "
                 f"issue_type must be a string or null, got {type(issue_type).__name__}")

    # `state` (#103) is the miner's own envelope field — the GitLab item state
    # ("opened" | "closed") of the item the report was posted on, read from the same
    # /issues listing as issue_type/issue_title, never from inside the foreign
    # kekrop-task-report/1 block. It must be present as a KEY on every record (same
    # rule as issue_type/issue_title above): a MISSING key means build.py regressed
    # and stopped writing the field at all.
    for i, r in enumerate(reports):
        if "state" not in (r or {}):
            fail(f"{path}: reports[{i}] (task {(r or {}).get('task')}) "
                 f"has no 'state' key")
        state = (r or {}).get("state")
        if state is not None and not isinstance(state, str):
            fail(f"{path}: reports[{i}] (task {(r or {}).get('task')}) "
                 f"state must be a string or null, got {type(state).__name__}")

    # Cross-check tasks_kept against the mined population itself (#103): the
    # per-field checks above already reject a MISSING count, but a build.py
    # regression that silently stopped counting (leaving tasks_walked/tasks_kept
    # at their initial 0) would still pass those — it looks exactly like a
    # project that genuinely has no task-typed report. Reject that silently-empty
    # shape here: a project that actually contributed at least one task-typed
    # report must show a non-zero tasks_kept (and, since kept <= walked was
    # already asserted above, a non-zero tasks_walked too).
    mined_task_slugs: dict[str, int] = {}
    for r in reports:
        r = r or {}
        if r.get("issue_type") != "task":
            continue
        slug = (r.get("repo") or {}).get("slug")
        if slug:
            mined_task_slugs[slug] = mined_task_slugs.get(slug, 0) + 1
    for p in projects:
        slug = (p or {}).get("slug")
        mined = mined_task_slugs.get(slug, 0)
        if mined and not (p or {}).get("tasks_kept"):
            fail(f"{path}: source.projects[{slug!r}] mined {mined} task-typed "
                 f"report(s) but tasks_kept=0 — build.py's population count "
                 f"silently stopped counting")

    # `issue_title` (#70) is the miner's own envelope field — the parent Issue's
    # title, built from the project's own /issues listing, never taken from inside
    # the foreign kekrop-task-report/1 block. It must be present as a KEY on every
    # record (build.py always sets it, even to None for a standalone Task or an
    # unresolvable parent) so a record whose parent is genuinely untitled is never
    # indistinguishable from one where build.py simply regressed and stopped writing
    # the field at all.
    for i, r in enumerate(reports):
        if "issue_title" not in (r or {}):
            fail(f"{path}: reports[{i}] (task {(r or {}).get('task')}) "
                 f"has no 'issue_title' key")
        issue_title = (r or {}).get("issue_title")
        if issue_title is not None and not isinstance(issue_title, str):
            fail(f"{path}: reports[{i}] (task {(r or {}).get('task')}) "
                 f"issue_title must be a string or null, got {type(issue_title).__name__}")

    # #79: the gate that should have caught the "prose in a mined field" class
    # of defect — this check never looked inside a mined report before, so a
    # malformed report published silently and blanked the whole page (`pipes.
    # forEach is not a function`). Deliberately asymmetric, per Task #79's own
    # decision, not an oversight: `smoke` mines the live group on every MR, so
    # failing on another project's tracker data would paint THIS repository's
    # CI red until someone else repaired their own tracker, blocking all work
    # here for a defect nobody here can touch. A malformed report from this
    # repository's own tracker is our own regression and fails the job; one
    # from any other repository is reported loudly (count, repo, task iids,
    # field names) on stderr, where every `smoke` job log shows it, and never
    # fails. index.html applies the identical rule (malformedFields()) to
    # quarantine such a record out of the rendered population, so a green
    # pipeline keeps meaning what it always meant: the site would not publish
    # empty or malformed data.
    own_bad: list[tuple[object, list[str]]] = []
    foreign_bad: dict[str, list[tuple[object, list[str]]]] = {}
    for r in reports:
        r = r or {}
        fields = malformed_fields(r)
        if not fields:
            continue
        slug = (r.get("repo") or {}).get("slug") or "(unknown repo)"
        entry = (r.get("task"), fields)
        if slug == SELF_PROJECT_PATH:
            own_bad.append(entry)
        else:
            foreign_bad.setdefault(slug, []).append(entry)

    for slug, entries in sorted(foreign_bad.items()):
        tasks = ", ".join(str(t) for t, _ in entries)
        all_fields = ", ".join(sorted({f for _, fs in entries for f in fs}))
        print(
            f"WARNING: {len(entries)} malformed report(s) from '{slug}' "
            f"(tasks: {tasks}; fields: {all_fields}) — not this repository's "
            f"regression, not failing the job",
            file=sys.stderr,
        )

    if own_bad:
        tasks = ", ".join(str(t) for t, _ in own_bad)
        all_fields = ", ".join(sorted({f for _, fs in own_bad for f in fs}))
        fail(
            f"{path}: {len(own_bad)} malformed report(s) from this repository's "
            f"own tracker ({SELF_PROJECT_PATH}) (tasks: {tasks}; fields: {all_fields})"
        )

    # DCHK-34: the version marker beside the data file must exist and agree with it, so an
    # inconsistent marker is never published. Last, so a file broken in any other way still
    # reports its own, more specific, error first.
    marker_path = os.path.join(os.path.dirname(os.path.abspath(path)), "data-version.json")
    try:
        with open(marker_path, encoding="utf-8") as fh:
            marker = json.load(fh)
    except OSError as exc:
        fail(f"{path}: version marker {marker_path} cannot be read: {exc}")
    except (ValueError, RecursionError) as exc:
        fail(f"{path}: version marker {marker_path} is not valid JSON: {exc}")
    if not isinstance(marker, dict):
        fail(f"{path}: version marker {marker_path} must be a JSON object, got "
             f"{type(marker).__name__}")
    for key in ("pipeline_id", "generated_at"):
        if key not in marker or marker[key] != data.get(key):
            fail(f"{path}: version marker {marker_path} {key} "
                 f"{marker.get(key, '<missing>')!r} differs from the data file's "
                 f"{data.get(key)!r}")

    per_repo = ", ".join(f"{p['slug']}={p.get('reports')}" for p in projects)
    print(f"OK: {len(reports)} report(s) from {len(projects)} project(s) [{per_repo}]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
