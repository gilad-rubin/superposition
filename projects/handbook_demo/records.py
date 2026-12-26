"""Typed handbook boundary values owned by the demo project."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sp.records import Decision, Manifest


class HandbookRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DocumentPage(HandbookRecord):
    page_number: int
    text: str


class PreparedPage(HandbookRecord):
    page_number: int
    text: str
    vector: list[float]


class HandbookUploadMeta(HandbookRecord):
    station: str


class PreparedUpload(HandbookRecord):
    filename: str
    content: bytes
    meta: HandbookUploadMeta
    resolution: str
    trace_id: str
    index_rows: list[PreparedPage]


class PreparedVector(HandbookRecord):
    document_id: str
    page_number: int
    vector: list[float]


class PreparedIndexWrite(HandbookRecord):
    name: str
    resolution: str
    trace_id: str
    index_rows: list[PreparedVector]


class Document(HandbookRecord):
    id: str
    title: str
    filename: str
    station: str
    sha256: str
    active: bool
    pages: list[DocumentPage] = Field(default_factory=list)

    @property
    def page_count(self) -> int:
        return len(self.pages)


class HandbookTraceback(HandbookRecord):
    trace_id: str
    resolution: Manifest
    release: Manifest
    content: list[str]
    ship_decision: Decision
    evidence: list[str]
    knowledge_base: Manifest
    profile: Manifest
    documents: list[Document]

    @property
    def markdown(self) -> str:
        lines = [
            f"# Trace back {self.trace_id}",
            "",
            f"Release: `{self.release.id}`",
            f"Resolution: `{self.resolution.id}`",
            "",
            "## Resolution parameters",
        ]
        for parameter in self.resolution.parameters:
            lines.append(
                f"- `{parameter.path}` = `{parameter.selected!r}` "
                f"({parameter.source}; default `{parameter.default!r}`)"
            )
        lines.extend(
            [
                "",
                "## Exact content",
                f"- Knowledge base: `{self.knowledge_base.id}`",
                f"  - principal: `{self.knowledge_base.principal}`",
                "  - authorization decision: "
                f"`{self.knowledge_base.authorization_decision}`",
                f"- Profile: `{self.profile.id}`",
                f"  - principal: `{self.profile.principal}`",
                f"  - authorization decision: `{self.profile.authorization_decision}`",
            ]
        )
        for document in self.documents:
            lines.append(f"- Document: {document.title}")
            lines.extend(
                f"  - page {page.page_number}: {page.text}" for page in document.pages
            )
        lines.extend(
            [
                "",
                "## Human ship",
                f"- Decision: `{self.ship_decision.id}`",
                f"- Shipped by: `{self.ship_decision.resolved_by}`",
                "- Evidence, in order:",
            ]
        )
        lines.extend(
            f"  {index}. `{trace_id}`"
            for index, trace_id in enumerate(self.evidence, 1)
        )
        return "\n".join(lines)


class NamedIndex(HandbookRecord):
    name: str
    prepared_id: str
    resolution: str
    instance_version: str
    vector_count: int
    dimensions: int
    storage_ref: str


class PreparedIndex(HandbookRecord):
    """Digest-addressed preparation retained by one release."""

    name: str
    id: str
    resolution: str
    instance_version: str
    dimensions: int
    prepared_digest: str
    knowledge_base_digest: str


class HandbookReleaseState(HandbookRecord):
    runnable: str
    resolution: str
    profile: str
    reason: str
    content: list[str]
    prepared_index: PreparedIndex


class SearchHit(HandbookRecord):
    index: str
    document_id: str
    title: str
    station: str
    page_number: int
    text: str
    score: float


class Upload(HandbookRecord):
    id: str
    instance: str
    filename: str
    title: str
    station: str
    sha256: str
    status: Literal["parked", "applied"]
    resolution: str
    trace_id: str
    decision: str | None = None
    applied_version: str | None = None
    created_at: str
