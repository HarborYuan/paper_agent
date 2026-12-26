"""Every nightly cycle leaves a PipelineRun row; GET /api/pipeline/last-run reports the latest one."""
import json
from datetime import datetime

import pytest
from sqlmodel import Session, SQLModel, StaticPool, create_engine, select

import src.worker as worker
from src.models import Paper, PipelineRun
from src.services import run_service, verdict_pipeline
from src.services.arxiv import ArxivAPIError


class _Fetcher:
    new = []

    def __init__(self, categories=None):
        pass

    def fetch_papers(self, max_results=0):
        return list(self.new)

    def filter_new_papers(self, papers):
        return papers

    def save_papers(self, papers):
        pass


class _FailingFetcher(_Fetcher):
    def fetch_papers(self, max_results=0):
        raise ArxivAPIError("arXiv API failed after 4 attempts: HTTP 503")


@pytest.fixture
def engine(monkeypatch):
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(eng)
    monkeypatch.setattr(worker, "engine", eng)
    monkeypatch.setattr(verdict_pipeline, "engine", eng)
    monkeypatch.setattr("src.database.engine", eng)
    monkeypatch.setattr(worker.settings, "ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(worker.settings, "HOT_ENABLED", False)
    monkeypatch.setattr(worker, "ArxivFetcher", _Fetcher)

    async def _no_embed(*a, **kw):
        return 0

    async def _log(msg):
        pass
    monkeypatch.setattr(worker, "embed_new_papers", _no_embed)
    monkeypatch.setattr(worker.logger, "log", _log)
    return eng


def _add(eng, pid, status="NEW", verdict=None, score=None, title=None, published=datetime(2026, 12, 16)):
    reason = {"pipeline": "verdict", "deep": {"verdict": verdict, "score": score}} if verdict else None
    with Session(eng) as s:
        s.add(Paper(id=pid, title=title or f"Paper {pid}", authors='["A. Author"]', summary_generic="abstract",
                    published_at=published, category_primary="cs.CV", all_categories='["cs.CV"]',
                    pdf_url=f"https://arxiv.org/pdf/{pid}", status=status, score=score,
                    score_reason=json.dumps(reason) if reason else None,
                    summary_personalized=f"## TL;DR\nTeaser of {pid}.\n## Method\nDetails." if verdict else None))
        s.commit()


def _set(eng, pid, **fields):
    with Session(eng) as s:
        p = s.get(Paper, pid)
        for k, v in fields.items():
            setattr(p, k, v)
        s.add(p)
        s.commit()


def _runs(eng):
    with Session(eng) as s:
        return s.exec(select(PipelineRun).order_by(PipelineRun.id)).all()


async def test_ok_run_records_counts_and_key_papers(engine, monkeypatch):
    for pid in ("2612.00001", "2612.00002", "2612.00003", "2612.00004", "2612.00005"):
        _add(engine, pid)
    _add(engine, "2612.00009", "SUMMARIZED", "must_read", 97)   # key paper of an earlier run: not this one's

    boost = {"reason": "important_author", "from": 79, "to": 90}
    outcome = {  # deep-read in this run: (status, verdict, score, boost)
        "2612.00001": ("SUMMARIZED", "worth_reading", 88, None),
        "2612.00002": ("SUMMARIZED", "must_read", 94, None),
        "2612.00003": ("SUMMARIZED", "skim", 90, None),     # skim at 90 without a boost record: not key
        "2612.00004": ("FILTERED", "skim", 70, None),
        "2612.00005": ("SUMMARIZED", "skim", 90, boost),    # important-author boost: a pick, so key
    }

    async def _score(papers, log=None, deep_read_ids=None):
        for pid, (status, verdict, score, b) in outcome.items():
            reason = {"pipeline": "verdict", "deep": {"verdict": verdict, "score": score}}
            if b:
                reason["boost"] = b
            _set(engine, pid, status=status, score=score, score_reason=json.dumps(reason))
            deep_read_ids.append(pid)
        return {"screened": 5, "reviewed": 5, "deep_read": 5}
    monkeypatch.setattr(worker, "score_papers", _score)
    monkeypatch.setattr(worker, "cost_since", lambda since: 1.25)

    await worker.run_worker("manual")
    [run] = _runs(engine)
    assert (run.trigger, run.status, run.error, run.fetch_error) == ("manual", "ok", None, None)
    assert run.finished_at is not None and run.finished_at >= run.started_at
    assert (run.fetched, run.scored, run.reviewed, run.deep_read, run.key) == (0, 5, 5, 5, 3)
    assert json.loads(run.key_paper_ids) == ["2612.00001", "2612.00002", "2612.00005"]
    assert run.cost_usd == 1.25
    assert not verdict_pipeline.RUN_LOCK.locked()


async def test_quiet_day_is_ok(engine, monkeypatch):
    monkeypatch.setattr(_Fetcher, "new", [])
    await worker.run_worker()
    [run] = _runs(engine)
    assert (run.trigger, run.status, run.key, run.fetch_error) == ("scheduled", "ok", 0, None)
    assert json.loads(run.key_paper_ids) == []


async def test_crashing_cycle_is_failed(engine, monkeypatch):
    _add(engine, "2612.00001")

    async def boom(papers, log=None, deep_read_ids=None):
        deep_read_ids.append("2612.00001")   # finished before the crash: still counted
        _set(engine, "2612.00001", status="SUMMARIZED", score=93,
             score_reason=json.dumps({"deep": {"verdict": "must_read"}}))
        raise RuntimeError("database is locked")
    monkeypatch.setattr(worker, "score_papers", boom)
    await worker.run_worker("scheduled")
    [run] = _runs(engine)
    assert run.status == "failed" and run.error == "RuntimeError: database is locked"
    assert run.finished_at is not None and run.scored == 1 and run.key == 1
    assert not verdict_pipeline.RUN_LOCK.locked()


async def test_fetch_error_keeps_status_ok(engine, monkeypatch):
    _add(engine, "2612.00001")
    monkeypatch.setattr(worker, "ArxivFetcher", _FailingFetcher)
    scored = []

    async def _score(papers, log=None, deep_read_ids=None):
        scored.extend(p.id for p in papers)
        return {"reviewed": 1, "deep_read": 0}
    monkeypatch.setattr(worker, "score_papers", _score)
    await worker.run_worker()
    [run] = _runs(engine)
    assert run.status == "ok" and run.error is None
    assert run.fetch_error == "arXiv API failed after 4 attempts: HTTP 503"
    assert scored == ["2612.00001"] and run.scored == 1 and run.reviewed == 1


async def test_running_rows_are_interrupted_on_startup(engine):
    with Session(engine) as s:
        s.add(PipelineRun(trigger="scheduled", status="ok", finished_at=datetime(2026, 12, 16, 7, 30)))
        s.add(PipelineRun(trigger="scheduled", status="running"))
        s.commit()
    assert run_service.mark_interrupted() == 1
    done, killed = _runs(engine)
    assert done.status == "ok" and done.finished_at == datetime(2026, 12, 16, 7, 30)
    assert killed.status == "interrupted" and killed.finished_at is not None
    assert run_service.mark_interrupted() == 0


async def test_score_papers_collects_deep_reads_from_both_paths(engine, monkeypatch):
    _add(engine, "2612.00001")
    _add(engine, "2612.00002", "SCORED")   # deep read left from an earlier run

    async def _pipeline(papers, runner, log=None, done_ids=None, **kw):
        done_ids.append("2612.00001")
        return {"screened": 1, "reviewed": 1, "deep_read": 1}

    async def _deep(papers, runner, log=None, batch=None, final=True):
        return {p.id: {"verdict": "must_read"} for p in papers}

    async def _log(msg):
        pass
    monkeypatch.setattr(verdict_pipeline, "run_pipeline", _pipeline)
    monkeypatch.setattr(verdict_pipeline, "deep_read", _deep)
    monkeypatch.setattr(verdict_pipeline.claude_budget, "affordable", lambda stage, n: n)
    ids = []
    with Session(engine) as s:
        new = s.exec(select(Paper).where(Paper.status == "NEW")).all()
    stats = await worker.score_papers(new, log=_log, deep_read_ids=ids)
    assert ids == ["2612.00001", "2612.00002"] and stats["deep_read"] == 2


async def test_score_papers_deep_read_cap(engine, monkeypatch):
    for i in range(15):
        _add(engine, f"2612.{i:05d}", "SCORED")   # deep reads left from earlier runs
    seen = []

    async def _deep(papers, runner, log=None, batch=None, final=True):
        seen.append(len(papers))
        return {p.id: {} for p in papers}

    async def _log(msg):
        pass
    new_reads = {"n": 0}

    async def _pipeline(papers, runner, log=None, done_ids=None, **kw):
        return {"screened": 1, "reviewed": 1, "deep_read": new_reads["n"]}
    monkeypatch.setattr(verdict_pipeline, "deep_read", _deep)
    monkeypatch.setattr(verdict_pipeline, "run_pipeline", _pipeline)
    budget = {"n": 1000}
    monkeypatch.setattr(verdict_pipeline.claude_budget, "affordable", lambda stage, n: min(n, budget["n"]))

    async def run(max_per_run, done_by_pipeline=0, papers=()):
        monkeypatch.setattr(worker.settings, "DEEP_READ_MAX_PER_RUN", max_per_run)
        new_reads["n"] = done_by_pipeline
        seen.clear()
        return await worker.score_papers(list(papers), log=_log, deep_read_ids=[])

    stats = await run(0)                       # 0 = no cap: the whole backlog (more than the old 12)
    assert seen == [15] and stats["deep_read"] == 15
    budget["n"] = 3
    await run(0)                               # ... but the budget still decides
    assert seen == [3]
    budget["n"] = 1000
    await run(4)                               # a positive cap still applies
    assert seen == [4]
    one = [Paper(id="2612.09999", title="t", authors="[]", summary_generic="", published_at=datetime(2026, 12, 16),
                 category_primary="cs.CV", all_categories="[]", pdf_url="")]
    await run(4, done_by_pipeline=3, papers=one)   # shared with the new papers' deep reads
    assert seen == [1]
    await run(4, done_by_pipeline=6, papers=one)   # cap already used up: nothing, never a negative slice
    assert seen == []
    stats = await run(0, done_by_pipeline=6, papers=one)
    assert seen == [15] and stats["deep_read"] == 21


def test_last_run_labels_important_author_picks(client, session):
    _paper(session, "2612.00001", "worth_reading", 88)
    session.add(Paper(id="2612.00002", title="Paper 2612.00002", authors='["A. Author"]', summary_generic="abstract",
                      published_at=datetime(2026, 12, 15, 17, 0), category_primary="cs.CV", all_categories='["cs.CV"]',
                      pdf_url="", status="SUMMARIZED", score=90,
                      score_reason=json.dumps({"deep": {"verdict": "skim"},
                                               "boost": {"reason": "important_author", "from": 75, "to": 90}})))
    session.commit()
    _row(session, trigger="scheduled", status="ok", key=2, key_paper_ids=json.dumps(["2612.00002", "2612.00001"]))
    d = client.get("/api/pipeline/last-run").json()
    assert [(k["id"], k["verdict"], k["score"]) for k in d["key_papers"]] == [
        ("2612.00001", "Worth Reading", 88), ("2612.00002", "Important author", 90)]


# ---------------------------------------------------------------------------- endpoint
def _row(session, **kw):
    row = PipelineRun(**kw)
    session.add(row)
    session.commit()
    session.refresh(row)
    return row


def _paper(session, pid, verdict, score, published=datetime(2026, 12, 15, 17, 0)):
    session.add(Paper(id=pid, title=f"Paper {pid}", authors='["A. Author"]', summary_generic="abstract",
                      published_at=published, category_primary="cs.CV", all_categories='["cs.CV"]',
                      pdf_url="", status="SUMMARIZED", score=score,
                      score_reason=json.dumps({"deep": {"verdict": verdict}}),
                      summary_personalized=f"## TL;DR\n{'Long teaser. ' * 30}\n## Method\nx"))
    session.commit()


def test_last_run_empty(client):
    assert client.get("/api/pipeline/last-run").json() == {"run": None, "key_papers": []}
    assert client.get("/api/pipeline/last-run", params={"trigger": "scheduled"}).json() == {"run": None,
                                                                                          "key_papers": []}


def test_last_run_shape_and_order(client, session):
    _paper(session, "2612.00001", "worth_reading", 91)
    _paper(session, "2612.00002", "must_read", 93)
    _paper(session, "2612.00003", "must_read", 97)
    _row(session, trigger="scheduled", status="ok", started_at=datetime(2026, 12, 17, 7, 0, 0),
         finished_at=datetime(2026, 12, 17, 7, 42, 5), fetched=120, scored=118, reviewed=20, deep_read=4, key=3,
         key_paper_ids=json.dumps(["2612.00001", "2612.00002", "2612.00003"]), cost_usd=3.5,
         fetch_error="arXiv API failed after 4 attempts: HTTP 503")
    d = client.get("/api/pipeline/last-run").json()
    assert set(d) == {"run", "key_papers"}
    assert d["run"] == {
        "id": 1, "trigger": "scheduled", "status": "ok",
        "started_at": "2026-12-17T07:00:00+00:00", "finished_at": "2026-12-17T07:42:05+00:00",
        "fetch_error": "arXiv API failed after 4 attempts: HTTP 503", "error": None,
        "counts": {"fetched": 120, "scored": 118, "reviewed": 20, "deep_read": 4, "key": 3},
        "cost_usd": 3.5,
    }
    assert [(k["id"], k["verdict"], k["score"]) for k in d["key_papers"]] == [
        ("2612.00003", "Must Read", 97), ("2612.00002", "Must Read", 93), ("2612.00001", "Worth Reading", 91)]
    k = d["key_papers"][0]
    assert set(k) == {"id", "title", "verdict", "score", "tldr", "published_at"}
    assert k["title"] == "Paper 2612.00003" and k["published_at"] == "2026-12-15"
    assert k["tldr"].startswith("Long teaser.") and len(k["tldr"]) == 201 and k["tldr"].endswith("…")


def test_last_run_trigger_filter(client, session):
    _row(session, trigger="scheduled", status="failed", started_at=datetime(2026, 12, 17, 7, 0),
         finished_at=datetime(2026, 12, 17, 7, 1), error="RuntimeError: boom")
    _row(session, trigger="manual", status="running", started_at=datetime(2026, 12, 17, 9, 0))
    latest = client.get("/api/pipeline/last-run").json()
    assert latest["run"]["trigger"] == "manual" and latest["run"]["status"] == "running"
    assert latest["run"]["finished_at"] is None and latest["run"]["cost_usd"] is None
    assert latest["key_papers"] == []
    sched = client.get("/api/pipeline/last-run", params={"trigger": "scheduled"}).json()
    assert sched["run"]["id"] == 1 and sched["run"]["status"] == "failed"
    assert sched["run"]["error"] == "RuntimeError: boom"
    assert client.get("/api/pipeline/last-run", params={"trigger": "bogus"}).status_code == 422


def test_migration_007_creates_table_on_existing_db():
    from sqlalchemy import inspect
    from src.migrations import MIGRATIONS, migration_007_pipeline_run
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    tables = [t for name, t in SQLModel.metadata.tables.items() if name != "pipelinerun"]
    SQLModel.metadata.create_all(eng, tables=tables)
    assert "pipelinerun" not in inspect(eng).get_table_names()
    with Session(eng) as s:
        migration_007_pipeline_run(s)
        migration_007_pipeline_run(s)   # idempotent
    assert "pipelinerun" in inspect(eng).get_table_names()
    assert MIGRATIONS.index(migration_007_pipeline_run) == 6   # schema version 7
