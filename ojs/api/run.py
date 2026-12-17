"""Importable entry points for the OJS API pipelines.

:mod:`ojs.cli` is a thin shell over this module: each ``ojs api ...`` command
declares its options, calls the matching ``run_*`` function, and translates an
:class:`~ojs.errors.OjsError` into an exit code. An embedding caller drives the
same pipelines in-process and gets a result object and exceptions instead of
printed lines and a process exit.

Every entry point takes keyword-only arguments that default to ``None``, meaning
"read the environment" -- the same defaults the CLI has always used. Progress
goes to the ``ojs`` logger rather than stdout, so a library caller's console is
quiet unless it attaches a handler.
"""

import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from ojs import paths
from ojs.api import client
from ojs.api import files as api_files
from ojs.api.normalize import normalize_api
from ojs.api.sync import (
    SYNC_STATE_FILENAME,
    KeyFn,
    build_submission_modified,
    load_sync_state,
    merge_write_json,
    read_sync_state,
    save_sync_state,
    stats_window_start,
    submission_watermark,
    upsert_json_list,
    write_json,
)
from ojs.errors import ConfigError, HttpError, MissingDataError, OptionError

__all__ = [
    "DatasetCount",
    "DownloadResult",
    "FetchResult",
    "NormResult",
    "StatsResult",
    "run_download",
    "run_fetch",
    "run_norm",
    "run_stats",
]

logger = logging.getLogger(__name__)

# The JSON dumps `api norm` requires; a missing one means `api fetch` never ran.
REQUIRED_NORM_FILES = ("submissions", "publications", "_submissions", "users")

# The JSON dumps `api norm` folds in when present. Each name is both the dump's
# filename stem and the `normalize_api` keyword argument it feeds, so `run_norm`
# loads them by iterating this tuple -- adding a dump here is the whole change.
OPTIONAL_NORM_FILES = (
    "publication_stats",
    "views_timeline",
    "views_timeline_totals",
    "submission_files",
    "user_details",
)

# Timeline granularities the OJS stats endpoints accept. The CLI constrains
# `--stats-interval` with its own enum; this is the library-side guard, so a
# direct caller gets an OptionError instead of an HTTP error from the server.
STATS_INTERVALS = ("day", "month")


@dataclass(frozen=True)
class DatasetCount:
    """How many records a fetch pulled, and how many the dump holds afterwards.

    On a full pull the two are equal (the dump is overwritten). On an incremental
    pull ``fetched`` is the changed slice and ``total`` is the merged dump.
    """

    fetched: int
    total: int


@dataclass(frozen=True)
class FetchResult:
    """What a :func:`run_fetch` run pulled and where it landed."""

    out_dir: Path
    incremental: bool
    submissions: DatasetCount
    submissions_extended: DatasetCount
    publications: DatasetCount
    users: DatasetCount
    user_details: DatasetCount | None = None
    submission_files: DatasetCount | None = None
    publication_stats: DatasetCount | None = None
    views_timeline: DatasetCount | None = None
    views_timeline_totals: DatasetCount | None = None
    # False when stats were disabled, or when their fetch was refused or failed
    # and the run carried the prior stats watermark forward instead of advancing it.
    stats_ok: bool = False
    sync_state_written: bool = False
    tracked_submissions: int | None = None
    # The failure that kept the statistics from being fetched, or None. Its
    # ``status_code`` tells a refusal (403, 404) from a failure (a 5xx, or None
    # for a timeout or a refused connection). The rest of the fetch was kept.
    stats_error: HttpError | None = None


@dataclass(frozen=True)
class StatsResult:
    """What a :func:`run_stats` run pulled and where it landed.

    ``window_start`` is the ``YYYY-MM-DD`` the timelines were fetched from, or
    ``None`` for a full pull that overwrote them.
    """

    out_dir: Path
    publication_stats: DatasetCount
    views_timeline: DatasetCount
    views_timeline_totals: DatasetCount
    window_start: str | None = None


