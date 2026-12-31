import asyncio
from datetime import datetime
from typing import Any, Dict, List, Optional

from sqlalchemy.exc import OperationalError
from sqlmodel import Session, select
from src.database import engine
from src.config import settings
from src.models import Paper
from src.services.arxiv import ArxivFetcher, ArxivAPIError
from src.services.settings_service import get_llm_config
from src.services.usage_service import cost_since
from src.services.embedding_service import embed_new_papers
from src.logger import logger

# Upper bound on the paged daily fetch; it normally stops after 2-3 pages, at papers already in the library
PAPER_SYNC_LIMIT = 2000
# Waits (s) between attempts to close the run record; each attempt also waits out the SQLite busy timeout
FINISH_RETRY_DELAYS = (5, 15, 60)


async def score_papers(papers: List[Paper], log=None, deep_read_ids: Optional[List[str]] = None) -> Dict[str, int]:
    """
    Verdict pipeline over NEW papers (screen -> review -> deep read, each stage one Batch API job), then
    deep reads left over from earlier runs (status SCORED), within the monthly budget (and the per-run cap
    when DEEP_READ_MAX_PER_RUN > 0; 0 = no cap).
    Ids of the papers whose deep read completed are appended to `deep_read_ids` as they finish.
    """
    from src.services import claude_budget, verdict_pipeline
    from src.services.claude_runner import ClaudeRunner
    log = log or logger.log
    runner = ClaudeRunner()
    with Session(engine) as session:
        pending_deep = session.exec(select(Paper).where(Paper.status == "SCORED", Paper.user_score == None)).all()  # noqa: E711
    stats = {"screened": 0, "reviewed": 0, "deep_read": 0}
    if papers:
        await log(f"Verdict pipeline on {len(papers)} papers...")
        stats = await verdict_pipeline.run_pipeline(papers, runner, log=log, done_ids=deep_read_ids)
    if pending_deep:
        cap = claude_budget.affordable("deep", len(pending_deep))
        if settings.DEEP_READ_MAX_PER_RUN > 0:   # optional per-run cap, shared with this run's new papers
            cap = min(cap, max(0, settings.DEEP_READ_MAX_PER_RUN - stats.get("deep_read", 0)))
        chosen = verdict_pipeline.select_for_deep(pending_deep, cap)
        if chosen:
            await log(f"Deep-reading {len(chosen)} of {len(pending_deep)} paper(s) left from earlier runs...")
            try:
                done = await verdict_pipeline.deep_read(chosen, runner, log, final=True)
                stats["deep_read"] = stats.get("deep_read", 0) + len(done)
                if deep_read_ids is not None:
                    deep_read_ids.extend(done)
            except Exception as e:
                # Never let an unexpected error on historical backlog end the run.
                await log(f"Backlog deep-read stopped with an error: {type(e).__name__}: {e}")
    return stats


async def run_worker(trigger: str = "scheduled"):
    """
    The nightly cycle (trigger: "scheduled" from the scheduler, "manual" from POST /api/run). One run at a
    time (shared with backfills); a crash is logged and the run ends. Each cycle is recorded as a PipelineRun.
    """
    from src.services import verdict_pipeline, run_service
    if verdict_pipeline.RUN_LOCK.locked():
        await logger.log("Another run or a backfill is in progress; this run starts when it finishes.")
    async with verdict_pipeline.RUN_LOCK:
        run_id = _record(run_service.start, trigger)
        info: Dict[str, Any] = {"deep_read_ids": []}
        started = datetime.now()
        status, error = "ok", None
        try:
            await _run_cycle(info)
        except Exception as e:
            import traceback
            traceback.print_exc()
            status, error = "failed", f"{type(e).__name__}: {e}"
            await logger.log(f"Worker cycle failed: {error} — "
                             f"papers it did not finish stay queued for the next run.")
        if run_id is not None:
            info.setdefault("cost_usd", cost_since(started))
            await _finish_run(run_id, status, info, error)


def _record(fn, *args):
    """Run bookkeeping must never sink the run itself."""
    try:
        return fn(*args)
    except Exception as e:
        print(f"Pipeline run record failed: {type(e).__name__}: {e}")
        return None


async def _finish_run(run_id: int, status: str, info: Dict[str, Any], error: Optional[str]) -> None:
    """Close the run record, retrying while the database is busy: a run that ended must not stay 'running'."""
    from src.services import run_service
    for delay in (*FINISH_RETRY_DELAYS, None):
        try:
            run_service.finish(run_id, status, info, error)
            return
        except Exception as e:
            if delay is None or not isinstance(e, OperationalError):
                await logger.log(f"Run {run_id} ended as '{status}' but its record was not updated: "
                                 f"{type(e).__name__}: {e}")
                return
            await logger.log(f"Run record {run_id} not updated ({type(e).__name__}), retrying in {delay}s...")
            await asyncio.sleep(delay)


def _has_pending_work() -> bool:
    with Session(engine) as session:
        return session.exec(select(Paper.id).where(Paper.status.in_(["NEW", "SCORED"]))).first() is not None


