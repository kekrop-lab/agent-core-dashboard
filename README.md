# dashboard — multi-repo execution-report dashboard

A static dashboard over the per-task **execution reports** produced across a GitLab group:
`build.py` mines the fenced `kekrop-task-report/1` JSON blocks that a repo's task-close procedure
leaves as an Issue/Task comment, writes `data.json`, and `index.html` renders it — one
self-contained page, no server, no database, no external resource.

> **This is a public snapshot mirror.** Development happens on a private GitLab instance; each
> `vX.Y.Z` release publishes one synthetic commit here with a curated file set (see below) — this
> mirror carries no branch/task history, and its own CI is disabled. Internal design notes live in
> [`docs/internals.md`](docs/internals.md) and are deliberately not part of this snapshot.

## What the page shows

A Tasks section with a sortable table grouped by Issue, charted breakdowns across four dimensions
(repository, model, role, and stage) with metrics (count, tokens, time) whose labels vary by dimension,
and a "Trend by closing day" chart that surfaces work patterns. The legend acts as the page's filter —
click a value to hide it everywhere (tiles, charts, and Tasks alike); selections persist per dimension
and combine across dimensions. Hovering a series isolates it across the breakdown block. Task rows show
sortable "Waited" and "Execution" columns tracking queue time and execution time separately. Every
grouping key and every link is repo-qualified — built from that record's own `repo.web_url` — because
the same task/issue number recurs across projects.

## Quick start — point it at your group

Put the dashboard project **inside the group you want reported on** — everything under that
group, subgroups included, is mined, and adding a repo to the group is the only step needed to
get it on the dashboard; in CI, `DASHBOARD_GROUP` defaults to the predefined
`CI_PROJECT_ROOT_NAMESPACE` (your project's top-level group), so this is all that's needed for
the common case. Set `DASHBOARD_GROUP` explicitly (env var locally, or a project CI/CD variable
in the pipeline) only when the dashboard project deliberately lives outside the group it reports
on. A **personal namespace is not a group**: if the dashboard project lives under a personal
account instead, `DASHBOARD_GROUP` resolves to a username, and `build.py` fails fast with an
explicit `<name> is a user namespace, not a group` error instead of a bare, unexplained 404.

```sh
export GITLAB_TOKEN=<a PAT with read access to your group>   # or DASHBOARD_API_TOKEN
export DASHBOARD_GROUP=<your-group-path-or-id>                # default (in CI): the project's root namespace
mkdir -p public && cp index.html public/
DASHBOARD_OUT="$PWD/public/data.json" python build.py
python ci/check_data.py public/data.json
python -m http.server -d public 8080     # then open http://localhost:8080/
```

Python 3.10+, standard library only — nothing to install. Serve `public/` over HTTP, not
`file://`: `fetch("data.json")` is blocked on the `file://` scheme. Env vars: `DASHBOARD_API_URL`
(the GitLab API base, e.g. `https://gitlab.example.com/api/v4`), `DASHBOARD_API_TOKEN` /
`GITLAB_TOKEN`, `DASHBOARD_GROUP` (locally, defaults to `kekrop-lab`; in CI, defaults to
`CI_PROJECT_ROOT_NAMESPACE`), `DASHBOARD_OUT`.

## Input contract

The miner extracts every non-draft fenced `kekrop-task-report/1` JSON block from each project's
issue/task notes; it never reads the surrounding prose, and never extends that schema. A mined
record carries the foreign schema data plus the miner's own envelope (`repo`, `source`, `issue_type`).
A group whose repos don't leave those comments is honestly empty — no reports, no error, just zero
records. `data.json` is generated on demand and is **not** committed to this repo.

## Deploying in GitLab CI

The pipeline's configuration lives in project CI/CD variables (under Settings → CI/CD →
Variables — never on the group). One is required for the mine itself; one more is
optional; three additional variables enable the optional "Refresh data" button on the
page.

**Mining:**

