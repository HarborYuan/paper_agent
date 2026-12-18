"""
Nightly run records (PipelineRun): one row per run_worker cycle, inserted at the start and closed at the
end, so a failed fetch or a crashed cycle is visible outside the live log (GET /api/pipeline/last-run).
"""
import json
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

from sqlmodel import Session, select

from src.models import Paper, PipelineRun, utcnow
from src.services.paper_views import summary_tldr

TRIGGERS = ("scheduled", "manual")
VERDICT_LABEL = {"must_read": "Must Read", "worth_reading": "Worth Reading"}
TLDR_CHARS = 200


def _engine():
    from src.database import engine   # resolved per call so tests can swap the engine
    return engine


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.replace(tzinfo=timezone.utc).isoformat(timespec="seconds") if dt else None


def _deep_verdict(p: Paper) -> Optional[str]:
    try:
        r = json.loads(p.score_reason) if p.score_reason else {}
    except (json.JSONDecodeError, TypeError):
        return None
    deep = r.get("deep") if isinstance(r, dict) else None
    return deep.get("verdict") if isinstance(deep, dict) else None


def start(trigger: str) -> int:
    with Session(_engine()) as s:
        row = PipelineRun(trigger=trigger if trigger in TRIGGERS else "scheduled", status="running")
        s.add(row)
        s.commit()
        s.refresh(row)
        return row.id


def finish(run_id: int, status: str, info: Dict[str, Any], error: Optional[str] = None) -> None:
    """Close a run with what the cycle recorded in `info` (counts, fetch_error, key ids, cost)."""
    with Session(_engine()) as s:
        row = s.get(PipelineRun, run_id)
        if row is None:
            return
        keys = key_paper_ids(info.get("deep_read_ids") or [], s)
        row.status = status
        row.finished_at = utcnow()
        row.error = error[:2000] if error else None
        row.fetch_error = str(info["fetch_error"])[:2000] if info.get("fetch_error") else None
        for k in ("fetched", "scored", "reviewed", "deep_read"):
            setattr(row, k, int(info.get(k) or 0))
        row.key_paper_ids = json.dumps(keys)
        row.key = len(keys)
        row.cost_usd = info.get("cost_usd")
        s.add(row)
        s.commit()


def mark_interrupted() -> int:
    """At startup: a run still 'running' was killed by the restart."""
    with Session(_engine()) as s:
        rows = s.exec(select(PipelineRun).where(PipelineRun.status == "running")).all()
        now = utcnow()
        for row in rows:
            row.status, row.finished_at = "interrupted", now
            s.add(row)
        s.commit()
        return len(rows)


def key_paper_ids(deep_read_ids: Iterable[str], session: Session) -> List[str]:
    """Of the papers deep-read in this run, those that ended SUMMARIZED as Must Read or Worth Reading."""
    ids = list(dict.fromkeys(deep_read_ids))
    if not ids:
        return []
    papers = session.exec(select(Paper).where(Paper.id.in_(ids))).all()
    ok = {p.id for p in papers if p.status == "SUMMARIZED" and _deep_verdict(p) in VERDICT_LABEL}
    return [i for i in ids if i in ok]


def last_run(session: Session, trigger: Optional[str] = None) -> Dict[str, Any]:
    q = select(PipelineRun)
    if trigger:
        q = q.where(PipelineRun.trigger == trigger)
    row = session.exec(q.order_by(PipelineRun.id.desc()).limit(1)).first()
    if row is None:
        return {"run": None, "key_papers": []}
    run = {
        "id": row.id, "trigger": row.trigger, "status": row.status,
        "started_at": _iso(row.started_at), "finished_at": _iso(row.finished_at),
        "fetch_error": row.fetch_error, "error": row.error,
        "counts": {"fetched": row.fetched, "scored": row.scored, "reviewed": row.reviewed,
                   "deep_read": row.deep_read, "key": row.key},
        "cost_usd": row.cost_usd,
    }
    ids = json.loads(row.key_paper_ids) if row.key_paper_ids else []
    papers = session.exec(select(Paper).where(Paper.id.in_(ids))).all() if ids else []
    key_papers = []
    for p in papers:
        label = VERDICT_LABEL.get(_deep_verdict(p))
        if not label:
            continue
        key_papers.append({
            "id": p.id, "title": p.title, "verdict": label, "score": int(p.score or 0),
            "tldr": summary_tldr(p.summary_personalized, TLDR_CHARS),
            "published_at": p.published_at.date().isoformat() if p.published_at else None,
        })
    key_papers.sort(key=lambda d: (d["verdict"] != "Must Read", -d["score"]))
    return {"run": run, "key_papers": key_papers}
