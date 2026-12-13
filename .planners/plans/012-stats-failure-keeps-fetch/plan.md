---
id: 12
slug: stats-failure-keeps-fetch
status: done
branch: feature/012-stats-failure-keeps-fetch
created: 2026-12-07T10:54:39-08:00
concluded: 2026-12-13T15:38:09-08:00
pr: https://github.com/gitronald/ojs/pull/69
---

# Keep the rest of a fetch when view statistics fail, and fetch statistics alone

## Plan

### Goal

`ojs api fetch` gets the editorial data (submissions, publications, users) and then the
view statistics, in one call. The statistics are the larger and more fragile half: the
totals pages, then two timeline requests for every published submission, then two
journal-wide ones. When one of those requests fails after its retries with anything but
a 403 or 404, `run_fetch` raises. By then the editorial dumps are on disk, but the sync
state is not saved, the command exits 1, and a caller that embeds `run_fetch` gets an
exception and no `FetchResult`. An outage of the statistics endpoints alone fails a
fetch whose editorial half succeeded.

This plan makes the two halves fail apart: a statistics failure is reported on the
result, the rest of the fetch is kept, and statistics get an entry point of their own so
they can be fetched again without the editorial data.

### Today

- `ojs/api/run.py`, `run_fetch`: the statistics block calls
  `client.fetch_publication_stats`, `fetch_view_timelines`, and
  `fetch_view_timeline_totals` inside one `try`. An `HttpError` whose status is in
  `client.SKIP_STATUSES` (403, 404) is logged and skipped. Any other is raised.
- The three statistics files are written only when all three fetches returned, so a
  failure leaves the earlier files as they were.
- The sync state is saved after the block. It already carries `stats_last_sync` forward
  when statistics did not succeed, so the rolling window covers the missed days on the
  next run (`ojs/api/sync.py`, `stats_window_start`).
- `FetchResult.stats_ok` is False when statistics were disabled or refused. Nothing says
  why.
- `--no-stats` leaves statistics out. Nothing fetches only them.

### Decisions

1. **A statistics failure does not fail the fetch.** It is the same outcome as the 403
   and 404 skip that exists today, with a different cause: the editorial data is saved,
   the sync state advances, `stats_last_sync` stays where it was, and the next fetch
   pulls the window it missed. Nothing is lost by going on.
2. **The command exits 0 with a warning**, as it does for the 403 and 404 skip. A job
   that runs `ojs api fetch` and then `ojs api norm` then normalizes fresh editorial
   tables beside the statistics of the last good fetch. The warning goes to stderr and
   names `ojs api stats`.
3. **An embedding caller reads the result.** This changes what `run_fetch` raises, so it
   goes under *Changed* in the changelog, in a minor release.
4. **A statistics fetch stays all or nothing.** The three files are written together or
   not at all, as today.

### Changes

#### 1. One helper for the statistics fetch

Move the body of the statistics block into a private function in `ojs/api/run.py` that
takes the resolved credentials, the output directory, the interval, the window, and
whether to merge or overwrite, and returns the three `DatasetCount` values. It raises
`HttpError` as the client does. `run_fetch` calls it. No behavior changes in this step.

#### 2. `run_fetch` returns a statistics failure

- Catch every `HttpError` from the helper. A 403 or 404 keeps its message. Any other is
  logged as a warning with its status and message.
- `FetchResult` gains `stats_error: HttpError | None = None`, set for every caught
  failure, the 403 and 404 included, so a caller can tell "refused" from "failed" by
  `stats_error.status_code` (None for a timeout or a refused connection). `stats_ok`
  stays False in each case.
- The sync state is saved as it is on success. The existing rule already keeps
  `stats_last_sync` unchanged.
- `ojs api fetch` prints one line to stderr when `stats_error` is set and is not a 403
  or 404, for example:
  `Warning: view statistics were not fetched (HTTP 504 Gateway Time-out); everything else was saved. Run "ojs api stats" to fetch them.`

#### 3. `run_stats` and `ojs api stats`

```python
def run_stats(
    *,
    base_url: str | None = None,
    api_key: str | None = None,
    out_dir: Path | str | None = None,
    interval: str = "day",
    since: str | None = None,
    until: str | None = None,
    full: bool = False,
) -> StatsResult: ...
```

- Fetches the three statistics datasets with the helper and nothing else.
- The timeline window starts at `since` when given, else at
  `stats_window_start(state)` when the sync state has a mark and `full` is not set, else
  at the beginning. A windowed fetch merges into the timeline files by the keys
  `run_fetch` uses. A full one overwrites them. The totals file is always overwritten.
- On success it sets `stats_last_sync` in the existing sync state and leaves every
  other key as it was. With no state file it writes none.
- On failure it raises `HttpError`, a 403 or 404 included, since statistics are all it
  was asked for. Nothing is written and the state is untouched.
- `StatsResult` carries the output directory, the three counts, and the window start it
  used.
- `ojs api stats` takes `--interval`, `--since`, `--until`, and `--full`, validated as
  `ojs api fetch` validates its own.

#### 4. Tests

In `tests/test_run.py`, with the fake client the fetch tests already use:

- A statistics request that fails with a 5xx after its retries: the result has
  `stats_ok` False and `stats_error` set, the editorial dumps are written, the sync
  state has a new `last_sync` and the earlier `stats_last_sync`, and no statistics file
  changed.
