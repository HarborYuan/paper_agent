"""A busy SQLite file must not sink a run: WAL + a longer wait, per-paper skips, and a retried run record."""
import json
import sqlite3
from datetime import datetime
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import OperationalError
from sqlmodel import Session, SQLModel, StaticPool, create_engine, select

import src.database as database
import src.worker as worker
from src.models import Paper, PaperReading, PipelineRun
from src.services import run_service, verdict_pipeline


def _locked():
    return OperationalError("UPDATE paper", {}, sqlite3.OperationalError("database is locked"))


def _paper(pid, **kw):
    return Paper(**{**dict(id=pid, title=f"Paper {pid}", authors='["A. Author"]', summary_generic="abstract",
                           published_at=datetime(2026, 12, 28), category_primary="cs.CV", all_categories='["cs.CV"]',
                           pdf_url=f"https://arxiv.org/pdf/{pid}"), **kw})


@pytest.fixture
def db(monkeypatch):
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(eng)
    monkeypatch.setattr("src.database.engine", eng)
    monkeypatch.setattr(worker, "engine", eng)
    monkeypatch.setattr(verdict_pipeline, "engine", eng)
    return eng


@pytest.fixture
def logs():
    return []


@pytest.fixture
def log(logs):
    async def _log(msg):
        logs.append(msg)
    return _log


# ---------------------------------------------------------------------------- connection settings
def _write_while_reading(eng, path):
    """Commit a write while another connection is in the middle of a read of the same file."""
    SQLModel.metadata.create_all(eng)
    with Session(eng) as s:
        s.add_all([_paper("2612.00001"), _paper("2612.00002")])
        s.commit()
    reader = sqlite3.connect(path)
    try:
        cur = reader.execute("SELECT id FROM paper")
        cur.fetchone()   # not exhausted: the read is still open
        with Session(eng) as s:
            s.get(Paper, "2612.00001").full_text = "text"
            s.commit()
    finally:
        reader.close()
        eng.dispose()


def test_open_read_blocks_a_write_without_wal(tmp_path):
    """The failure make_engine prevents (short wait here; the driver's default is 5 s)."""
    path = tmp_path / "old.db"
    with pytest.raises(OperationalError, match="database is locked"):
        _write_while_reading(create_engine(f"sqlite:///{path}", connect_args={"timeout": 0.1}), path)


def test_open_read_does_not_block_a_write(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "SQLITE_BUSY_TIMEOUT", 0.1)
    path = tmp_path / "new.db"
    _write_while_reading(database.make_engine(f"sqlite:///{path}"), path)
    with sqlite3.connect(path) as c:
        assert c.execute("SELECT full_text FROM paper WHERE id = '2612.00001'").fetchone() == ("text",)


def test_engine_settings_on_an_existing_database(tmp_path):
    path = tmp_path / "x.db"
    with sqlite3.connect(path) as c:
        c.execute("CREATE TABLE t (a)")
        assert c.execute("PRAGMA journal_mode").fetchone() == ("delete",)
    c.close()
    eng = database.make_engine(f"sqlite:///{path}")
    with eng.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA journal_mode").scalar() == "wal"
        assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar() == 30_000
    eng.dispose()


