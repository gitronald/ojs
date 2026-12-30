"""Download submission file artifacts from the OJS API.

``client.py`` fetches *metadata about* files (JSON); this module fetches the
file *bytes*, lays them out on disk by submission, and keeps a manifest so
repeat runs skip artifacts already downloaded.

OJS distinguishes two axes that both matter when downloading:

* **fileStage** -- where in the workflow a file lives (submission, review,
  copyedit, production/galley, ...). ``FILE_STAGE_LABELS`` names the ones the
  API validates, and ``STAGE_GROUPS`` bundles them into the ``--type`` choices.
* **revisions** -- each ``SubmissionFile`` may carry prior uploads of the same
  logical file in ``revisions[]``. Each revision is a distinct *physical* file
  (its own ``fileId``), so we download and track them individually.
"""

import json
import logging
import re
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any

from ojs.api.client import SKIP_STATUSES, _http_client, _request_with_retry
from ojs.errors import HttpError
from ojs.fsutil import write_bytes_atomic
from ojs.utils import localized

logger = logging.getLogger(__name__)

# OJS / PKP `SubmissionFile` stage constants (the ids the API validates on
# `fileStage`). 7 (fair copy) and 8 (editor) are deprecated upstream but still
# accepted, so they are mapped for completeness.
FILE_STAGE_LABELS: dict[int, str] = {
    2: "submission",
    3: "note",
    4: "review_file",
    5: "review_attachment",
    6: "final",
    7: "fair_copy",
    8: "editor",
    9: "copyedit",
    10: "proof",
    11: "production_ready",
    13: "attachment",
    15: "review_revision",
    17: "dependent",
    18: "query",
}

# `assocType` constant that ties a review file/revision to a particular review
# round; when set, `assocId` is the reviewRoundId.
ASSOC_TYPE_REVIEW_ROUND = 521

# Named bundles for the CLI `--type` option. `all` means "no stage filter".
STAGE_GROUPS: dict[str, list[int] | None] = {
    "all": None,
    # Production-ready files are the artifacts published as galleys.
    "galleys": [11],
    # Review files, author revisions, and reviewer attachments across rounds.
    "review": [4, 15, 5],
}

_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")

# Content types OJS answers with when it refuses a download with a 200: a JSON
# error envelope from the grid handler, or an HTML page (the login form) when no
# session is established. A file whose own mimetype is one of these is kept.
_REFUSAL_CONTENT_TYPES = ("application/json", "text/html")

# A stub written by a run before refusals were detected is a few dozen bytes; no
# file this large is read back to test whether it is one.
_STUB_MAX_BYTES = 4096


def stage_label(file_stage: Any) -> str:
    """Human-readable directory name for a `fileStage` id (falls back gracefully)."""
    try:
        return FILE_STAGE_LABELS.get(int(file_stage), f"stage_{int(file_stage)}")
    except (TypeError, ValueError):
        return "stage_unknown"


def review_round_id(file: dict[str, Any]) -> int | None:
    """The reviewRoundId a file belongs to, or None if it is not a review-round file."""
    if file.get("assocType") == ASSOC_TYPE_REVIEW_ROUND:
        return file.get("assocId")
    return None


def _safe_name(name: str | None) -> str:
    """Collapse anything filesystem-unfriendly in a filename to underscores."""
    cleaned = _UNSAFE.sub("_", name or "").strip("_")
    return cleaned or "file"


def _media_type(value: Any) -> str:
    """The bare, lowercased media type of a content type (parameters dropped)."""
    return str(value or "").split(";")[0].strip().lower()


def ojs_error_message(content: bytes) -> str | None:
    """The message of an OJS JSON error reply, or None when ``content`` is not one.

    Recognizes the grid handler's ``{"status": false, "content": ...}`` envelope
    and the REST API's ``{"error": ..., "errorMessage": ...}`` shape. An envelope
    with no message text yields a generic one, so a refusal is never mistaken
    for a file.
    """
    try:
        data = json.loads(content)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    if data.get("status") is False:
        return str(data.get("content") or "").strip() or "status false"
    if "error" in data and ("errorMessage" in data or len(data) == 1):
        return str(data.get("errorMessage") or data["error"]).strip() or "error"
    return None


def refusal_reason(
    content: bytes, content_type: str | None, expected_mimetype: str | None
) -> str | None:
    """Why a ``200`` response is not the file's bytes, or None when it is.

    OJS refuses some downloads with a ``200`` whose body is a JSON error or an
    HTML page rather than a ``403``. A JSON reply that is an OJS error envelope
    is a refusal whatever the file's type. Otherwise a JSON or HTML reply is a
    refusal only when the file's own ``mimetype`` differs, so an HTML galley or
    an uploaded JSON file still downloads.
    """
    got = _media_type(content_type)
    if got not in _REFUSAL_CONTENT_TYPES:
        return None
    if got == "application/json" and (message := ojs_error_message(content)):
        return f"OJS refused the download: {message}"
    expected = _media_type(expected_mimetype)
    if got == expected:
        return None
    return f"got {got}, expected {expected or 'the file'}"