@dataclass(frozen=True)
class DownloadResult:
    """What a :func:`run_download` run selected, fetched, and could not fetch."""

    files_dir: Path
    selected: int
    downloaded: list[dict[str, Any]] = field(default_factory=list)
    failed: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class NormResult:
    """Where :func:`run_norm` wrote, and the row count of each table."""

    out_dir: Path
    rows: dict[str, int]

    @property
    def tables(self) -> list[str]:
        """The names of the tables written, in output order."""
        return list(self.rows)


def _require_credentials(base_url: str | None, api_key: str | None) -> tuple[str, str]:
    """Resolve the API credentials from the arguments, then the environment.

    The base URL loses any trailing slash, since every API URL is built as
    ``f"{base_url}/api/v1/..."`` and a slash copied from the browser would
    otherwise double up.
    """
    base_url = (base_url or os.environ.get("OJS_BASE_URL") or "").rstrip("/")
    api_key = api_key or os.environ.get("OJS_API_KEY")
    if not base_url or not api_key:
        raise ConfigError("OJS_BASE_URL and OJS_API_KEY must be set (run `ojs init`).")
    return base_url, api_key


# Strict `YYYY-MM-DD`: `date.fromisoformat` also accepts compact forms such as
# `20260101`, which then compare lexically below every `Y-m-d H:i:s` timestamp
# and make an incremental pull silently fetch nothing.
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _validate_date(flag: str, value: str) -> None:
    """Raise ``OptionError`` unless ``value`` is a real ``YYYY-MM-DD`` date."""
    try:
        if not _DATE_RE.fullmatch(value):
            raise ValueError(value)
        date.fromisoformat(value)
    except ValueError as e:
        raise OptionError(f"{flag} must be YYYY-MM-DD") from e


def _save_dump(
    path: Path,
    items: list[dict[str, Any]],
    key: str | KeyFn,
    *,
    merge: bool,
    incr_label: str,
    full_label: str,
) -> tuple[list[dict[str, Any]], DatasetCount]:
    """Merge ``items`` into the dump at ``path``, or overwrite it, and report."""
    if merge:
        merged = merge_write_json(path, items, key)
        logger.info(f"Merged {len(items)} {incr_label} ({len(merged)} total)")
        return merged, DatasetCount(len(items), len(merged))
    write_json(path, items)
    logger.info(f"Saved {len(items)} {full_label}")
    return items, DatasetCount(len(items), len(items))


def _validate_interval(interval: str) -> None:
    """Raise ``OptionError`` unless ``interval`` is one of :data:`STATS_INTERVALS`.

    The CLI's enum rejects a bad interval before the call, so this guard only
    ever fires for a direct caller -- who gets a typed error here instead of
    the API's rejection surfacing as a raw HTTP error mid-fetch.
    """
    if interval not in STATS_INTERVALS:
        choices = ", ".join(STATS_INTERVALS)
        raise OptionError(
            f"unknown stats interval {interval!r}; expected one of: {choices}"
        )


