"""
Verdict pipeline (SCORING_PIPELINE = "verdict"), Claude API direct.

  screen  (stage-1 model, Haiku)  title + abstract -> relevance tier 0-5
  review  (stage-2 model, Sonnet) abstract + first STAGE2_TEXT_CHAR_LIMIT chars -> verdict + affiliations
  deep    (summary model, Sonnet) whole paper as reading units -> final verdict, summary,
                                   per-group gist + claim flags
  translate (translate model, Haiku) every unit -> Chinese, alongside the deep read

Verdicts map onto the existing 0-100 score so the UI, MCP, reports and thresholds keep working:
must_read 92-99, worth_reading 85-91, skim 60-84, skip 20-59 (position inside the band from
novelty + evidence + reusability). Papers at must_read / worth_reading get the deep read; the
deep read's verdict is final. score_reason keeps the {"stage1", "stage2"} shape plus "deep".
"""
import asyncio
import json
import re
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import defer
from sqlmodel import Session, select

from src.config import settings
from src.database import engine
from src.models import Author, Paper, PaperReading
from src.services import claude_budget, project_service, reading_service
from src.services.claude_runner import ClaudeRequest, ClaudeRunner
from src.services.pdf_service import pdf_service
from src.services.prompt_service import prompt_service
from src.services.settings_service import (TASK_STAGE1, TASK_STAGE2, TASK_SUMMARY, get_llm_config)
from src.utils import sanitize_text

TASK_TRANSLATE = "translate"
# Papers without stored text are fetched from arXiv before review; a few at a time keeps a big run
# (a backfill reviews hundreds) from tripping arXiv's per-IP throttling.
FULLTEXT_CONCURRENCY = 4
VERDICTS = ["must_read", "worth_reading", "skim", "skip"]
PUSH_VERDICTS = ("must_read", "worth_reading")
DEEP_MAX_FAILURES = 2      # after this many failed deep reads a paper is left to an on-demand read
DEEP_READ_CHUNK_SIZE = 20  # prepare + submit deep reads in bounded chunks to cap RAM and checkpoint progress
MAX_READING_UNITS = 400    # longer papers (huge tech reports) get a full-text read without the side-by-side guide
TRANSLATED_KINDS = ("para", "figure", "table")
BANDS = {"must_read": (92, 99), "worth_reading": (85, 91), "skim": (60, 84), "skip": (20, 59)}

# ---------------------------------------------------------------------------- schemas
_DIM = {"type": "integer", "enum": [0, 1, 2, 3, 4, 5]}
_STRS = {"type": "array", "items": {"type": "string"}}
_NSTR = {"type": ["string", "null"]}


def _obj(props: Dict[str, Any]) -> dict:
    return {"type": "object", "additionalProperties": False, "required": list(props), "properties": props}


SCREEN_SCHEMA = _obj({
    "main_contribution": {"type": "string"}, "matched_interest": {"type": "string"},
    "matched_section": {"type": "string", "enum": ["core", "strong", "angle", "excluded", "none"]},
    "relevance": _DIM, "one_line_reason": {"type": "string"},
})
REVIEW_SCHEMA = _obj({
    "strengths": _STRS, "weaknesses": _STRS, "risk_flags": _STRS,
    "relevance": _DIM, "novelty": _DIM, "evidence": _DIM, "reusability": _DIM,
    "verdict": {"type": "string", "enum": VERDICTS}, "one_line_reason": {"type": "string"},
    "affiliations": _STRS, "main_company": _NSTR, "main_university": _NSTR, "main_affiliation": _NSTR,
})
_FLAG = _obj({"id": {"type": "string"}, "span": {"type": "string"},
              "kind": {"type": "string", "enum": ["questionable", "big_claim"]}, "why": {"type": "string"}})
DEEP_SCHEMA = _obj({
    "verdict": {"type": "string", "enum": VERDICTS}, "verdict_change_reason": {"type": "string"},
    "relevance": _DIM, "novelty": _DIM, "evidence": _DIM, "reusability": _DIM,
    "one_line_reason": {"type": "string"}, "tldr": {"type": "string"},
    "notes": {"type": "array", "items": _obj({"ids": _STRS, "gist": {"type": "string"},
                                               "flags": {"type": "array", "items": _FLAG}})},
})
def screen_schema(project_names: List[str]) -> dict:
    if not project_names:
        return SCREEN_SCHEMA
    props = dict(SCREEN_SCHEMA["properties"])
    props["matched_projects"] = {"type": "array", "items": {"type": "string", "enum": sorted(project_names)}}
    return _obj(props)


def review_schema(project_names: List[str]) -> dict:
    if not project_names:
        return REVIEW_SCHEMA
    props = dict(REVIEW_SCHEMA["properties"])
    props["project_matches"] = {"type": "array", "items": _obj({
        "project": {"type": "string", "enum": sorted(project_names)}, "relevant": {"type": "boolean"},
        "reason": {"type": "string"}})}
    return _obj(props)


TRANSLATE_SCHEMA = _obj({"translations": {"type": "array", "items": _obj({"id": {"type": "string"}, "zh": {"type": "string"}})}})


