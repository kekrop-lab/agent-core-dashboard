# dashboard — multi-repo execution-report dashboard

A static dashboard over the per-task **execution reports** produced across a GitLab group:
`build.py` mines the fenced `kekrop-task-report/1` JSON blocks that a repo's task-close procedure
leaves as an Issue/Task comment, writes `data.json` (plus a tiny `data-version.json` marker beside it), and `index.html` renders it — one
self-contained page, no server, no database, no external resource.

> **This is a public snapshot mirror.** Development happens on a private GitLab instance; each
> `vX.Y.Z` release publishes one synthetic commit here with a curated file set (see below) — this
> mirror carries no branch/task history, and its own CI is disabled. Internal design notes live in
> the fact-checked `docs/` tree and are deliberately not part of this snapshot.

## What the page shows

A Tasks section with a sortable table grouped by Issue — each Issue group row keeps its header text and also
shows Σ totals under the Execution, Waited, Problems and Cost columns (`covers c/n` when only some of its
tasks are measured); charted breakdowns across four dimensions
(repository, model, role, and stage) with metrics (count, tokens, time) whose labels vary by dimension;
a "Trend by closing day" chart that surfaces work patterns; and a "Pipelines — success / failure" chart
showing pipeline health. Summary tiles are grouped into two blocks: **Totals** (eight tiles summing Tasks,
Dispatches, Tokens with composition breakdown, Problems found, Commits, Lines of code, Tests added, and
Cost) and **Averages** (six medians — Tokens / task, Cost / task, Execution time, Lines of code / task,
Pipelines / task, Commits / task — plus Rework percentage and Waited time, which is a mean). Execution
time is the agents' pure working time: the sum of a report's dispatch windows (`ended - started`), measured
only when every dispatch is timed. A bucket with no measured
tokens, or no priceable dispatch, shows an explicit absence rather than a zero. Cost is computed in the
page from the raw per-dispatch token split (`input`/`output`/`cache_read`/`cache_write`/`cache_write_1h`)
against a dated, hardcoded rate table keyed by `model.family`; a dispatch prices only when every one of
those five fields is a measured number and its family resolves in the table — a partial split, or an
unresolvable family (never guessed at a neighbouring one's rate), excludes that dispatch whole. Tile
captions are kept short; coverage statements (which dispatches or tasks contributed to each figure)
remain visible in the caption, while longer explanations live in tooltips behind an "i" control — focus
or hover the button to see it, and press Escape to dismiss. When a breakdown tile covers only part
of its units, its hover tip states "covers N of M" with the unit the metric measures — dispatches,
or reports for the time metric over repository. Some tooltips — the Tokens tile's composition bar segments and the Pipelines chart
segments — are keyboard-reachable; the per-task stage bar deliberately is not (its segments carry no
information found elsewhere). Every currency figure on the page sits beside a visible "rates as of"
caption. The legend acts as the page's filter — click a value to hide it everywhere (tiles, charts,
and Tasks alike); selections persist per dimension and combine across dimensions. Hovering a series
isolates it across the breakdown block. Task rows show sortable "Waited", "Execution" and "Cost" columns: queue
time, dispatch-window working time and per-task cost (measured only when every dispatch is priced). Every grouping key and every link is repo-qualified — built
from that record's own `repo.web_url` — because the same task/issue number recurs across projects.

The Trend, Total, Issue rollups and Tasks panels clip their content at a fixed height and offer an
Expand control only when the content is taller; the check is repeated on window resize, so narrowing
the window can make it appear. A dropped-report
group lists "unattributable" first.