def _fetch_stats(
    base_url: str,
    api_key: str,
    api_out_dir: Path,
    *,
    interval: str,
    date_start: str | None,
    date_end: str | None,
    merge: bool,
) -> tuple[DatasetCount, DatasetCount, DatasetCount]:
    """Fetch the three view-statistics datasets and write them, all or nothing.

    Returns the counts of ``publication_stats``, ``views_timeline``, and
    ``views_timeline_totals``. The files are written only once all three fetches
    returned, so a failure leaves the earlier files as they were. ``merge``
    merges the two timelines into the existing dumps (a windowed pull);
    otherwise they are overwritten. ``publication_stats`` is always overwritten.

    Raises:
        HttpError: a statistics request failed after its retries.
    """
    # publication_stats are cumulative totals, so they are always pulled in
    # full and overwritten -- windowing them would corrupt the totals. The
    # date window applies only to the per-period timelines, which merge
    # safely by (submission_id, date, kind) and so refresh recent buckets
    # without dropping history.
    pub_stats = client.fetch_publication_stats(base_url, api_key)
    # Only published submissions appear in the stats response; reuse
    # their ids so per-submission timeline calls skip unpublished work.
    stat_submission_ids = [
        sid
        for record in pub_stats
        if (sid := (record.get("publication") or {}).get("id")) is not None
    ]
    timeline = client.fetch_view_timelines(
        base_url,
        api_key,
        stat_submission_ids,
        interval=interval,
        date_start=date_start,
        date_end=date_end,
    )
    # Journal-wide aggregate (the statistics-page graph). Abstract and
    # galley come from distinct endpoints, so these series differ even
    # when the per-submission endpoints collapse to identical values.
    timeline_totals = client.fetch_view_timeline_totals(
        base_url,
        api_key,
        interval=interval,
        date_start=date_start,
        date_end=date_end,
    )
    write_json(api_out_dir / "publication_stats.json", pub_stats)
    logger.info(f"Saved {len(pub_stats)} publication stat records")
    pub_stats_count = DatasetCount(len(pub_stats), len(pub_stats))
    # Keys use .get() (a missing field yields a None component, not a
    # KeyError that would strand the watermark) and include `interval`, so
    # switching the stats interval partitions day vs month series into
    # disjoint keyspaces instead of merging them into a double-counted pile.
    _, timeline_count = _save_dump(
        api_out_dir / "views_timeline.json",
        timeline,
        lambda p: (
            p.get("_submission_id"),
            p.get("interval"),
            p.get("date"),
            p.get("kind"),
        ),
        merge=merge,
        incr_label="view-timeline points",
        full_label="view-timeline points",
    )
    _, totals_count = _save_dump(
        api_out_dir / "views_timeline_totals.json",
        timeline_totals,
        lambda p: (p.get("interval"), p.get("date"), p.get("kind")),
        merge=merge,
        incr_label="timeline-total points",
        full_label="timeline-total points",
    )
    return pub_stats_count, timeline_count, totals_count


