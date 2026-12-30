"""Tests for the importable run entry points, path resolution, and logging.

The CLI tests in ``test_ojs.py`` / ``test_reports.py`` stay the compatibility
check -- they exercise the same pipelines through ``CliRunner`` and must keep
passing untouched. These call the library directly, which is what the extraction
made possible.
"""

import json
import logging
from pathlib import Path
from typing import Any

import pytest

from ojs import paths
from ojs.api import run as api_run
from ojs.errors import ConfigError, HttpError, MissingDataError, OptionError
from ojs.website import run as web_run

# --- Path resolution ----------------------------------------------------------

# (resolver, env var, default relative to the other defaults)
PATH_CASES = [
    (paths.downloads_dir, "OJS_DOWNLOADS_DIR", "data/ojs-website"),
    (paths.articles_dir, "OJS_ARTICLES_DIR", "data/ojs-website/articles"),
    (paths.reviews_dir, "OJS_REVIEWS_DIR", "data/ojs-website/reviews"),
    (paths.api_dir, "OJS_API_DIR", "data/ojs-api"),
    (paths.files_dir, "OJS_FILES_DIR", "data/ojs-api/files"),
]

PATH_ENV_VARS = [var for _, var, _ in PATH_CASES]


@pytest.fixture
def clean_path_env(monkeypatch):
    """Unset every directory env var so the built-in defaults are observable."""
    for var in PATH_ENV_VARS:
        monkeypatch.delenv(var, raising=False)


@pytest.mark.parametrize(("resolve", "env_var", "default"), PATH_CASES)
def test_path_default(clean_path_env, resolve, env_var, default):
    assert resolve() == Path(default)


@pytest.mark.parametrize(("resolve", "env_var", "default"), PATH_CASES)
def test_path_env_override(clean_path_env, monkeypatch, resolve, env_var, default):
    monkeypatch.setenv(env_var, "/from/env")
    assert resolve() == Path("/from/env")


@pytest.mark.parametrize(("resolve", "env_var", "default"), PATH_CASES)
def test_path_explicit_argument_wins(
    clean_path_env, monkeypatch, resolve, env_var, default
):
    # An explicit argument beats the environment, so an embedding caller can
    # place output without mutating os.environ.
    monkeypatch.setenv(env_var, "/from/env")
    assert resolve("/explicit") == Path("/explicit")


def test_nested_defaults_follow_their_parent(clean_path_env, monkeypatch):
    # articles/reviews default *under* OJS_DOWNLOADS_DIR and files under
    # OJS_API_DIR, so moving the parent moves them too.
    monkeypatch.setenv("OJS_DOWNLOADS_DIR", "/w")
    monkeypatch.setenv("OJS_API_DIR", "/a")
    assert paths.articles_dir() == Path("/w/articles")
    assert paths.reviews_dir() == Path("/w/reviews")
    assert paths.files_dir() == Path("/a/files")


# The derived directories, each with the keyword naming the parent it derives
# from, its own env var, and the subdirectory it appends to that parent.
# (resolver, parent keyword, env var, subdir)
DERIVED_PATH_CASES = [
    (paths.articles_dir, "downloads", "OJS_ARTICLES_DIR", "articles"),
    (paths.reviews_dir, "downloads", "OJS_REVIEWS_DIR", "reviews"),
    (paths.files_dir, "api", "OJS_FILES_DIR", "files"),
]


@pytest.mark.parametrize(
    ("resolve", "parent_kw", "env_var", "subdir"), DERIVED_PATH_CASES
)
def test_derived_path_follows_a_parent_argument(
    clean_path_env, resolve, parent_kw, env_var, subdir
):
    # A parent passed as an argument is what a caller that overrode the parent
    # chains down, so the derived directory lands under it rather than under the
    # parent's own default.
    assert resolve(**{parent_kw: "/parent"}) == Path("/parent") / subdir


@pytest.mark.parametrize(
    ("resolve", "parent_kw", "env_var", "subdir"), DERIVED_PATH_CASES
)
def test_parent_argument_outranks_the_child_env_var(
    clean_path_env, monkeypatch, resolve, parent_kw, env_var, subdir
):
    # The precedence rule is one rule, not two: anything the caller passes beats
    # anything in the environment, a parent argument included. Pinned by a test
    # because the alternative reading (the child's env var winning) is the one
    # that made a library caller's override silently ignored.
    monkeypatch.setenv(env_var, "/from/env")
    assert resolve(**{parent_kw: "/parent"}) == Path("/parent") / subdir


@pytest.mark.parametrize(
    ("resolve", "parent_kw", "env_var", "subdir"), DERIVED_PATH_CASES
)
def test_direct_override_beats_the_parent_argument(
    clean_path_env, resolve, parent_kw, env_var, subdir
):
    # Saying where this directory goes outranks saying where its parent went.
    assert resolve("/explicit", **{parent_kw: "/parent"}) == Path("/explicit")


# --- Library logging ----------------------------------------------------------


def test_library_is_quiet_without_a_handler(tmp_path, capsys):
    """A library caller gets no console output unless it asks for one.

    Importing ``ojs.cli`` (as most tests do) attaches a stdout handler to the
    ``ojs`` logger, so the handlers are swapped out here for the NullHandler the
    package installs on its own.
    """
    from ojs.schema import write_schema_docs
    from ojs.website.reviews.schemas import REVIEW_TABLES

    ojs_logger = logging.getLogger("ojs")
    child = logging.getLogger("ojs.schema")
    child_enabled_before = child.isEnabledFor(logging.INFO)
    saved_handlers, saved_level = ojs_logger.handlers[:], ojs_logger.level
    ojs_logger.handlers = [logging.NullHandler()]
    ojs_logger.setLevel(logging.NOTSET)
    try:
        write_schema_docs(REVIEW_TABLES, tmp_path / "table_schemas.csv")
    finally:
        ojs_logger.handlers = saved_handlers
        # setLevel, not `.level = ...`: only setLevel clears the per-logger
        # effective-level cache. A bare assignment leaves every `ojs.*` child
        # logger holding the `isEnabledFor(INFO) -> False` answer it cached
        # while this test had the parent at NOTSET, which would silently
        # swallow INFO records in any later test in the session.
        ojs_logger.setLevel(saved_level)

    assert capsys.readouterr().out == ""
    assert (tmp_path / "table_schemas.csv").exists()  # the work still happened
    # Probing the library must leave the rest of the session where it found it:
    # the child logger answers about INFO exactly as it did before.
    assert child.isEnabledFor(logging.INFO) == child_enabled_before


# --- api run_norm -------------------------------------------------------------


def _write_api_dumps(api_dir: Path, *, optional: bool = True) -> None:
    api_dir.mkdir(parents=True, exist_ok=True)
    dumps: dict[str, list[dict]] = {
        "submissions": [
            {
                "id": 1,
                "statusLabel": "Published",
                "publications": [{"sectionId": 1, "fullTitle": {"en_US": "T"}}],
            }
        ],
        "publications": [
            {
                "_submission_id": 1,
                "id": 10,
                "status": 3,
                "galleys": [],
                "keywords": None,
                "abstract": None,
                "authors": [{"familyName": {"en_US": "Doe"}, "seq": 1}],
            }
        ],
        "_submissions": [{"id": 1, "reviewAssignments": [{"id": 5, "round": 1}]}],
        "users": [{"id": 100, "email": "a@example.org"}],
    }
    if optional:
        dumps["publication_stats"] = [
            {"abstractViews": 5, "publication": {"id": 1}},
        ]
    for name, payload in dumps.items():
        (api_dir / f"{name}.json").write_text(json.dumps(payload))


