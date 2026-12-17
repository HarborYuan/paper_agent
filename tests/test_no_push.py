"""Lark was retired in 2.1.11: a single-paper run ends in SUMMARIZED and sends nothing."""
import asyncio
from datetime import datetime

import pytest
from sqlmodel import SQLModel, Session, StaticPool, create_engine

import src.worker as worker
from src.models import Paper


def _make_engine():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    return engine


def _insert_paper(engine, **overrides):
    fields = dict(
        id="2501.00001",
        title="Test Paper",
        authors='["A. Author"]',
        summary_generic="abstract",
        published_at=datetime(2026, 1, 1),
        category_primary="cs.CV",
        all_categories='["cs.CV"]',
        pdf_url="https://arxiv.org/pdf/2501.00001",
        updated_at=datetime(2026, 1, 1),
        status="SUMMARIZED",
        score=90,
        summary_personalized="summary",
    )
    fields.update(overrides)
    paper = Paper(**fields)
    with Session(engine) as session:
        session.add(paper)
        session.commit()
    return fields["id"]


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setattr(worker.settings, "ANTHROPIC_API_KEY", "test-key")


def test_no_notifier_left():
    import importlib.util
    assert importlib.util.find_spec("src.services.notifier") is None
    assert not hasattr(worker, "get_notifier")


def test_single_paper_stays_summarized(monkeypatch):
    engine = _make_engine()
    pid = _insert_paper(engine)
    monkeypatch.setattr(worker, "engine", engine)

    async def _no_embed(*a, **kw):
        return 0
    monkeypatch.setattr(worker, "embed_new_papers", _no_embed)

    asyncio.run(worker.process_single_paper(pid))

    with Session(engine) as session:
        assert session.get(Paper, pid).status == "SUMMARIZED"   # terminal: nothing moves it to PUSHED


def test_scored_paper_gets_its_deep_read(monkeypatch):
    """SCORED = reviewed as worth reading but not deep-read yet: a single-paper run finishes it."""
    from src.services import verdict_pipeline
    engine = _make_engine()
    pid = _insert_paper(engine, status="SCORED", summary_personalized=None)
    called = []

    async def _deep(papers, runner, log=None, batch=None, final=True):
        called.extend(p.id for p in papers)
        return {}
    monkeypatch.setattr(worker, "engine", engine)
    monkeypatch.setattr(verdict_pipeline, "deep_read", _deep)

    asyncio.run(worker.process_single_paper(pid))

    assert called == [pid]


def test_no_key_does_nothing(monkeypatch):
    engine = _make_engine()
    pid = _insert_paper(engine, status="NEW")
    monkeypatch.setattr(worker, "engine", engine)
    monkeypatch.setattr(worker.settings, "ANTHROPIC_API_KEY", None)
    asyncio.run(worker.process_single_paper(pid))
    with Session(engine) as session:
        assert session.get(Paper, pid).status == "NEW"


def test_add_paper_still_accepts_push_flag(client, session, monkeypatch):
    """Older clients still send `push`; it is accepted and ignored."""
    import src.main as main_mod
    calls = []

    async def _single(*args):
        calls.append(args)
    monkeypatch.setattr(main_mod, "process_single_paper", _single)
    session.add(Paper(id="2501.00009", title="T", authors='["A"]', summary_generic="a", published_at=datetime(2026, 1, 1),
                      updated_at=datetime(2026, 1, 1), category_primary="cs.CV", all_categories='["cs.CV"]',
                      pdf_url="", status="NEW"))
    session.commit()
    r = client.post("/api/papers/add", json={"input": "2501.00009", "push": True})
    assert r.status_code == 200 and calls == [("2501.00009", False)]