def run_fetch(
    *,
    base_url: str | None = None,
    api_key: str | None = None,
    out_dir: Path | str | None = None,
    stats: bool = True,
    files: bool = False,
    stats_interval: str = "day",
    stats_since: str | None = None,
    stats_until: str | None = None,
    incremental: bool = False,
    since: str | None = None,
    full: bool = False,
    user_details: bool = False,
    user_roles: list[int] | None = None,
) -> FetchResult:
    """Fetch data from the OJS API and save raw JSON.

    Default is a full pull. ``incremental`` (or ``since``) fetches only changed
    records and merges them into the existing JSON dumps; ``full`` forces a
    complete pull and resets the sync state.

    ``user_details`` also fetches each selected user's full record (one request
    per user) and upserts it by id into ``user_details.json``, stamped with a
    ``_fetched_at`` time. Every selected user is refetched: users carry no
    recency signal, and fields such as the last-login date change without one.
    Users outside the selection keep their earlier record (and its stamp), so
    ``user_roles`` -- which limits the fetch to accounts holding one of the
    given OJS role ids, e.g. 4096 for reviewers -- never discards details
    fetched before.

    Raises:
        ConfigError: neither the arguments nor the environment supply
            ``base_url``/``api_key``.
        OptionError: ``full`` combined with ``incremental``/``since``, a date
            argument that is not ``YYYY-MM-DD``, a ``stats_interval`` outside
            :data:`STATS_INTERVALS`, or ``user_roles`` without ``user_details``.
        HttpError: a request for the editorial data failed after retries.

    A failure of the view statistics does not raise. The statistics are fetched
    last, and when one of their requests is refused (403, 404) or fails after
    its retries, the editorial dumps are kept, the sync state is saved with the
    earlier ``stats_last_sync`` so the next fetch pulls the window this one
    missed, and the result has ``stats_ok`` False and the failure in
    ``stats_error``. No statistics file is changed. :func:`run_stats` fetches
    the statistics alone.

    ``stats_last_sync`` moves only when the statistics were fetched and
    ``stats_until`` is not set: a run bounded by ``stats_until`` did not request
    the days after it, so it leaves the mark for a later run to cover. A null
    ``stats_last_sync`` means the statistics were never fetched (a first fetch
    whose statistics failed, were refused, or were left out with ``stats=False``),
    and the next run that fetches them pulls the timelines from the beginning.
    """
    resolved_base_url, resolved_api_key = _require_credentials(base_url, api_key)

    if full and (incremental or since):
        raise OptionError("--full cannot be combined with --incremental/--since")
    if user_roles and not user_details:
        raise OptionError("--user-roles requires --user-details")
    incremental = incremental or since is not None

    # Validate date filters up front so a typo fails fast, before any fetch.
    for flag, value in (
        ("--since", since),
        ("--stats-since", stats_since),
        ("--stats-until", stats_until),
    ):
        if value is not None:
            _validate_date(flag, value)

    if stats:
        _validate_interval(stats_interval)

    api_out_dir = paths.api_dir(out_dir)
    api_out_dir.mkdir(parents=True, exist_ok=True)
    state_path = api_out_dir / SYNC_STATE_FILENAME

    # Resolve the incremental watermark: `since` overrides the stored mark;
    # otherwise derive it from the previous sync. No usable mark -> full pull.
    state: dict[str, Any] = (
        load_sync_state(state_path) if incremental else {"submission_modified": {}}
    )
    sub_since = (
        since
        if since is not None
        else (submission_watermark(state) if incremental else None)
    )
    do_incremental = incremental and sub_since is not None
    if incremental and not do_incremental:
        logger.info(
            "No prior sync watermark; doing a full pull to establish a baseline."
        )

    def _save(
        path: Path,
        items: list[dict[str, Any]],
        key: str | KeyFn,
        *,
        incr_label: str,
        full_label: str,
    ) -> tuple[list[dict[str, Any]], DatasetCount]:
        """Merge (incremental) or overwrite (full) `items` at `path`, and report."""
        return _save_dump(
            path,
            items,
            key,
            merge=do_incremental,
            incr_label=incr_label,
            full_label=full_label,
        )

    submissions = client.fetch_submissions(
        resolved_base_url, resolved_api_key, since=sub_since if do_incremental else None
    )
    merged_subs, submissions_count = _save(
        api_out_dir / "submissions.json",
        submissions,
        "id",
        incr_label="changed submissions",
        full_label="submissions",
    )

    submissions_ext = client.fetch_submissions_extended(
        resolved_base_url, resolved_api_key, since=sub_since if do_incremental else None
    )
    _, submissions_ext_count = _save(
        api_out_dir / "_submissions.json",
        submissions_ext,
        "id",
        incr_label="changed extended subs",
        full_label="extended submissions",
    )

    # In incremental mode, skip the detail GET for submissions whose
    # dateLastActivity is unchanged since the watermark stored last run.
    known = (
        {int(k): v for k, v in state.get("submission_modified", {}).items()}
        if do_incremental
        else None
    )
    publications = client.fetch_all_publications(
        resolved_base_url, resolved_api_key, submissions, known=known
    )
    _, publications_count = _save(
        api_out_dir / "publications.json",
        publications,
        "_submission_id",
        incr_label="changed publications",
        full_label="publications",
    )

    files_count: DatasetCount | None = None
    if files:
        # File metadata keeps its own watermark (`files_modified`), advanced only
        # by runs that fetched files. Walking every known submission against it
        # means a first `--files` after runs without it backfills everything,
        # while a submission unchanged since the last *files* fetch is skipped.
        files_known = (
            {int(k): v for k, v in state.get("files_modified", {}).items()}
            if do_incremental
            else None
        )
        submission_files = client.fetch_all_submission_files(
            resolved_base_url, resolved_api_key, merged_subs, known=files_known
        )
        _, files_count = _save(
            api_out_dir / "submission_files.json",
            submission_files,
            "id",
            incr_label="changed file records",
            full_label="submission file records",
        )

    # Users have no recency sort in the API, so they are always pulled in full.
    users = client.fetch_users(resolved_base_url, resolved_api_key)
    write_json(api_out_dir / "users.json", users)
    logger.info(f"Saved {len(users)} users")

    user_details_count: DatasetCount | None = None
    if user_details:
        roles = set(user_roles or ())
        detail_ids = [
            u["id"]
            for u in users
            if not roles or any(g.get("roleId") in roles for g in u.get("groups") or [])
        ]
        details = client.fetch_user_details(
            resolved_base_url, resolved_api_key, detail_ids
        )
        fetched_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for detail in details:
            detail["_fetched_at"] = fetched_at
        merged_details = merge_write_json(
            api_out_dir / "user_details.json", details, "id"
        )
        logger.info(
            f"Merged {len(details)} user detail records ({len(merged_details)} total)"
        )
        user_details_count = DatasetCount(len(details), len(merged_details))

    # Tracks whether the stats block fully succeeded, so the rolling stats window
    # only advances when stats were actually written (see watermark block below).
    stats_ok = False
    stats_error: HttpError | None = None
    pub_stats_count: DatasetCount | None = None
    timeline_count: DatasetCount | None = None
    totals_count: DatasetCount | None = None
    if stats:
        # The rolling window applies only to the timelines (see _fetch_stats).
        timeline_since = (
            stats_since
            if stats_since is not None
            else (stats_window_start(state) if do_incremental else None)
        )
        try:
            pub_stats_count, timeline_count, totals_count = _fetch_stats(
                resolved_base_url,
                resolved_api_key,
                api_out_dir,
                interval=stats_interval,
                date_start=timeline_since,
                date_end=stats_until,
                merge=do_incremental,
            )
        except HttpError as e:
            # Either way the editorial data above is kept and the stats window
            # stays where it was, so the next fetch pulls what this one missed.
            stats_error = e
            if e.status_code in client.SKIP_STATUSES:
                logger.info(
                    f"  Skipping stats: {e.status_code} {e.reason} "
                    "(API key may lack stats access)"
                )
            else:
                logger.debug(
                    f"View statistics were not fetched ({describe_error(e)}); "
                    "everything else was saved."
                )
        else:
            stats_ok = True

    # Advance sync state only after every editorial fetch above succeeded, so a
    # failed run never moves the watermark. A statistics failure is not one: it
    # leaves only `stats_last_sync` behind. `full` rewrites (resets) the state.
    tracked: int | None = None
    if incremental or full:
        now = datetime.now().astimezone().isoformat()
        # Advance the stats window anchor only when stats were actually written
        # and not cut off by `stats_until`; otherwise carry the prior mark
        # forward so a skipped/failed/disabled/bounded stats run does not lose
        # the days it never pulled.
        new_state = {
            "last_sync": now,
            "stats_last_sync": (
                now
                if (stats and stats_ok and stats_until is None)
                else state.get("stats_last_sync")
            ),
            "submission_modified": build_submission_modified(merged_subs),
            # Advance the file-metadata watermark only when files were fetched.
            "files_modified": (
                build_submission_modified(merged_subs)
                if files
                else state.get("files_modified", {})
            ),
        }
        save_sync_state(state_path, new_state)
        tracked = len(new_state["submission_modified"])
        logger.info(f"Updated sync state ({tracked} submissions tracked)")

    logger.info(f"\nAll API data saved to {api_out_dir}/")

    return FetchResult(
        out_dir=api_out_dir,
        incremental=do_incremental,
        submissions=submissions_count,
        submissions_extended=submissions_ext_count,
        publications=publications_count,
        users=DatasetCount(len(users), len(users)),
        user_details=user_details_count,
        submission_files=files_count,
        publication_stats=pub_stats_count,
        views_timeline=timeline_count,
        views_timeline_totals=totals_count,
        stats_ok=stats_ok,
        sync_state_written=incremental or full,
        tracked_submissions=tracked,
        stats_error=stats_error,
    )