async def _run_cycle(info: Optional[Dict[str, Any]] = None):
    """`info` collects what the run record needs: counts, fetch_error, deep_read_ids, cost_usd."""
    info = info if info is not None else {}
    info.setdefault("deep_read_ids", [])
    await logger.log("Starting worker cycle...")
    run_started_at = datetime.now()

    # 1. Fetch
    fetcher = ArxivFetcher(categories=settings.ARXIV_CATEGORIES)
    fetch_error = None
    try:
        fetched_papers = await asyncio.to_thread(fetcher.fetch_papers, max_results=PAPER_SYNC_LIMIT)
    except ArxivAPIError as e:
        # Don't mistake an outage for a quiet day: log it, then still work through pending papers
        fetch_error = e
        info["fetch_error"] = str(e)
        fetched_papers = e.partial  # pages fetched before the failure are still worth keeping
        await logger.log(f"arXiv fetch failed: {e} — pending papers are still processed; "
                         f"new ones are picked up by the next successful fetch.")
    new_papers = fetcher.filter_new_papers(fetched_papers)
    fetcher.save_papers(new_papers)
    info["fetched"] = len(new_papers)

    # 1b. Embed every paper still without a vector: today's papers plus anything added by hand, bulk inserts
    # or an earlier failed call — no manual backfill needed. Non-fatal.
    try:
        n = await embed_new_papers(limit=settings.EMBED_CATCHUP_PER_RUN, log=logger.log)
        if n:
            await logger.log(f"Embedded {n} paper(s).")
    except Exception as e:
        await logger.log(f"Embedding skipped: {e}")

    # 1c. Hot lane: refresh Hugging Face popularity; hot papers missing from the library are added as NEW
    # and go through the same pipeline as every other paper.
    if settings.HOT_ENABLED:
        try:
            from src.services import hot_service
            await hot_service.refresh(log=logger.log)
        except Exception as e:
            await logger.log(f"Hot lane refresh skipped: {e}")

    # Work can be pending without today's fetch producing anything (weekends, a backfill, an earlier
    # run that died, deep reads left for a free slot), so only the genuinely idle case stops early.
    if not new_papers and not _has_pending_work():
        await logger.log("Nothing to do: the arXiv fetch failed and no papers are pending." if fetch_error
                         else "No new papers retrieved.")
        return

    cfg = get_llm_config()
    await logger.log(f"Models — screen: {cfg.stage1_model} | review: {cfg.stage2_model} | deep read: {cfg.summary_model}")

    # 2. Score NEW papers (screen -> review -> deep read). Papers that clear the threshold end in SUMMARIZED.
    with Session(engine) as session:
        papers_to_score = session.exec(select(Paper).where(Paper.status == "NEW")).all()
    if not settings.chat_api_key:
        await logger.log(f"{settings.chat_key_name} is not configured — scoring skipped; papers stay NEW.")
        return
    info["scored"] = len(papers_to_score)
    stats = await score_papers(papers_to_score, deep_read_ids=info["deep_read_ids"])
    info.update(reviewed=stats.get("reviewed", 0), deep_read=stats.get("deep_read", 0))
    above_threshold_count = 0
    if papers_to_score:
        with Session(engine) as session:
            above_threshold_count = len(session.exec(select(Paper).where(
                Paper.id.in_([p.id for p in papers_to_score]), Paper.score >= cfg.score_threshold)).all())

    run_cost = cost_since(run_started_at)
    info["cost_usd"] = run_cost
    cost = f", LLM cost ${run_cost:.3f}" if run_cost is not None else ""
    await logger.log(f"Run finished: scored {len(papers_to_score)}, reviewed {stats.get('reviewed', 0)}, "
                     f"deep read {stats.get('deep_read', 0)}, Must Read / Worth Reading {above_threshold_count}{cost}.")


async def process_single_paper(paper_id: str, force_rescore: bool = False):
    """One paper in real time: screen -> review -> deep read (when it is worth reading)."""
    from src.services import verdict_pipeline
    from src.services.claude_runner import ClaudeRunner
    await logger.log(f"Processing single paper: {paper_id} (force_rescore={force_rescore})")
    with Session(engine) as session:
        paper = session.get(Paper, paper_id)
    if not paper:
        await logger.log(f"Paper {paper_id} not found in DB.")
        return
    if not settings.chat_api_key:
        await logger.log(f"{settings.chat_key_name} is not configured — cannot score.")
        return
    try:  # vector first: semantic search and project recall need it
        await embed_new_papers([paper_id])
    except Exception as e:
        await logger.log(f"Embedding of {paper_id} skipped: {e}")
    runner = ClaudeRunner(use_batch=False)
    if force_rescore or paper.status in ("NEW", "FILTERED"):
        await verdict_pipeline.run_pipeline([paper], runner, log=logger.log, rescreen=force_rescore)
    with Session(engine) as session:
        paper = session.get(Paper, paper_id)
    if paper and paper.status == "SCORED":  # reviewed as worth reading, deep read still missing
        await verdict_pipeline.deep_read([paper], runner, logger.log, final=True)


async def resummarize_single_paper(paper_id: str):
    """Redo the deep read of one paper (reviewing it first if needed); no notification, status unchanged."""
    from src.services import verdict_pipeline
    await logger.log(f"Re-running the deep read of {paper_id}")
    await verdict_pipeline.deep_read_on_demand(paper_id, log=logger.log)


if __name__ == "__main__":
    from src.database import init_db
    try:
        init_db()
    except Exception as e:
        print(f"DB Init Error: {e}")
    asyncio.run(run_worker())
