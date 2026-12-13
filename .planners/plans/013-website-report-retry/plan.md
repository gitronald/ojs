---
id: 13
slug: website-report-retry
status: done
branch: feature/013-website-report-retry
created: 2026-12-07T10:54:40-08:00
concluded: 2026-12-13T15:38:48-08:00
pr: https://github.com/gitronald/ojs/pull/70
---

# Retry the website login and report download

## Plan

### Goal

The API client retries a request that fails transiently: three attempts, waiting 2 then
4 seconds, on a 429, a 5xx, or a transport error (`ojs/api/client.py`,
`_request_with_retry`). The website reports do not. `ojs articles fetch` and
`ojs reviews fetch` log in through the sign-in form and download one CSV, and a single
502 or timeout on any of the three requests fails the command. This plan gives the
report download the same policy as the API client, from one definition.

### Today

- `ojs/website/reports.py`, `download_report`: opens one `httpx.Client` with a 60-second
  timeout, calls `login` (a GET of the login page for its CSRF token, then a POST of the
  credentials), then `fetch_report` (a GET of the report URL). Each response goes
  through `raise_for_status`.
- An `httpx.HTTPStatusError` or `httpx.TransportError` from any of the three becomes an
  `HttpError` at once. There is one attempt.
- `ReportAuthError` is raised when the site answers with the sign-in form or with HTML
  where a CSV was expected. That is a credentials or session problem, not a transient
  one.
- `ojs/website/run.py`, `run_report_fetch` is the only caller, for both reports.

### Decisions

1. **Retry the whole sequence, not one request.** The report GET depends on the session
   the login made. A retry opens a new client and logs in again, so no attempt runs on a
   session a failed request may have left half made.
2. **The same policy as the API client:** the statuses in `RETRY_STATUSES`, transport
   errors, `MAX_RETRIES` attempts, the growing delay, and an integer `Retry-After`
   honored up to `MAX_RETRY_AFTER`. The constants are defined once.
3. **Never retry `ReportAuthError`,** or any status outside `RETRY_STATUSES`. A wrong
   password comes back as the sign-in form with a 200, so it is never sent twice, and a
   retry cannot count toward an account lockout.
4. **Posting the credentials again is safe.** A sign-in that succeeded on the server
   and failed on the way back made a session nobody holds. The next attempt makes
   another.
5. **The 60-second timeout stays.** A report can take longer to build than an API page.
   The worst case is then three timeouts and two waits, a little over three minutes,
   and the retry line says so as it happens.

### Changes

#### 1. One retry policy

Add `ojs/retry.py` with the constants (`MAX_RETRIES`, `RETRY_DELAY`, `RETRY_STATUSES`,
`MAX_RETRY_AFTER`) and one function that runs a callable and retries it on a transient
`httpx` failure:

```python
def retry_transient(attempt: Callable[[], T], *, label: str = "") -> T: ...
```

- It catches `httpx.HTTPStatusError` whose status is in `RETRY_STATUSES` and
  `httpx.TransportError`, logs the line the API client logs today
  (`Retry 1/3 after HTTP 502, waiting 2s...`), sleeps, and calls `attempt` again.
- The last failure, and any other exception, propagates unchanged, so each caller
  wraps it in its own `HttpError`.
- `ojs/api/client.py`: `_request_with_retry` is rewritten on it and keeps its
  signature, its `HttpError`, and its token redaction. The constants stay importable
  from `ojs.api.client`, where `ojs/api/files.py` and the tests read them.

#### 2. `download_report` retries

- The body of the `try` becomes the attempt: open a client, `login`, `fetch_report`,
  return the bytes.
- The existing `except` clauses stay around the retry and turn the last failure into
  `HttpError` as they do now.
- `ReportAuthError` is not an `httpx` error, so it passes straight through.
- The retry line names the step by its path only. The form, the username, and the
  password are never logged.

#### 3. Tests

In `tests/test_reports.py`, with `time.sleep` replaced as the API client's retry tests
replace it:

- A 502 on the login page, then success: one retry, the report is written.
- A 503 on the sign-in POST, then success: the second attempt logs in again from the
  login page, on a new client.