* **`DASHBOARD_API_TOKEN`** — a **group access token** on the group you're mining,
  role Reporter, scope `read_api` (read-only — the miner never writes). Create it yourself under
  the group's Settings → Access tokens, then add it to your project as a **masked** CI/CD
  variable named `DASHBOARD_API_TOKEN`; `build.py` sends it as the `PRIVATE-TOKEN` header. Every
  job that mines (`smoke`, `pages`, `publish-report-host`) fail-stops with an explicit
  "`DASHBOARD_API_TOKEN` is not set" message when it's absent, before attempting anything — that
  is intended behaviour, not a bug: a "green" pipeline that had silently mined nothing, or mined
  unauthenticated, would be worse than a red one.
* **`DASHBOARD_API_URL`** (optional — most instances need nothing here) — only required when your
  GitLab instance's own `external_url` is not reachable from *inside* a CI job container on your
  runner (e.g. it resolves to `localhost`, which inside a container means the container itself,
  not the host). Without it, `build.py` falls back to the predefined `CI_API_V4_URL`, which is
  correct out of the box for any instance reachable at its own `external_url` — including
  gitlab.com and most self-managed instances. Set `DASHBOARD_API_URL` as a project CI/CD variable
  (plain text, e.g. `https://gitlab.example.com/api/v4`) only if you hit that specific case.

**"Refresh data" button (optional):**

The page displays an optional "Refresh data" button when `DASHBOARD_PUBLIC_API_URL`,
`DASHBOARD_TRIGGER_TOKEN`, and `CI_PROJECT_ID` (automatic) are all present and
non-empty; no button when any is missing — that is the normal, supported state for
a cloner who wants none of this. Additionally:

* **`DASHBOARD_PUBLIC_API_URL`** — the browser-reachable GitLab API base (e.g.
  `https://gitlab.example.com/api/v4`), deliberately NOT the in-network
  `DASHBOARD_API_URL` the miner uses. The button fires a pipeline trigger from the
  browser, which must reach the real, public API.
* **`DASHBOARD_TRIGGER_TOKEN`** — a pipeline trigger token, scoped to the dashboard
  project itself. Set it as a **masked** variable.
* **`DASHBOARD_READ_TOKEN`** — a project access token on the dashboard project, role
  Reporter, scope `read_api`, **optional**. The page uses it to poll the triggered
  pipeline's outcome (success/failure/running). Without it, the page can fire a
  rebuild but cannot observe its status; it keeps showing a neutral, time-based
  waiting message rather than reporting a status it never observed. This is a
  supported (if less informative) state.

**Security note:** Both `DASHBOARD_TRIGGER_TOKEN` and `DASHBOARD_READ_TOKEN` are
written into the published `data.json` and are therefore readable by anyone who can
access the dashboard. This is inherent to a static page with no server — a reader
must be able to weigh the consequence: the trigger token can fire pipelines on the
dashboard project only, nothing more.

| Job | What |
|---|---|
| `lint` | syntax + self-contained-page check (no external `src=`/`href=`/`url(...)`/`@import`) |
| `smoke` | a real mine against the live API, then `ci/check_data.py` over the result |
| `pages` | the same mine, then publish to GitLab Pages — runs only when the group-level `REPORTS_ROOT` variable is unset |
| `publish-report-host` | the same mine, then copy into a shared report host instead — runs only when `REPORTS_ROOT` is set (an infrastructure choice some GitLab instances make; see the vendored `.claude/publish-layout.md` contract) |
| `publish-release` | on a `vX.Y.Z` tag, snapshot-publish a curated tree to a public mirror |

**GitLab Pages delay.** If your instance deploys via `pages`, a newly published site is
often not visible for several minutes after a green pipeline — that gap is the Pages
daemon's own cache, not a bug in this project. It is configurable (the cache TTL) on a
self-managed GitLab instance; on gitlab.com it is not configurable.

## Invariants

* **Self-contained page** — `index.html` references no external resource, ever.
* **Raw-first mining** — the `kekrop-task-report/1` schema is mined untouched; the miner's envelope
  never extends that foreign schema, only wraps it with its own annotations.
* **Repo-qualified everything** — every grouping key and link is built from the record's own repo,
  never a hardcoded project base URL.
* **Never publish silently-empty data** — a failed mine (bad token, bad group) hard-fails the job
  rather than deploying an empty site.

## License

MIT — see `LICENSE`.
