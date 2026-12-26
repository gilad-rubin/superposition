"""A deterministic graph whose only job is to exercise resolutions and pins."""

from __future__ import annotations

import re

from hypergraph import Graph, node
from hypster import HP


SNIPPETS = (
    "Check the refund amount before approval.",
    "Record ticket status after resolution.",
    "Escalate persistent outage reports to the on-call engineer.",
)


@node(output_name="query_terms")
def split_query(query: str, splitter: str) -> list[str]:
    if splitter == "words":
        return re.findall(r"[a-z]+", query.lower())
    return [part.strip().lower() for part in query.split("|") if part.strip()]


@node(output_name="ranked_snippets")
def rank_snippets(query_terms: list[str], top_k: int, minimum_score: int) -> list[str]:
    scored = [
        (sum(term in snippet.lower() for term in query_terms), snippet)
        for snippet in SNIPPETS
    ]
    ranked = [
        snippet
        for score, snippet in sorted(scored, key=lambda item: (-item[0], item[1]))
        if score >= minimum_score
    ]
    return ranked[:top_k]


def demo_qa_space(hp: HP) -> Graph:
    """Split a query, score fixed snippets, and return the top deterministic matches."""
    splitter = hp.select(
        ["words", "phrases"], name="splitter", default="words", options_only=True
    )
    if splitter == "words":
        top_k = hp.int(2, name="top_k", min=1, max=len(SNIPPETS))
        minimum_score = hp.int(
            1, name="word_minimum_score", min=0, metadata={"branch": "splitter=words"}
        )
    else:
        top_k = hp.int(1, name="top_k", min=1, max=1)
        minimum_score = hp.int(
            1,
            name="phrase_minimum_score",
            min=0,
            metadata={"branch": "splitter=phrases"},
        )
    return Graph([split_query, rank_snippets], name="demo_qa").bind(
        splitter=splitter,
        top_k=top_k,
        minimum_score=minimum_score,
    )