def is_refusal_stub(path: Path) -> bool:
    """True if ``path`` holds an OJS JSON error reply written in place of a file.

    Runs before refusals were detected wrote these stubs under the file's own
    name and recorded them in the manifest; ``run_download`` uses this to find
    and drop them so the files are fetched again.
    """
    try:
        if path.stat().st_size > _STUB_MAX_BYTES:
            return False
        return ojs_error_message(path.read_bytes()) is not None
    except OSError:
        return False


def drop_refusal_stubs(
    manifest: list[dict[str, Any]], dest_dir: Path
) -> tuple[list[dict[str, Any]], int]:
    """Remove refusal stubs, and their records, left by earlier runs.

    Returns the manifest without the records whose file is an OJS error reply
    (:func:`is_refusal_stub`), and how many were dropped. Each stub file is
    deleted, so the next download fetches that file again. Only paths inside
    ``dest_dir`` are read or deleted.
    """
    kept: list[dict[str, Any]] = []
    dropped = 0
    for record in manifest:
        rel = record.get("path")
        path = dest_dir / str(rel) if rel else None
        if path is not None and _is_within(dest_dir, path) and is_refusal_stub(path):
            path.unlink(missing_ok=True)
            dropped += 1
            continue
        kept.append(record)
    return kept, dropped


def download_targets(
    file: dict[str, Any], *, include_revisions: bool = True
) -> Iterator[dict[str, Any]]:
    """Yield one downloadable artifact per physical `fileId` for a SubmissionFile.

    Emits the current file plus, when ``include_revisions`` is set, every prior
    revision. Each yielded dict carries the resolved download ``url``, the
    physical ``file_id``, and the metadata needed to place and record it.
    Targets without a ``url`` or ``file_id`` are skipped (nothing to fetch), and
    duplicate ``file_id`` values (a revision repeating the current file) are
    de-duplicated.
    """
    submission_id = file.get("_submission_id")
    submission_file_id = file.get("id")
    stage = stage_label(file.get("fileStage"))
    base_name = _safe_name(localized(file.get("name"), fallback_any=True))

    seen: set[Any] = set()

    def _record(file_id: Any, url: Any, mimetype: Any) -> dict[str, Any] | None:
        if not file_id or not url or file_id in seen:
            return None
        seen.add(file_id)
        return {
            "submission_id": submission_id,
            "submission_file_id": submission_file_id,
            "file_id": file_id,
            "file_stage": file.get("fileStage"),
            "stage": stage,
            "review_round_id": review_round_id(file),
            "url": url,
            "mimetype": mimetype,
            "filename": f"{file_id}_{base_name}",
        }

    # The current file, then (optionally) each prior revision. _record dedupes
    # by fileId and drops anything without a url/fileId.
    # A revision without its own mimetype is taken to share the current file's.
    mimetype = file.get("mimetype")
    candidates = [(file.get("fileId"), file.get("url"), mimetype)]
    if include_revisions:
        revisions = file.get("revisions") or []
        candidates += [
            (r.get("fileId"), r.get("url"), r.get("mimetype") or mimetype)
            for r in revisions
        ]
    for file_id, url, file_mimetype in candidates:
        if record := _record(file_id, url, file_mimetype):
            yield record


def manifest_key(record: dict[str, Any]) -> Any:
    """Manifest identity for a downloaded artifact: its immutable physical fileId."""
    return record.get("file_id")


def _is_within(base: Path, candidate: Path) -> bool:
    """True if ``candidate`` resolves inside ``base`` -- blocks ``..``/absolute escapes.

    Path components for downloads (``submission_id``/stage) and the orphan-cleanup
    unlink (the manifest ``path``) can come from on-disk state that could be
    corrupt or hand-edited, so every filesystem effect is gated on containment.
    """
    try:
        return candidate.resolve().is_relative_to(base.resolve())
    except OSError:
        return False


def _failure(target: dict[str, Any], status: Any, reason: Any) -> dict[str, Any]:
    """The skip-log record for a target the server would not serve."""
    return {
        "file_id": target["file_id"],
        "submission_id": target["submission_id"],
        "submission_file_id": target["submission_file_id"],
        "file_stage": target["file_stage"],
        "stage": target["stage"],
        "review_round_id": target["review_round_id"],
        "url": target["url"],
        "status": status,
        "reason": reason,
    }