def describe_error(error: HttpError) -> str:
    """``HTTP 504 Gateway Time-out`` for a status, else the error's own message."""
    if error.status_code is None:
        return str(error)
    return f"HTTP {error.status_code} {error.reason}".rstrip()


def run_stats(
    *,
    base_url: str | None = None,
    api_key: str | None = None,
    out_dir: Path | str | None = None,
    interval: str = "day",
    since: str | None = None,
    until: str | None = None,
    full: bool = False,
) -> StatsResult:
    """Fetch the view statistics alone and save raw JSON.

    Fetches the three statistics datasets :func:`run_fetch` fetches last
    (``publication_stats``, ``views_timeline``, ``views_timeline_totals``) and
    nothing else, for a fetch whose statistics failed or were left out.

    The timeline window starts at ``since`` when given; else, unless ``full``,
    at the rolling window the sync state gives
    (:func:`~ojs.api.sync.stats_window_start`); else at the beginning. A
    windowed fetch merges into the two timeline files by the keys ``run_fetch``
    uses, and one from the beginning overwrites them. ``publication_stats``
    holds cumulative totals and is always overwritten.

    On success ``stats_last_sync`` is set in the existing sync state and every
    other key is left as it was, except after a run bounded by ``until``, which
    does not move the mark (the days after ``until`` were not requested). With
    no state file, none is written. A state file that exists but cannot be read
    is left as it is, with a warning, and the fetched statistics are still
    saved. A null ``stats_last_sync`` (the statistics were never fetched)
    starts the timelines at the beginning. On failure nothing is written and
    the state is untouched.

    Raises:
        ConfigError: neither the arguments nor the environment supply
            ``base_url``/``api_key``.
        OptionError: ``full`` combined with ``since``, a date argument that is
            not ``YYYY-MM-DD``, or an ``interval`` outside
            :data:`STATS_INTERVALS`.
        HttpError: a statistics request failed after retries. A 403 or 404 is
            raised too, since statistics are all that was asked for.
    """
    resolved_base_url, resolved_api_key = _require_credentials(base_url, api_key)

    if full and since is not None:
        raise OptionError("--full cannot be combined with --since")
    for flag, value in (("--since", since), ("--until", until)):
        if value is not None:
            _validate_date(flag, value)
    _validate_interval(interval)

    api_out_dir = paths.api_dir(out_dir)
    api_out_dir.mkdir(parents=True, exist_ok=True)
    state_path = api_out_dir / SYNC_STATE_FILENAME
    state = read_sync_state(state_path)
    if state is None and state_path.exists():
        logger.warning(
            f"WARNING: the sync state at {state_path} could not be read; "
            "it is left as it is and the statistics mark is not recorded."
        )

    if since is not None:
        window_start: str | None = since
    elif state is not None and not full:
        window_start = stats_window_start(state)
    else:
        window_start = None

    pub_stats_count, timeline_count, totals_count = _fetch_stats(
        resolved_base_url,
        resolved_api_key,
        api_out_dir,
        interval=interval,
        date_start=window_start,
        date_end=until,
        merge=window_start is not None,
    )

    # A run bounded by `until` leaves the mark: the days after it were not
    # requested, so the next unbounded run must still pull them.
    if state is not None and until is None:
        state["stats_last_sync"] = datetime.now().astimezone().isoformat()
        save_sync_state(state_path, state)
        logger.info("Updated the statistics mark in the sync state")

    logger.info(f"\nView statistics saved to {api_out_dir}/")

    return StatsResult(
        out_dir=api_out_dir,
        publication_stats=pub_stats_count,
        views_timeline=timeline_count,
        views_timeline_totals=totals_count,
        window_start=window_start,
    )