def test_api_run_norm_returns_tables_and_row_counts(tmp_path):
    import polars as pl

    api_dir = tmp_path / "api"
    _write_api_dumps(api_dir)

    result = api_run.run_norm(api_dir=api_dir)

    assert result.out_dir == api_dir / "normalized"
    # The six required tables, plus publication_stats because its dump exists.
    assert result.tables == [
        "submissions",
        "publications",
        "authors",
        "review_assignments",
        "users",
        "user_groups",
        "publication_stats",
    ]
    assert result.rows["submissions"] == 1
    assert result.rows["authors"] == 1
    assert result.rows["users"] == 1
    # Row counts describe what was written, so they match the CSVs on disk.
    for name, rows in result.rows.items():
        assert pl.read_csv(result.out_dir / f"{name}.csv").height == rows


def test_api_run_norm_writes_recommended_reviewers(tmp_path):
    import polars as pl

    from ojs.api.schemas import Submissions

    api_dir = tmp_path / "api"
    _write_api_dumps(api_dir)
    pubs_path = api_dir / "publications.json"
    pubs = json.loads(pubs_path.read_text())
    pubs[0]["recommendedReviewers"] = {
        "en_US": "Jane Doe (jane.doe@example.com)<br />\r\n<br />\r\nJ. Roe"
    }
    pubs_path.write_text(json.dumps(pubs))

    result = api_run.run_norm(api_dir=api_dir)

    df = pl.read_csv(result.out_dir / "submissions.csv")
    dtype = Submissions.polars_schema()["recommended_reviewers"]
    assert df.schema["recommended_reviewers"] == dtype
    assert df["recommended_reviewers"].to_list() == [
        "Jane Doe (jane.doe@example.com)\nJ. Roe"
    ]
    # The column sits where the schema declares it, right after keywords.
    assert df.columns.index("recommended_reviewers") == (
        df.columns.index("keywords") + 1
    )


def test_api_run_norm_omits_absent_optional_tables(tmp_path):
    api_dir = tmp_path / "api"
    _write_api_dumps(api_dir, optional=False)
    result = api_run.run_norm(api_dir=api_dir)
    assert "publication_stats" not in result.tables


def test_api_run_norm_honors_explicit_out_dir(tmp_path):
    api_dir = tmp_path / "api"
    _write_api_dumps(api_dir)
    out = tmp_path / "elsewhere"
    result = api_run.run_norm(api_dir=api_dir, out_dir=out)
    assert result.out_dir == out
    assert (out / "submissions.csv").exists()


def test_api_run_norm_names_the_first_missing_input(tmp_path):
    api_dir = tmp_path / "api"
    _write_api_dumps(api_dir)
    (api_dir / "publications.json").unlink()

    with pytest.raises(MissingDataError) as exc:
        api_run.run_norm(api_dir=api_dir)
    # The message names the missing file, not just "something is missing".
    assert "publications.json" in str(exc.value)
    assert "ojs api fetch" in str(exc.value)


# --- api run_fetch ------------------------------------------------------------


@pytest.fixture
def fake_client(monkeypatch):
    """Stub the API client with a mutable in-memory 'server'."""
    from ojs.api import client as client_mod

    server: dict[int, dict] = {
        1: {
            "id": 1,
            "dateLastActivity": "2024-01-01 00:00:00",
            "publications": [{"id": 11}],
        },
        2: {
            "id": 2,
            "dateLastActivity": "2024-06-01 00:00:00",
            "publications": [{"id": 22}],
        },
    }

    def changed(since):
        subs = list(server.values())
        if since is not None:  # emulate the early-stop DESC filtering
            subs = [s for s in subs if s["dateLastActivity"] > since]
        return subs

    monkeypatch.setattr(
        client_mod, "fetch_submissions", lambda *a, since=None, **k: changed(since)
    )
    monkeypatch.setattr(
        client_mod,
        "fetch_submissions_extended",
        lambda *a, since=None, **k: [
            {"id": s["id"], "reviewAssignments": []} for s in changed(since)
        ],
    )
    monkeypatch.setattr(
        client_mod,
        "fetch_all_publications",
        lambda base, key, submissions, **k: [
            {"id": s["publications"][0]["id"], "_submission_id": s["id"]}
            for s in submissions
        ],
    )
    monkeypatch.setattr(
        client_mod, "fetch_users", lambda *a, **k: [{"id": 100, "email": "a@x.org"}]
    )
    return server


@pytest.fixture
def fake_stats(monkeypatch):
    """Stub the three stats endpoints with one published submission's series."""
    from ojs.api import client as client_mod

    monkeypatch.setattr(
        client_mod,
        "fetch_publication_stats",
        lambda *a, **k: [{"abstractViews": 7, "publication": {"id": 11}}],
    )
    monkeypatch.setattr(
        client_mod,
        "fetch_view_timelines",
        lambda *a, interval="day", **k: [
            {"_submission_id": 11, "interval": interval, "date": d, "kind": "abstract"}
            for d in ("2024-01-01", "2024-01-02")
        ],
    )
    monkeypatch.setattr(
        client_mod,
        "fetch_view_timeline_totals",
        lambda *a, interval="day", **k: [
            {"interval": interval, "date": "2024-01-01", "kind": "abstract"}
        ],
    )


def test_run_fetch_stats_success_populates_counts_and_dumps(
    tmp_path, fake_client, fake_stats
):
    result = api_run.run_fetch(
        base_url="http://base", api_key="key", out_dir=tmp_path, stats=True
    )

    # The whole stats block succeeded, so every stats dataset reports a count.
    assert result.stats_ok is True
    assert result.publication_stats == api_run.DatasetCount(1, 1)
    assert result.views_timeline == api_run.DatasetCount(2, 2)
    assert result.views_timeline_totals == api_run.DatasetCount(1, 1)
    # The counts describe what landed on disk.
    for name, count in (
        ("publication_stats", 1),
        ("views_timeline", 2),
        ("views_timeline_totals", 1),
    ):
        assert len(json.loads((tmp_path / f"{name}.json").read_text())) == count


def test_run_fetch_stats_success_advances_the_stats_watermark(
    tmp_path, fake_client, fake_stats
):
    api_run.run_fetch(
        base_url="http://base",
        api_key="key",
        out_dir=tmp_path,
        stats=True,
        incremental=True,
    )
    state = json.loads((tmp_path / "sync_state.json").read_text())
    # A successful stats pull moves the window anchor forward with the run,
    # rather than carrying the prior (here absent) mark.
    assert state["stats_last_sync"] == state["last_sync"]


def test_run_fetch_full_writes_and_resets_sync_state(tmp_path, fake_client):
    # Seed a stale state naming a submission the server no longer reports.
    (tmp_path).mkdir(parents=True, exist_ok=True)
    (tmp_path / "sync_state.json").write_text(
        json.dumps(
            {"last_sync": "2020-01-01T00:00:00", "submission_modified": {"99": 1}}
        )
    )

    result = api_run.run_fetch(
        base_url="http://base",
        api_key="key",
        out_dir=tmp_path,
        stats=False,
        full=True,
    )

    assert result.incremental is False  # --full is always a complete pull
    assert result.sync_state_written is True
    assert result.tracked_submissions == 2
    state = json.loads((tmp_path / "sync_state.json").read_text())
    # Rewritten from scratch: the stale id is gone, not merged forward.
    assert set(state["submission_modified"]) == {"1", "2"}


