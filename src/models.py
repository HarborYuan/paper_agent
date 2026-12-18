from datetime import datetime, timezone
from typing import Optional, List
from sqlmodel import SQLModel, Field, Column, LargeBinary
import json

class Paper(SQLModel, table=True):
    id: str = Field(primary_key=True)  # arXiv ID
    title: str
    authors: str  # JSON list
    summary_generic: str
    published_at: datetime = Field(index=True)
    category_primary: str
    all_categories: str  # JSON list
    pdf_url: str

    full_text: Optional[str] = Field(default=None)

    affiliations: Optional[str] = None # JSON list
    main_company: Optional[str] = None
    main_university: Optional[str] = None
    main_affiliation: Optional[str] = None

    score: Optional[int] = None            # Final score (stage 2 if it ran, else stage 1; user_score overrides)
    score_stage1: Optional[int] = None     # Cheap first-pass screening score
    score_model: Optional[str] = None      # Model that produced the final AI score
    user_score: Optional[int] = None # Manually set by user, takes precedence
    score_reason: Optional[str] = None # JSON with details ({"stage1": {...}, "stage2": {...}})
    summary_personalized: Optional[str] = None

    status: str = "NEW" # NEW, SCORED, FILTERED, SUMMARIZED, PUSHED, ERROR

    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)

    @property
    def authors_list(self) -> List[str]:
        if not self.authors:
            return []
        try:
            return json.loads(self.authors)
        except json.JSONDecodeError:
            # Fallback for malformed JSON (e.g. unescaped quotes in names like O"Regan")
            # Split by '", "' delimiter and strip surrounding brackets/quotes
            parts = self.authors.strip('[]').split('", "')
            return [p.strip('"') for p in parts if p.strip('"')]


class Project(SQLModel, table=True):
    """
    A research project that collects papers. New papers are recalled for it by embedding similarity
    (seed papers + description) and by the screen model; the reviewer confirms each match.
    """
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(index=True, sa_column_kwargs={"unique": True})
    description: str = ""
    keywords: Optional[str] = None          # JSON list
    active: bool = True                     # inactive projects are not used for recall
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)


class ProjectPaper(SQLModel, table=True):
    project_id: int = Field(primary_key=True)
    paper_id: str = Field(primary_key=True)
    source: str = "auto"                    # seed | manual | auto (recalled + confirmed by the reviewer)
    reason: Optional[str] = None
    similarity: Optional[float] = None
    added_at: datetime = Field(default_factory=datetime.now)


class HotSignal(SQLModel, table=True):
    """Hugging Face Daily Papers popularity of a paper (upvotes / GitHub stars), refreshed nightly."""
    paper_id: str = Field(primary_key=True)
    upvotes: int = 0
    github_stars: int = 0
    hf_date: Optional[str] = None           # daily-papers date it was listed on
    ai_summary: Optional[str] = None        # HF's one-line summary (fallback TL;DR)
    github_repo: Optional[str] = None
    first_seen: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)
    pushed_at: Optional[datetime] = None    # legacy: sent in the retired Lark Hot section


class PaperReading(SQLModel, table=True):
    """
    Deep read of one paper (verdict pipeline): the paper split into reading units
    (paragraphs / equations / figures / tables), the reviewer's per-group Chinese gist and
    claim flags, and a full Chinese translation of every unit. Rendered at /read/{paper_id}.
    """
    paper_id: str = Field(primary_key=True)
    status: str = "PENDING"                 # PENDING | RUNNING | DONE | ERROR
    source: Optional[str] = None            # "html" (arXiv LaTeXML units) | "text" (PDF text only, no units)
    units: Optional[str] = None             # JSON list of units
    notes: Optional[str] = None             # JSON list of {ids, gist, flags:[{id, span, kind, why, verified}]}
    translations: Optional[str] = None      # JSON {unit_id: zh}
    deep: Optional[str] = None              # JSON: final verdict + dimensions + reason
    model: Optional[str] = None
    error: Optional[str] = None
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)