def run_download(
    *,
    base_url: str | None = None,
    api_key: str | None = None,
    api_dir: Path | str | None = None,
    dest_dir: Path | str | None = None,
    submission_ids: list[int] | None = None,
    file_type: str = "all",
    file_stages: list[int] | None = None,
    revisions: bool = True,
    fetch: bool = True,
) -> DownloadResult:
    """Download submission file artifacts (PDFs, etc.) from the OJS API.

    Fetches file metadata for the targeted submissions (merging into
    ``submission_files.json``), then downloads the binary artifacts into
    ``dest_dir``, laid out as ``<submission_id>/<stage>/<fileId>_<name>``. A
    manifest records every downloaded file by its immutable ``fileId``, so reruns
    skip artifacts already on disk -- new uploads and revisions are picked up
    incrementally.

    ``api_dir`` is the JSON dump directory this reads (the same one
    :func:`run_fetch` writes and :func:`run_norm` reads); ``dest_dir`` is where
    the artifacts land. The two are named for what they hold rather than both
    being ``out_dir``, so redirecting the downloads is unambiguous. With no
    ``dest_dir``, the artifacts land under ``api_dir`` when that was passed, so
    overriding the dump directory carries the artifacts with it; otherwise
    ``OJS_FILES_DIR`` (or the default) decides.

    Raises:
        ConfigError: neither the arguments nor the environment supply
            ``base_url``/``api_key``.
        OptionError: ``file_type`` is not one of the known stage groups.
        MissingDataError: a JSON dump the run needs is not on disk.
        HttpError: an API request failed after retries (403/404 on one
            submission's file list or one file is skipped and recorded instead).
    """
    resolved_base_url, resolved_api_key = _require_credentials(base_url, api_key)

    if file_stages:
        stages = file_stages
    elif file_type in api_files.STAGE_GROUPS:
        stages = api_files.STAGE_GROUPS[file_type]
    else:
        choices = ", ".join(sorted(api_files.STAGE_GROUPS))
        raise OptionError(
            f"unknown file type {file_type!r}; expected one of: {choices}"
        )

    api_out_dir = paths.api_dir(api_dir)
    files_json = api_out_dir / "submission_files.json"

    # Resolve the target submissions. Explicit ids are fetched as given; with no
    # ids we operate over every submission recorded by `api fetch`.
    if submission_ids:
        target_ids = set(submission_ids)
        target_subs: list[dict[str, Any]] = [
            {"id": sid, "dateLastActivity": None} for sid in submission_ids
        ]
    else:
        subs_path = api_out_dir / "submissions.json"
        if not subs_path.exists():
            raise MissingDataError(f"{subs_path} not found. Run 'ojs api fetch' first.")
        target_subs = json.loads(subs_path.read_text())
        target_ids = {s["id"] for s in target_subs}

    # Choose the candidate file records. With `fetch` we pull current metadata
    # for the target submissions (already scoped to them, and to `stages`
    # server-side) and merge it to disk; otherwise we reuse the stored dump,
    # narrowed to the target submissions.
    if fetch:
        candidates = client.fetch_all_submission_files(
            resolved_base_url, resolved_api_key, target_subs, file_stages=stages
        )
        merge_write_json(files_json, candidates, "id")
    else:
        if not files_json.exists():
            raise MissingDataError(f"{files_json} not found. Run with --fetch first.")
        stored = json.loads(files_json.read_text())
        # Distinguish "no files for this id" from "this id was never fetched":
        # an explicit id absent from the stored dump has no metadata to use.
        if submission_ids:
            known_ids = {f.get("_submission_id") for f in stored}
            missing = target_ids - known_ids
            if missing == target_ids:
                raise MissingDataError(
                    f"no stored file metadata for submission id(s) "
                    f"{sorted(target_ids)} in {files_json}. "
                    "Run with --fetch to retrieve it first."
                )
            if missing:
                logger.warning(
                    f"WARNING: no stored file metadata for submission id(s) "
                    f"{sorted(missing)}; run with --fetch to include them. "
                    "Processing the rest."
                )
        candidates = [f for f in stored if f.get("_submission_id") in target_ids]

    # Apply the stage filter -- a no-op on the fetch path (the server already
    # filtered), but needed when reusing the stored dump.
    stage_set = set(stages) if stages else None
    to_download = [
        f for f in candidates if stage_set is None or f.get("fileStage") in stage_set
    ]
    logger.info(f"{len(to_download)} file records selected for download")

    # Pass the raw `api_dir` argument, not the resolved `api_out_dir`: when the
    # caller gave none, the helper must still fall through to OJS_FILES_DIR
    # rather than to a path derived from the default API directory.
    artifacts_dir = paths.files_dir(dest_dir, api=api_dir)
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = artifacts_dir / "manifest.json"
    manifest: list[dict[str, Any]] = (
        json.loads(manifest_path.read_text()) if manifest_path.exists() else []
    )
    # Runs before refusals were detected wrote OJS error replies under the
    # files' names and recorded them as downloaded. Drop them so those files are
    # fetched again, and fail into skipped.json if they are still refused.
    manifest, stubs = api_files.drop_refusal_stubs(manifest, artifacts_dir)
    if stubs:
        write_json(manifest_path, manifest)
        logger.warning(
            f"WARNING: removed {stubs} files from earlier runs that held an OJS "
            "error reply rather than the file; retrying them"
        )
    downloaded = {api_files.manifest_key(r): r for r in manifest}

    def _persist(record: dict[str, Any]) -> None:
        # Flush each record as soon as its bytes hit disk. Merging against the
        # in-memory manifest (the same snapshot that built the skip map above)
        # keeps the write consistent with the skip decisions; an atomic write
        # means an interrupted run leaves a complete manifest of what landed.
        # This re-serializes the whole manifest per file (the durability cost of
        # per-file flushing), which is dwarfed by the network transfer of the file
        # itself; if batches ever grow large enough for that to matter, flush every
        # K records instead of every one.
        nonlocal manifest
        manifest = upsert_json_list(manifest, [record], api_files.manifest_key)
        write_json(manifest_path, manifest)

    new_records, failed_records = api_files.download_files(
        to_download,
        api_key=resolved_api_key,
        dest_dir=artifacts_dir,
        downloaded=downloaded,
        include_revisions=revisions,
        on_record=_persist,
    )

    # Persist the files the API would not serve (a 403/404, or a refusal sent
    # with a 200), keyed by fileId like the manifest, so the skip history
    # survives the run instead of scrolling by.
    skipped_path = artifacts_dir / "skipped.json"
    if failed_records:
        prior_skips = (
            json.loads(skipped_path.read_text()) if skipped_path.exists() else []
        )
        merged_skips = upsert_json_list(
            prior_skips, failed_records, api_files.manifest_key
        )
        write_json(skipped_path, merged_skips)

    logger.info(f"\nDownloaded {len(new_records)} new files to {artifacts_dir}/")
    if failed_records:
        logger.warning(
            f"WARNING: {len(failed_records)} files were not downloaded; "
            f"the reasons are in {skipped_path}"
        )
        # A refusal sent with a 200 is OJS turning the API token away, not a
        # missing file: say what would get past it.
        if any(r["status"] == 200 for r in failed_records):
            logger.warning(
                "WARNING: OJS refused the API token for some files. OJS 3.3 serves "
                "files that are not published only to a logged-in session; see "
                "the README's file download section"
            )

    return DownloadResult(
        files_dir=artifacts_dir,
        selected=len(to_download),
        downloaded=new_records,
        failed=failed_records,
    )