def test_run_fetch_files_pulls_and_counts_submission_files(
    tmp_path, fake_client, monkeypatch
):
    from ojs.api import client as client_mod

    monkeypatch.setattr(
        client_mod,
        "fetch_all_submission_files",
        lambda base, key, submissions, **k: [
            {"id": 900 + s["id"], "_submission_id": s["id"]} for s in submissions
        ],
    )

    result = api_run.run_fetch(
        base_url="http://base",
        api_key="key",
        out_dir=tmp_path,
        stats=False,
        files=True,
    )

    assert result.submission_files == api_run.DatasetCount(2, 2)
    stored = json.loads((tmp_path / "submission_files.json").read_text())
    assert sorted(f["id"] for f in stored) == [901, 902]


def test_run_fetch_rejects_an_unknown_stats_interval(tmp_path):
    # The CLI's enum catches this on its side; a direct caller gets the same
    # typed error instead of the API rejecting the value mid-fetch.
    with pytest.raises(OptionError) as exc:
        api_run.run_fetch(
            base_url="http://base",
            api_key="key",
            out_dir=tmp_path,
            stats_interval="days",
        )
    assert "day" in str(exc.value) and "month" in str(exc.value)
    # Rejected before any fetch, so nothing was written.
    assert not (tmp_path / "submissions.json").exists()


def test_run_fetch_full_pull_counts_and_no_sync_state(tmp_path, fake_client):
    result = api_run.run_fetch(
        base_url="http://base", api_key="key", out_dir=tmp_path, stats=False
    )

    assert result.out_dir == tmp_path
    assert result.incremental is False
    # A full pull overwrites, so fetched == total for every dataset.
    assert result.submissions == api_run.DatasetCount(2, 2)
    assert result.publications == api_run.DatasetCount(2, 2)
    assert result.users == api_run.DatasetCount(1, 1)
    assert result.stats_ok is False
    # Stats were off, and the optional datasets were never pulled.
    assert result.publication_stats is None
    assert result.submission_files is None
    # The default full pull writes no sync state.
    assert result.sync_state_written is False
    assert not (tmp_path / "sync_state.json").exists()


def test_run_fetch_incremental_merges_and_writes_state(tmp_path, fake_client):
    # First run: no watermark yet, so it falls back to a full baseline.
    baseline = api_run.run_fetch(
        base_url="http://base",
        api_key="key",
        out_dir=tmp_path,
        stats=False,
        incremental=True,
    )
    assert baseline.incremental is False  # no watermark -> baseline pull
    assert baseline.sync_state_written is True
    assert baseline.tracked_submissions == 2

    # Upstream: submission 2 edited, submission 3 added.
    fake_client[2]["dateLastActivity"] = "2024-07-01 00:00:00"
    fake_client[3] = {
        "id": 3,
        "dateLastActivity": "2024-08-01 00:00:00",
        "publications": [{"id": 33}],
    }

    result = api_run.run_fetch(
        base_url="http://base",
        api_key="key",
        out_dir=tmp_path,
        stats=False,
        incremental=True,
    )

    assert result.incremental is True
    # Only the two changed submissions were fetched; all three are on disk.
    assert result.submissions == api_run.DatasetCount(2, 3)
    assert result.tracked_submissions == 3
    merged = json.loads((tmp_path / "submissions.json").read_text())
    assert sorted(s["id"] for s in merged) == [1, 2, 3]
    state = json.loads((tmp_path / "sync_state.json").read_text())
    assert set(state["submission_modified"]) == {"1", "2", "3"}


def test_run_fetch_missing_credentials_raises_config_error(tmp_path, monkeypatch):
    monkeypatch.delenv("OJS_BASE_URL", raising=False)
    monkeypatch.delenv("OJS_API_KEY", raising=False)

    with pytest.raises(ConfigError) as exc:
        api_run.run_fetch(out_dir=tmp_path)
    assert "OJS_BASE_URL" in str(exc.value)

    # A base_url alone is still incomplete.
    with pytest.raises(ConfigError):
        api_run.run_fetch(base_url="http://base", out_dir=tmp_path)


def test_run_fetch_reads_credentials_from_the_environment(
    tmp_path, monkeypatch, fake_client
):
    monkeypatch.setenv("OJS_BASE_URL", "http://base")
    monkeypatch.setenv("OJS_API_KEY", "key")
    result = api_run.run_fetch(out_dir=tmp_path, stats=False)
    assert result.submissions.total == 2


def test_run_fetch_rejects_full_with_incremental(tmp_path):
    with pytest.raises(OptionError) as exc:
        api_run.run_fetch(
            base_url="http://base",
            api_key="key",
            out_dir=tmp_path,
            full=True,
            incremental=True,
        )
    assert "--full" in str(exc.value)

    # `since` implies incremental, so it conflicts with --full too.
    with pytest.raises(OptionError):
        api_run.run_fetch(
            base_url="http://base",
            api_key="key",
            out_dir=tmp_path,
            full=True,
            since="2024-01-01",
        )


def test_run_fetch_rejects_malformed_dates(tmp_path):
    # Every date filter is validated up front, and the error names the flag the
    # CLI exposes so the message reads the same from either side.
    with pytest.raises(OptionError, match="--since"):
        api_run.run_fetch(
            base_url="http://base", api_key="key", out_dir=tmp_path, since="nope"
        )
    with pytest.raises(OptionError, match="--stats-since"):
        api_run.run_fetch(
            base_url="http://base", api_key="key", out_dir=tmp_path, stats_since="nope"
        )
    with pytest.raises(OptionError, match="--stats-until"):
        api_run.run_fetch(
            base_url="http://base",
            api_key="key",
            out_dir=tmp_path,
            stats_until="2024-13-01",
        )
    # Validation happens before any fetch, so nothing was written.
    assert not (tmp_path / "submissions.json").exists()


# --- api run_download ---------------------------------------------------------


def test_run_download_missing_submissions_dump_raises(tmp_path):
    with pytest.raises(MissingDataError) as exc:
        api_run.run_download(
            base_url="http://base", api_key="key", api_dir=tmp_path, fetch=False
        )
    assert "submissions.json" in str(exc.value)


def test_run_download_rejects_unknown_file_type(tmp_path):
    with pytest.raises(OptionError) as exc:
        api_run.run_download(
            base_url="http://base",
            api_key="key",
            api_dir=tmp_path,
            file_type="nonsense",
        )
    # The message lists what would have worked.
    assert "galleys" in str(exc.value)


