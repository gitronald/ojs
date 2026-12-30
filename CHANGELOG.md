# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/),
and this project adheres to [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.12.0] - 2026-12-29

### Added

- `ojs login` opens an ordinary Chrome window for a person to sign in to the OJS website, for a site whose login form has a CAPTCHA, and saves the session to `~/.config/ojs/session.json` (`OJS_SESSION_PATH`). `ojs.website.reports.login`, and with it `ojs articles fetch` and `ojs reviews fetch`, uses the saved session while OJS accepts it. Needs Chrome or Chromium, and the new `browser` extra (Playwright), which reads the cookies once the window is closed.
- `ojs --version` and `ojs -V` print `ojs <version>` on one plain line and exit, before any other option or command is read.
- `ojs api stats` and `ojs.api.run.run_stats` fetch the view statistics alone, for a fetch whose statistics failed or were left out. The timelines are fetched from the window the sync state gives (or from `--since`) and merged in, or from the beginning with `--full`; a success moves only `stats_last_sync` in the sync state, except a run with `--until`, which leaves it. A state file that cannot be read is left alone, with a warning.
- `FetchResult.stats_error` holds the `HttpError` that kept the statistics from being fetched, a 403 or 404 refusal included.

### Changed

- A refused website sign-in reports the reason OJS gave, such as an unanswered CAPTCHA, and names `ojs login`.
- `ojs articles fetch`, `ojs reviews fetch`, and `download_report` retry a transient failure of the login page, the sign-in, or the report download (a 429, a 5xx, a timeout, a refused connection) under the API client's policy: three attempts, waiting 2 then 4 seconds, with an integer `Retry-After` honored up to 60 seconds. Each attempt logs in again on a new client. A refused sign-in (`ReportAuthError`) and any other error status are not retried.
- The retry policy and its constants live in the new `ojs.retry` module (`retry_transient`). The constants are still importable from `ojs.api.client`, and the API client retries as before. The retry reads them from `ojs.retry`, so rebinding one on `ojs.api.client` no longer changes it; rebind it on `ojs.retry`.
- A view-statistics request that fails after its retries no longer fails `ojs api fetch` or `run_fetch`. The editorial data is saved, the sync state advances with the earlier `stats_last_sync` kept (so the next fetch pulls the missed window, or the whole history when the statistics were never fetched, as after a failed first fetch or `--no-stats`), the statistics files are left as they were, and the CLI prints one warning to stderr and exits 0. A fetch with `--stats-until` does not move `stats_last_sync`. `run_fetch` no longer raises `HttpError` for a statistics failure: read `stats_ok` and `stats_error` on the result.
- `ojs.__version__` is read from the installed package's metadata (`0+unknown` without it), not from a literal in the package.

### Fixed

- `ojs api download` and `run_download` no longer save an OJS refusal as the file. A `200` reply that is an OJS JSON error, or that is JSON or HTML when the file's `mimetype` is not, is recorded in `skipped.json` and `DownloadResult.failed` with status `200` and the reason, and nothing is written. A stub that an earlier run saved this way is deleted, dropped from `manifest.json`, and fetched again. The run ends with a warning that counts the files not downloaded, and says when OJS refused the API token itself, which on OJS 3.3 is every file that is not published.

## [0.11.3] - 2026-11-13

- Sync the development tooling with repotemplates 0.15.0: bump the ruff pre-commit hook to v0.17.3 and relock `ruff` to match, bump the `setup-uv` action to v10.3.3 in both workflows, rename the template stamp table in `pyproject.toml` to `[tool.repotemplates]`, and point the Dependabot config's guide link at the renamed template repo.
- No runtime code changes; CLI and library behavior are unchanged.

## [0.11.2] - 2026-11-06