class SchemaVersion(SQLModel, table=True):
    id: int = Field(primary_key=True, default=1)
    version: int
    updated_at: datetime = Field(default_factory=datetime.now)

class Author(SQLModel, table=True):
    name: str = Field(primary_key=True)
    bio: Optional[str] = None
    website: Optional[str] = None
    affiliation: Optional[str] = None
    is_important: bool = Field(default=False)
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)


class LLMUsage(SQLModel, table=True):
    """
    One row per LLM call. Used for real-cost accounting and for estimating
    per-task token volumes when previewing a model switch.
    """
    id: Optional[int] = Field(default=None, primary_key=True)
    paper_id: Optional[str] = Field(default=None, index=True)
    task: str = Field(index=True)   # score_stage1 | score_stage2 | summarize | affiliation
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cost: Optional[float] = None    # USD, as reported by OpenRouter (or estimated from list price)
    cost_estimated: bool = False    # True if cost was computed from list price rather than reported
    latency_ms: Optional[int] = None
    success: bool = True
    created_at: datetime = Field(default_factory=datetime.now, index=True)


class PaperEmbedding(SQLModel, table=True):
    """
    One embedding vector per paper (title + abstract), stored as little-endian float32 bytes.
    `model` / `dim` are recorded so a model switch is detectable (rows of other models are ignored
    by the in-memory index and re-embedded by the backfill task).
    """
    paper_id: str = Field(primary_key=True)
    model: str = Field(index=True)
    dim: int
    vector: bytes = Field(sa_column=Column(LargeBinary, nullable=False))
    created_at: datetime = Field(default_factory=datetime.now)


class BibEntry(SQLModel, table=True):
    """
    The user's BibTeX library: one entry per arXiv paper (independent of the scoring pipeline, so any
    arXiv id can be cited). No automatic venue lookup — the agent checks venues (MCP) and writes the
    verdict back; see services/bibtex_service.py.
    """
    paper_id: str = Field(primary_key=True)         # arXiv id, no version
    cite_key: str = Field(index=True, unique=True)  # stable across venue updates
    title: str
    authors: str                                    # JSON list — as on arXiv (refreshed from the API)
    published_authors: Optional[str] = None         # JSON list — as in the official version (agent; published only)
    arxiv_year: int
    status: str = "unchecked"                       # unchecked | preprint (checked, not published) | published
    venue_type: Optional[str] = None                # conference | journal (published only)
    venue: Optional[str] = None                     # "CVPR", "IEEE TPAMI", or a full journal name
    venue_year: Optional[int] = None
    evidence: Optional[str] = None                  # where the agent confirmed it (URL / note)
    checked_at: Optional[datetime] = None           # when the agent last checked
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)


def utcnow() -> datetime:
    """Naive UTC now (SQLite keeps no offset); serialise with +00:00."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class PipelineRun(SQLModel, table=True):
    """
    One row per nightly cycle (run_worker: scheduled or the manual "Fetch New"); backfills and single-paper
    processing are not runs. Times are naive UTC. Exposed at GET /api/pipeline/last-run.
    """
    id: Optional[int] = Field(default=None, primary_key=True)
    trigger: str = Field(default="scheduled", index=True)   # scheduled | manual
    status: str = "running"                 # running | ok | failed | interrupted (a restart killed it)
    started_at: datetime = Field(default_factory=utcnow)
    finished_at: Optional[datetime] = None
    fetch_error: Optional[str] = None       # arXiv fetch failed; the run still processed pending papers
    error: Optional[str] = None             # "<ExceptionType>: <message>" when the cycle raised
    fetched: int = 0                        # new papers saved
    scored: int = 0
    reviewed: int = 0
    deep_read: int = 0
    key: int = 0                            # len(key_paper_ids)
    key_paper_ids: Optional[str] = None     # JSON list: deep-read in this run, SUMMARIZED, Must Read / Worth Reading
    cost_usd: Optional[float] = None