def test_run_download_selects_and_records(tmp_path, monkeypatch):
    from ojs.api import files as files_mod

    class _Resp:
        content = b"PDFDATA"
        status_code = 200
        headers = {"content-type": "application/pdf"}

        def raise_for_status(self):
            pass

        def json(self):  # pragma: no cover - the downloader only reads bytes
            return None

    class _Client:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, params=None):
            return _Resp()

    monkeypatch.setattr(files_mod, "_http_client", _Client)

    api_dir = tmp_path / "api"
    api_dir.mkdir()
    (api_dir / "submission_files.json").write_text(
        json.dumps(
            [
                {
                    "_submission_id": 5,
                    "id": 100,
                    "fileId": 900,
                    "fileStage": 11,
                    "name": "final.pdf",
                    "url": "http://base/files/900",
                    "revisions": [],
                }
            ]
        )
    )

    result = api_run.run_download(
        base_url="http://base",
        api_key="key",
        api_dir=api_dir,
        dest_dir=tmp_path / "files",
        submission_ids=[5],
        fetch=False,
    )

    assert result.files_dir == tmp_path / "files"
    assert result.selected == 1
    assert [r["file_id"] for r in result.downloaded] == [900]
    assert result.failed == []
    assert (tmp_path / "files" / "5/production_ready/900_final.pdf").exists()


def _stub_file_downloads(monkeypatch) -> None:
    """Serve every artifact request the same bytes, so no network is touched."""
    from ojs.api import files as files_mod

    class _Resp:
        content = b"PDFDATA"
        status_code = 200
        headers = {"content-type": "application/pdf"}

        def raise_for_status(self):
            pass

    class _Client:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, params=None):
            return _Resp()

    monkeypatch.setattr(files_mod, "_http_client", _Client)


def _write_one_file_record(api_dir: Path) -> None:
    api_dir.mkdir(parents=True, exist_ok=True)
    (api_dir / "submission_files.json").write_text(
        json.dumps(
            [
                {
                    "_submission_id": 5,
                    "id": 100,
                    "fileId": 900,
                    "fileStage": 11,
                    "name": "final.pdf",
                    "url": "http://base/files/900",
                    "revisions": [],
                }
            ]
        )
    )


def test_run_download_api_dir_override_reaches_the_artifacts(
    clean_path_env, tmp_path, monkeypatch
):
    # Overriding the dump directory carries the artifacts with it: reading the
    # JSON from the override but landing the files under the default was the
    # same non-chaining bug as the website tables.
    _stub_file_downloads(monkeypatch)
    api_dir = tmp_path / "api"
    _write_one_file_record(api_dir)

    result = api_run.run_download(
        base_url="http://base",
        api_key="key",
        api_dir=api_dir,
        submission_ids=[5],
        fetch=False,
    )

    assert result.files_dir == api_dir / "files"
    assert (api_dir / "files" / "5/production_ready/900_final.pdf").exists()


def test_run_download_api_dir_override_outranks_the_files_env_var(
    clean_path_env, tmp_path, monkeypatch
):
    monkeypatch.setenv("OJS_FILES_DIR", str(tmp_path / "from-env"))
    _stub_file_downloads(monkeypatch)
    api_dir = tmp_path / "api"
    _write_one_file_record(api_dir)

    result = api_run.run_download(
        base_url="http://base",
        api_key="key",
        api_dir=api_dir,
        submission_ids=[5],
        fetch=False,
    )

    assert result.files_dir == api_dir / "files"
    assert not (tmp_path / "from-env").exists()


def test_run_download_files_env_var_applies_without_an_override(
    clean_path_env, tmp_path, monkeypatch
):
    # With no directory argument the env var still decides, as it does for the CLI.
    _stub_file_downloads(monkeypatch)
    api_dir = tmp_path / "api"
    _write_one_file_record(api_dir)
    monkeypatch.setenv("OJS_API_DIR", str(api_dir))
    monkeypatch.setenv("OJS_FILES_DIR", str(tmp_path / "from-env"))

    result = api_run.run_download(
        base_url="http://base",
        api_key="key",
        submission_ids=[5],
        fetch=False,
    )

    assert result.files_dir == tmp_path / "from-env"


def test_run_download_records_inaccessible_files(tmp_path, monkeypatch):
    """A 403 file lands in DownloadResult.failed and in skipped.json."""
    import httpx

    from ojs.api import files as files_mod

    class _Resp:
        content = b"PDFDATA"
        status_code = 200
        headers = {"content-type": "application/pdf"}

        def raise_for_status(self):
            pass

    class _Forbidden:
        def raise_for_status(self):
            request = httpx.Request("GET", "http://base/files/901")
            raise httpx.HTTPStatusError(
                "forbidden",
                request=request,
                response=httpx.Response(403, request=request),
            )

    class _Client:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, params=None):
            # The API refuses one of the two files; the run must carry on.
            return _Forbidden() if url.endswith("901") else _Resp()

    monkeypatch.setattr(files_mod, "_http_client", _Client)

    api_dir = tmp_path / "api"
    api_dir.mkdir()
    (api_dir / "submission_files.json").write_text(
        json.dumps(
            [
                {
                    "_submission_id": 5,
                    "id": 100,
                    "fileId": 900,
                    "fileStage": 11,
                    "name": "ok.pdf",
                    "url": "http://base/files/900",
                    "revisions": [],
                },
                {
                    "_submission_id": 5,
                    "id": 101,
                    "fileId": 901,
                    "fileStage": 11,
                    "name": "denied.pdf",
                    "url": "http://base/files/901",
                    "revisions": [],
                },
            ]
        )
    )

    result = api_run.run_download(
        base_url="http://base",
        api_key="key",
        api_dir=api_dir,
        dest_dir=tmp_path / "files",
        submission_ids=[5],
        fetch=False,
    )

    assert result.selected == 2
    assert [r["file_id"] for r in result.downloaded] == [900]
    assert [r["file_id"] for r in result.failed] == [901]
    assert result.failed[0]["status"] == 403
    # The skip history is persisted, so it survives the run instead of
    # scrolling past in the log.
    skipped = json.loads((tmp_path / "files" / "skipped.json").read_text())
    assert [r["file_id"] for r in skipped] == [901]


def test_run_download_retries_stubs_from_earlier_runs_and_warns(
    tmp_path, monkeypatch, caplog
):
    """A stub an earlier run saved is dropped and retried; a refusal is warned."""
    from ojs.api import files as files_mod

    class _Refusal:
        content = b'{"status":false,"content":"Access denied."}'
        status_code = 200
        headers = {"content-type": "application/json"}

        def raise_for_status(self):
            pass

    class _Client:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, params=None):
            return _Refusal()

    monkeypatch.setattr(files_mod, "_http_client", _Client)

    api_dir = tmp_path / "api"
    _write_one_file_record(api_dir)
    files_dir = tmp_path / "files"
    stub = files_dir / "5/production_ready/900_final.pdf"
    stub.parent.mkdir(parents=True)
    stub.write_bytes(_Refusal.content)
    (files_dir / "manifest.json").write_text(
        json.dumps([{"file_id": 900, "path": "5/production_ready/900_final.pdf"}])
    )

    with caplog.at_level("INFO", logger="ojs"):
        result = api_run.run_download(
            base_url="http://base",
            api_key="key",
            api_dir=api_dir,
            dest_dir=files_dir,
            submission_ids=[5],
            fetch=False,
        )

    # The stub was dropped, so the file was asked for again, and refused.
    assert result.downloaded == []
    assert [(r["file_id"], r["status"]) for r in result.failed] == [(900, 200)]
    assert json.loads((files_dir / "manifest.json").read_text()) == []
    assert not stub.exists()
    skipped = json.loads((files_dir / "skipped.json").read_text())
    assert [r["file_id"] for r in skipped] == [900]
    assert "WARNING: removed 1 files from earlier runs" in caplog.text
    assert "WARNING: 1 files were not downloaded" in caplog.text
    assert "OJS refused the API token" in caplog.text


