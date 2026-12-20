"""Tests for pipeline stage resolution."""

from __future__ import annotations

import inspect
import threading
import time
from datetime import UTC, datetime

from rolesail import pipeline
from rolesail.database import delete_jobs_older_than, get_jobs_by_stage, get_stats, init_db
from rolesail.enrichment.detail import SKIP_DETAIL_SITES
from rolesail.pipeline import _PENDING_SQL, _enrich_pending_sql, _resolve_stages


def test_discover_includes_enrich_and_score_when_llm_available(monkeypatch) -> None:
    monkeypatch.setattr("rolesail.config.get_tier", lambda: 2)
    assert _resolve_stages(["discover"]) == ["discover", "enrich", "score"]


def test_discover_stays_alone_without_llm(monkeypatch) -> None:
    monkeypatch.setattr("rolesail.config.get_tier", lambda: 1)
    assert _resolve_stages(["discover"]) == ["discover"]


def test_discover_with_later_stages_keeps_order(monkeypatch) -> None:
    monkeypatch.setattr("rolesail.config.get_tier", lambda: 2)
    assert _resolve_stages(["discover", "tailor"]) == [
        "discover",
        "enrich",
        "score",
        "tailor",
    ]


def test_explicit_score_only_unchanged(monkeypatch) -> None:
    monkeypatch.setattr("rolesail.config.get_tier", lambda: 2)
    assert _resolve_stages(["score"]) == ["score"]


def test_sequential_pipeline_forwards_score_workers(monkeypatch) -> None:
    received: list[int] = []
    monkeypatch.setitem(
        pipeline._STAGE_RUNNERS,
        "score",
        lambda workers: received.append(workers) or {"status": "ok"},
    )

    result = pipeline._run_sequential(["score"], min_score=7, score_workers=4)

    assert received == [4]
    assert result["errors"] == {}


def test_pipeline_defaults_to_streaming() -> None:
    assert inspect.signature(pipeline.run_pipeline).parameters["stream"].default is True


def test_pipeline_defaults_to_three_discovery_enrichment_workers() -> None:
    assert inspect.signature(pipeline.run_pipeline).parameters["workers"].default == 3


def test_delete_jobs_older_than_uses_posted_date_then_discovered_date(tmp_path) -> None:
    connection = init_db(tmp_path / "jobs.db")
    connection.executemany(
        "INSERT INTO jobs (url, posted_at, discovered_at) VALUES (?, ?, ?)",
        [
            ("old-iso", "2026-07-19T11:59:59+00:00", "2026-08-19T12:00:00+00:00"),
            ("old-display", "July 18, 2026", "2026-08-19T12:00:00+00:00"),
            ("old-fallback", None, "2026-07-01T12:00:00+00:00"),
            ("old-applied", "2026-06-01", "2026-06-01T12:00:00+00:00"),
            ("cutoff", "2026-07-20T12:00:00+00:00", "2026-07-20T12:00:00+00:00"),
            ("recent", "2026-08-18", "2026-06-01T12:00:00+00:00"),
        ],
    )
    connection.execute(
        "UPDATE jobs SET applied_at = '2026-08-01T12:00:00+00:00' WHERE url = 'old-applied'"
    )
    connection.commit()

    deleted = delete_jobs_older_than(
        connection,
        days=30,
        now=datetime(2026, 8, 19, 12, 0, tzinfo=UTC),
    )

    assert deleted == 3
    remaining = connection.execute("SELECT url FROM jobs ORDER BY url").fetchall()
    assert [row[0] for row in remaining] == ["cutoff", "old-applied", "recent"]


def test_pipeline_cleans_old_jobs_before_running(monkeypatch) -> None:
    calls: list[tuple[str, int | None]] = []
    monkeypatch.setattr(pipeline, "load_env", lambda: None)
    monkeypatch.setattr(pipeline, "ensure_dirs", lambda: None)
    monkeypatch.setattr(pipeline, "init_db", lambda: None)
    monkeypatch.setattr(
        pipeline,
        "delete_jobs_older_than",
        lambda *, days: calls.append(("cleanup", days)) or 2,
    )
    monkeypatch.setattr(pipeline, "get_stats", lambda: {
        "total": 0,
        "pending_detail": 0,
        "discovery_rejected": 0,
        "with_description": 0,
        "scored": 0,
        "tailored": 0,
        "with_cover_letter": 0,
        "ready_to_apply": 0,
        "applied": 0,
    })
    monkeypatch.setattr(
        pipeline,
        "_run_sequential",
        lambda *args, **kwargs: {
            "stages": [{"stage": "score", "status": "ok", "elapsed": 0.0}],
            "errors": {},
            "elapsed": 0.0,
        },
    )

    pipeline.run_pipeline(["score"], stream=False)

    assert calls == [("cleanup", 7)]


