"""A fetch that finds nothing must still score papers already waiting as NEW.

Backfilled papers land in the DB directly, so run_worker's rest-day shortcut
would otherwise strand them: the daily fetch sees no new ids and returns before
the scoring step ever runs.
"""
import asyncio
from datetime import datetime

import pytest
from sqlmodel import SQLModel, Session, StaticPool, create_engine

import src.worker as worker
from src.models import Paper


class _StubFetcher:
    def __init__(self, categories=None):
        pass

    def fetch_papers(self, max_results=0):
        return []

    def filter_new_papers(self, papers):
        return []

    def save_papers(self, papers):
        pass




def _make_engine():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    return engine


def _insert(engine, pid, status):
    with Session(engine) as session:
        session.add(Paper(
            id=pid,
            title="Test Paper",
            authors='["A. Author"]',
            summary_generic="abstract",
            published_at=datetime(2026, 1, 1),
            updated_at=datetime(2026, 1, 1),
            category_primary="cs.CV",
            all_categories='["cs.CV"]',
            pdf_url=f"https://arxiv.org/pdf/{pid}",
            status=status,
        ))
        session.commit()


def _base_patches(monkeypatch, engine, scored):
    async def _score(papers, log=None, **kw):
        scored.extend(p.id for p in papers)
        return {"reviewed": 0, "deep_read": 0}


    monkeypatch.setattr(worker, "engine", engine)
    monkeypatch.setattr(worker, "ArxivFetcher", _StubFetcher)
    monkeypatch.setattr(worker, "score_papers", _score)
    monkeypatch.setattr(worker.settings, "ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(worker.settings, "HOT_ENABLED", False)

    async def _no_embed(*a, **kw):
        return 0
    monkeypatch.setattr(worker, "embed_new_papers", _no_embed)
    monkeypatch.setattr("src.database.engine", engine)


def _capture_logs(monkeypatch):
    logs = []

    async def _log(msg):
        logs.append(msg)
    monkeypatch.setattr(worker.logger, "log", _log)
    return logs


def test_pending_new_is_scored_when_fetch_is_empty(monkeypatch):
    engine = _make_engine()
    _insert(engine, "2501.00001", "NEW")
    scored = []
    _base_patches(monkeypatch, engine, scored)

    asyncio.run(worker.run_worker())

    assert scored == ["2501.00001"]


@pytest.mark.parametrize("status", ["PUSHED", "SUMMARIZED"])
def test_rest_day_when_nothing_new_and_nothing_pending(monkeypatch, status):
    """SUMMARIZED is terminal now: papers sitting in it are not pending work."""
    engine = _make_engine()
    _insert(engine, "2501.00002", status)
    scored = []
    _base_patches(monkeypatch, engine, scored)
    logs = _capture_logs(monkeypatch)

    asyncio.run(worker.run_worker())

    assert scored == []
    assert any("No new papers" in m for m in logs)
    with Session(engine) as session:
        assert session.get(Paper, "2501.00002").status == status