# --- website run --------------------------------------------------------------


def _write_reviews_csv(path: Path) -> None:
    import polars as pl

    pl.DataFrame(
        [
            {
                "Submission ID": 1,
                "Round": 1,
                "Reviewer": "rev1",
                "Declined": "No",
                "Recommendation": "Accept",
                "Comments On Submission": "<p>Good</p>",
            }
        ]
    ).write_csv(path)


def test_website_run_norm_picks_the_newest_export(tmp_path):
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    _write_reviews_csv(downloads / "reviews-20240101.csv")
    _write_reviews_csv(downloads / "reviews-20240601.csv")

    result = web_run.run_norm(
        "reviews", downloads_dir=downloads, out_dir=tmp_path / "out"
    )

    # Date-stamped names sort lexicographically, so newest-first is a reverse sort.
    assert result.input_file.name == "reviews-20240601.csv"
    assert result.tables == ["reviews"]
    assert result.rows == {"reviews": 1}
    assert (tmp_path / "out" / "reviews.csv").exists()


def _write_articles_csv(path: Path) -> None:
    import polars as pl

    pl.DataFrame(
        [
            {
                "Submission ID": 1,
                "Title": "On Computing",
                "Abstract": "<p>An abstract</p>",
                "Status": "Published",
                "Date submitted": "2024-01-01 09:00:00",
                "Given Name (Author 1)": "Ada",
                "Family Name (Author 1)": "Lovelace",
                "Given Name (Editor 1)": "Charles",
                "Family Name (Editor 1)": "Babbage",
                "Editor Decision 1  (Editor 1)": "Accept",
                "Date decided 1  (Editor 1)": "2024-02-15 12:00:00",
            }
        ]
    ).write_csv(path)


# (report, CSV writer, the report's own output env var, one table it writes)
WEBSITE_REPORT_CASES = [
    ("reviews", _write_reviews_csv, "OJS_REVIEWS_DIR", "reviews.csv"),
    ("articles", _write_articles_csv, "OJS_ARTICLES_DIR", "submissions.csv"),
]


@pytest.mark.parametrize(
    ("report", "write_csv", "env_var", "table"), WEBSITE_REPORT_CASES
)
def test_website_run_norm_downloads_override_reaches_the_tables(
    clean_path_env, tmp_path, report, write_csv, env_var, table
):
    # Overriding the downloads directory redirects both ends of the pipeline:
    # the export is read from there and the tables are written under it. Before
    # the derived helpers took a parent argument, the tables silently went to
    # the default (or env-var) location instead.
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    write_csv(downloads / f"{report}-20240601.csv")

    result = web_run.run_norm(report, downloads_dir=downloads)

    assert result.out_dir == downloads / report
    assert (downloads / report / table).exists()


@pytest.mark.parametrize(
    ("report", "write_csv", "env_var", "table"), WEBSITE_REPORT_CASES
)
def test_website_run_norm_downloads_override_outranks_the_table_env_var(
    clean_path_env, monkeypatch, tmp_path, report, write_csv, env_var, table
):
    # The caller's argument beats the ambient environment, so a stray env var in
    # the caller's .env cannot silently divert the tables.
    monkeypatch.setenv(env_var, str(tmp_path / "from-env"))
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    write_csv(downloads / f"{report}-20240601.csv")

    result = web_run.run_norm(report, downloads_dir=downloads)

    assert result.out_dir == downloads / report
    assert not (tmp_path / "from-env").exists()


def test_website_run_norm_table_env_var_applies_without_an_override(
    clean_path_env, monkeypatch, tmp_path
):
    # The other half of the rule: with no directory argument, the env var still
    # decides -- which is every CLI invocation.
    monkeypatch.setenv("OJS_DOWNLOADS_DIR", str(tmp_path / "downloads"))
    monkeypatch.setenv("OJS_REVIEWS_DIR", str(tmp_path / "from-env"))
    (tmp_path / "downloads").mkdir()
    _write_reviews_csv(tmp_path / "downloads" / "reviews-20240601.csv")

    result = web_run.run_norm("reviews")

    assert result.out_dir == tmp_path / "from-env"


def test_website_run_norm_accepts_an_explicit_input_file(tmp_path):
    source = tmp_path / "anywhere.csv"
    _write_reviews_csv(source)
    result = web_run.run_norm("reviews", input_file=source, out_dir=tmp_path / "out")
    assert result.input_file == source


def test_website_run_norm_no_matching_export_raises(tmp_path):
    with pytest.raises(MissingDataError) as exc:
        web_run.run_norm("reviews", downloads_dir=tmp_path, out_dir=tmp_path / "out")
    assert "reviews-*.csv" in str(exc.value)


def test_website_run_rejects_unknown_report(tmp_path):
    with pytest.raises(OptionError) as exc:
        web_run.run_norm("editors", downloads_dir=tmp_path)
    assert "articles" in str(exc.value) and "reviews" in str(exc.value)


def test_website_run_report_fetch_names_every_missing_setting(tmp_path, monkeypatch):
    monkeypatch.delenv("OJS_BASE_URL", raising=False)
    monkeypatch.delenv("OJS_USERNAME", raising=False)
    monkeypatch.delenv("OJS_PASSWORD", raising=False)
    monkeypatch.delenv("OJS_ARTICLES_REPORT_URL", raising=False)

    with pytest.raises(ConfigError) as exc:
        web_run.run_report_fetch("articles", downloads_dir=tmp_path)
    message = str(exc.value)
    for var in (
        "OJS_BASE_URL",
        "OJS_USERNAME",
        "OJS_PASSWORD",
        "OJS_ARTICLES_REPORT_URL",
    ):
        assert var in message


def test_website_run_report_fetch_writes_dated_csv(tmp_path, monkeypatch):
    from datetime import date

    from ojs.website import reports

    written: dict[str, object] = {}

    def fake_download(*, base_url, username, password, report_url, dest):
        written.update(report_url=report_url, dest=dest)
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_text("Submission ID\n1\n")

    monkeypatch.setattr(reports, "download_report", fake_download)

    dest = web_run.run_report_fetch(
        "articles",
        base_url="https://host/index.php/j",
        username="editor",
        password="pw",
        report_url="report/articles",
        downloads_dir=tmp_path,
    )

    # Named for the report and stamped with today's date, in the directory
    # `run_norm` globs -- so the fetch -> norm handoff needs no manual step.
    assert dest == tmp_path / f"articles-{date.today():%Y%m%d}.csv"
    assert dest.read_text() == "Submission ID\n1\n"
    # A relative report URL is resolved against the base URL.
    assert written["report_url"] == "https://host/index.php/j/report/articles"


# --- Review-fix regressions ---------------------------------------------------


@pytest.mark.parametrize(("resolve", "env_var", "default"), PATH_CASES)
def test_path_empty_env_var_falls_back_to_default(
    clean_path_env, monkeypatch, resolve, env_var, default
):
    # A blank `OJS_API_DIR=` line loads as "", which must not mean the CWD.
    monkeypatch.setenv(env_var, "")
    assert resolve() == Path(default)


def test_require_credentials_strips_a_trailing_slash(monkeypatch):
    monkeypatch.setenv("OJS_BASE_URL", "https://example.org/index.php/j/")
    monkeypatch.setenv("OJS_API_KEY", "key")
    assert api_run._require_credentials(None, None) == (
        "https://example.org/index.php/j",
        "key",
    )
    assert api_run._require_credentials("http://base//", "k")[0] == "http://base"