- A timeout on the report GET, then success.
- Three failures: `HttpError` with the last status, and nothing written to `dest`.
- A sign-in form in answer to the POST: `ReportAuthError` after one attempt, no sleep.
- A 404 on the report URL: `HttpError` after one attempt.
- A `Retry-After` header longer than the default delay is honored, up to the cap.

The API client's own retry tests pass unchanged, apart from where they patch `sleep`.

#### 4. Docs

- `README.md`: one sentence where the report commands are described, and the
  library section's line on `HttpError` ("after any retries").
- `CHANGELOG.md`, `[Unreleased]`.

### Out of scope

- Reusing a session across commands or caching the session cookie.
- A configurable policy. The constants stay constants.
- The API client's behavior, which does not change.

### Order

Step 1 with the API client's tests green, then steps 2 to 4. One branch and one PR.

## Log

- **2026-12-13T12:48:26-08:00** — Activated.
  - Branch: `feature/013-website-report-retry`
  - Base: `dev` at `0644c18`
  - Worktree: `.worktrees/013-website-report-retry`
  - PR: pending
- **2026-12-13T12:51:08-08:00** — PR opened: https://github.com/gitronald/ojs/pull/70
- **2026-12-13T12:51:09-08:00** — Implemented steps 1 to 4. `ojs/retry.py` holds the constants and `retry_transient`; `_request_with_retry` is rewritten on it with its signature, its `HttpError`, and its token redaction; `download_report` retries the whole login and fetch sequence on a new client per attempt.

  - `retry_transient`'s `label` takes a string or a callable returning one. The report attempt has three requests, and a callable lets the retry line name the one that failed: `Retry 1/3 after HTTP 503 (login/signIn), waiting 2s...`. `login` gained an optional keyword `step` callback for this. The label is the route's path alone; the report URL's query string, the form, and the credentials are not logged, and a test asserts it.
  - The API client's line is unchanged (no label).
  - Two of the API client's retry tests changed where they patch: `time.sleep` and `MAX_RETRY_AFTER` are now patched on `ojs.retry`, since a patch of the name re-exported from `ojs.api.client` no longer reaches the code that reads it. A caller that patched `ojs.api.client.MAX_RETRY_AFTER` to change the cap would need the same change.
  - Checks: ruff, ruff format, and pyrefly pass; 281 tests pass (95% coverage). All tests use fake clients. Nothing was run against a live OJS site.
  - This branch and plan 012's both add to `CHANGELOG.md` and `README.md`, so the second to merge needs a merge of dev.
- **2026-12-13T12:51:11-08:00** — Implemented: 5 commits ahead of `dev`.
- **2026-12-13T15:42:43-08:00** — Full code review of the PR before the close. Two documentation points were confirmed; no code changed.
  - Review follow-up, fixed in `update docs for where the retry policy lives`: the changelog said the API client's behaviour is unchanged, but the retry now reads its constants from `ojs.retry`, so rebinding one on `ojs.api.client` no longer has an effect; the entry says so. The README's package tree lists `retry.py` and no longer credits the retry to the API client.
  - Conscious no-ops: a 5xx or a timeout on the sign-in request posts the credentials again, which the plan chose (a wrong password comes back as a sign-in form and is never retried); the constants stay importable from `ojs.api.client` for callers that import them there; the current step is kept in a list the sign-in appends to; and the error raised after the last attempt carries the report URL with its query string, as it did before this plan (the URL is the user's own setting, and the credentials travel in the request body).
  - Checks: ruff, ruff format, pyrefly, pytest 281 passed, coverage 95%. No request was sent to a site.

## Retrospective

- The retry was lifted out of the API client so the website reports could
  share it. Moving a policy also moves where its constants are read from,
  and "still importable" is not "still adjustable from the old place". The
  tests had to change where they patch, which was the sign the changelog
  needed the same sentence.
- A report fetch is a sign-in and then a download on one session, so a
  retry has to start again from the sign-in. Deciding what is safe to repeat
  there (a gateway error, yes; a rejected password, never) was the real
  design question, and the plan answered it before any code.
- The retry notice names the step that failed by its route only. Keeping
  the query string and the form out of every message was a rule from the
  start, and the review checked the error text for it.
- Nothing ran against a live site, so the retry has only met made-up
  failures.
