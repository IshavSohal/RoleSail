"""Tests for enrichment URL resolution under concurrent-friendly commits."""

from __future__ import annotations

from rolesail.database import init_db
from rolesail.enrichment import urls


class _CommitTrackingConnection:
    """Delegates to a real SQLite connection while counting commits."""

    def __init__(self, conn):
        self._conn = conn
        self.commits = 0

    def execute(self, *args, **kwargs):
        return self._conn.execute(*args, **kwargs)

    def commit(self):
        self.commits += 1
        self._conn.commit()


def test_resolve_all_urls_only_updates_relative_urls(tmp_path, monkeypatch) -> None:
    connection = init_db(tmp_path / "jobs.db")
    connection.executemany(
        "INSERT INTO jobs (url, site, application_url) VALUES (?, ?, ?)",
        [
            ("https://example.com/absolute", "Other", None),
            ("/jobs/123", "Job Bank Canada", "/apply/123"),
            ("relative-only", "Unknown Site", None),
        ],
    )
    connection.commit()

    tracker = _CommitTrackingConnection(connection)
    monkeypatch.setattr(urls, "_URL_RESOLVE_COMMIT_EVERY", 1)

    stats = urls.resolve_all_urls(tracker)

    rows = {
        row[0]: (row[1], row[2])
        for row in connection.execute(
            "SELECT url, site, application_url FROM jobs ORDER BY url"
        ).fetchall()
    }

    assert stats["resolved"] == 1
    assert stats["already_absolute"] == 1
    assert stats["failed"] == 1
    assert stats["app_resolved"] == 1
    assert "https://example.com/absolute" in rows
    assert rows["https://www.jobbank.gc.ca/jobs/123"] == (
        "Job Bank Canada",
        "https://www.jobbank.gc.ca/apply/123",
    )
    assert "relative-only" in rows
    # One commit per write with chunk size 1 (job url + application url)
    assert tracker.commits >= 2


def test_resolve_all_urls_commits_in_chunks(tmp_path, monkeypatch) -> None:
    connection = init_db(tmp_path / "jobs.db")
    for i in range(5):
        connection.execute(
            "INSERT INTO jobs (url, site) VALUES (?, ?)",
            (f"/jobs/{i}", "Job Bank Canada"),
        )
    connection.commit()

    tracker = _CommitTrackingConnection(connection)
    monkeypatch.setattr(urls, "_URL_RESOLVE_COMMIT_EVERY", 2)

    stats = urls.resolve_all_urls(tracker)

    assert stats["resolved"] == 5
    # 2 + 2 + final remainder 1
    assert tracker.commits == 3