# ---------------------------------------------------------------------------- helpers
def verdict_score(verdict: str, d: Dict[str, Any]) -> int:
    lo, hi = BANDS.get(verdict, BANDS["skip"])
    q = (int(d.get("novelty") or 0) + int(d.get("evidence") or 0) + int(d.get("reusability") or 0)) / 15
    return int(round(lo + q * (hi - lo)))


def _authors_str(p: Paper) -> str:
    a = p.authors_list
    return ", ".join(a[:8]) + (f" (+{len(a) - 8} more)" if len(a) > 8 else "")


def _profile() -> str:
    return settings.USER_PROFILE


def _reason(p: Paper) -> Dict[str, Any]:
    try:
        d = json.loads(p.score_reason) if p.score_reason else {}
        return d if isinstance(d, dict) else {}
    except json.JSONDecodeError:
        return {}


def score_to_verdict(score: Optional[int]) -> str:
    """Inverse of the verdict bands, for scores from the old two-stage pipeline."""
    s = int(score or 0)
    return "must_read" if s >= 92 else "worth_reading" if s >= 85 else "skim" if s >= 60 else "skip"


def provisional_review(p: Paper) -> Optional[Dict[str, Any]]:
    """
    The review a deep read starts from. A two-stage review from the old pipeline (0-100 score, quality /
    clarity, no verdict) is reused, not redone: its score is mapped to a verdict and quality stands in
    for evidence. None when the paper was never reviewed.
    """
    s2 = _reason(p).get("stage2")
    if not isinstance(s2, dict) or s2.get("error"):
        return None
    if s2.get("verdict") in VERDICTS:
        return s2
    return {"verdict": score_to_verdict(s2.get("score", p.score)), "relevance": s2.get("relevance", 0),
            "novelty": s2.get("novelty", 0), "evidence": s2.get("quality", 0), "reusability": 0,
            "one_line_reason": s2.get("one_line_reason") or "(review from the previous scoring pipeline)",
            "legacy": True}


def _important_ids(papers: Iterable[Paper]) -> set:
    """Papers with at least one author marked important (they skip the gates and get >= 90)."""
    with Session(engine) as s:
        names = {a.name for a in s.exec(select(Author).where(Author.is_important == True)).all()}  # noqa: E712
    if not names:
        return set()
    return {p.id for p in papers if any(n in names for n in p.authors_list)}


def _save(paper: Paper, **fields) -> None:
    with Session(engine) as s:
        db = s.get(Paper, paper.id)
        if not db:
            return
        for k, v in fields.items():
            setattr(db, k, v)
        db.updated_at = datetime.now()
        s.add(db)
        s.commit()
        for k, v in fields.items():
            setattr(paper, k, v)


def _verify_flags(notes: List[dict], units: List[dict]) -> None:
    text = {u["id"]: (u.get("text") or u.get("caption") or "") for u in units}
    norm = lambda t: re.sub(r"\s+", " ", t if isinstance(t, str) else "").strip()
    for n in notes:
        for f in n.get("flags", []):
            f["verified"] = bool(f.get("span")) and norm(f["span"]) in norm(text.get(f.get("id"), ""))


