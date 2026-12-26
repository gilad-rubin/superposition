"""Handbook demo application code for the explicit ordinary runnable loop.

This module is deliberately outside ``src/sp``: it is caller-owned execution,
not a door provider or invocation surface. Each operation spells out the
configure -> caller-run -> project-record sequence used by demos and tests.
"""

from __future__ import annotations

import json
from typing import Any, cast

from hypergraph import SyncRunner

from projects.handbook_demo.client import HandbookSession
from projects.handbook_demo.records import (
    DocumentPage,
    NamedIndex,
    PreparedIndexWrite,
    PreparedPage,
    PreparedUpload,
    PreparedVector,
    SearchHit,
    Upload,
)
from sp import InstanceHandle, PhoenixBridge
from sp.records import Json


def upload(
    handle: InstanceHandle,
    *,
    using: str,
    filename: str,
    content: bytes,
    meta: Json,
    reason: str,
    bridge: PhoenixBridge,
    values: Json | None = None,
) -> Upload:
    session = cast(HandbookSession, handle.session)
    configured = session.runnables[using].configure(values=values)
    trace_inputs = {
        "instance": handle.instance.name,
        "filename": filename,
        "meta": meta,
    }
    with bridge.stamp(
        f"{configured.runnable.name}.run",
        resolution=configured.resolution.id,
        content=[handle.pin],
        inputs=trace_inputs,
    ) as span:
        result = SyncRunner().run(configured.runtime, {"pdf_bytes": content}).values
        rows = [
            PreparedPage.model_validate(
                row.model_dump(mode="json") if hasattr(row, "model_dump") else row
            )
            for row in result["index_rows"]
        ]
        with bridge.stamp(
            f"{configured.runnable.name}.result",
            resolution=configured.resolution.id,
            content=[handle.pin],
            inputs=trace_inputs,
        ) as result_span:
            result_span.set_attribute("output.mime_type", "application/json")
            result_span.set_attribute(
                "output.value",
                json.dumps({"page_count": len(rows)}, sort_keys=True),
            )
        trace_id = format(span.get_span_context().trace_id, "032x")
    return session.record_upload(
        handle,
        prepared=PreparedUpload(
            filename=filename,
            content=content,
            meta=meta,
            resolution=configured.resolution.id,
            trace_id=trace_id,
            index_rows=rows,
        ),
        reason=reason,
    )


def add_index(
    handle: InstanceHandle,
    *,
    using: str,
    name: str,
    reason: str,
    bridge: PhoenixBridge,
    values: Json | None = None,
) -> NamedIndex:
    session = cast(HandbookSession, handle.session)
    configured = session.runnables[using].configure(values=values)
    documents = [
        item for item in session.list_documents(handle.instance.name) if item.active
    ]
    page_keys: list[tuple[str, int]] = []
    pages: list[DocumentPage] = []
    for document in documents:
        for page in document.pages:
            page_keys.append((document.id, page.page_number))
            pages.append(page)
    if not pages:
        raise ValueError(
            f"instance {handle.instance.name!r} has no derived pages to index"
        )
    trace_inputs = {
        "instance": handle.instance.name,
        "index": name,
        "page_count": len(pages),
    }
    with bridge.stamp(
        f"{configured.runnable.name}.run",
        resolution=configured.resolution.id,
        content=[handle.pin],
        inputs=trace_inputs,
    ) as span:
        result = SyncRunner().run(configured.runtime, {"pages": pages}).values
        prepared_rows: list[Any] = result["index_rows"]
        rows = [
            PreparedVector(
                document_id=document_id,
                page_number=page_number,
                vector=row.vector,
            )
            for (document_id, page_number), row in zip(
                page_keys, prepared_rows, strict=True
            )
        ]
        with bridge.stamp(
            f"{configured.runnable.name}.result",
            resolution=configured.resolution.id,
            content=[handle.pin],
            inputs=trace_inputs,
        ) as result_span:
            result_span.set_attribute("output.mime_type", "application/json")
            result_span.set_attribute(
                "output.value",
                json.dumps({"vector_count": len(rows)}, sort_keys=True),
            )
        trace_id = format(span.get_span_context().trace_id, "032x")
    return session.record_index(
        handle,
        prepared=PreparedIndexWrite(
            name=name,
            resolution=configured.resolution.id,
            trace_id=trace_id,
            index_rows=rows,
        ),
        reason=reason,
    )


def search(
    handle: InstanceHandle,
    *,
    query: str,
    index: str,
    limit: int = 5,
) -> list[SearchHit]:
    session = cast(HandbookSession, handle.session)
    return session.search(
        handle.instance.name,
        query=query,
        index=index,
        limit=limit,
        pin_run=False,
    )
