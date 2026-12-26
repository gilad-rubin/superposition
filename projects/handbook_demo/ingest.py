"""Deterministic local preparation graphs for the runbook knowledge base."""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO

from hypergraph import FunctionNode, Graph, node
from hypster import HP
from pydantic import BaseModel, ConfigDict
from pypdf import PdfReader

from projects.handbook_demo.embedding import SeededHashEmbedder
from projects.handbook_demo.records import DocumentPage


class IndexRow(BaseModel):
    """One prepared page crossing from the graph to durable index storage."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    page_number: int
    text: str
    vector: list[float]


class PdfTextExtractor:
    """Extract the embedded text layer from a real PDF without network access."""

    def extract_pages(self, pdf_bytes: bytes) -> list[DocumentPage]:
        reader = PdfReader(BytesIO(pdf_bytes))
        pages = [
            DocumentPage(page_number=number, text=(page.extract_text() or "").strip())
            for number, page in enumerate(reader.pages, start=1)
        ]
        if not pages:
            raise ValueError("PDF contains no pages")
        empty = [page.page_number for page in pages if not page.text]
        if empty:
            raise ValueError(f"PDF pages have no extractable text: {empty}")
        return pages


@node(output_name="index_row")
def embed_page(page: DocumentPage, embedder: SeededHashEmbedder) -> IndexRow:
    return IndexRow(
        page_number=page.page_number,
        text=page.text,
        vector=embedder.embed_text(page.text),
    )


def local_a_embedder_config(hp: HP) -> SeededHashEmbedder:
    seed = hp.text("handbook-local-a", name="seed")
    dimensions = hp.int(512, name="dimensions", min=32)
    return SeededHashEmbedder(seed=seed, dimensions=dimensions)


def local_b_embedder_config(hp: HP) -> SeededHashEmbedder:
    seed = hp.text("handbook-local-b", name="seed")
    dimensions = hp.int(768, name="dimensions", min=32)
    return SeededHashEmbedder(seed=seed, dimensions=dimensions)


def runbook_ingest_space(hp: HP) -> Graph:
    """Extract one PDF, map its pages through one local embedder, emit index rows."""
    selected = hp.select(
        {"local-a": local_a_embedder_config, "local-b": local_b_embedder_config},
        name="embedder",
        default="local-a",
        options_only=True,
    )
    embedder = hp.nest(selected, name="embedding")
    extractor = PdfTextExtractor()
    extract_pages = FunctionNode(
        extractor.extract_pages,
        name="extract_pdf_pages",
        output_name="pages",
    )
    page_graph = Graph([embed_page], name="prepare_page").bind(embedder=embedder)
    embed_pages = (
        page_graph.as_node(name="embed_pages")
        .rename_inputs(page="pages")
        .rename_outputs(index_row="index_rows")
        .map_over("pages")
    )
    return Graph([extract_pages, embed_pages], name="runbook_ingest")


@dataclass(frozen=True)
class KBRetrieval:
    """One configured retrieval over a prepared KB; takes a query at run time."""

    strategy: str
    index: str
    limit: int

    @property
    def input_signature(self) -> dict[str, str]:
        return {"query": "str"}


def kb_retrieval_space(hp: HP) -> KBRetrieval:
    """Configure a retrieval over a prepared KB.

    The full strategy vocabulary is declared here; which options a given KB can
    actually reach (which indexes exist, whether hybrid is possible) is explored
    against that instance's live bindings, never declared in a manifest.
    """
    strategy = hp.select(
        ["single", "hybrid"], name="strategy", default="single", options_only=True
    )
    index = hp.text("default", name="index")
    limit = hp.int(5, name="limit", min=1, max=20)
    return KBRetrieval(strategy=strategy, index=index, limit=limit)


def page_index_space(hp: HP) -> Graph:
    """Map already-derived pages through one selected local embedder."""
    selected = hp.select(
        {"local-a": local_a_embedder_config, "local-b": local_b_embedder_config},
        name="embedder",
        default="local-a",
        options_only=True,
    )
    embedder = hp.nest(selected, name="embedding")
    page_graph = Graph([embed_page], name="prepare_existing_page").bind(
        embedder=embedder
    )
    embed_pages = (
        page_graph.as_node(name="embed_existing_pages")
        .rename_inputs(page="pages")
        .rename_outputs(index_row="index_rows")
        .map_over("pages")
    )
    return Graph([embed_pages], name="page_index")
