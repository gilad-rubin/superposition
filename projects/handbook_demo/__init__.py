"""The deterministic handbook demo for Slice 1."""

from projects.handbook_demo.demo import demo_qa_space
from projects.handbook_demo.client import HandbookSession, HandbookRunnable
from projects.handbook_demo.evaluate import (
    HandbookJudge,
    content_with_case,
    handbook_judge_space,
)
from projects.handbook_demo.ingest import (
    kb_retrieval_space,
    page_index_space,
    runbook_ingest_space,
)
from projects.handbook_demo.pdf import synthetic_2026_pdf, text_pdf_bytes
from projects.handbook_demo.serve import (
    CITE_SOURCES_INSTRUCTION,
    HandbookAgent,
    handbook_agent_space,
    load_serving_profile,
    split_serving_profile,
)

__all__ = [
    "CITE_SOURCES_INSTRUCTION",
    "HandbookAgent",
    "HandbookSession",
    "HandbookJudge",
    "HandbookRunnable",
    "content_with_case",
    "handbook_agent_space",
    "handbook_judge_space",
    "demo_qa_space",
    "kb_retrieval_space",
    "load_serving_profile",
    "page_index_space",
    "runbook_ingest_space",
    "split_serving_profile",
    "synthetic_2026_pdf",
    "text_pdf_bytes",
]
