# Task report dashboard for agent-core

A web page that shows what AI coding agents did on the tasks of your GitLab group: how much work,
how many tokens, how long, and at what estimated cost.

It is for teams whose agents work under
[agent-core](https://gitlab.com/kekrop-lab/agent-core/instructions). Those agents leave an
execution report on each finished GitLab task: a JSON block in a task comment. The dashboard
collects the reports from every project in your group, subgroups included. Without such reports
the page is empty.

![The dashboard on invented sample data: date filters, a breakdown by repository, a chart of tasks closed per day, a donut chart of tasks per repository, and tiles with totals and averages](assets/screenshot.png)

## What you see on the page

* **Totals and averages:** tasks, agent runs, tokens, cost, commits, lines of code, tests added,
  problems found, execution and waiting time.
* **Breakdown** by repository, AI model, agent role or work stage.
* **Trend** of work by the day each task was closed.
* **CI pipelines:** how many succeeded and how many failed.
* **Task table**, grouped by parent issue, with sortable columns and links back to GitLab.
* **Filters:** pick a date range, or click a legend entry to hide it everywhere.

Cost is an estimate. The page computes it from token counts and a price table built into it.
The page is made for desktop screens.

## Quick start

You need Python 3.10 or newer (nothing to install with pip) and a GitLab token with the `read_api`
scope that can read your group. These are shell commands for Linux, macOS or Git Bash.

```sh
export DASHBOARD_API_URL=https://gitlab.com/api/v4   # your GitLab's API address
export DASHBOARD_API_TOKEN=<your-token>
export DASHBOARD_GROUP=<your-group-path>             # a group, not a personal namespace

mkdir -p public && cp index.html public/
DASHBOARD_OUT="$PWD/public/data.json" python build.py   # collect the reports
python ci/check_data.py public/data.json                # check the result
python -m http.server -d public 8080
```

Then open <http://localhost:8080/>. Opening `index.html` straight from disk does not work, because
the browser will not load the data that way.

The page is a single file with no external resources, so it also works on an offline network.

## Deploy with GitLab CI

The repository includes a `.gitlab-ci.yml` that builds the page and publishes it with GitLab Pages.
You need GitLab with Pages enabled and a runner that can run Docker images.

1. Put this repository in a project inside the group you want to report on.
2. Create a group access token for that group: role Reporter, scope `read_api`. On a free
   gitlab.com plan (group tokens there need Premium or Ultimate), a personal access token with
   `read_api` does the same job. It reads everything its owner can, so give it an expiry date.
3. In the project, go to Settings, CI/CD, Variables. Add the token as `DASHBOARD_API_TOKEN` and
   mask it. Leave it unprotected if your default branch is not protected.
4. Run a pipeline on the default branch. A newly published Pages site can take a few minutes to
   appear.

The data is as fresh as the last run. To update it regularly, add a pipeline schedule.

| Variable | Needed | What it is |
|---|---|---|
| `DASHBOARD_API_TOKEN` | yes | The token that reads the reports. |
| `DASHBOARD_GROUP` | no | Group to report on. Default: the top-level group of the project. |
| `DASHBOARD_API_URL` | no | GitLab API address, if CI jobs cannot reach the default one. |

## Refresh data button (optional)

The **Refresh data** button starts a new build from the page. Its tokens are published in
`data.json`, so anyone who can open the page can use them.

**Required first step:** in the project, go to Settings, CI/CD, Variables and set "Minimum role to
use pipeline variables" to "No one allowed". Otherwise a visitor can start a pipeline with their
own `DASHBOARD_API_URL` and have your `DASHBOARD_API_TOKEN` sent to their server. The button keeps
working, because it sends no variables. Self-managed GitLab does not set this by default.

Then add these variables:

| Variable | Needed | What it is |
|---|---|---|
| `DASHBOARD_PUBLIC_API_URL` | yes | GitLab API address as a browser sees it, for example `https://gitlab.example.com/api/v4`. |
| `DASHBOARD_TRIGGER_TOKEN` | yes | A pipeline trigger token of this project. Mask it. |
| `DASHBOARD_READ_TOKEN` | no | A project access token of this project (role Reporter, scope `read_api`) so the button can show progress. Mask it. |

Never put a personal access token into `DASHBOARD_READ_TOKEN`: visitors would get everything its
owner can read. A free gitlab.com plan has no project access tokens, so leave the variable unset
there. The button still works, but does not show progress.

## Security

**Anyone who can open the page can read `data.json`.** It holds the collected reports, with task
titles from your group. Check who has access to your Pages site.

With the Refresh data button set up, a visitor can also start pipelines in the dashboard project,
and with the read token can read that project through the API. `DASHBOARD_API_TOKEN` is not written
into `data.json`, but it stays safe only with the setting described above.

## About this repository

This is a snapshot mirror: one commit per release, published to
[gitlab.com/kekrop-lab/agent-core/dashboard](https://gitlab.com/kekrop-lab/agent-core/dashboard).
Development happens on a private GitLab instance.

## License

MIT, see [LICENSE](LICENSE).
