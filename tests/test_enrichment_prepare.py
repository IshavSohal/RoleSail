"""Tests for once-per-session enrichment prepare gating."""

from __future__ import annotations

from rolesail.database import init_db
from rolesail.enrichment import detail


def test_prepare_enrichment_session_runs_once_unless_forced(monkeypatch, tmp_path) -> None:
    connection = init_db(tmp_path / "jobs.db")
    reconcile_calls: list[str] = []
    reset_calls: list[str] = []

    monkeypatch.setattr(
        detail,
        "reconcile_unscored_jobs",
        lambda conn: reconcile_calls.append("reconcile") or {
            "checked": 0,
            "accepted": 0,
            "rejected": 0,
            "changed": 0,
        },
    )
    for name in (
        "reset_incomplete_apple_descriptions",
        "reset_incomplete_amazon_descriptions",
        "reset_incomplete_microsoft_descriptions",
        "reset_incomplete_meta_descriptions",
        "reset_failed_linkedin_descriptions",
        "reset_incomplete_gc_jobs_descriptions",
    ):
        monkeypatch.setattr(
            detail,
            name,
            lambda conn, _name=name: reset_calls.append(_name) or 0,
        )

    detail.reset_enrichment_session()
    assert detail._prepare_enrichment_session(connection) is True
    assert detail._prepare_enrichment_session(connection) is False
    assert detail._prepare_enrichment_session(connection, force=True) is True

    assert reconcile_calls == ["reconcile", "reconcile"]
    assert reset_calls.count("reset_incomplete_apple_descriptions") == 2