- Add `recommended_reviewers` to the `submissions` table from `ojs api norm`: the reviewers an author recommended at submission (the publication's `recommendedReviewers` field), as plain text with one line per line the author typed. Blank values are null; placeholder text such as `N/A` is kept as typed.
- HTML stripping for abstracts and review comments now breaks lines at uppercase tags (`<BR>`, `</P>`), at `<br>` tags with attributes, at `</div>`, and at a lone carriage return, where adjacent lines used to run together.
- Sync the development tooling with project template 0.11.7: bump the `ruff` dev dependency and pre-commit hook to 0.17.1, update the `pyrefly` and `pytest` pins, and sync the GitHub workflows and Dependabot config. Refresh the lockfile to releases past the Dependabot cooldown, including `certifi` 2026.10.19 past a critical advisory (GHSA-6q48-6c7w-9gw2), and `filelock` 4.2.9 and `virtualenv` 21.15.6 past their open advisories. `filelock` and `virtualenv` are development-only dependencies via `pre-commit`.

## [0.11.1] - 2026-10-12

- Sync the development tooling with project template 0.11.2: pin the `ruff` dev dependency to the 0.16 minor and bump it and the ruff pre-commit hook to 0.16.10, run pre-commit hooks on commit only, regenerate the plan index after a merge, and bump the `setup-uv` action to v10.2.0 in both workflows.

## [0.11.0] - 2026-10-12

- Add `ojs api fetch --user-details`, which fetches each user's full record (one request per user) into `user_details.json` and joins it into the `users` table as `country`, `affiliation`, `date_registered`, `date_last_login`, and `details_fetched_at`. `--user-roles` (repeatable OJS role ids, e.g. `4096` for reviewers) limits the fetch. Each run refetches the selected users and merges their records by id into the dump, so accounts outside the selection keep their earlier details; `details_fetched_at` records when each row was fetched. Accounts never fetched keep the columns null. Library callers get `run_fetch(user_details=..., user_roles=...)` and `ojs.api.client.fetch_user_details`.
- Add `users` and `user_groups` tables to `ojs api norm`, built from the `users.json` that `ojs api fetch` already writes. `users` has one row per account (`user_id`, `username`, `email`, `full_name`, `orcid`, `disabled`); `user_groups` has one row per account and user group (`group_id`, `group_name`, `group_abbrev`, `role_id`), so a consumer can list everyone who holds a role without parsing the raw JSON. Both carry personal data, like `authors`. `ojs api schema` documents them, and `ojs.api.normalize` exposes `normalize_users` and `normalize_user_groups`.
- `ojs api fetch` now requests disabled user accounts as well as active ones (`status=all`). The `/users` endpoint returns only active accounts by default, so earlier `users.json` dumps lack disabled accounts; the next fetch adds them, and authors whose account is disabled can now be matched by email.
- Refresh the lockfile to pull `virtualenv` past four published advisories (GHSA-x78j-v8h9-3j2q, GHSA-94p9-xgh2-xp45, GHSA-p58f-9548-mpm2, and GHSA-9h9j-4vrj-gf7g, fixed by 21.7.13; resolved to 21.14.7). `virtualenv` is a development-only dependency via `pre-commit`; the installed package is unaffected.

## [0.10.1] - 2026-09-26

- Fix the CLI ignoring a project's `.env` when `ojs` is installed as a package rather than in editable mode. The file was searched for from the installed module's directory instead of the current directory; it is now read from the current directory as documented, with the `$OJS_CONFIG_PATH` / `~/.config/ojs/.env` fallback unchanged.
- Fix HTTP failures printing a Python traceback. An error status or connection failure from the OJS API or the website report download now surfaces as `Error: <message>` with exit code 1, via a new `ojs.errors.HttpError` (an `OjsError` carrying `status_code` and `reason`). Library callers that caught `httpx.HTTPStatusError` from `ojs.api` should catch `HttpError` instead.
- Retry rate-limit and transient server responses (429, 500, 502, 503, 504) with backoff, honoring an integer `Retry-After` (capped at 60 seconds), instead of aborting on the first one. Previously only connection-level errors were retried.
- Fix `--since` accepting compact dates such as `20260101`, which compared below every API timestamp and made an incremental fetch silently pull nothing. `--since`, `--stats-since`, and `--stats-until` now require `YYYY-MM-DD`.
- Fix `ojs api fetch --incremental --files` fetching file metadata only for recently changed submissions when earlier runs did not use `--files`. File metadata now has its own watermark (`files_modified` in `sync_state.json`); the first incremental `--files` run after upgrading refetches file metadata for every submission once.
- Fetch each submission's current publication version (`currentPublicationId`) rather than the first entry of its `publications` list, so publication details and the `submissions` title, DOI, URL, and section follow new versions. `ojs.api.client.current_publication` exposes the selection.
- Warn when `ojs api norm` leaves published submissions out of the `publications` table because their stored publication detail is not published.
- Skip (and log) a submission whose file list returns 403/404 during `ojs api download --fetch` or `ojs api fetch --files`, instead of aborting the batch.
- Write downloaded submission files atomically, so a run interrupted mid-download can no longer leave a truncated file that later runs treat as complete.
- Strip a trailing slash from `OJS_BASE_URL` before building API URLs, and treat an empty `OJS_*_DIR` variable as unset rather than as the current directory.
- Stop paging a list endpoint that ignores `offset` and keeps returning the same page, with a warning, instead of looping forever.
- Prefix the ambiguous-author-email and missing-file-metadata warnings with `WARNING`, like every other warning.

## [0.10.0] - 2026-09-26

- Add `date_last_activity` to the API `submissions` table (from `dateLastActivity`, the same timestamp `ojs api fetch` uses as its sync watermark). It is the latest editorial activity on the submission, which moves when the stage changes while `last_modified` does not. It records the most recent action, not the stage change: the next action overwrites it, so a consumer dating a stage change must capture the value the first time it sees the new `stage_id`. Like the other API datetimes it is naive server-local time; the API reports no offset.
- Add `review_round` and `review_round_status` to the `submissions` table: the number and status label (e.g. "Waiting for reviewers to be assigned.") of the latest review round from the extended submissions endpoint (highest review stage, then highest round within it), so a consumer can tell which activity `date_last_activity` most likely belongs to. Both are null when no round has been opened. `normalize_submissions` gains an optional third argument, `submissions_ext`, that supplies these; omitting it keeps the columns null.

## [0.9.3] - 2026-09-25

- Fix `ojs articles norm` silently dropping editors and decisions beyond fixed caps. The normalizer hardcoded 15 authors, 4 editors, and 9 decisions per editor; an export carrying a fifth editor or a tenth decision had those columns reported as unmapped and left out of `editors.csv` / `decisions.csv`. The author, editor, and decision indices are now read off the export's own headers (`entity_numbers`, `decision_slots` in `ojs.website.articles.normalize`), so the tables follow the export's width. The `AUTHOR_RANGE`, `EDITOR_RANGE`, and `DECISION_RANGE` module constants are removed. Output for entities within the old caps is unchanged.
- Refresh the lockfile to pull `anyio` past two published advisories (CVE-2026-63374 and CVE-2026-64847, fixed in 4.14.2; resolved to 4.15.1). `anyio` is a transitive dependency via `httpx`; no direct dependency bounds change.

## [0.9.2] - 2026-09-09

- Sync the development tooling with the project template: bump the ruff pre-commit hook to v0.16.6, the `setup-uv` action to v10.0.1 in both workflows, and the `pytest` dev floor to 9.0.3.
- Point Dependabot version updates at the `dev` branch so its PRs open against the development branch rather than `main`.
- Pin the test matrix interpreter explicitly on the `uv sync` step so every matrix cell tests the Python version it names.
- No runtime code changes; CLI and library behavior are unchanged.

## [0.9.1] - 2026-09-08

- Fix directory overrides being silently ignored by the directories derived from them: a library caller passing `downloads_dir` to `ojs.website.run.run_norm` (or `api_dir` to `ojs.api.run.run_download`) read from the override but wrote the normalized tables and downloaded artifacts to the default location instead. `ojs.paths.articles_dir` and `reviews_dir` gain a keyword-only `downloads` argument and `files_dir` a keyword-only `api` argument, which the run entry points now pass through; the additions are backward compatible. A parent passed as an argument counts as an explicit argument and so outranks the child's own `OJS_ARTICLES_DIR`/`OJS_REVIEWS_DIR`/`OJS_FILES_DIR` — those still apply whenever no directory argument is given, which includes every CLI invocation. CLI behavior is unchanged.

## [0.9.0] - 2026-09-08

- Add importable run entry points so the pipelines can be driven in-process instead of only through the console script: `ojs.api.run` (`run_fetch`, `run_download`, `run_norm`) and `ojs.website.run` (`run_report_fetch`, `run_norm`). Apart from the website entry points' leading `report` argument, every argument is keyword-only, with locations and credentials falling back to the environment; each returns a result object (`FetchResult`, `DownloadResult`, `NormResult`) carrying the counts the commands print.
- Add `ojs.paths` (`downloads_dir`, `articles_dir`, `reviews_dir`, `api_dir`, `files_dir`) so a caller can ask where the package writes instead of reconstructing the defaults, and `ojs.errors` (`OjsError`, `ConfigError`, `OptionError`, `MissingDataError`), which library code raises in place of `typer.Exit`. `ReportAuthError` now also subclasses `OjsError`.
- Library progress and warnings now go to the `ojs` logger (fitted with a `NullHandler`) rather than `print`, so an embedding caller's console is quiet by default; the CLI attaches a stdout handler at import. The normalize pipelines return the tables they wrote.
- CLI behavior is unchanged: every command keeps its name, options, defaults, printed output, and exit codes.
- Documentation: generalize the website schema module docstrings, document `OJS_CONFIG_PATH` in the README env var table, sync the README project-structure tree with the package (adding `website/reports.py` and the per-pipeline `normalize`/`schemas` modules), and link the changelog from the README.
- Documentation: add a README "Normalized output" section covering the CSV output format, the per-command output directories, and a reference for all thirteen normalized tables; surface the view-stats `interval` upgrade note (run a one-time `ojs api fetch --full` after upgrading) from the `api fetch` help text into the README.

## [0.8.3] - 2026-09-08

- Bump runtime dependencies and dev tooling (polars 1.44.1, typer 0.27.2, ruff 0.16.5, pyrefly 1.2.0, python-dotenv 1.2.3, pre-commit 4.6.2), and rename the deprecated `ruff` pre-commit hook id to `ruff-check`.

## [0.8.2] - 2026-09-06

- Sync the dev tooling with the project template: trim the sdist to the package, README, changelog, and license; run `pytest` with branch coverage by default and fail below an 86% floor; bump the ruff pre-commit hook to v0.16.1 and the checkout, setup-uv, and PyPI publish actions in the workflows.

## [0.8.1] - 2026-07-08

- Bump runtime dependencies and dev tooling (polars 1.42.0, typer 0.26.8, ruff 0.15.20, pyrefly 1.1.1, pytest 9.1.1).
- Pin GitHub Actions to commit SHAs in the publish and test workflows, and drop the redundant github-actions cooldown from the Dependabot config.

## [0.8.0] - 2026-07-08

- Add `ojs reviews fetch` and `ojs articles fetch`, which log in to the OJS website with `OJS_USERNAME` / `OJS_PASSWORD` and download the instance-specific report CSVs (`OJS_REVIEWS_REPORT_URL` / `OJS_ARTICLES_REPORT_URL`) as `{name}-<YYYYMMDD>.csv` into `OJS_DOWNLOADS_DIR`, so the `fetch` to `norm` handoff needs no manual export; `ojs init` scaffolds the new keys.
- Breaking: drop `OJS_DATA_DIR` (and the `ojs init --data-dir` flag); output directories now split by source into `OJS_DOWNLOADS_DIR` (default `data/ojs-website`, website exports) and `OJS_API_DIR` (default `data/ojs-api`, API data), with the articles and reviews directories defaulting under `OJS_DOWNLOADS_DIR`.
- Bump `idna` to 3.18 to resolve PYSEC-2026-215.

## [0.7.2] - 2026-06-08

- First public release (history squashed into the initial commit).

## [0.7.1] - 2026-06-08

- `OJS_DOWNLOADS_DIR` now defaults to `data/ojs-website` (was `$OJS_DATA_DIR/website-downloads`), placing website CSV exports beside the API data rather than nested under it.

## [0.7.0] - 2026-06-08

- Add a user-level config fallback (`~/.config/ojs/.env` by default, or the file named by `OJS_CONFIG_PATH`) for values not set in the local `.env`; drop the `ojs init --api-key` flag (the key comes only from `OJS_API_KEY` or the hidden prompt).

## [0.6.0] - 2026-06-08

- Make the CSV export globs fixed package constants (drop the `OJS_ARTICLES_GLOB` / `OJS_REVIEWS_GLOB` env vars); default the data directory to `data/ojs-api` with the API JSON at its root; infer the `submission_files` schema from all rows.

## [0.5.0] - 2026-06-05

- Add an `interval` column to the view-stats timelines so day/month points stay separable; write API JSON dumps atomically; always pull cumulative `publication_stats` in full; redact the API token from HTTP error messages; constrain file writes to the download tree; tolerate JSON `null` in normalization.

## [0.4.0] - 2026-06-05

- Add the typed schema framework (`ojs/schema.py`: `Column`/`Table`) as the runtime source of truth for normalization, with `ojs api schema` exporting `table_schemas.csv`; move the website CSV pipelines under `ojs.website`.

## [0.3.2] - 2026-06-05

- Log unservable files to `skipped.json`; drop zero-view days from the per-submission `views_timeline`; unwrap the `{items, itemsMax}` envelope for submission files.

## [0.3.0] - 2026-06-01

- Add `ojs api download` for submission file artifacts (manifest-tracked, incremental) and a journal-wide `views_timeline_totals` table; normalize empty localized values to `null`.

## [0.2.1] - 2026-05-28

- Bump runtime dependencies and dev tooling (polars, typer, ruff, pyrefly).

## [0.2.0] - 2026-05-28

- Add incremental fetch (`ojs api fetch --incremental`/`--full`, with a sync-state watermark) and publication view stats (`publication_stats`, `views_timeline`).
