# ojs

Tools for working with the Open Journal Systems (OJS) API.

Pulls submissions, publications, reviews, users, and publication view statistics
from an OJS journal's `/api/v1/*` REST API, downloads the attached file artifacts
(manuscripts, revisions, reviewer attachments, and production galleys), and
normalizes the JSON into typed relational tables backed by polars. Incremental
sync re-pulls only what changed since the last run, so routine top-ups stay
cheap. A typed schema layer (`Column`/`Table` classes) is the single source of
truth for normalization and doubles as exportable column documentation. Also
normalizes the OJS dashboard's Articles and Reviews CSV report exports. Ships a
Typer CLI for the common fetch, download, and normalize workflows. Built against
the [OJS 3.3 REST API](https://docs.pkp.sfu.ca/dev/api/ojs/3.3); other versions
are untested and may differ, as the REST API saw breaking changes between 3.2
and 3.3.

## Project Structure

```
ojs/
├── cli.py              # Typer CLI: init, articles, reviews, api (+ schema docs)
├── errors.py           # OjsError hierarchy raised by the run entry points
├── fsutil.py           # Atomic file writes shared by every pipeline
├── paths.py            # Output directory resolution (argument → env var → default)
├── retry.py            # Shared retry policy for both pipelines (retry_transient)
├── schema.py           # Typed schema framework: Column/Table, apply(), doc export
├── utils.py            # HTML stripping, localized fields, sample logging
├── website/            # Website CSV-export pipelines
│   ├── run.py          # run_report_fetch / run_norm entry points
│   ├── reports.py      # Authenticated report-CSV fetch (OJS login + download)
│   ├── session.py      # `ojs login`: browser sign-in and the saved session
│   ├── articles/       # Wide CSV → submissions, authors, editors, decisions
│   │   ├── normalize.py    # Unpivot the wide CSV into the four tables
│   │   └── schemas.py      # Submissions/Authors/Editors/Decisions schemas
│   └── reviews/        # Long CSV → reviews
│       ├── normalize.py    # Rename and type-cast review data
│       └── schemas.py      # Reviews schema
└── api/                # REST pipeline
    ├── run.py          # run_fetch / run_download / run_norm entry points
    ├── client.py       # OJS REST client (httpx, pagination, early-stop)
    ├── files.py        # Submission file artifact downloads (disk layout, manifest)
    ├── normalize.py    # JSON → relational tables (schema-driven)
    ├── schemas.py      # API table schema classes
    ├── sync.py         # Incremental sync: high-water-mark state, raw-JSON upsert
    └── swagger.json    # OJS API reference (snapshot)
```

The CLI is a thin shell over `api/run.py` and `website/run.py`: every command
resolves its options, calls the matching `run_*` function, and turns an error
into an exit code. The pipelines themselves are importable — see
[Using ojs as a library](#using-ojs-as-a-library).

## Installation

```bash
uv tool install ojs
```

As a project dependency:

```bash
uv add ojs
```

From GitHub instead of PyPI:

```bash
uv tool install git+https://github.com/gitronald/ojs.git
# or, as a dependency: uv add git+https://github.com/gitronald/ojs.git
```

From source (for development):

```bash
git clone https://github.com/gitronald/ojs.git
cd ojs
uv sync
```

## Configuration

The CLI reads from a `.env` file in the current directory. Run `ojs init` to
scaffold one — it prompts for the journal URL and API token, and writes `.env`
with `0600` permissions:

```bash
ojs init
```

**Getting an API key.** In OJS, open your user profile
(`https://example.org/index.php/myjournal/user/profile`), select the **API Key**
tab, check **Enable external applications with the API key to access this
account**, and copy the key — use the **(re)generate** button if one isn't set
yet.

Values can also come from the environment. A user-level config file is loaded as
a fallback for anything not set in the current directory's `.env` (which takes
precedence): `~/.config/ojs/.env` by default, or the file named by
`OJS_CONFIG_PATH`.

| Variable | Default | Purpose |
| --- | --- | --- |
| `OJS_CONFIG_PATH` | `~/.config/ojs/.env` | User-level config file, loaded as a fallback for values the current directory's `.env` and the environment don't set |
| `OJS_BASE_URL` | (required for `api`) | OJS journal URL (e.g. `https://example.org/index.php/myjournal`) |
| `OJS_API_KEY` | (required for `api`) | OJS API token |
| `OJS_USERNAME` | (required for website `fetch`) | Editorial-manager login username |
| `OJS_PASSWORD` | (required for website `fetch`) | Password for that account |
| `OJS_SESSION_PATH` | `~/.config/ojs/session.json` | Where `ojs login` saves the website session |
| `OJS_REVIEWS_REPORT_URL` | (required for `reviews fetch`) | Review Report export URL (absolute, or a path relative to `OJS_BASE_URL`) |
| `OJS_ARTICLES_REPORT_URL` | (required for `articles fetch`) | Articles Report export URL (absolute, or a path relative to `OJS_BASE_URL`) |
| `OJS_DOWNLOADS_DIR` | `data/ojs-website` | Website CSV exports + normalized output |
| `OJS_ARTICLES_DIR` | `$OJS_DOWNLOADS_DIR/articles` | Articles output dir |
| `OJS_REVIEWS_DIR` | `$OJS_DOWNLOADS_DIR/reviews` | Reviews output dir |
| `OJS_API_DIR` | `data/ojs-api` | API JSON dump dir |
| `OJS_FILES_DIR` | `$OJS_API_DIR/files` | Where downloaded submission files land |

## CLI Commands

`norm` reads the typed schema classes directly — no separate step is required.
`schema` exports a `table_schemas.csv` documenting each table's columns, dtypes,
source mapping, and whether each column appears in the normalized output
(`in_output`).

### API

Fetch raw JSON from the REST API, download file artifacts, and normalize into
relational tables.

```bash
ojs api fetch               # fetch raw JSON from the OJS REST API
ojs api stats               # fetch the view statistics alone
ojs api download            # download submission file artifacts (PDFs, etc.)
ojs api norm                # normalize API JSON into relational tables
ojs api schema              # export table_schemas.csv docs
```

### Articles

Fetch and normalize the OJS dashboard's Articles Report CSV export.

```bash
ojs articles fetch          # download the latest articles export from the website
ojs articles norm           # normalize the most recent articles export
ojs articles schema         # export table_schemas.csv docs
```

### Reviews

Fetch and normalize the OJS dashboard's Review Report CSV export.

```bash
ojs reviews fetch           # download the latest reviews export from the website
ojs reviews norm            # normalize the most recent reviews export
ojs reviews schema          # export table_schemas.csv docs
```

### Website report fetch

The Articles and Review reports are OJS dashboard exports (Statistics > Tools),
not REST endpoints, so `fetch` authenticates differently from the `api` commands:
it logs in with `OJS_USERNAME` / `OJS_PASSWORD` to establish a session, then
downloads the report at `OJS_REVIEWS_REPORT_URL` / `OJS_ARTICLES_REPORT_URL`. The
CSV lands in `OJS_DOWNLOADS_DIR` as `reviews-<YYYYMMDD>.csv` /
`articles-<YYYYMMDD>.csv`, where the matching `norm` command picks up the newest
file. The report URLs are instance-specific — set them in `.env` (see
`.env.example`).

A transient failure of the login or the download (a 429, a 5xx, a timeout, a refused
connection) is retried as the API requests are: three attempts, waiting 2 then 4
seconds, each one logging in again on a new session. A refused sign-in is never
retried, so a wrong password is sent once.

### Website login through a browser

Some OJS sites put a CAPTCHA on the login form, which refuses the scripted login
above. `ojs login` opens an ordinary Chrome or Chromium window on the login page
instead. Sign in with "Keep me logged in" ticked, then close the window:

```bash
uv add "ojs[browser]"       # adds Playwright, which reads the closed window's cookies
ojs login                   # waits up to 300 seconds; --timeout changes it
```

It saves the site's cookies and the browser's User-Agent, and the website `fetch`
commands use them from then on without sending the password. When OJS ends the
session, a fetch tries the login form again, and its error says to run `ojs login`.

The session file, and the window's own profile in `chrome-profile` beside it, sign
their holder in as that account. Both are readable by their owner only; keep them out
of version control and synced folders.

### Article view stats

`ojs api fetch` also pulls publication view stats from the OJS `/stats/publications/*`
endpoints (skip with `--no-stats`). The API only exposes aggregated counts — the
finest granularity is **daily** (there are no per-event timestamps).

| Flag | Default | Purpose |
| --- | --- | --- |
| `--stats / --no-stats` | on | Toggle stats collection (e.g. when the API key lacks stats access) |
| `--stats-interval` | `day` | Timeline granularity: `day` or `month` |
| `--stats-since` | (none) | `dateStart` filter (`YYYY-MM-DD`) |
| `--stats-until` | (none) | `dateEnd` filter (`YYYY-MM-DD`) |

`ojs api norm` then writes three extra tables:

- `publication_stats` — one row per published submission with abstract, all-galley, PDF, HTML, and other view totals.
- `views_timeline` — long format (`submission_id`, `date`, `interval`, `views`, `kind`) with a per-submission abstract and galley series. `interval` records the granularity (`day` or `month`) a point was fetched at, so a file mixing both stays separable — filter on it rather than summing across intervals.
- `views_timeline_totals` — long format (`date`, `interval`, `views`, `kind`) with the journal-wide abstract and galley series, from the aggregate `/stats/publications/{abstract,galley}` endpoints (the data behind the OJS statistics-page graph). Use this for journal-wide totals rather than summing `views_timeline`.

If the API key lacks stats access (the stats requests return 403 or 404), `fetch` logs a note, skips the stats files, and exits 0, and `norm` simply omits the three tables.

The statistics are fetched last, with one request for each published submission and
view kind, so they are the part of a fetch most likely to fail on a slow server. When
one of those requests fails after its retries, `fetch` keeps everything else it
fetched, leaves the statistics files as they were, prints a warning, and exits 0:

```
Warning: view statistics were not fetched (HTTP 504 Gateway Time-out); everything else was saved. Run "ojs api stats" to fetch them.
```

`ojs api stats` fetches the three statistics files and nothing else:

```bash
ojs api stats                       # the window the sync state gives, merged in
ojs api stats --since 2026-01-01    # the timelines from a date, merged in
ojs api stats --full                # the timelines from the beginning, overwritten
```

It takes `--interval` and `--until` as `fetch` takes `--stats-interval` and
`--stats-until`. With no sync state (no `--incremental` or `--full` fetch has run in
the folder) it fetches the timelines from the beginning. A failure, a refusal
included, is an error and exits 1, and nothing is written.

### User details

The `/users` list returns a summary of each account. `--user-details` adds one
request per user for the full record, joined into the `users` table as
`country`, `affiliation`, `date_registered`, and `date_last_login` (about two
minutes per thousand accounts), plus `details_fetched_at`, the time the record
was fetched. Accounts never fetched this way keep those columns null.

```bash
ojs api fetch --user-details                      # every account -> user_details.json
ojs api fetch --user-details --user-roles 4096    # reviewers only (repeatable role ids)
```

Each run refetches every selected user (users carry no recency signal, and the
last-login date changes without one) and merges the records by user id into
`user_details.json`. Accounts outside the selection keep their earlier record,
so a `--user-roles` run never discards details fetched before, and `ojs api
norm` joins whatever the file holds, whether or not the latest fetch used the
flag. Check `details_fetched_at` for how current a row is; delete
`user_details.json` to start over. Common role ids: 16 manager, 17 section
editor, 4096 reviewer, 65536 author, 1048576 reader.

### Submission files

OJS attaches the actual file artifacts (manuscripts, revisions, reviewer
attachments, production galleys) to each submission. `ojs api download` fetches
their metadata and then downloads the binaries.

```bash
ojs api fetch --files                 # also dump file metadata -> submission_files.json
ojs api download                      # download all files for all submissions
ojs api download -s 123 -s 456        # only these submissions (repeatable)
ojs api download --type galleys       # only published galley files
ojs api download --type review        # only review files / revisions / attachments
ojs api download --file-stage 4 --file-stage 15   # raw fileStage ids
ojs api download --no-revisions       # current files only, skip prior revisions
```

| Flag | Default | Purpose |
| --- | --- | --- |
| `--submission-id` / `-s` | all | Limit to these submission ids (repeatable) |
| `--type` | `all` | `all`, `galleys` (published), or `review` |
| `--file-stage` | (none) | Raw `fileStage` id(s); overrides `--type` |
| `--revisions / --no-revisions` | on | Also download prior revisions of each file |
| `--fetch / --no-fetch` | on | Refresh file metadata first (off: use stored JSON) |

Files are laid out under `OJS_FILES_DIR` as
`<submission_id>/<stage>/<fileId>_<name>`. A manifest (`manifest.json`) records
every artifact by its immutable physical `fileId`, so reruns skip files already
on disk — new uploads and revisions are downloaded incrementally.

A file the server will not serve is not written. It is listed in `skipped.json`
beside the manifest, with its HTTP status and the reason, and the run ends with a
warning that counts them. OJS refuses some downloads with a `200` whose body is a
JSON error or an HTML page rather than the file, so a `200` counts as a refusal
when its content type is JSON or HTML and the file's own `mimetype` is not. A
stub of this kind that an earlier version saved under the file's name is deleted,
dropped from the manifest, and fetched again on the next run.

**Limitation on OJS 3.3.** The API token cannot download submission files. OJS
3.3's REST API returns file metadata only, and the editorial download handler
that each file's `url` points to authorizes by logged-in session, never by API
token, so every file comes back refused with `Access denied.`. Published galleys
are public on the journal's article pages, and files that are not published need
a logged-in session.

**Rounds and revisions.** OJS tracks two distinct axes. A file's *stage*
(`fileStage`) says where in the workflow it lives; review files additionally
carry an `assocId` naming the **review round** they belong to. Separately, each
file's `revisions[]` holds prior uploads of that same logical file. `ojs api
norm` writes a `submission_files` table with one row per current file, including
`file_stage_label`, `review_round_id` (joins to `review_assignments.round_id`),
and `revision_count`. Downloads cover the current file plus every revision, each
keyed by its own `fileId`.

Downloading files requires an API token with permission to view them; the API
returns `403` for files the key cannot access. Those files, and submissions whose
file list the API refuses, are logged and skipped rather than aborting the run.

### Incremental fetch

By default `ojs api fetch` does a full cold pull. For routine top-ups, `--incremental` fetches only what changed since the last successful sync and merges it into the existing JSON dumps, so `ojs api norm` stays a stateless re-derivation from the complete files.

| Flag | Purpose |
| --- | --- |
| `--incremental` / `-i` | Fetch only records changed since the last sync, merging into the JSON dumps |
| `--since YYYY-MM-DD` | Override the stored watermark (implies `--incremental`) |
| `--full` | Force a complete pull and reset the sync state |

How it works:

- A high-water mark lives in `data/ojs-api/sync_state.json` (the last sync time, plus each submission's `dateLastActivity`). It advances only after a run fully succeeds, so a failed fetch never skips records on the next run.
- Submissions and extended submissions are pulled newest-first by `dateLastActivity` and stop early at the watermark. Publication details are skipped for submissions whose `dateLastActivity` is unchanged — the biggest saving, since that endpoint costs one request per submission.
- A one-day overlap buffer re-pulls the boundary on each run; merges are idempotent (upsert by id), so the overlap is harmless.
- View stats: `publication_stats` (cumulative totals) is always pulled in full, while the daily `views_timeline` is re-pulled over a rolling window and merged by `(submission_id, interval, date, kind)`, refreshing recent buckets without dropping history.
- The stats window has its own mark (`stats_last_sync`), which moves only when the statistics were fetched, and not for a run bounded by `--stats-until` (or `--until` for `ojs api stats`), since the days after the bound were not requested. A run whose statistics failed or were skipped still saves the rest and advances the editorial mark, and the next `fetch`, or `ojs api stats`, pulls the window that run missed. A `null` mark means the statistics were never fetched (a first fetch whose statistics failed, were refused, or ran with `--no-stats`), so the next run that fetches them pulls the timelines from the beginning. A state file written before the mark existed takes the editorial mark as its value.
- File metadata (`--files`) keeps its own per-submission watermark, advanced only by runs that fetched files. Turning `--files` on for an incremental run therefore backfills every submission whose files were never fetched, then skips the unchanged ones on later runs.
- Users are always pulled in full — the API exposes no recency sort for users. Disabled accounts are included (`status=all`); the endpoint's default returns active accounts only.

The OJS API has no server-side "modified since" filter, so incremental cannot detect upstream deletions; run `ojs api fetch --full` periodically to reconcile.

**Upgrade note.** The view-stats timelines gained an `interval` column (`day` vs
`month`) that is part of the incremental merge key. Timelines written before that
change lack it, so the first `--incremental` run after upgrading would leave the
legacy points sitting alongside the re-fetched ones, since their keys differ. Run
a one-time `ojs api fetch --full` after upgrading to rewrite
`views_timeline.json` and `views_timeline_totals.json` cleanly.

## Normalized output

Every `norm` command writes one **CSV per table**, named for the table, next to a
`table_schemas.csv` written by the matching `schema` command:

| Command | Output directory |
| --- | --- |
| `ojs api norm` | `$OJS_API_DIR/normalized/` (default `data/ojs-api/normalized/`) |
| `ojs articles norm` | `$OJS_ARTICLES_DIR` (default `data/ojs-website/articles/`) |
| `ojs reviews norm` | `$OJS_REVIEWS_DIR` (default `data/ojs-website/reviews/`) |

**`ojs api norm`** — ten tables from the REST API:

| Table | One row per |
| --- | --- |
| `submissions` | Submission — status, stage, dates (incl. last activity), latest review round, type, DOI, a first-author summary, and the reviewers the author recommended (`recommended_reviewers`) |
| `publications` | Publication version — title, abstract, issue, pages, license, galley count |
| `authors` | Author per submission, `author_number` in display order, joined to OJS accounts via `user_id` |
| `review_assignments` | Reviewer assignment — round, status, response and review due dates |
| `users` | OJS user account, active or disabled — username, email, full name, ORCID, disabled flag; country, affiliation, registration and last-login dates after `--user-details` |
| `user_groups` | User and user group the account belongs to — group name, abbreviation, and role id (long format, since groups are install-specific) |
| `submission_files` | Current file artifact — stage, review round, revision count, uploader, URL |
| `publication_stats` | Published submission — abstract, galley, PDF, HTML, and other view totals |
| `views_timeline` | Submission/date/kind view count (long format) |
| `views_timeline_totals` | Journal-wide date/kind view count (long format) |

The last three appear only when stats were fetched, and `submission_files` only
after `ojs api fetch --files` or `ojs api download`.

**`ojs articles norm`** — four tables unpivoted from the wide Articles Report:
`submissions` (one row per submission, including the language, rights, subjects,
and disciplines metadata the REST API doesn't expose), plus `authors`, `editors`,
and `decisions`, each one row per numbered `(Author N)` / `(Editor N)` /
decision column group.

**`ojs reviews norm`** — a single `reviews` table, one row per reviewer
assignment, carrying the full date chain (assigned, notified, confirmed,
completed, acknowledged, reminded), the response and review overdue day counts,
the recommendation, and the reviewer's comments.

## Using ojs as a library

Every pipeline the CLI runs is an importable function, so the package can be
driven in-process instead of through `subprocess`:

```python
from ojs.api.run import run_fetch, run_norm

fetch = run_fetch(incremental=True, stats=False)
print(fetch.submissions.fetched, "changed;", fetch.submissions.total, "on disk")

norm = run_norm()
print(norm.rows)  # {"submissions": 354, "publications": 361, ...}
```

The website pipelines mirror this, parameterized by report. They have their own
`run_norm`, so import the modules rather than the functions when a caller drives
both pipelines:

```python
from ojs.website import run as website

export = website.run_report_fetch("reviews")  # -> Path to the downloaded CSV
result = website.run_norm("reviews", input_file=export)
```

Three conventions make these usable from another codebase:

- **Arguments before environment.** Apart from the website entry points' leading
  `report`, every argument is keyword-only, and the ones naming a location or a
  credential default to `None`, meaning "read the environment" — the same
  defaults the CLI uses. Pass `base_url`, `api_key`, `out_dir`, and friends
  explicitly to bypass `.env` entirely. `ojs.paths` exposes the same directory
  resolution (`api_dir()`, `articles_dir()`, …) so a caller can ask where output
  lands rather than reconstructing the defaults. An override reaches the
  directories *derived* from it, so `run_norm("articles",
  downloads_dir="custom")` writes its tables to `custom/articles` rather than to
  `$OJS_ARTICLES_DIR` — likewise `reviews_dir` from `downloads_dir`, and
  `files_dir` from `api_dir`. The rule is one rule in both directions: anything
  the caller passes beats anything in the environment, and the `OJS_*_DIR` vars
  apply whenever no directory argument is given (as in every CLI invocation).
- **Results, not printed lines.** `run_fetch` returns a `FetchResult` (per-dataset
  `fetched`/`total` counts, whether stats succeeded, whether the run was
  incremental, the output directory); `run_norm` returns the table names and row
  counts; `run_download` returns the downloaded and failed records.
- **A statistics failure is a result, not an exception.** `run_fetch` raises
  `HttpError` when a request for the editorial data fails. When a statistics
  request fails or is refused, it returns as usual with `stats_ok` False and the
  failure in `stats_error`: a `status_code` of 403 or 404 is a refusal, any other
  status or `None` (a timeout, a refused connection) is a failure.
  `run_stats(since=..., until=..., interval=..., full=...)` fetches the statistics
  alone and returns a `StatsResult`; it raises `HttpError` on any failure.
- **Exceptions, not exit codes.** Library code raises `ojs.errors.OjsError` —
  `ConfigError` (missing credentials or report settings), `OptionError`
  (contradictory or malformed arguments), `MissingDataError` (a required input is
  not on disk), `HttpError` (an API request or report download failed after
  any retries; carries `status_code` and `reason`). The CLI catches these and maps
  them back to its usual messages and exit codes.

Progress goes to the `ojs` logger, which the package fits with a `NullHandler`,
so an embedding caller sees nothing on the console by default. To get the same
lines the CLI prints, attach a handler on stdout (`basicConfig` alone would send
them to stderr):

```python
import logging
import sys

handler = logging.StreamHandler(sys.stdout)
handler.setFormatter(logging.Formatter("%(message)s"))
logger = logging.getLogger("ojs")
logger.addHandler(handler)
logger.setLevel(logging.INFO)
```

## Security & privacy

- The API token lives in `.env` (the `init` prompt hides input), alongside `OJS_PASSWORD` for the website `fetch` commands. `.env` is gitignored and written `0600` — keep it out of version control and out of shared locations.
- The API JSON dumps contain personal data pulled from OJS: `users.json` and `user_details.json` hold user records **including email addresses**, as do the normalized `users` and `user_groups` tables (names, emails, ORCIDs, roles, and, with `--user-details`, country, affiliation, and login dates), and the author/submission tables carry author names, emails, and ORCIDs. ojs writes these tables and leaves where they are stored to you. These files are written with the process umask (typically `0644`, i.e. world-readable). On a shared or multi-user host, run with a restrictive umask (e.g. `umask 077`) or point `OJS_API_DIR` at a private directory so other local users can't read them.
- The fetched website reports (`reviews-*.csv`, `articles-*.csv`) and their normalized tables likewise carry reviewer and author names, emails, and ORCIDs. They write under `OJS_DOWNLOADS_DIR` (default `data/ojs-website`, under the gitignored `data/`) — apply the same umask/private-directory care as for the API dumps.

## Changelog

Release history is in [CHANGELOG.md](CHANGELOG.md).