The page targets desktop widths from roughly 850 px upward; below that, the sticky filter bar may
change height when a rebuild goes live.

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
record carries the foreign schema data plus the miner's own envelope (`repo`, `source`, `issue_type`,
`issue_title`, `state` — the item's GitLab state, `opened`/`closed`). An item whose issue number is
not an integer is kept with a null `issue_title` rather than aborting the mine, and the page treats
it as having no parent Issue.
A group whose repos don't leave those comments is honestly empty — no reports, no error, just zero
records. A group where discovery finds zero projects is different: `build.py` exits non-zero rather
than write an empty `data.json`. `ci/check_data.py` reports a malformed `data.json` shape as `ERROR`
lines and a non-zero exit, never a traceback. `data.json` and the `data-version.json` marker (`pipeline_id`, `generated_at`) are generated on demand and are **not** committed to this repo; `ci/check_data.py` also checks that the marker agrees with the data file. Each
`source.projects[]` entry also carries `tasks_walked`/`tasks_kept`: how many task-typed items the
mine walked, and how many of those were kept because they carry a report — a report-less Task is
counted but never mined, and the page states this population as its own line above the summary
tiles ("N tasks total, M with a report").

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

While waiting for a refresh, the page polls only the small `data-version.json` marker
(bypassing caches) and downloads `data.json` once, when the marker names the triggered pipeline.

**Security note:** Both `DASHBOARD_TRIGGER_TOKEN` and `DASHBOARD_READ_TOKEN` are
written into the published `data.json` and are therefore readable by anyone who can
access the dashboard. This is inherent to a static page with no server — a reader
must be able to weigh the consequence: the trigger token can fire pipelines on the
dashboard project only, nothing more.

| Job | What |
|---|---|
| `lint` | syntax + self-contained-page check (no external `src=`/`href=`/`url(...)`/`@import`) |
| `unit` | the test suite: stdlib `unittest` plus Node's built-in `node:test` — no pip, no npm |
| `smoke` | a real mine against the live API, then `ci/check_data.py` over the result |
| `pages` | the same mine, then publish to GitLab Pages — runs only when the group-level `REPORTS_ROOT` variable is unset |
| `publish-report-host` | the same mine, then copy into a shared report host instead (`index.html` first, then `data.json`, then the `data-version.json` marker last; `data.json` and the marker atomically, `index.html` as a plain copy) — runs only when `REPORTS_ROOT` is set (an infrastructure choice some GitLab instances make; see the vendored `.claude/publish-layout.md` contract) |
| `publish-release` | on a `vX.Y.Z` tag, snapshot-publish a curated tree to a public mirror |
| `render-check` | release pipelines only (the `chore/release-vX.Y.Z` push, its MR to `master`, the `vX.Y.Z` tag): the real `index.html` in headless Chromium — zero exceptions and console errors on a real mine, committed fixtures (populated, empty, a rich one driven through legend, date-range, sort, tooltip and Expand/Collapse interactions) and a failed load; blocking (`allow_failure: false`) |

**Release flow.** A release is cut on `chore/release-vX.Y.Z` from `master`; that branch's pipeline and
its MR into `master` run `render-check`, the MR merges only on green, and the annotated `vX.Y.Z` tag is
then created on `master` (its pipeline runs `render-check` again and then `publish-release`). Task
branches, ordinary MRs and `master` pushes never run it.

**GitLab Pages delay.** If your instance deploys via `pages`, a newly published site is
often not visible for several minutes after a green pipeline — that gap is the Pages
daemon's own cache, not a bug in this project. It is configurable (the cache TTL) on a
self-managed GitLab instance; on gitlab.com it is not configurable.

## Favicon

`index.html` inlines its tab icon as a `data:` URI (`<link rel="icon" type="image/png"
href="data:image/png;base64,...">` in `<head>`) rather than referencing an external file — the page
stays self-contained (see Invariants below). The processed master this data URI is derived from is
committed at `assets/favicon.png`: a 128×128 indexed-palette PNG with a transparent background,
cropped from the project owner's source artwork (a JPEG icon on a plain white field) by flood-filling
the white surround from the image edges — never by a global white colour-key, which would also erase
the white figure and check mark drawn *inside* the icon — then cropping to the artwork's own bounding
box, downscaling and palette-quantizing for size.

To regenerate the inlined data URI from the committed master after a change to
`assets/favicon.png`, base64-encode it and paste the result into the `href` of that one `<link>` tag:

```
python -c "import base64; print(base64.b64encode(open('assets/favicon.png','rb').read()).decode())"
```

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
