"""The nightly run must keep going, log what it could not do, and leave its picks in SUMMARIZED."""
import json
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest
from sqlmodel import Session, SQLModel, StaticPool, create_engine, select

import src.worker as worker
from src.models import Paper, PaperReading
from src.services import claude_runner, project_service, verdict_pipeline
from src.services.claude_runner import ClaudeRequest, ClaudeRunner


@pytest.fixture
def engine(monkeypatch):
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(eng)
    for mod in (worker, verdict_pipeline, project_service):
        monkeypatch.setattr(mod, "engine", eng)
    monkeypatch.setattr("src.database.engine", eng)
    monkeypatch.setattr(worker.settings, "ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(worker.settings, "HOT_ENABLED", False)

    class _Fetcher:
        def __init__(self, categories=None):
            pass

        def fetch_papers(self, max_results=0):
            return []

        def filter_new_papers(self, papers):
            return []

        def save_papers(self, papers):
            pass

    async def _no_embed(*a, **kw):
        return 0
    monkeypatch.setattr(worker, "ArxivFetcher", _Fetcher)
    monkeypatch.setattr(worker, "embed_new_papers", _no_embed)
    return eng


def _add(eng, pid, status, reason=None, title=None, score=90):
    with Session(eng) as s:
        s.add(Paper(id=pid, title=title or f"Paper {pid}", authors='["A. Author"]', summary_generic="abstract",
                    published_at=datetime(2026, 11, 20), category_primary="cs.CV", all_categories='["cs.CV"]',
                    pdf_url=f"https://arxiv.org/pdf/{pid}", status=status, score=score,
                    score_reason=json.dumps(reason) if reason else None, summary_personalized="## TL;DR\nShort."))
        s.commit()


@pytest.fixture
def logs(monkeypatch):
    out = []

    async def _log(msg):
        out.append(msg)
    monkeypatch.setattr(worker.logger, "log", _log)
    return out


def _statuses(eng):
    with Session(eng) as s:
        return {p.id: p.status for p in s.exec(select(Paper)).all()}


async def _no_score(papers, log=None, **kw):
    return {"reviewed": 0, "deep_read": 0}


async def test_summarized_papers_stay_summarized(engine, monkeypatch, logs):
    for i in range(3):
        _add(engine, f"2611.{i:05d}", "SUMMARIZED")
    _add(engine, "2611.00009", "NEW")
    monkeypatch.setattr(worker, "score_papers", _no_score)
    await worker.run_worker()
    st = _statuses(engine)
    assert [st[f"2611.{i:05d}"] for i in range(3)] == ["SUMMARIZED"] * 3   # no PUSHED step any more
    assert any(m.startswith("Run finished") for m in logs)


async def test_crash_is_logged(engine, monkeypatch, logs):
    _add(engine, "2611.00001", "NEW")

    async def boom(papers, log=None, **kw):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(worker, "score_papers", boom)
    await worker.run_worker()
    assert any("Worker cycle failed" in m and "database is locked" in m for m in logs)
    assert not verdict_pipeline.RUN_LOCK.locked()


async def test_leftover_deep_reads_run_on_a_quiet_day(engine, monkeypatch, logs):
    _add(engine, "2611.00001", "SCORED", reason={"pipeline": "verdict"})
    called = []

    async def score(papers, log=None, **kw):
        called.append(len(papers))
        return {"reviewed": 0, "deep_read": 0}
    monkeypatch.setattr(worker, "score_papers", score)
    await worker.run_worker()
    assert called == [0] and not any("No new papers" in m for m in logs)


async def test_backlog_is_reported(engine, monkeypatch):
    v = {"pipeline": "verdict", "stage1": {"relevance": 5}, "stage2": {"verdict": "must_read"}}
    _add(engine, "2611.00001", "SCORED", reason={**v, "deep_failures": 1}, title="Flaky paper")
    _add(engine, "2611.00002", "SCORED", reason={**v, "deep_failures": 2}, title="Broken paper")
    _add(engine, "2611.00003", "SCORED", reason=v, title="Queued paper")
    _add(engine, "2611.00004", "NEW", reason={"pipeline": "verdict", "stage1": {"relevance": 5}})
    _add(engine, "2611.00005", "NEW")
    with Session(engine) as s:
        s.add(PaperReading(paper_id="2611.00001", status="ERROR", error="ReadTimeout: arxiv.org"))
        s.add(PaperReading(paper_id="2611.00002", status="ERROR", error="max_tokens", updated_at=datetime(2030, 1, 1)))
        s.commit()
    bl = verdict_pipeline.backlog()
    assert [x["id"] for x in bl["deep_retry"]] == ["2611.00001"]
    assert [x["id"] for x in bl["deep_gave_up"]] == ["2611.00002"]
    assert [x["id"] for x in bl["deep_waiting"]] == ["2611.00003"]
    assert [x["id"] for x in bl["review_pending"]] == ["2611.00004"] and bl["screen_pending"] == 1


def test_restart_marks_running_readings_failed(engine):
    _add(engine, "2611.00001", "SCORED", reason={"pipeline": "verdict"})
    _add(engine, "2611.00003", "SCORED", reason={"pipeline": "verdict"})
    with Session(engine) as s:
        s.add(PaperReading(paper_id="2611.00001", status="RUNNING"))
        s.add(PaperReading(paper_id="2611.00002", status="DONE"))
        s.add(PaperReading(paper_id="2611.00003", status="PREPARING"))
        s.commit()
    assert verdict_pipeline.reset_interrupted() == 2
    assert verdict_pipeline.get_reading("2611.00001")["status"] == "ERROR"
    assert verdict_pipeline.get_reading("2611.00002")["status"] == "DONE"
    r3 = verdict_pipeline.get_reading("2611.00003")
    assert r3["status"] == "ERROR" and "prepare" in r3["error"]
    with Session(engine) as s:
        # RUNNING interrupted by restart does not burn deep_failures; PREPARING crash does
        assert verdict_pipeline.deep_failures(s.get(Paper, "2611.00001")) == 0
        assert verdict_pipeline.deep_failures(s.get(Paper, "2611.00003")) == 1


async def test_deep_read_chunks_large_backlog(engine, monkeypatch):
    from src.services import reading_service
    papers = []
    for i in range(5):
        pid = f"2611.1000{i}"
        _add(engine, pid, "SCORED", reason={"pipeline": "verdict", "stage2": {"verdict": "worth_reading"}})
    with Session(engine) as s:
        papers = s.exec(select(Paper).order_by(Paper.id)).all()

    async def no_units(pid, pdf_url=None):
        return None
    monkeypatch.setattr(reading_service, "fetch_units", no_units)

    batch_sizes = []

    class _FakeRunner:
        async def run(self, reqs, log=None, batch=None):
            batch_sizes.append(len(reqs))
            return {
                r.key: claude_runner.ClaudeResult(
                    key=r.key,
                    data={"verdict": "worth_reading", "verdict_change_reason": "", "relevance": 4,
                          "novelty": 4, "evidence": 4, "reusability": 4, "one_line_reason": "ok",
                          "tldr": "short", "notes": []},
                )
                for r in reqs
            }

    out = await verdict_pipeline.deep_read(papers, _FakeRunner(), final=True, chunk_size=2)
    assert len(out) == 5
    assert batch_sizes == [2, 2, 1]
    assert all(v == "SUMMARIZED" for v in _statuses(engine).values())


def test_lines_skips_embedded_images():
    import pymupdf
    from src.services import reading_service
    seen_flags = []

    class _FakePage:
        def get_text(self, mode, flags=None):
            seen_flags.append((mode, flags))
            return {"blocks": [{"lines": [{"bbox": (0, 0, 10, 10), "spans": [{"text": "Hi", "font": "F", "size": 10.0}]}]}]}

    lines = reading_service._lines(_FakePage())
    assert len(lines) == 1
    assert seen_flags[0][0] == "dict"
    assert (seen_flags[0][1] & pymupdf.TEXT_PRESERVE_IMAGES) == 0


async def test_batch_polling_survives_a_network_blip(engine):
    created = []

    class _Batches:
        polls = 0

        async def create(self, requests):
            created.append(len(requests))
            self.reqs = requests
            return SimpleNamespace(id="b1", processing_status="in_progress")

        async def retrieve(self, bid):
            self.polls += 1
            if self.polls == 1:
                raise httpx.ConnectError("connection reset")
            return SimpleNamespace(id=bid, processing_status="ended")

        async def results(self, bid):
            async def gen():
                for r in self.reqs:
                    msg = SimpleNamespace(content=[SimpleNamespace(type="text", text='{"ok": 1}')],
                                          stop_reason="end_turn", usage=None)
                    yield SimpleNamespace(custom_id=r["custom_id"], result=SimpleNamespace(type="succeeded", message=msg))
            return gen()

    def no_stream(**params):
        raise AssertionError("fell back to real time")
    client = SimpleNamespace(messages=SimpleNamespace(batches=_Batches(), stream=no_stream))
    res = await ClaudeRunner(client=client, use_batch=True, poll_seconds=0).run(
        [ClaudeRequest(key="a", task="t", model="claude-haiku-5-5", system="S", user="u", schema={"type": "object"})])
    assert res["a"].ok and res["a"].batch and created == [1]