- The next fetch after that failure asks for a window that starts from the earlier
  `stats_last_sync`.
- A timeout (no status) is handled the same way.
- The 403 path writes what it wrote before and now sets `stats_error`.
- `run_stats`: a success writes the three files and moves only `stats_last_sync`; a
  failure raises, writes nothing, and leaves the state; `since` and `full` choose the
  window described above.
- CLI: `ojs api fetch` exits 0 and prints the warning; `ojs api stats` reaches
  `run_stats` and reports an `OjsError` as the other commands do.

#### 5. Docs

- `README.md`: the *Article view stats* section (what a failure does, the new command),
  the incremental-sync notes, and the library section (`stats_error`, `run_stats`).
- `CHANGELOG.md`, `[Unreleased]`: the changed behavior of `run_fetch` and the new
  command.

### Out of scope

- Keeping the part of a statistics fetch that did succeed.
- Fewer statistics requests. The API has one timeline endpoint for each submission and
  view kind.
- Any change to the client's retry policy.

### Order

Steps 1 to 5 in order, one branch and one PR. Step 1 lands as its own commit so the
behavior change in step 2 is a small diff.

## Log

- **2026-12-13T12:43:20-08:00** — Activated.
  - Branch: `feature/012-stats-failure-keeps-fetch`
  - Base: `dev` at `ec654da`
  - Worktree: `.worktrees/012-stats-failure-keeps-fetch`
  - PR: pending
- **2026-12-13T12:47:57-08:00** — PR opened: https://github.com/gitronald/ojs/pull/69
- **2026-12-13T12:48:08-08:00** — Implemented steps 1 to 5. `run_fetch` now returns a statistics failure on `FetchResult.stats_error` (a 403 or 404 included) and keeps the editorial fetch; `ojs api fetch` prints the warning to stderr and exits 0; `run_stats` and `ojs api stats` fetch the statistics alone. Step 1 is its own commit.

  - One departure from the plan's wording: the plan says the totals file is always overwritten. The existing fetch merges `views_timeline_totals` in a windowed pull, by `(interval, date, kind)`, and overwrites only `publication_stats` (cumulative totals). `run_stats` uses the same helper, so it does the same: a windowed pull merges both timelines and overwrites `publication_stats`.
  - `run_stats` validates `since`, `until`, and `interval` as `run_fetch` does, and refuses `full` with `since`.
  - The sync state is written by an `--incremental` or `--full` fetch only, as before; a plain fetch whose statistics fail writes no state, and `run_stats` with no state file fetches from the beginning and writes none.
  - Checks: ruff, ruff format, and pyrefly pass; 287 tests pass (95% coverage). All tests use the stubbed client. Nothing was run against a live OJS site.
- **2026-12-13T12:48:18-08:00** — Implemented: 5 commits ahead of `dev`.
- **2026-12-13T15:42:41-08:00** — Full code review of the PR before the close. Five points were confirmed, three of them about the sync state.
  - Review follow-up, fixed with tests in `keep the stats history and mark across partial runs`: after a first or `--full` fetch whose statistics failed, the state held `last_sync` and a null `stats_last_sync`, and the window fell back to `last_sync`, so `api stats` and the next incremental fetch asked for about one day and the history was never fetched. A null mark now means the statistics were never fetched and the window is the whole history; a state file from before the key existed is backfilled from `last_sync` when it is read. A first fetch with `--no-stats`, or one refused with a 403 or 404, is covered the same way.
  - Also fixed there: a run bounded by `--until` (or `--stats-until` on fetch) no longer moves the mark, since the days after the bound were not requested; `api stats` no longer rewrites a state file it could not read, it warns and leaves the file; and a statistics failure is printed once, on stderr, not also by the logger on stdout.
  - Docs (`update stats docs for the mark and warning fixes`): the README, changelog, docstrings, and `api stats` help say the above, the sentence about a key without statistics access matches what is printed, and a stray blank line in the changelog is gone.
  - Conscious no-ops: `api stats` names its options `--interval`, `--since`, and `--until` where `api fetch` has the `--stats-` forms; and the small save wrapper in `run_fetch` stays.
  - Note for a reader of the Plan section: it describes the window falling back to `last_sync`. That fallback is removed, as above.
  - Checks: ruff, ruff format, pyrefly, pytest 298 passed, coverage 95%. No request was sent to a site.

## Retrospective

- Letting a fetch succeed without its statistics made a new state possible:
  everything saved, statistics never fetched. The code that reads the state
  was written when that state could not exist, and its fallback turned it
  into "fetched just now". A change that makes a failure survivable has to
  be followed through every reader of what the failure used to prevent.
- The mark means "statistics are complete up to here". Each of the three
  state fixes is that sentence applied: a failed first fetch has no such
  point, a run that stopped at `--until` did not reach now, and an
  unreadable file is not an empty one.
- A null value and an absent key now mean different things in the state
  file (never fetched, and written before the key existed). That is easy to
  lose in a later refactor, and the tests for the two cases are what hold it.
- The review reproduced each state bug with the tests' own stub client
  before anything was changed, which made the fixes and their tests one
  piece of work.
- Nothing ran against a live site. A real 504 on the statistics endpoints
  is where this plan started, and it has not been seen again with the fix
  in place.