def download_files(
    files: Iterable[dict[str, Any]],
    *,
    api_key: str,
    dest_dir: Path,
    downloaded: dict[Any, dict[str, Any]] | None = None,
    include_revisions: bool = True,
    on_record: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Download artifacts for ``files`` into ``dest_dir``.

    Returns ``(new_records, failed_records)``. ``new_records`` is one manifest
    record per artifact written this run (the caller persists it). ``downloaded``
    maps already-fetched ``file_id`` -> manifest record; targets present there
    with the file still on disk are skipped, making repeat runs incremental.
    Layout is ``dest_dir/<submission_id>/<stage>/<fileId>_<name>``. A renamed file
    (same ``file_id``, new name) is re-fetched to its new path and its now-orphaned
    prior artifact is deleted, so reruns do not silently accumulate stale files.

    ``on_record`` is invoked with each manifest record immediately after its bytes
    are written, before the next file is fetched. Callers use it to persist the
    manifest incrementally, so a mid-batch error that propagates out cannot lose
    the record of files already written to disk.

    ``failed_records`` is one record per artifact the API would not serve, carrying
    the HTTP ``status``/``reason`` so the caller can persist a skip log: a
    ``403``/``404`` (a stage the key cannot view, or a removed file), or a ``200``
    that :func:`refusal_reason` reads as a refusal (an OJS JSON error, an HTML
    page), which is never written to disk. Other statuses are unexpected and
    propagate.
    """
    downloaded = downloaded or {}
    new_records: list[dict[str, Any]] = []
    failed_records: list[dict[str, Any]] = []
    skipped = 0

    with _http_client() as client:
        for file in files:
            for target in download_targets(file, include_revisions=include_revisions):
                file_id = target["file_id"]
                rel = Path(str(target["submission_id"])) / target["stage"]
                dest = dest_dir / rel / target["filename"]
                # Defense-in-depth: keep every artifact inside the download tree.
                # `submission_id`/stage come from on-disk state that could be
                # corrupt; a `..` in either must not let a write (or the skip
                # probe / mkdir below) escape dest_dir.
                if not _is_within(dest_dir, dest):
                    raise ValueError(f"refusing path outside {dest_dir}: {dest}")

                prior = downloaded.get(file_id)
                # Skip only when this file_id is already recorded AND the file
                # resolved for THIS run is on disk. Testing the freshly resolved
                # `dest` (not the old recorded path) means a renamed file -- whose
                # new `dest` does not yet exist -- correctly falls through and is
                # re-fetched, replacing the stale manifest entry by file_id.
                if prior is not None and dest.exists():
                    skipped += 1
                    continue

                try:
                    response = _request_with_retry(
                        client, target["url"], {"apiToken": api_key}
                    )
                except HttpError as e:
                    # OJS returns 403/404 per file (a stage the key cannot view,
                    # or a file that has since been removed). Record it and keep
                    # going rather than aborting the whole run; other statuses
                    # are unexpected and propagate.
                    if e.status_code not in SKIP_STATUSES:
                        raise
                    failed_records.append(_failure(target, e.status_code, e.reason))
                    logger.info(
                        f"  Skipping file {file_id}: {e.status_code} {e.reason}"
                    )
                    continue
                content = response.content
                # A refusal that arrives as a 200 (an OJS JSON error, a login
                # page) is a failure like a 403: recorded, and never written
                # under the file's name.
                reason = refusal_reason(
                    content, response.headers.get("content-type"), target["mimetype"]
                )
                if reason is not None:
                    failed_records.append(
                        _failure(target, response.status_code, reason)
                    )
                    logger.info(f"  Skipping file {file_id}: {reason}")
                    continue
                # `bytes` below is this in-memory response length.
                size = len(content)
                # Atomic, so an interrupted write never leaves a truncated file
                # at `dest` that the skip check above would accept as complete.
                write_bytes_atomic(dest, content)

                record = {
                    "file_id": file_id,
                    "submission_id": target["submission_id"],
                    "submission_file_id": target["submission_file_id"],
                    "file_stage": target["file_stage"],
                    "review_round_id": target["review_round_id"],
                    "path": str(dest.relative_to(dest_dir)),
                    "bytes": size,
                }
                new_records.append(record)
                # Persist before moving on, so a later file's failure cannot
                # strand this already-written file out of the manifest.
                if on_record is not None:
                    on_record(record)
                # A renamed file (same file_id) was just written under a new name;
                # delete the now-orphaned prior artifact so reruns do not silently
                # accumulate stale files. Done AFTER the manifest flush above so a
                # crash here leaves only a harmless orphan, never a manifest entry
                # pointing at a path that no longer exists.
                if prior is not None:
                    prior_path = prior.get("path")
                    if prior_path and prior_path != record["path"]:
                        orphan = dest_dir / prior_path
                        # Only delete inside the download tree: a tampered/corrupt
                        # manifest `path` (e.g. "../x") must not turn cleanup into
                        # arbitrary file deletion outside dest_dir.
                        if _is_within(dest_dir, orphan):
                            orphan.unlink(missing_ok=True)
                logger.info(f"  Downloaded {dest.relative_to(dest_dir)} ({size} bytes)")

    if skipped:
        logger.info(f"  Skipped {skipped} already-downloaded files")
    if failed_records:
        logger.info(f"  Skipped {len(failed_records)} files the server would not serve")
    return new_records, failed_records