def test_connects_when_wal_cannot_be_enabled(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(database, "SQLITE_BUSY_TIMEOUT", 0.1)
    path = tmp_path / "x.db"
    other = sqlite3.connect(path)
    other.execute("CREATE TABLE t (a)")
    cur = other.executemany("INSERT INTO t VALUES (?)", [(1,), (2,)])
    other.commit()
    cur = other.execute("SELECT a FROM t")
    cur.fetchone()   # an open read keeps the file from switching modes
    eng = database.make_engine(f"sqlite:///{path}")
    with eng.connect() as conn:
        assert len(conn.exec_driver_sql("SELECT a FROM t").all()) == 2
    assert "WAL mode not enabled" in capsys.readouterr().out
    other.close()
    eng.dispose()


# ---------------------------------------------------------------------------- one paper fails, the rest go on
class _Runner:
    def __init__(self, data):
        self.data, self.keys = data, []

    async def run(self, reqs, log=None, batch=None):
        self.keys += [r.key for r in reqs]
        return {r.key: SimpleNamespace(ok=True, data=dict(self.data), error=None) for r in reqs}


REVIEW = {"verdict": "worth_reading", "relevance": 4, "novelty": 3, "evidence": 3, "reusability": 3,
          "one_line_reason": "ok"}


async def test_review_skips_only_the_paper_whose_text_is_not_saved(db, monkeypatch, log, logs):
    ids = ["2612.00001", "2612.00002", "2612.00003"]
    with Session(db) as s:
        s.add_all([_paper(i) for i in ids])
        s.commit()
        papers = s.exec(select(Paper).order_by(Paper.id)).all()

    async def _text(url):
        return f"text of {url[-10:]}"
    monkeypatch.setattr(verdict_pipeline.pdf_service, "extract_text_from_url", _text)
    save = verdict_pipeline._save

    def _flaky(p, **fields):
        if p.id == "2612.00002" and "full_text" in fields:
            raise _locked()
        save(p, **fields)
    monkeypatch.setattr(verdict_pipeline, "_save", _flaky)

    runner = _Runner(REVIEW)
    out = await verdict_pipeline.review(papers, runner, log)
    assert runner.keys == ["review:2612.00001", "review:2612.00003"]
    assert set(out) == {"2612.00001", "2612.00003"}
    with Session(db) as s:
        got = {p.id: (p.status, p.full_text) for p in s.exec(select(Paper)).all()}
    assert got == {"2612.00001": ("SCORED", "text of 2612.00001"), "2612.00002": ("NEW", None),
                   "2612.00003": ("SCORED", "text of 2612.00003")}
    assert any("2612.00002 skipped" in m and "locked" in m for m in logs)


@pytest.mark.parametrize("stage", ["PREPARING", "RUNNING"])
async def test_deep_read_skips_a_paper_on_a_locked_database(db, monkeypatch, log, stage):
    ids = ["2612.00001", "2612.00002"]
    reason = json.dumps({"pipeline": "verdict", "stage2": REVIEW})
    with Session(db) as s:
        s.add_all([_paper(i, status="SCORED", score=88, score_reason=reason, full_text="body") for i in ids])
        s.commit()
        papers = s.exec(select(Paper).order_by(Paper.id)).all()

    async def _no_units(*a):
        return None
    monkeypatch.setattr(verdict_pipeline.reading_service, "fetch_units", _no_units)
    upsert = verdict_pipeline._upsert_reading

    def _flaky(pid, **fields):
        if pid == ids[0] and fields.get("status") == stage:
            raise _locked()
        upsert(pid, **fields)
    monkeypatch.setattr(verdict_pipeline, "_upsert_reading", _flaky)

    runner = _Runner({**REVIEW, "tldr": "t", "notes": []})
    assert set(await verdict_pipeline.deep_read(papers, runner, log)) == {ids[1]}
    assert runner.keys == [f"deep:{ids[1]}"]   # nothing paid for the skipped paper
    with Session(db) as s:
        skipped = s.get(Paper, ids[0])
        assert skipped.status == "SCORED" and verdict_pipeline.deep_failures(skipped) == 0
        assert s.get(PaperReading, ids[1]).status == "DONE"


# ---------------------------------------------------------------------------- the run record
@pytest.fixture
def cycle(db, monkeypatch, log):
    """run_worker with a no-op cycle; returns the sleeps between attempts to close the record."""
    async def _cycle(info):
        info["reviewed"] = 7
    slept = []

    async def _sleep(s):
        slept.append(s)
    monkeypatch.setattr(worker, "_run_cycle", _cycle)
    monkeypatch.setattr(worker.logger, "log", log)
    monkeypatch.setattr(worker, "asyncio", SimpleNamespace(sleep=_sleep))
    return slept


def _fail_finish(monkeypatch, times, exc):
    finish, calls = run_service.finish, []

    def _flaky(*args):
        calls.append(args)
        if len(calls) <= times:
            raise exc
        finish(*args)
    monkeypatch.setattr(run_service, "finish", _flaky)
    return calls


async def test_run_record_is_retried_until_written(db, monkeypatch, cycle):
    calls = _fail_finish(monkeypatch, 2, _locked())
    await worker.run_worker("manual")
    with Session(db) as s:
        [run] = s.exec(select(PipelineRun)).all()
    assert (run.status, run.reviewed, run.finished_at is not None) == ("ok", 7, True)
    assert len(calls) == 3 and cycle == [5, 15]


async def test_run_record_gives_up_and_says_so(db, monkeypatch, cycle, logs):
    calls = _fail_finish(monkeypatch, 99, _locked())
    await worker.run_worker("manual")
    assert len(calls) == 4 and cycle == [5, 15, 60]
    assert any("ended as 'ok'" in m and "locked" in m for m in logs)
    assert not verdict_pipeline.RUN_LOCK.locked()


async def test_other_errors_are_not_retried(db, monkeypatch, cycle, logs):
    calls = _fail_finish(monkeypatch, 99, ValueError("bad"))
    await worker.run_worker("manual")
    assert len(calls) == 1 and cycle == []
    assert any("ValueError: bad" in m for m in logs)
