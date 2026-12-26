"""Tests for the compact paper views, mainly the tl;dr extraction."""
from src.services.paper_views import summary_tldr

STRUCTURED = (
    "## TL;DR\nA streaming distillation framework that extends context 2-10x.\n\n"
    "## Problem\nStudent-teacher mismatch in streaming video generation.\n"
)
LEGACY = "## Problem\nSolves X.\n\n## Method Summary\nDoes Y with Z.\n"


def test_tldr_section_extracted():
    assert summary_tldr(STRUCTURED) == "A streaming distillation framework that extends context 2-10x."


def test_tldr_section_never_leaks_headings():
    assert "##" not in summary_tldr(STRUCTURED, 20)


def test_legacy_summary_falls_back_to_stripped_text():
    assert summary_tldr(LEGACY).startswith("Solves X.")
    assert "##" not in summary_tldr(LEGACY)


def test_tldr_truncates_with_ellipsis():
    out = summary_tldr(STRUCTURED, 20)
    assert len(out) == 21 and out.endswith("…")


def test_tldr_variant_heading_and_empty():
    assert summary_tldr("## TLDR\nShort one.\n## Problem\nP.") == "Short one."
    assert summary_tldr(None) == ""
    assert summary_tldr("") == ""


# ---------------------------------------------------------------------------- reason / picks
import json
from datetime import datetime

from src.models import Paper
from src.services.paper_views import is_boosted, is_pick, one_line_reason, paper_verdict, pick_label, pick_rank

BOOST = {"reason": "important_author", "from": 79, "to": 90}


def _p(pid="2612.00001", status="SUMMARIZED", score=90, **reason):
    return Paper(id=pid, title="T", authors="[]", summary_generic="", published_at=datetime(2026, 12, 1),
                 category_primary="cs.CV", all_categories="[]", pdf_url="", status=status, score=score,
                 score_reason=json.dumps(reason) if reason else None)


def test_one_line_reason_prefers_the_deep_read():
    s1, s2 = {"one_line_reason": "screen"}, {"verdict": "worth_reading", "one_line_reason": "review"}
    deep = {"verdict": "skim", "one_line_reason": "deep read revised it"}
    assert one_line_reason(_p(stage1=s1, stage2=s2, deep=deep)) == "deep read revised it"
    assert one_line_reason(_p(stage1=s1, stage2=s2)) == "review"
    assert one_line_reason(_p(stage1=s1)) == "screen"
    assert one_line_reason(_p()) == ""


def test_is_pick_covers_verdicts_and_the_important_author_boost():
    must = _p("a", score=95, deep={"verdict": "must_read"})
    worth = _p("b", score=88, stage2={"verdict": "must_read"}, deep={"verdict": "worth_reading"})
    boosted = _p("c", score=90, deep={"verdict": "skim"}, boost=BOOST)
    legacy = _p("d", status="PUSHED", score=86, stage2={"verdict": "worth_reading"})
    assert all(is_pick(p) for p in (must, worth, boosted, legacy))
    assert paper_verdict(worth) == "worth_reading" and is_boosted(boosted) and not is_boosted(must)
    assert not is_pick(_p("e", score=90, deep={"verdict": "skim"}))                       # no boost record
    assert not is_pick(_p("f", status="SCORED", score=90, stage2={"verdict": "must_read"}))  # deep read pending
    assert not is_pick(_p("g", score=80, deep={"verdict": "skim"}, boost=BOOST))          # under the threshold
    assert is_pick(_p("g", score=80, deep={"verdict": "skim"}, boost=BOOST), threshold=80)
    ordered = sorted([boosted, worth, legacy, must], key=pick_rank)
    assert [p.id for p in ordered] == ["a", "b", "d", "c"]
    assert [pick_label(p) for p in ordered] == ["Must Read", "Worth Reading", "Worth Reading", "Important author"]
