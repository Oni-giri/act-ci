# UI speed harness

Measures how fast the admin UI feels in a real browser (Chromium, through Python Playwright),
with realistic data. It measured the Jinja pages for the baseline (ACT-44), and it will measure
the React pages with the same data and checks.

## Run it

Playwright isn't an Act-CI dependency. Install it once in your development environment:

```sh
pip install -e ".[dev,bench]"
python -m playwright install chromium
```

Then, from the repository root:

```sh
unset DOCKER_HOST
PYTHONPATH=src python -m scripts.ui_bench --out /tmp/ui-bench/run1
```

A full run takes about 5 minutes. It writes `results.json` (every sample) and `summary.md`
(tables) to `--out`. Don't commit results.

The harness starts Act-CI in a separate Python process (`child.py`, a fresh interpreter), with
temporary data, on a free `127.0.0.1` port. Another short-lived process seeds the data first, so
seeding leaves nothing in the server's memory. The server process runs the log growth; the
harness drives it with one-line JSON commands on its stdin and stdout. Playwright
runs in the harness's own process, so it doesn't share memory or the Python lock with Act-CI. The runner, scheduler and image cleanup are off, and the Docker address
points to a socket that doesn't exist, so it never touches Docker. The browser can only reach
`127.0.0.1`: other hosts fail at once, so results don't depend on the network. The pages
need none: the Omakase fonts are served with the CSS.

Options:

| Option | Default | Meaning |
| --- | --- | --- |
| `--pages` | `all` | Page names from the page file, comma-separated |
| `--measures` | `all` | `first_load,navigate,revisit,back,live,rss` |
| `--iterations` | 20 | Counted samples per page and measure |
| `--warmup` | 2 | Samples taken first and not counted |
| `--state` | `active` | `active`: two running runs keep getting new log output. `idle`: nothing changes |
| `--grow-chars`, `--grow-interval` | 1024, 1.5 | New log output per tick, and seconds between ticks |
| `--ui` / `--pages-file` | `jinja` | Page definitions: `pages/<ui>.json`, or any file |
| `--runs` | 200 | Runs in the test data |
| `--app-factory` | `act_ci.app:create_app` | `module:callable` or `path/to/file.py:callable` that takes `Settings` and returns the app. Called in the seeding and server processes, for example to register pages first. A file path is relative to the current folder |

Check the machine is quiet first (`uptime`). The load average is saved with the results; if it
was high, run again. Compare runs only with the same data, browser and machine.

## Test data

`seed.py` builds the same data every time through `CiService` and the database: 8 repositories
with every credential type and saved secrets, a Git connection, 200 runs in every status (with
several jobs and steps, failures, overlays, private runs, a rerun and kept artifacts), workflow
limits, schedules, API tokens with queue limits, about 450 activity rows, GitHub settings with
pull request commits, and Impact settings. IDs and times differ between runs.

Two runs are `running`. A background thread appends log output to each of them through
`Database.upsert_step_log`, as the runner does. The main one has a step that starts at 1.6 MiB;
before the live-update measure it's brought to just under 2 MiB, and it keeps growing during it.

## What each number means

Times are in milliseconds, reported as the median and the 95th percentile (linear interpolation)
of the counted samples. Each time has two forms:

- **Content**: the page's ready check passes. A page script records the time when the URL
  matches, the whole document is parsed, and every selector and text in the page's `ready`
  definition is present.
- **Painted**: the next animation frame after that, which is close to when it's on screen. Use
  this one for the quality gates.

The measures:

- `first_load`: a new browser profile (empty cache) opens the page directly. Time from the
  start of navigation. Also records time to first byte, DOMContentLoaded, first contentful
  paint, bytes transferred and requests.
- `navigate`: a page not yet visited. A new browser profile opens the page's `via` page, then
  clicks the link to the page. Time from the click. For Jinja this is a full page load with
  shared CSS already cached; for React it includes loading the page's code and data.
- `revisit`: a page already visited. In one profile, from the page, click to its `via` page,
  then click back to the page. Time from the second click.
- `back`: in one profile, from the page, click to its `via` page, then press the browser's
  Back button. Also counts how many times the page came back from the back/forward cache.
- `live`: opens a page with a `poll` list and lets it run. For each live-update request (path
  matches a `poll` pattern): the response body size in bytes as the server sent it (the app
  doesn't compress), and the server time from receiving the request to sending the last byte.
  The server process keeps these figures only for paths that match a `poll` pattern. Both UIs
  poll `/admin/api/runs/<id>` and then `/admin/api/runs/<id>/logs`, so each update counts as
  two requests; each sample has its `path`. Results from before ACT-43 counted the Jinja page's
  one `/runs/<id>/live` request and aren't comparable.
  Also records the growing step's size before and after.
- `rss`: the Act-CI server process's resident memory while idle, in MiB. The process collects
  garbage and hands freed memory back to the system when the harness asks; after 3 s the harness
  reads its `VmRSS` from `/proc` 6 times, half a second apart, and takes the median. Measured
  after every page was requested once and before the browser starts, and again after the browser
  closes. The process also holds uvicorn, the seed code and the log growth thread, which a
  production server doesn't, so compare the same row between runs. Results before this change
  (ACT-51) measured the harness's own process, Playwright included, and aren't comparable.

## Page definitions

`pages/jinja.json` lists the pages. Each has a `name`, a `url`, the `via` page it's reached
from, the `link` selector to click on that page, and a `ready` check (`selectors` that must
exist and `text` pairs of selector and substring). Pages with live updates have `poll`, a list
of regular expressions for request paths. `{placeholders}` are filled from the test data
(`featured_run`, `live_run`, `repo_id` and others; see `seed.py`).

To measure the React UI, add `pages/react.json` with the same page names and React's ready
checks, and run with `--ui react`. Keep each ready check unique to its page, so content left
over from the previous page can't pass it.

`tests/test_ui_bench_harness.py` checks the test data, the page definitions against the Jinja
pages, and the statistics, without a browser.
