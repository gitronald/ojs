---
id: 0
slug: submission-file-downloads
status: active
branch: feature/ojs-file-download-auth
created: 2026-06-08T22:33:49-07:00
concluded:
pr: https://github.com/gitronald/ojs/pull/71
---

# Investigate submission file binary download

## Plan

`ojs api download` pulls submission file **metadata** fine but cannot retrieve the
file **bytes** from an OJS 3.3.0.7 instance (REST API spec 3.3) using an API
token. A `--type all` run produces **0 real files and 805 "Access denied" JSON
stubs**, yet reports `Downloaded 808 new files`. This is an exploratory plan:
confirm the diagnosis against the package, decide the misleading-behavior fixes
`ojs` needs regardless, and research whether token- or session-based binary
download is possible before picking a retrieval strategy. **Decision is
deferred** — we lay out the options here.

### The problem

Each file's metadata (`/submissions/{id}/files`) carries two URLs:

- `url` — the OJS **grid handler**
  (`…/$$$call$$$/api/file/file-api/download-file?submissionFileId=…&submissionId=…&stageId=…`),
  the editorial-UI download component, authenticated by **session cookie**.
- `_href` — the REST resource `…/api/v1/submissions/{id}/files/{fileId}`.

### What we've already tried (probed read-only against the live instance)

| Request | Result |
|---|---|
| `url` + `?apiToken=` (what `ojs api download` sends) | `200` JSON `{"status":false,"content":"Access denied."}` (~73 B) |
| `url` + `Authorization: Bearer <token>` | `200` JSON "the current role does not have access to this operation" |
| `_href` + `?apiToken=` (no stageId) | `403` "A workflow stage was not specified." |
| `_href` + `?apiToken=&stageId=N` | `200` **metadata JSON only** (~1 KB) — never the binary |
| `article/download/{submissionId}/{galleyId}` (no auth) | `200` **real PDF** |

Findings:

- This instance authenticates the token via the **`?apiToken=` query param**, not
  the `Authorization: Bearer` header (Bearer returns `403` everywhere — that is
  the *unauthenticated* role, not the token's).
- The grid `download-file` handler does not accept the API token at all.
- The REST file resource returns **metadata JSON, not bytes** — OJS 3.3 appears to
  have no REST endpoint that streams file content.
- **Published galley files are public** via `article/download/{submissionId}/{galleyId}`.
- Owner-confirmed: the same file link downloads in a logged-in browser and fails
  logged-out → the binaries are **session-gated**, matching the grid handler.

### `ojs` fixes needed regardless of retrieval strategy

1. **Detect non-binary / error responses.** `download_files` (`ojs/api/files.py`)
   only treats `403`/`404` as failures (a per-file skip log); on a `200` it writes
   `response.content` straight to disk with no content-type check. Here every
   blocked file returns `200` + `Content-Type: application/json` with an OJS
   `{"status":false,…}` error envelope, so those JSON stubs land as `.pdf`/`.docx`.
   Extend the skip path to treat a JSON/HTML content-type (or an OJS error
   envelope) as a **failure** — log it to `skipped.json` and do not write the file.
2. **Don't report false success.** Count only real artifacts; surface the
   skipped/failed count prominently (`Downloaded 808 new files` with 0 real is
   actively misleading).
3. **Document the limitation** in the README/CHANGELOG: API-token download does
   not work on OJS 3.3 grid-handler installs; a session is required for non-public
   files.

### Retrieval options (decision deferred)

1. **Reuse a logged-in session cookie (recommended start).** The owner pastes
   their session cookie; the downloader sends it on the grid-handler `url`s.
   Covers every stage; no password stored. Caveat: cookies expire (CSRF not
   needed for GET downloads).
2. **Scripted login.** Fetch the login page `csrfToken`, POST `/login/signIn`,
   capture the session cookie, download with it. Fully automatable; handles
   credentials at runtime (never commit them).
3. **Public galleys only.** `article/download/{submissionId}/{galleyId}` (no
   auth) — simple and credential-free, but only covers *published* galleys.
4. **Metadata-only (status quo).** Keep the metadata tables; rely on the external
   canonical file store for the actual documents.

Likely combination: option 3 for published galleys + option 1 for everything
else, with option 2 as a fallback.

### Research to do (web / PKP docs) — pin to OJS 3.3.0.7, API spec 3.3

Behavior differs across 3.2 / 3.3 / 3.4, so verify against the exact version:

- Does OJS 3.3's REST API expose any **file-content download** endpoint, or is the
  grid `download-file` handler the only path?
- Can an **API token's role** be granted grid-handler file-download access, or is
  token auth simply not wired to it in 3.3? (PKP forum, `pkp/pkp-lib` issues.)
- Is there a supported **headless/session** flow (login + cookie, or a CSRF token
  flow) others use to script OJS file downloads?
- Did **OJS 3.4+** add token- or REST-based file download (informs whether an
  upgrade would fix this)?
- Confirm the **public galley URL** pattern for 3.3
  (`article/download/{submissionId}/{galleyId}` vs `/{galleyId}/{fileId}`).

Record findings here before choosing an option.

### Out of scope

Implementing the chosen retrieval strategy. This plan ends when the
misleading-behavior fixes are done, the research is captured, and an option is
chosen; implementation is a follow-up plan on `feature/ojs-file-download-auth`.

## Log

- **2026-12-16T18:44:04-08:00** — Activated.
  - Branch: `feature/ojs-file-download-auth`
  - Base: `dev` at `940ebdc`
  - Worktree: `.worktrees/000-submission-file-downloads`
  - PR: pending
- **2026-12-16T18:47:05-08:00** — Fixes 1-3 done: download_files treats a 200 whose body is an OJS JSON error, or JSON/HTML when the file's mimetype is not, as a failure (skipped.json, status 200, nothing written); run_download deletes and retries refusal stubs an earlier run recorded in manifest.json, and ends with a warning counting files not downloaded; README and CHANGELOG document the OJS 3.3 limitation. Checks at this commit: pytest 319 passed (95% coverage), ruff check and format, pyrefly 0 errors.
- **2026-12-16T18:47:23-08:00** — Research findings (pkp-lib and ojs source on the stable-3_3_0 branch, read on GitHub; no instance probed):
    - No REST route streams file bytes in 3.3. PKPSubmissionFileHandler has list, get, add, edit, and delete under submissions/{id}/files, all returning JSON. The same holds in 3.4 and 3.5. The only byte path is the grid FileApiHandler downloadFile.
    - The token never reaches the grid handler. ApiTokenDecodingMiddleware (Bearer header or apiToken query) is attached only to the Slim app in APIHandler, and PKPRequest::getUser resolves a token user only when the router's handler holds a token. $$$call$$$ URLs go through the component router, so the user is null and SubmissionFileAccessPolicy answers 200 "Access denied." No config key or role grant changes this. pkp-lib issue 13926 reports the same and is the request for a REST download route; it was fixed on the 3.6 development line (not verified which release ships it), and nothing indicates a backport to 3.3.
    - Session flow (inferred from source, no PKP doc found): log in (CSRF token on the sign-in POST only), then GET the grid url with the session cookie. downloadFile authorizes by the session user's role and stage assignment on the submission, so an editorial manager without a stage assignment may still be refused files in some stages; to be confirmed against the instance.
    - Public galleys: ArticleHandler parses article/download/{submission}/{galley}/{fileId?}; the galley segment matches the galley's URL path or its id, and the optional fileId serves the galley's file or a dependent file. Galley ids come from publications[].galleys[] in the submission's REST record. Served only when the article is published.
    - 3.4 and 3.5 do not add token download; upgrading this instance to either would not fix it.
- **2026-12-16T18:47:28-08:00** — PR opened: https://github.com/gitronald/ojs/pull/71