@pytest.mark.parametrize("value", ["20260101", "2026-W01-1", "2026-1-01"])
def test_run_fetch_rejects_non_canonical_dates(tmp_path, value):
    # fromisoformat accepts these, but a compact `since` compares lexically below
    # every `Y-m-d H:i:s` timestamp and would silently fetch nothing.
    with pytest.raises(OptionError, match="--since"):
        api_run.run_fetch(
            base_url="http://base", api_key="key", out_dir=tmp_path, since=value
        )


def test_run_fetch_incremental_files_backfills_never_fetched_submissions(
    tmp_path, fake_client, monkeypatch
):
    from ojs.api import client as client_mod

    fetched_for: list[list[int]] = []

    def fake_files(base, key, submissions, *, known=None, **k):
        known = known or {}
        todo = [
            s
            for s in submissions
            if known.get(s["id"]) is None or known[s["id"]] != s.get("dateLastActivity")
        ]
        fetched_for.append([s["id"] for s in todo])
        return [{"id": 900 + s["id"], "_submission_id": s["id"]} for s in todo]

    monkeypatch.setattr(client_mod, "fetch_all_submission_files", fake_files)
    common = dict(base_url="http://base", api_key="key", out_dir=tmp_path, stats=False)

    # Baseline without files, then an incremental run that turns files on:
    # every submission must get file metadata, not just the recently changed.
    api_run.run_fetch(**common, incremental=True)
    api_run.run_fetch(**common, incremental=True, files=True)
    assert fetched_for[-1] == [1, 2]
    stored = json.loads((tmp_path / "submission_files.json").read_text())
    assert sorted(f["id"] for f in stored) == [901, 902]

    # Nothing changed since the last files fetch -> nothing refetched.
    api_run.run_fetch(**common, incremental=True, files=True)
    assert fetched_for[-1] == []
    state = json.loads((tmp_path / "sync_state.json").read_text())
    assert set(state["files_modified"]) == {"1", "2"}


STATS_FILES = ("publication_stats", "views_timeline", "views_timeline_totals")


def _break_stats(monkeypatch, error, *, at="fetch_view_timelines"):
    """Make one statistics request raise ``error``, as after its retries."""
    from ojs.api import client as client_mod

    def broken(*a, **k):
        raise error

    monkeypatch.setattr(client_mod, at, broken)


def _stats_bytes(folder):
    return {
        name: (folder / f"{name}.json").read_bytes()
        for name in STATS_FILES
        if (folder / f"{name}.json").exists()
    }


def _fetch(tmp_path, **kwargs):
    return api_run.run_fetch(
        base_url="http://base",
        api_key="key",
        out_dir=tmp_path,
        stats=True,
        incremental=True,
        **kwargs,
    )


def _state(tmp_path):
    return json.loads((tmp_path / "sync_state.json").read_text())


@pytest.mark.parametrize(
    "error",
    [
        HttpError("gateway", status_code=504, reason="Gateway Time-out"),
        HttpError("Request failed: timed out"),
    ],
    ids=["server-error", "timeout"],
)
def test_run_fetch_stats_failure_keeps_the_editorial_fetch(
    tmp_path, fake_client, fake_stats, monkeypatch, error
):
    _fetch(tmp_path)
    before = _state(tmp_path)
    stats_before = _stats_bytes(tmp_path)
    assert set(stats_before) == set(STATS_FILES)

    # The server gains a submission, then the statistics fail on the next run.
    fake_client[3] = {
        "id": 3,
        "dateLastActivity": "2030-01-01 00:00:00",
        "publications": [{"id": 33}],
    }
    _break_stats(monkeypatch, error)
    result = _fetch(tmp_path)

    assert result.stats_ok is False
    assert result.stats_error is error
    assert result.publication_stats is None
    # The editorial dumps were written and the editorial mark moved.
    ids = {s["id"] for s in json.loads((tmp_path / "submissions.json").read_text())}
    assert ids == {1, 2, 3}
    after = _state(tmp_path)
    assert after["last_sync"] > before["last_sync"]
    assert "3" in after["submission_modified"]
    # The statistics mark and files are as the last good run left them.
    assert after["stats_last_sync"] == before["stats_last_sync"]
    assert _stats_bytes(tmp_path) == stats_before


def test_run_fetch_after_a_stats_failure_pulls_the_missed_window(
    tmp_path, fake_client, fake_stats, monkeypatch
):
    from ojs.api import client as client_mod
    from ojs.api.sync import stats_window_start

    _fetch(tmp_path)
    good = _state(tmp_path)
    _break_stats(monkeypatch, HttpError("gateway", status_code=502, reason="Bad"))
    _fetch(tmp_path)

    seen: dict[str, Any] = {}

    def timelines(*a, interval="day", **k):
        seen.update(k)
        return []

    monkeypatch.setattr(client_mod, "fetch_view_timelines", timelines)
    result = _fetch(tmp_path)

    assert result.stats_ok is True
    assert result.stats_error is None
    assert seen["date_start"] == stats_window_start(
        {"stats_last_sync": good["stats_last_sync"]}
    )
    assert _state(tmp_path)["stats_last_sync"] > good["stats_last_sync"]


def test_run_fetch_stats_failure_on_a_first_run_writes_the_state(
    tmp_path, fake_client, monkeypatch, caplog
):
    error = HttpError("gateway", status_code=504, reason="Gateway Time-out")
    _break_stats(monkeypatch, error, at="fetch_publication_stats")
    with caplog.at_level("DEBUG", logger="ojs"):
        result = _fetch(tmp_path)

    assert result.stats_error is error
    assert result.sync_state_written is True
    state = _state(tmp_path)
    assert state["last_sync"]
    assert not state.get("stats_last_sync")
    assert _stats_bytes(tmp_path) == {}
    assert "HTTP 504 Gateway Time-out" in caplog.text


def test_run_fetch_stats_forbidden_is_skipped(tmp_path, fake_client, monkeypatch):
    from ojs.api import client as client_mod
    from ojs.errors import HttpError

    def forbidden(*a, **k):
        raise HttpError("forbidden", status_code=404, reason="Not Found")

    monkeypatch.setattr(client_mod, "fetch_publication_stats", forbidden)
    result = api_run.run_fetch(
        base_url="http://base", api_key="key", out_dir=tmp_path, stats=True
    )
    assert result.stats_ok is False
    assert result.publication_stats is None
    assert not (tmp_path / "publication_stats.json").exists()
    # The refusal is on the result, told from a failure by its status.
    assert result.stats_error is not None
    assert result.stats_error.status_code == 404


def _stats(tmp_path, **kwargs):
    return api_run.run_stats(
        base_url="http://base", api_key="key", out_dir=tmp_path, **kwargs
    )


def _record_timeline_calls(monkeypatch):
    """Record the keyword arguments of each timeline request."""
    from ojs.api import client as client_mod

    calls: dict[str, dict[str, Any]] = {}

    def timelines(*a, interval="day", **k):
        calls["timelines"] = k
        return [
            {"_submission_id": 11, "interval": interval, "date": "2024-01-03"},
        ]

    def totals(*a, interval="day", **k):
        calls["totals"] = k
        return [{"interval": interval, "date": "2024-01-03"}]

    monkeypatch.setattr(client_mod, "fetch_view_timelines", timelines)
    monkeypatch.setattr(client_mod, "fetch_view_timeline_totals", totals)
    return calls


