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
import sys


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
    except json.JSONDecodeError as exc:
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
    if pipeline_id is not None and not isinstance(pipeline_id, int):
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

    source = data.get("source") or {}
    projects = source.get("projects")
    # An empty project list means discovery itself failed (auth, group path, or a
    # group that really has no projects) — the dashboard would render an empty page
    # while the pipeline stayed green. That is exactly the false success to catch.
    if not isinstance(projects, list) or not projects:
        fail(f"{path}: source.projects is empty — group discovery found nothing")

    reports = data.get("reports")
    if not isinstance(reports, list):
        fail(f"{path}: 'reports' must be a list")
    if data.get("count") != len(reports):
        fail(f"{path}: count={data.get('count')} disagrees with len(reports)={len(reports)}")

    # The `repo` annotation is load-bearing: without it index.html cannot tell three
    # different #142 apart, nor build a correct task/MR link (#10 D3). A record missing
    # it is a miner bug, not a data quirk — fail rather than render ambiguous links.
    for i, r in enumerate(reports):
        repo = (r or {}).get("repo") or {}
        missing = [k for k in ("id", "slug", "web_url") if not repo.get(k)]
        if missing:
            fail(f"{path}: reports[{i}] (task {(r or {}).get('task')}) "
                 f"has no repo annotation ({', '.join(missing)} missing)")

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

    per_repo = ", ".join(f"{p.get('slug')}={p.get('reports')}" for p in projects)
    print(f"OK: {len(reports)} report(s) from {len(projects)} project(s) [{per_repo}]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