def test_pending_tailoring_excludes_jobs_already_applied_to(tmp_path) -> None:
    connection = init_db(tmp_path / "jobs.db")
    for url, applied_at in (
        ("https://example.com/not-applied", None),
        ("https://example.com/already-applied", "2026-08-02T12:00:00+00:00"),
    ):
        connection.execute(
            "INSERT INTO jobs (url, title, full_description, fit_score, applied_at) "
            "VALUES (?, 'Engineer', 'Complete job description', 8, ?)",
            (url, applied_at),
        )
    connection.commit()

    pending = get_jobs_by_stage(
        connection,
        stage="pending_tailor",
        min_score=7,
    )
    assert [job["url"] for job in pending] == ["https://example.com/not-applied"]
    assert get_stats(connection)["untailored_eligible"] == 1

    pipeline_count = connection.execute(_PENDING_SQL["tailor"], (7,)).fetchone()[0]
    assert pipeline_count == 1


def test_pending_enrich_excludes_skip_detail_sites(tmp_path) -> None:
    connection = init_db(tmp_path / "jobs.db")
    connection.executemany(
        "INSERT INTO jobs (url, title, site, discovery_status) VALUES (?, ?, ?, ?)",
        [
            ("https://example.com/ok", "Engineer", "Greenhouse", "accepted"),
            ("https://glassdoor.com/1", "Skip me", "glassdoor", "accepted"),
            ("https://google.com/1", "Skip me", "google", "accepted"),
            ("https://workopolis.com/1", "Skip me", "Workopolis", "accepted"),
        ],
    )
    connection.commit()

    sql = _enrich_pending_sql()
    assert connection.execute(sql).fetchone()[0] == 1
    for site in SKIP_DETAIL_SITES:
        assert f"site != '{site}'" in sql


def test_streaming_stage_backs_off_on_errors(monkeypatch) -> None:
    calls: list[str] = []
    waits: list[float | None] = []
    update_calls: list[dict] = []

    def failing_runner(**_kwargs):
        calls.append("run")
        return {"status": "error: database is locked"}

    monkeypatch.setitem(pipeline._STAGE_RUNNERS, "score", failing_runner)
    monkeypatch.setattr(pipeline, "_STREAM_PASS_MIN_INTERVAL", 0.01)
    monkeypatch.setattr(pipeline, "_STREAM_POLL_INTERVAL", 0.08)
    monkeypatch.setattr(pipeline, "_count_pending", lambda stage, min_score=7: 1)
    monkeypatch.setattr(
        "rolesail.usage.update_run",
        lambda run_id, **kwargs: update_calls.append({"run_id": run_id, **kwargs}),
    )
    monkeypatch.setattr("rolesail.usage.usage_context", lambda *_a, **_k: _NullContext())

    stop = threading.Event()
    original_wait = stop.wait

    def tracking_wait(timeout=None):
        waits.append(timeout)
        if len(calls) >= 4:
            stop.set()
            return True
        return original_wait(timeout=timeout)

    stop.wait = tracking_wait  # type: ignore[method-assign]

    tracker = pipeline._StageTracker()
    tracker.mark_done("enrich")

    started = time.monotonic()
    pipeline._run_stage_streaming(
        "score",
        tracker,
        stop,
        run_id="run-1",
    )
    elapsed = time.monotonic() - started

    assert 4 <= len(calls) <= 8
    assert elapsed >= 0.01 + 0.02 + 0.04  # exponential backoff on errors
    assert waits[0] == 0.01
    assert waits[1] == 0.02
    assert waits[2] == 0.04
    assert update_calls == [{"run_id": "run-1", "current_stage": "score"}]


def test_streaming_stage_sleeps_after_successful_pass(monkeypatch) -> None:
    calls = {"n": 0}
    waits: list[float | None] = []

    def ok_runner(**_kwargs):
        calls["n"] += 1
        return {"status": "ok"}

    monkeypatch.setitem(pipeline._STAGE_RUNNERS, "score", ok_runner)
    monkeypatch.setattr(pipeline, "_STREAM_PASS_MIN_INTERVAL", 0.05)
    monkeypatch.setattr(pipeline, "_STREAM_POLL_INTERVAL", 10)
    monkeypatch.setattr(pipeline, "_count_pending", lambda stage, min_score=7: 1)
    monkeypatch.setattr("rolesail.usage.usage_context", lambda *_a, **_k: _NullContext())

    stop = threading.Event()
    original_wait = stop.wait

    def tracking_wait(timeout=None):
        waits.append(timeout)
        if calls["n"] >= 2:
            stop.set()
            return True
        return original_wait(timeout=timeout)

    stop.wait = tracking_wait  # type: ignore[method-assign]

    tracker = pipeline._StageTracker()
    tracker.mark_done("enrich")
    pipeline._run_stage_streaming("score", tracker, stop)

    assert calls["n"] >= 2
    assert waits[0] == 0.05


class _NullContext:
    def __enter__(self):
        return None

    def __exit__(self, *_exc):
        return False