def test_run_stats_writes_the_files_and_moves_only_the_stats_mark(
    tmp_path, fake_client, fake_stats, monkeypatch
):
    from ojs.api import client as client_mod
    from ojs.api.sync import stats_window_start

    _fetch(tmp_path)
    before = _state(tmp_path)
    submissions = (tmp_path / "submissions.json").read_bytes()

    def editorial(*a, **k):
        raise AssertionError("run_stats fetched editorial data")

    for name in ("fetch_submissions", "fetch_submissions_extended", "fetch_users"):
        monkeypatch.setattr(client_mod, name, editorial)
    calls = _record_timeline_calls(monkeypatch)
    result = _stats(tmp_path)

    window = stats_window_start(before)
    assert result.window_start == window
    assert result.out_dir == tmp_path
    assert calls["timelines"]["date_start"] == window
    assert calls["timelines"]["date_end"] is None
    # A windowed pull merges into both timelines, as a fetch does, and
    # overwrites the cumulative publication stats.
    assert result.publication_stats == api_run.DatasetCount(1, 1)
    assert result.views_timeline == api_run.DatasetCount(1, 3)
    assert result.views_timeline_totals == api_run.DatasetCount(1, 2)
    assert len(json.loads((tmp_path / "views_timeline.json").read_text())) == 3
    after = _state(tmp_path)
    assert after["stats_last_sync"] > before["stats_last_sync"]
    assert {k: v for k, v in after.items() if k != "stats_last_sync"} == {
        k: v for k, v in before.items() if k != "stats_last_sync"
    }
    assert (tmp_path / "submissions.json").read_bytes() == submissions


def test_run_stats_since_and_full_choose_the_window(
    tmp_path, fake_client, fake_stats, monkeypatch
):
    _fetch(tmp_path)
    calls = _record_timeline_calls(monkeypatch)

    result = _stats(tmp_path, since="2023-12-25", interval="month")
    assert result.window_start == "2023-12-25"
    assert calls["timelines"]["date_start"] == "2023-12-25"
    assert len(json.loads((tmp_path / "views_timeline.json").read_text())) == 3

    result = _stats(tmp_path, full=True)
    assert result.window_start is None
    assert calls["timelines"]["date_start"] is None
    # A pull from the beginning overwrites the timeline.
    assert result.views_timeline == api_run.DatasetCount(1, 1)
    assert len(json.loads((tmp_path / "views_timeline.json").read_text())) == 1


def test_run_stats_without_a_sync_state_pulls_everything_and_writes_none(
    tmp_path, fake_stats
):
    result = _stats(tmp_path)
    assert result.window_start is None
    assert set(_stats_bytes(tmp_path)) == set(STATS_FILES)
    assert not (tmp_path / "sync_state.json").exists()


@pytest.mark.parametrize("status", [404, 504, None])
def test_run_stats_failure_raises_and_writes_nothing(
    tmp_path, fake_client, fake_stats, monkeypatch, status
):
    _fetch(tmp_path)
    before = (tmp_path / "sync_state.json").read_bytes()
    stats_before = _stats_bytes(tmp_path)

    error = HttpError("no", status_code=status, reason="No")
    _break_stats(monkeypatch, error, at="fetch_view_timeline_totals")
    with pytest.raises(HttpError) as raised:
        _stats(tmp_path)

    assert raised.value is error
    assert (tmp_path / "sync_state.json").read_bytes() == before
    assert _stats_bytes(tmp_path) == stats_before


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"full": True, "since": "2024-01-01"}, "--full cannot be combined"),
        ({"since": "01/02/2024"}, "--since"),
        ({"until": "soon"}, "--until"),
        ({"interval": "week"}, "unknown stats interval"),
    ],
)
def test_run_stats_rejects_bad_options(tmp_path, fake_stats, kwargs, match):
    with pytest.raises(OptionError, match=match):
        _stats(tmp_path, **kwargs)
    assert _stats_bytes(tmp_path) == {}


def test_run_stats_requires_credentials(tmp_path, monkeypatch):
    monkeypatch.delenv("OJS_BASE_URL", raising=False)
    monkeypatch.delenv("OJS_API_KEY", raising=False)
    with pytest.raises(ConfigError):
        api_run.run_stats(out_dir=tmp_path)


def test_run_download_explicit_ids_without_a_files_dump_raises(tmp_path):
    with pytest.raises(MissingDataError, match="submission_files.json"):
        api_run.run_download(
            base_url="http://base",
            api_key="key",
            api_dir=tmp_path,
            submission_ids=[5],
            fetch=False,
        )


def test_run_download_partial_stored_ids_warn_with_the_prefix(
    tmp_path, monkeypatch, caplog
):
    _stub_file_downloads(monkeypatch)
    _write_one_file_record(tmp_path)
    caplog.set_level(logging.WARNING, logger="ojs")
    api_run.run_download(
        base_url="http://base",
        api_key="key",
        api_dir=tmp_path,
        submission_ids=[5, 999],
        fetch=False,
    )
    assert "WARNING: no stored file metadata for submission id(s) [999]" in caplog.text


def test_website_run_norm_missing_explicit_input_file_raises(tmp_path):
    missing = tmp_path / "nope.csv"
    with pytest.raises(MissingDataError, match="nope.csv"):
        web_run.run_norm("reviews", input_file=missing, out_dir=tmp_path / "out")


def test_run_fetch_user_details_limited_to_roles(tmp_path, fake_client, monkeypatch):
    from ojs.api import client as client_mod

    reviewer = {"id": 16, "roleId": 4096}
    author = {"id": 14, "roleId": 65536}
    monkeypatch.setattr(
        client_mod,
        "fetch_users",
        lambda *a, **k: [
            {"id": 1, "groups": [reviewer, author]},
            {"id": 2, "groups": [author]},
            {"id": 3, "groups": None},
            {"id": 4, "groups": [reviewer]},
        ],
    )
    asked: list[list[int]] = []
    monkeypatch.setattr(
        client_mod,
        "fetch_user_details",
        lambda base, key, ids: asked.append(ids) or [{"id": i} for i in ids],
    )

    result = api_run.run_fetch(
        base_url="http://base",
        api_key="key",
        out_dir=tmp_path,
        stats=False,
        user_details=True,
        user_roles=[4096],
    )

    assert asked == [[1, 4]]
    assert result.user_details == api_run.DatasetCount(2, 2)
    dumped = json.loads((tmp_path / "user_details.json").read_text())
    assert [d["id"] for d in dumped] == [1, 4]


def test_run_fetch_user_details_off_by_default(tmp_path, fake_client, monkeypatch):
    from ojs.api import client as client_mod

    def boom(*a, **k):
        raise AssertionError("user details fetched without --user-details")

    monkeypatch.setattr(client_mod, "fetch_user_details", boom)
    result = api_run.run_fetch(
        base_url="http://base", api_key="key", out_dir=tmp_path, stats=False
    )
    assert result.user_details is None
    assert not (tmp_path / "user_details.json").exists()


def test_run_fetch_user_roles_requires_user_details(tmp_path):
    with pytest.raises(OptionError, match="--user-roles requires --user-details"):
        api_run.run_fetch(
            base_url="http://base", api_key="key", out_dir=tmp_path, user_roles=[4096]
        )