def run_norm(
    *,
    api_dir: Path | str | None = None,
    out_dir: Path | str | None = None,
) -> NormResult:
    """Normalize the raw API JSON dumps into relational tables.

    Reads the dumps written by :func:`run_fetch` from ``api_dir`` and writes one
    CSV per table into ``out_dir`` (default: ``<api_dir>/normalized``).

    Raises:
        MissingDataError: naming the first required dump that is absent.
    """
    source_dir = paths.api_dir(api_dir)
    output_dir = Path(out_dir) if out_dir is not None else source_dir / "normalized"

    required: dict[str, list[dict[str, Any]]] = {}
    for name in REQUIRED_NORM_FILES:
        path = source_dir / f"{name}.json"
        if not path.exists():
            raise MissingDataError(f"{path} not found. Run 'ojs api fetch' first.")
        required[name] = json.loads(path.read_text())

    def _load_optional(name: str) -> list[dict[str, Any]] | None:
        path = source_dir / f"{name}.json"
        return json.loads(path.read_text()) if path.exists() else None

    optional = {name: _load_optional(name) for name in OPTIONAL_NORM_FILES}

    tables = normalize_api(
        required["submissions"],
        required["publications"],
        required["_submissions"],
        required["users"],
        output_dir,
        **optional,
    )
    return NormResult(
        out_dir=output_dir, rows={name: df.height for name, df in tables.items()}
    )