def _dicts(items: Any) -> List[dict]:
    """The dict elements of a list from a model answer (anything else in it is dropped)."""
    return [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []


def _strs(items: Any) -> List[str]:
    return [x for x in items if isinstance(x, str)] if isinstance(items, list) else []


def _need_object(d: Any) -> dict:
    """A structured answer must be a JSON object; anything else is a malformed result (see _guarded)."""
    if not isinstance(d, dict):
        raise ValueError(f"expected JSON object, got {type(d).__name__}")
    return d


# ---------------------------------------------------------------------------- request builders
def screen_request(p: Paper, model: str, projects: Optional[list] = None) -> ClaudeRequest:
    projects = projects or []
    return ClaudeRequest(
        key=f"screen:{p.id}", task=TASK_STAGE1, model=model, paper_id=p.id,
        schema=screen_schema([x.name for x in projects]),
        system=prompt_service.render_prompt("screen_system.jinja2", user_profile=_profile(),
                                            projects=project_service.prompt_block(projects)),
        user=prompt_service.render_prompt("screen_user.jinja2", paper=p), max_tokens=4000, effort="low")


def review_request(p: Paper, full_text: Optional[str], model: str, projects: Optional[list] = None,
                   candidates: Optional[List[str]] = None) -> ClaudeRequest:
    limit = settings.STAGE2_TEXT_CHAR_LIMIT
    ex = full_text[:limit] if full_text else None
    projects = projects or []
    return ClaudeRequest(
        key=f"review:{p.id}", task=TASK_STAGE2, model=model, paper_id=p.id,
        schema=review_schema([x.name for x in projects]),
        system=prompt_service.render_prompt("review_system.jinja2", user_profile=_profile(),
                                            projects=project_service.prompt_block(projects)),
        user=prompt_service.render_prompt(
            "review_user.jinja2", paper=p, authors_str=_authors_str(p), text_snippet=ex,
            truncated=bool(full_text) and len(full_text) > limit,
            visible_pct=round(100 * len(ex) / len(full_text)) if full_text else 100,
            candidate_projects=sorted(candidates or [])),
        max_tokens=16000)


def deep_request(p: Paper, review: Dict[str, Any], units: Optional[List[dict]], full_text: Optional[str],
                 model: str) -> ClaudeRequest:
    return ClaudeRequest(
        key=f"deep:{p.id}", task=TASK_SUMMARY, model=model, paper_id=p.id, schema=DEEP_SCHEMA,
        system=prompt_service.render_prompt("deep_system.jinja2", user_profile=_profile(),
                                            language=settings.SUMMARY_LANGUAGE),
        user=prompt_service.render_prompt(
            "deep_user.jinja2", paper=p, authors_str=_authors_str(p), review=SimpleNamespace(**review),
            units=units, full_text=(full_text or "")[:300_000] if not units else None),
        max_tokens=48000)


def translate_request(p: Paper, units: List[dict]) -> ClaudeRequest:
    return ClaudeRequest(
        key=f"translate:{p.id}", task=TASK_TRANSLATE, model=get_llm_config().translate_model, paper_id=p.id,
        schema=TRANSLATE_SCHEMA,
        system=prompt_service.render_prompt("translate_system.jinja2"),
        user=prompt_service.render_prompt("translate_user.jinja2", units=units), max_tokens=64000, effort="low")


# ---------------------------------------------------------------------------- text
async def _full_text(p: Paper) -> Optional[str]:
    if p.full_text:
        return p.full_text
    if not p.pdf_url:
        return None
    try:
        text = await pdf_service.extract_text_from_url(p.pdf_url)
    except Exception:
        text = None
    if text:
        _save(p, full_text=sanitize_text(text))
    return p.full_text


# ---------------------------------------------------------------------------- stages
async def screen(papers: List[Paper], runner: ClaudeRunner, log=None, batch=None,
                 keep: Iterable[str] = (), projects: Optional[list] = None) -> Dict[str, dict]:
    """Papers below SCREEN_MIN_RELEVANCE (and not in `keep`) become FILTERED; the rest stay NEW until
    reviewed, so a failed review is simply retried on the next run."""
    model = get_llm_config().stage1_model
    keep = set(keep)
    res = await runner.run([screen_request(p, model, projects) for p in papers], log, batch=batch)
    out = {}
    for p in papers:
        r = res.get(f"screen:{p.id}")
        if r is None or not r.ok:
            continue  # stays NEW; retried next run
        if await _guarded(log, "screen", p, _apply_screen, p, r.data, model, keep):
            out[p.id] = r.data
    return out


def _apply_screen(p: Paper, d: dict, model: str, keep) -> None:
    _need_object(d)
    d["relevance"] = int(d["relevance"])
    if "matched_projects" in d:
        d["matched_projects"] = _strs(d["matched_projects"])
    s1 = 20 * d["relevance"]
    reason = {"pipeline": "verdict", "stage1": {"model": model, "score": s1, **d}}
    passed = d["relevance"] >= settings.SCREEN_MIN_RELEVANCE or p.id in keep or bool(d.get("matched_projects"))
    _save(p, score_stage1=s1, score=s1, score_model=model, score_reason=json.dumps(reason, ensure_ascii=False),
          status="NEW" if passed else "FILTERED")


async def _guarded(log, stage: str, p: Paper, fn, *args) -> bool:
    """Apply one paper's result; a malformed result is logged and the paper stays where it was, so one
    bad answer never throws away the rest of a paid batch."""
    try:
        fn(*args)
        return True
    except Exception as e:
        await _say(log, f"  - {stage} result for {p.id} not applied: {type(e).__name__}: {e}")
        return False


async def review(papers: List[Paper], runner: ClaudeRunner, log=None, batch=None, projects: Optional[list] = None,
                 candidates: Optional[Dict[str, Dict[str, Optional[float]]]] = None,
                 important: Optional[set] = None) -> Dict[str, dict]:
    """candidates: {paper_id: {project_name: cosine or None}}; confirmed matches join the project.
    important: ids with an important author (looked up when None); they stay SCORED whatever the verdict."""
    model = get_llm_config().stage2_model
    candidates = candidates or {}
    important = _important_ids(papers) if important is None else set(important)
    sem = asyncio.Semaphore(FULLTEXT_CONCURRENCY)

    async def text_of(p):
        async with sem:
            try:
                return True, await _full_text(p)
            except Exception as e:   # e.g. its text could not be saved: only this paper waits for the next run
                await _say(log, f"  - Review of {p.id} skipped: {type(e).__name__}: {e}")
                return False, None
    fetched = await asyncio.gather(*(text_of(p) for p in papers))
    papers = [p for p, (ok, _) in zip(papers, fetched) if ok]
    texts = [t for ok, t in fetched if ok]
    res = await runner.run([review_request(p, t, model, projects, list(candidates.get(p.id, {})))
                            for p, t in zip(papers, texts)], log, batch=batch)
    out = {}
    for p, t in zip(papers, texts):
        r = res.get(f"review:{p.id}")
        if r is None or not r.ok:
            continue
        if await _guarded(log, "review", p, _apply_review, p, r.data, t, model, candidates.get(p.id, {}),
                          p.id in important):
            out[p.id] = r.data
    return out


def _apply_review(p: Paper, d: dict, text: Optional[str], model: str, cand: dict, important: bool = False) -> None:
    """Must Read / Worth Reading -> SCORED (waits for the deep read), else FILTERED. A paper by an important
    author always goes to SCORED: its deep read is owed whatever the review says (and _apply_deep lifts it
    to >= 90), so if this run cannot read it (cap, budget, a failure) a later run or the backlog still does."""
    _need_object(d)
    if "project_matches" in d:
        d["project_matches"] = _dicts(d["project_matches"])
    score = verdict_score(d["verdict"], d)
    reason = _reason(p)
    reason["stage2"] = {"model": model, "had_full_text": bool(text), "score": score, **d}
    fields = dict(score=score, score_model=model, score_reason=json.dumps(reason, ensure_ascii=False),
                  status="SCORED" if d["verdict"] in PUSH_VERDICTS or important else "FILTERED")
    if d.get("affiliations"):
        fields.update(affiliations=sanitize_text(json.dumps(d["affiliations"], ensure_ascii=False)),
                      main_company=sanitize_text(d.get("main_company")),
                      main_university=sanitize_text(d.get("main_university")),
                      main_affiliation=sanitize_text(d.get("main_affiliation")))
    _save(p, **fields)
    for m in _dicts(d.get("project_matches")):
        if m.get("relevant") and isinstance(m.get("project"), str) and m["project"] in cand:
            try:
                project_service.add_papers(m["project"], [p.id], source="auto", reason=m.get("reason"),
                                           similarity=cand[m["project"]])
            except ValueError:
                pass


async def deep_read(papers: List[Paper], runner: ClaudeRunner, log=None, batch=None,
                    final: bool = True, chunk_size: int = DEEP_READ_CHUNK_SIZE) -> Dict[str, dict]:
    """
    Full read + translation. With final=True (pipeline) the deep verdict sets the final score and
    status (SUMMARIZED when it clears SCORE_THRESHOLD); with final=False (on-demand) only the
    reading, summary and score_reason["deep"] are written.

    Processes `papers` in bounded chunks so peak RAM stays flat and completed papers are committed
    between chunks instead of lost if the container restarts mid-backlog.
    """
    if not papers:
        return {}
    step = max(1, int(chunk_size or DEEP_READ_CHUNK_SIZE))
    out: Dict[str, dict] = {}
    total_chunks = (len(papers) + step - 1) // step
    for idx in range(0, len(papers), step):
        chunk = papers[idx:idx + step]
        if total_chunks > 1:
            await _say(log, f"  - Deep-read chunk {idx // step + 1}/{total_chunks} ({len(chunk)} paper(s))...")
        out.update(await _deep_read_chunk(chunk, runner, log=log, batch=batch, final=final))
    return out


async def _deep_read_chunk(papers: List[Paper], runner: ClaudeRunner, log=None, batch=None,
                           final: bool = True) -> Dict[str, dict]:
    cfg = get_llm_config()
    model = cfg.summary_model
    reqs, ctx = [], {}
    for p in papers:
        rv = provisional_review(p) or {"verdict": "worth_reading", "relevance": 0, "novelty": 0, "evidence": 0,
                                       "reusability": 0, "one_line_reason": "(no provisional review)"}
        # Record PREPARING before parsing HTML/PDF so a hard process kill (OOM / native crash) leaves
        # a trace on the offending paper and reset_interrupted() can trip its failure counter.
        try:
            _upsert_reading(p.id, status="PREPARING", source=None, model=model, error=None)
            units = await reading_service.fetch_units(p.id, p.pdf_url)
            if units and len(units) > MAX_READING_UNITS:
                await _say(log, f"  - {p.id}: {len(units)} units, reading the full text instead")
                units = None
            text = None if units else await _full_text(p)
            paper_reqs = [deep_request(p, rv, units, text, model)] + ([translate_request(p, units)] if units else [])
            _upsert_reading(p.id, status="RUNNING", source="html" if units else "text", model=model,
                            units=reading_service.dumps(units) if units else None, error=None)
        except OperationalError as e:  # the database, not the paper: retried next run, not counted as a failure
            await _say(log, f"  - Deep read of {p.id} skipped: {type(e).__name__}: {e}")
            continue
        except Exception as e:  # one paper that cannot be prepared must not sink the whole batch
            await _say(log, f"  - Deep read of {p.id} skipped: {type(e).__name__}: {e}")
            await _guarded(log, "deep-read failure", p, _deep_failed, p, f"prepare: {type(e).__name__}: {e}")
            continue
        ctx[p.id] = (units, rv)
        reqs.extend(paper_reqs)
    res = await runner.run(reqs, log, batch=batch)
    translated = await _translate_gaps(papers, ctx, res, runner, log)
    important = _important_ids(papers) if final else set()
    out = {}
    for p in papers:
        if p.id not in ctx:
            continue
        units, rv = ctx[p.id]
        r = res.get(f"deep:{p.id}")
        if r is None or not r.ok:
            await _guarded(log, "deep-read failure", p, _deep_failed, p, r.error if r else "no result")
            continue
        try:
            out[p.id] = _apply_deep(p, dict(_need_object(r.data)), units, translated.get(p.id, {}), model, final,
                                    p.id in important, cfg.score_threshold)
        except Exception as e:
            await _say(log, f"  - deep result for {p.id} not applied: {type(e).__name__}: {e}")
            await _guarded(log, "deep-read failure", p, _deep_failed, p, f"apply: {type(e).__name__}: {e}")
    return out


def _apply_deep(p: Paper, d: dict, units, translations: Dict[str, str], model: str, final: bool,
                important: bool, threshold: int) -> dict:
    notes = _dicts(d.pop("notes", []))
    for n in notes:
        n["flags"] = _dicts(n.get("flags"))
    notes, translations = reading_service.normalize_reading(notes, translations)
    tl = d.pop("tldr", "")
    tl = tl.strip() if isinstance(tl, str) else ""
    summary = f"## TL;DR\n{tl}" if tl else ""
    if units:
        _verify_flags(notes, units)
    score = verdict_score(d["verdict"], d)
    reason = _reason(p)
    reason.pop("deep_failures", None)
    reason["deep"] = {"model": model, "score": score, **d}
    fields: Dict[str, Any] = dict(score_reason=json.dumps(reason, ensure_ascii=False),
                                  summary_personalized=sanitize_text(summary) or p.summary_personalized)
    if final:
        if important and score < 90:
            reason["boost"] = {"reason": "important_author", "from": score, "to": 90}
            fields["score_reason"] = json.dumps(reason, ensure_ascii=False)
            score = 90
        fields.update(score=score, score_model=model, status="SUMMARIZED" if score >= threshold else "FILTERED")
    _save(p, **fields)
    _upsert_reading(p.id, status="DONE", notes=json.dumps(notes, ensure_ascii=False),
                    translations=json.dumps(translations, ensure_ascii=False),
                    deep=json.dumps(reason["deep"], ensure_ascii=False), error=None)
    return reason["deep"]


def _translations(r) -> Dict[str, str]:
    """{unit id: translation} from a translate result: {"translations": [...]} or, defensively, a bare
    list of {"id", "zh"} items; malformed items are skipped."""
    if r is None or not r.ok:
        return {}
    data = r.data
    items = data.get("translations") if isinstance(data, dict) else data
    out: Dict[str, str] = {}
    for t in _dicts(items):
        uid = reading_service.unit_id(t.get("id"))   # "[P3]" -> "P3"
        if uid and isinstance(t.get("zh"), str) and t["zh"]:
            out[uid] = t["zh"]
    return out


async def _translate_gaps(papers, ctx, res, runner: ClaudeRunner, log=None) -> Dict[str, Dict[str, str]]:
    """
    Translations per paper. The translator sometimes stops early with a well-formed but partial list;
    the units it left out are sent once more, in real time.
    """
    out, again = {}, []
    for p in papers:
        units = ctx.get(p.id, (None, None))[0]
        if not units:
            continue
        out[p.id] = _translations(res.get(f"translate:{p.id}"))
        missing = [u for u in units if u["kind"] in TRANSLATED_KINDS and u["id"] not in out[p.id]]
        if missing:
            again.append(translate_request(p, missing))
    if again:
        await _say(log, f"  - Translating the units left out of {len(again)} paper(s) again")
        more = await runner.run(again, log, batch=False)
        for pid in out:
            out[pid].update(_translations(more.get(f"translate:{pid}")))
    return out


def _deep_failed(p: Paper, error: str) -> None:
    """Mark the reading as failed and count the failure; see DEEP_MAX_FAILURES."""
    reason = _reason(p)
    reason["deep_failures"] = int(reason.get("deep_failures", 0)) + 1
    _save(p, score_reason=json.dumps(reason, ensure_ascii=False))
    _upsert_reading(p.id, status="ERROR", error=(error or "")[:500])


def deep_failures(p: Paper) -> int:
    return int(_reason(p).get("deep_failures", 0))


def _upsert_reading(paper_id: str, **fields) -> None:
    with Session(engine) as s:
        row = s.get(PaperReading, paper_id) or PaperReading(paper_id=paper_id)
        for k, v in fields.items():
            setattr(row, k, v)
        row.updated_at = datetime.now()
        s.add(row)
        s.commit()


# ---------------------------------------------------------------------------- orchestration
class BudgetExceeded(RuntimeError):
    pass


async def _say(log, msg):
    if log:
        await log(msg)
    else:
        print(msg)


def select_for_deep(papers: List[Paper], limit: Optional[int] = None) -> List[Paper]:
    """Most valuable first: must_read before worth_reading, then by score (id as the tie-break). Skips
    papers whose deep read already failed DEEP_MAX_FAILURES times. `limit` None = all of them; an int
    (e.g. what the budget affords, possibly 0) is a hard count."""
    rank = {"must_read": 0, "worth_reading": 1}

    def key(p):
        v = (provisional_review(p) or {}).get("verdict")
        return (rank.get(v, 2), -(p.score or 0))
    papers = [p for p in papers if deep_failures(p) < DEEP_MAX_FAILURES]   # failed twice: on-demand only
    ranked = sorted(sorted(papers, key=lambda p: p.id, reverse=True), key=key)
    return ranked if limit is None else ranked[:max(0, limit)]


def deep_cap(n: int, limit: Optional[int] = None) -> int:
    """
    How many of n waiting deep reads to run now: what the budget affords, further capped by `limit`
    when it is a positive number. `limit` None / <= 0 means no per-run cap (DEEP_READ_MAX_PER_RUN=0,
    the default: the monthly budget alone governs).
    """
    afford = claude_budget.affordable("deep", n)
    return afford if limit is None or limit <= 0 else min(limit, afford)


def stage1_of(p: Paper) -> Optional[dict]:
    """
    The screen result a NEW paper already has (its review was deferred or failed), or None when it
    needs screening: a verdict-pipeline stage1 dict without an error and with a relevance tier.
    """
    r = _reason(p)
    s1 = r.get("stage1")
    if r.get("pipeline") != "verdict" or not isinstance(s1, dict) or s1.get("error"):
        return None
    try:
        rel = int(s1["relevance"])
    except (KeyError, TypeError, ValueError):
        return None
    return {**s1, "relevance": rel}


def _max_sim(hits) -> float:
    """Best cosine of [(project, cosine)] or {project: cosine or None}; 0 without one."""
    pairs = hits.items() if isinstance(hits, dict) else (hits or ())
    return max((float(s) for _, s in pairs if s is not None), default=0.0)


_EPOCH = datetime(1970, 1, 1)


def _by_priority(papers: List[Paper], important: set, emb: Dict[str, Any], first=None) -> List[Paper]:
    """
    Deterministic order for the budget cut: (`first(p)` when given, e.g. -relevance), important authors,
    project candidates (closest embedding first), newest publication (undated last), then id descending.
    `emb`: {paper_id: [(project, cosine)]} or {paper_id: {project: cosine or None}}.
    """
    def key(p):
        ts = (p.published_at.replace(tzinfo=None) - _EPOCH).total_seconds() if p.published_at else 0.0
        return ((first(p),) if first else ()) + (
            p.id not in important, p.id not in emb, -_max_sim(emb.get(p.id)), p.published_at is None, -ts)
    return sorted(sorted(papers, key=lambda p: p.id, reverse=True), key=key)


async def run_pipeline(papers: List[Paper], runner: Optional[ClaudeRunner] = None, log=None,
                       batch: Optional[bool] = None, deep_limit: Optional[int] = None,
                       done_ids: Optional[List[str]] = None, rescreen: bool = False) -> Dict[str, int]:
    """
    Screen -> review -> deep read for NEW papers (user-scored papers are skipped). Every stage is
    sized against the Claude budget first; whatever does not fit stays NEW / SCORED for the next run.
    When the budget cuts a stage, important authors and project candidates go first, then the newest.

    A NEW paper that already passed the screen (its review was deferred or failed) is not screened
    again: its stored stage1 goes straight to the review gate. `rescreen=True` screens every paper
    afresh (explicit re-scores: re-score-date, force_rescore, backfill of old-pipeline papers).
    `deep_limit` caps the deep reads of this call (default DEEP_READ_MAX_PER_RUN; <= 0 = budget only).
    Ids whose deep read completed are appended to `done_ids` (the nightly run record's key papers).
    """
    runner = runner or ClaudeRunner()
    papers = [p for p in papers if p.user_score is None]
    stats = {"screened": 0, "reviewed": 0, "deep_read": 0, "deferred": 0, "project_candidates": 0}
    if not papers:
        return stats
    projects = project_service.active_projects()
    active = {x.name for x in projects}
    carried: Dict[str, dict] = {}
    if not rescreen:
        for p in papers:
            s1 = stage1_of(p) if p.status == "NEW" else None
            if s1 is not None:
                s1["matched_projects"] = [n for n in _strs(s1.get("matched_projects")) if n in active]
                carried[p.id] = s1
    fresh = [p for p in papers if p.id not in carried]
    important = _important_ids(papers)
    emb = await project_service.embedding_candidates([p.id for p in papers], projects) if projects else {}
    fresh = _by_priority(fresh, important, emb)
    n = claude_budget.affordable("screen", len(fresh))
    if n < len(fresh):
        await _say(log, f"Budget: screening {n} of {len(fresh)} papers ({claude_budget.status()})")
        stats["deferred"] += len(fresh) - n
        fresh = fresh[:n]
    if carried:
        await _say(log, f"Screen: {len(carried)} paper(s) already screened (review pending), not screened again")
    pool = fresh + [p for p in papers if p.id in carried]
    if not pool:
        return stats
    in_pool = {p.id for p in pool}
    emb = {pid: hits for pid, hits in emb.items() if pid in in_pool}
    s = await screen(fresh, runner, log, batch, keep=important | set(emb), projects=projects) if fresh else {}
    stats["screened"] = len(s)
    s1 = {**carried, **s}
    # project candidates from both routes: {paper_id: {project: cosine or None}}
    cand: Dict[str, Dict[str, Optional[float]]] = {}
    for pid, hits in emb.items():
        cand.setdefault(pid, {}).update({name: sim for name, sim in hits})
    for pid, d in s1.items():
        for name in _strs(d.get("matched_projects")):
            cand.setdefault(pid, {}).setdefault(name, None)
    stats["project_candidates"] = len(cand)
    gate = lambda p: (s1[p.id]["relevance"] >= settings.SCREEN_MIN_RELEVANCE or p.id in important or p.id in cand)
    to_review = [p for p in pool if p.id in s1 and gate(p)]
    for p in pool:   # an earlier pass no longer holds (project gone, gate raised): filtered, as a fresh screen would
        if p.id in carried and not gate(p):
            await _guarded(log, "gate", p, lambda p=p: _save(p, status="FILTERED"))
    to_review = _by_priority(to_review, important, cand, first=lambda p: -s1[p.id]["relevance"])
    n = claude_budget.affordable("review", len(to_review))
    if n < len(to_review):
        await _say(log, f"Budget: reviewing {n} of {len(to_review)} papers; the rest stay NEW")
        stats["deferred"] += len(to_review) - n
        to_review = to_review[:n]
    await _say(log, f"Screen: {len(s)} scored, {len(to_review)} go to review")
    rv = await review(to_review, runner, log, batch, projects=projects, candidates=cand, important=important)
    stats["reviewed"] = len(rv)
    to_deep = [p for p in to_review if p.id in rv and (rv[p.id]["verdict"] in PUSH_VERDICTS or p.id in important)]
    limit = deep_limit if deep_limit is not None else settings.DEEP_READ_MAX_PER_RUN
    chosen = select_for_deep(to_deep, deep_cap(len(to_deep), limit))
    if len(chosen) < len(to_deep):
        await _say(log, f"Deep read: {len(chosen)} of {len(to_deep)} this run (cap / budget); the rest stay SCORED")
        stats["deferred"] += len(to_deep) - len(chosen)
    await _say(log, f"Review: {len(rv)} reviewed, {len(chosen)} go to deep read")
    dr = await deep_read(chosen, runner, log, batch, final=True)
    stats["deep_read"] = len(dr)
    if done_ids is not None:
        done_ids.extend(dr)
    return stats


async def deep_read_on_demand(paper_id: str, log=None) -> Optional[dict]:
    """Deep read one paper now (real time), reviewing it first if it has no review yet."""
    with Session(engine) as s:
        p = s.get(Paper, paper_id)
    if p is None:
        return None
    if claude_budget.affordable("deep", 3) < 3:   # real time costs ~2x batch; keep a margin
        raise BudgetExceeded(f"Budget nearly used up: {claude_budget.status()}")
    runner = ClaudeRunner(use_batch=False)
    if provisional_review(p) is None:   # never reviewed (old two-stage reviews are reused)
        await review([p], runner, log, batch=False)
    with Session(engine) as s:
        p = s.get(Paper, paper_id)
    # a paper still waiting for its deep read (SCORED) gets its final verdict here, so the nightly run
    # does not read it a second time and the next digest pushes it
    res = await deep_read([p], runner, log, batch=False, final=p.status == "SCORED")
    return res.get(paper_id)


def get_reading(paper_id: str) -> Optional[dict]:
    with Session(engine) as s:
        row = s.get(PaperReading, paper_id)
    if row is None:
        return None
    load = lambda v, default: json.loads(v) if v else default
    # readings stored before ids were normalised may carry "[P3]" keys; repair them on read
    units = load(row.units, [])
    notes, translations = reading_service.normalize_reading(load(row.notes, []), load(row.translations, {}))
    if units:
        _verify_flags(notes, units)
    return {"paper_id": row.paper_id, "status": row.status, "source": row.source, "model": row.model,
            "error": row.error, "units": units, "notes": notes,
            "translations": translations, "deep": load(row.deep, None),
            "updated_at": row.updated_at.isoformat() if row.updated_at else None}


# ---------------------------------------------------------------------------- backfill
BACKFILL: Dict[str, Any] = {"running": False}


def is_verdict_scored(p: Paper) -> bool:
    try:
        r = json.loads(p.score_reason or "{}")
    except json.JSONDecodeError:
        return False
    return isinstance(r, dict) and r.get("pipeline") == "verdict"


async def backfill(start, end, deep_limit: int = 200,
                   runner: Optional[ClaudeRunner] = None, log=None) -> Dict[str, Any]:
    """
    Run the verdict pipeline over past days, newest first, one day per set of batches: papers the
    old pipeline scored get screen -> review -> deep read; papers this pipeline already reviewed but
    never deep-read get their deep read. `deep_limit` caps deep reads per day (<= 0 = budget only);
    the monthly budget always applies.
    """
    from datetime import timedelta
    from src.services.usage_service import cost_since
    runner = runner or ClaudeRunner()
    began = datetime.now()
    st = BACKFILL
    st.update(running=True, started_at=began.isoformat(), start=str(start), end=str(end),
              days={}, spent=0.0)
    try:
        day = end
        while day >= start:
            st["spent"] = round(cost_since(began) or 0.0, 4)
            lo, hi = datetime.combine(day, datetime.min.time()), datetime.combine(day, datetime.max.time())
            with Session(engine) as s:
                papers = s.exec(select(Paper).where(Paper.published_at >= lo, Paper.published_at <= hi,
                                                    Paper.user_score == None)).all()  # noqa: E711
            old = [p for p in papers if not is_verdict_scored(p)]
            waiting = [p for p in papers if is_verdict_scored(p) and p.status == "SCORED"]
            await _say(log, f"Backfill {day}: {len(old)} to re-run, {len(waiting)} waiting for a deep read")
            try:
                stats = await run_pipeline(old, runner, log=log, deep_limit=deep_limit, rescreen=True) if old else {}
                if waiting:
                    cap = deep_cap(len(waiting), deep_limit)
                    done = await deep_read(select_for_deep(waiting, cap), runner, log, final=True)
                    stats["deep_read"] = stats.get("deep_read", 0) + len(done)
            except BudgetExceeded:
                raise
            except Exception as e:  # move on to the next day; a re-run picks this one up again
                await _say(log, f"Backfill {day} failed: {type(e).__name__}: {e}")
                stats = {"error": f"{type(e).__name__}: {e}"[:500]}
            st["days"][str(day)] = stats
            day -= timedelta(days=1)
        st["spent"] = round(cost_since(began) or 0.0, 4)
        await _say(log, f"Backfill finished: ${st['spent']:.2f} spent")
        return st
    finally:
        st.update(running=False, finished_at=datetime.now().isoformat())


# ---------------------------------------------------------------------------- run lock / backlog
# One pipeline run at a time: the nightly run, a manual run and a backfill would otherwise pick the
# same NEW / SCORED papers and pay for them twice.
RUN_LOCK = asyncio.Lock()


def reset_interrupted() -> int:
    """
    At startup: readings left PREPARING / RUNNING / PENDING by a restart can never finish; mark them
    failed. A paper still in PREPARING died while parsing HTML/PDF, so count it toward deep_failures
    so a poison-pill paper moves to deep_gave_up after DEEP_MAX_FAILURES crashes instead of looping.
    """
    with Session(engine) as s:
        rows = s.exec(select(PaperReading).where(PaperReading.status.in_(["PREPARING", "RUNNING", "PENDING"]))).all()
        crashed_prepare = [row.paper_id for row in rows if row.status == "PREPARING"]
        now = datetime.now()
        for row in rows:
            row.error = ("interrupted during prepare by a restart" if row.status == "PREPARING"
                         else "interrupted by a restart")
            row.status = "ERROR"
            row.updated_at = now
            s.add(row)
        for pid in crashed_prepare:
            p = s.get(Paper, pid)
            if p is not None:
                reason = _reason(p)
                reason["deep_failures"] = int(reason.get("deep_failures", 0)) + 1
                p.score_reason = json.dumps(reason, ensure_ascii=False)
                p.updated_at = now
                s.add(p)
        s.commit()
    return len(rows)


def backlog() -> Dict[str, Any]:
    """
    Papers the pipeline still owes work on, for the digest and the home page:
    deep_retry   - deep read failed, retried on the next run
    deep_gave_up - deep read failed DEEP_MAX_FAILURES times; needs an on-demand read
    deep_waiting - reviewed as worth reading (or by an important author), waiting for a deep-read slot
                   (budget, or the optional DEEP_READ_MAX_PER_RUN cap)
    review_pending - passed the screen, review missing (failed or deferred); the next run reviews it
                     from its stored screen result (see stage1_of) without screening it again
    screen_pending - not screened yet (failed, deferred, or fetched since the last run)
    """
    with Session(engine) as s:
        light = defer(Paper.full_text)
        scored = s.exec(select(Paper).where(Paper.status == "SCORED", Paper.user_score == None).options(light)).all()  # noqa: E711
        new = s.exec(select(Paper).where(Paper.status == "NEW", Paper.user_score == None).options(light)).all()  # noqa: E711
        ids = [p.id for p in scored]
        readings = {r.paper_id: r for r in s.exec(select(PaperReading).where(PaperReading.paper_id.in_(ids))).all()} if ids else {}

    def item(p: Paper, error: Optional[str] = None) -> dict:
        r = readings.get(p.id)
        return {"id": p.id, "title": p.title, "published_at": p.published_at.isoformat() if p.published_at else None,
                "verdict": (provisional_review(p) or {}).get("verdict"), "score": p.score,
                "failures": deep_failures(p), "error": error,
                "failed_at": r.updated_at.isoformat() if r and r.status == "ERROR" and r.updated_at else None}

    order = lambda p: ({"must_read": 0, "worth_reading": 1}.get((provisional_review(p) or {}).get("verdict"), 2),
                       -(p.score or 0))
    out = {"deep_retry": [], "deep_gave_up": [], "deep_waiting": [], "review_pending": [], "screen_pending": 0}
    for p in sorted(scored, key=order):
        n, r = deep_failures(p), readings.get(p.id)
        err = (r.error if r is not None and r.status == "ERROR" else None) or ("deep read failed" if n else None)
        key = "deep_gave_up" if n >= DEEP_MAX_FAILURES else "deep_retry" if n else "deep_waiting"
        out[key].append(item(p, err))
    for p in new:
        if stage1_of(p) is not None:
            out["review_pending"].append(item(p))
        else:
            out["screen_pending"] += 1
    return out