def test_api_run_norm_joins_user_details(tmp_path):
    import polars as pl

    api_dir = tmp_path / "api"
    _write_api_dumps(api_dir, optional=False)
    (api_dir / "user_details.json").write_text(
        json.dumps(
            [
                {
                    "id": 100,
                    "country": "CA",
                    "affiliation": {"en_US": "Example University"},
                    "dateRegistered": "2023-05-01 10:00:00",
                    "dateLastLogin": "2026-01-02 03:04:05",
                }
            ]
        )
    )

    result = api_run.run_norm(api_dir=api_dir)

    users = pl.read_csv(result.out_dir / "users.csv")
    row = users.row(0, named=True)
    assert row["country"] == "CA"
    assert row["affiliation"] == "Example University"
    assert row["date_last_login"].startswith("2026-01-02T03:04:05")


def test_run_fetch_user_details_merges_and_keeps_unselected(
    tmp_path, fake_client, monkeypatch
):
    # Regression: a role-limited run used to overwrite user_details.json, so
    # every account outside the roles lost the details fetched before.
    from ojs.api import client as client_mod

    old = "2026-01-01 00:00:00"
    (tmp_path / "user_details.json").write_text(
        json.dumps(
            [
                {"id": 1, "country": "US", "_fetched_at": old},
                {"id": 2, "country": "FR", "_fetched_at": old},
            ]
        )
    )
    monkeypatch.setattr(
        client_mod,
        "fetch_users",
        lambda *a, **k: [
            {"id": 1, "groups": [{"roleId": 4096}]},
            {"id": 2, "groups": [{"roleId": 65536}]},
        ],
    )
    monkeypatch.setattr(
        client_mod,
        "fetch_user_details",
        lambda base, key, ids: [{"id": i, "country": "CA"} for i in ids],
    )

    result = api_run.run_fetch(
        base_url="http://base",
        api_key="key",
        out_dir=tmp_path,
        stats=False,
        user_details=True,
        user_roles=[4096],
    )

    assert result.user_details == api_run.DatasetCount(1, 2)
    by_id = {
        d["id"]: d for d in json.loads((tmp_path / "user_details.json").read_text())
    }
    assert by_id[1]["country"] == "CA"  # refetched
    assert by_id[1]["_fetched_at"] > old
    assert by_id[2] == {"id": 2, "country": "FR", "_fetched_at": old}  # kept


# --- The statistics mark ------------------------------------------------------


def _fail_stats_once(monkeypatch):
    """Make the statistics fail now; ``_stats_work`` restores them."""
    _break_stats(monkeypatch, HttpError("gateway", status_code=504, reason="Bad"))


def _stats_work(monkeypatch):
    """Restore working statistics and record the timeline requests."""
    from ojs.api import client as client_mod

    monkeypatch.setattr(client_mod, "fetch_publication_stats", lambda *a, **k: [])
    return _record_timeline_calls(monkeypatch)


def test_run_stats_after_a_failed_first_fetch_pulls_the_history(
    tmp_path, fake_client, fake_stats, monkeypatch
):
    _fail_stats_once(monkeypatch)
    _fetch(tmp_path)
    state = _state(tmp_path)
    assert state["last_sync"]
    assert state["stats_last_sync"] is None

    calls = _stats_work(monkeypatch)
    result = _stats(tmp_path)

    assert result.window_start is None
    assert calls["timelines"]["date_start"] is None
    assert _state(tmp_path)["stats_last_sync"]


def test_incremental_fetch_after_a_failed_first_fetch_pulls_the_history(
    tmp_path, fake_client, fake_stats, monkeypatch
):
    _fail_stats_once(monkeypatch)
    _fetch(tmp_path)
    assert _state(tmp_path)["stats_last_sync"] is None

    calls = _stats_work(monkeypatch)
    result = _fetch(tmp_path)

    assert result.stats_ok is True
    assert calls["timelines"]["date_start"] is None
    assert _state(tmp_path)["stats_last_sync"]


def test_a_no_stats_first_fetch_leaves_the_history_to_the_next_run(
    tmp_path, fake_client, fake_stats, monkeypatch
):
    api_run.run_fetch(
        base_url="http://base",
        api_key="key",
        out_dir=tmp_path,
        stats=False,
        incremental=True,
    )
    assert _state(tmp_path)["stats_last_sync"] is None

    calls = _stats_work(monkeypatch)
    _fetch(tmp_path)

    assert calls["timelines"]["date_start"] is None


def test_a_refused_first_fetch_leaves_the_history_to_the_next_run(
    tmp_path, fake_client, fake_stats, monkeypatch
):
    _break_stats(monkeypatch, HttpError("no", status_code=403, reason="Forbidden"))
    _fetch(tmp_path)
    assert _state(tmp_path)["stats_last_sync"] is None

    calls = _stats_work(monkeypatch)
    _fetch(tmp_path)

    assert calls["timelines"]["date_start"] is None


def test_a_legacy_state_without_the_stats_mark_still_gets_the_short_window(
    tmp_path, fake_client, fake_stats, monkeypatch
):
    _fetch(tmp_path)
    state = _state(tmp_path)
    del state["stats_last_sync"]  # as written before the key existed
    (tmp_path / "sync_state.json").write_text(json.dumps(state))

    calls = _stats_work(monkeypatch)
    result = _stats(tmp_path)

    assert result.window_start is not None
    assert calls["timelines"]["date_start"] == result.window_start


def test_run_stats_with_until_does_not_move_the_stats_mark(
    tmp_path, fake_client, fake_stats
):
    _fetch(tmp_path)
    before = _state(tmp_path)

    _stats(tmp_path, until="2024-02-01")

    assert _state(tmp_path) == before


def test_run_fetch_with_stats_until_does_not_move_the_stats_mark(
    tmp_path, fake_client, fake_stats
):
    _fetch(tmp_path)
    before = _state(tmp_path)

    result = _fetch(tmp_path, stats_until="2024-02-01")

    assert result.stats_ok is True
    after = _state(tmp_path)
    assert after["last_sync"] > before["last_sync"]
    assert after["stats_last_sync"] == before["stats_last_sync"]


def test_run_stats_leaves_an_unreadable_state_file_alone(
    tmp_path, fake_client, fake_stats, caplog
):
    _fetch(tmp_path)
    path = tmp_path / "sync_state.json"
    truncated = path.read_bytes()[:20]
    path.write_bytes(truncated)

    with caplog.at_level("WARNING", logger="ojs"):
        result = _stats(tmp_path)

    assert path.read_bytes() == truncated
    assert result.publication_stats is not None
    assert set(_stats_bytes(tmp_path)) == set(STATS_FILES)
    assert "sync state" in caplog.text


def test_cli_prints_a_statistics_failure_once(
    tmp_path, fake_client, fake_stats, monkeypatch, capsys
):
    from typer.testing import CliRunner

    from ojs import cli

    monkeypatch.setenv("OJS_BASE_URL", "http://base")
    monkeypatch.setenv("OJS_API_KEY", "key")
    monkeypatch.setenv("OJS_API_DIR", str(tmp_path))
    _fail_stats_once(monkeypatch)

    r = CliRunner().invoke(cli.app, ["api", "fetch", "--incremental"])

    assert r.exit_code == 0, r.output
    seen = r.output + capsys.readouterr().out
    assert seen.lower().count("view statistics were not fetched") == 1
