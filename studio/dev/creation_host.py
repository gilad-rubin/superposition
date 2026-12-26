"""Dev Host checks and the born-first Knowledge Base creation operation."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Literal

import sp
from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse
from hypergraph import (
    AsyncRunner,
    FunctionNode,
    Graph,
    NodeEndEvent,
    NodeErrorEvent,
    NodeStartEvent,
    RunEndEvent,
    RunStatus,
    StreamingChunkEvent,
)
from hypster import HP
from pydantic import BaseModel, ConfigDict, Field

from projects.handbook_demo.client import HandbookSession
from projects.handbook_demo.records import NamedIndex
from sp.api import Credential, InstanceHandle
from sp.errors import SpError
from sp.local import InMemoryBridge
from sp.records import InstanceVersion, Json

CREATE_KNOWLEDGE_BASE = "create-knowledge-base"
SEEDED_COMPATIBLE_INDEX = "handbook-index"
SEEDED_INCOMPATIBLE_INDEX = "legacy-index"
SEEDED_BUCKET = "handbook-documents"
SEEDED_MODEL = "handbook-embed-v2"


class Check(BaseModel):
    """One provisional edit-time fact returned by a Host check."""

    model_config = ConfigDict(populate_by_name=True)

    state: Literal["ready", "planned", "blocked"]
    summary: str
    details: list[str]
    checked_at: str = Field(alias="checkedAt")


class SearchIndexMutation(BaseModel):
    """Dev-only test hook payload for proving act-time re-checking."""

    model_config = ConfigDict(extra="forbid")

    dimensions: int = Field(gt=0)


@dataclass(frozen=True)
class SearchIndexState:
    dimensions: int
    vector_count: int
    knowledge_base: str | None = None


@dataclass(frozen=True)
class ContentBucketState:
    region: str
    encrypted: bool
    accessible: bool = True
    knowledge_base: str | None = None


@dataclass(frozen=True)
class EmbeddingModelState:
    dimensions: int
    accessible: bool = True


class DevResources:
    """Concrete, mutable provider reality for the deterministic dev world."""

    def __init__(self) -> None:
        self.search_indexes: dict[str, SearchIndexState] = {}
        self.content_buckets: dict[str, ContentBucketState] = {
            SEEDED_BUCKET: ContentBucketState(
                region="eu-west-1", encrypted=True
            ),
            "restricted-documents": ContentBucketState(
                region="eu-west-1", encrypted=True, accessible=False
            ),
        }
        self.embedding_models: dict[str, EmbeddingModelState] = {
            SEEDED_MODEL: EmbeddingModelState(dimensions=512),
            "text-embedding-3-small": EmbeddingModelState(dimensions=1536),
            "retired-embed-v1": EmbeddingModelState(
                dimensions=512, accessible=False
            ),
        }

    def seed_search_indexes(self, source: NamedIndex) -> None:
        """Copy real dimensions/counts from the seeded handbook KB index."""
        self.search_indexes[SEEDED_COMPATIBLE_INDEX] = SearchIndexState(
            dimensions=source.dimensions,
            vector_count=source.vector_count,
        )
        self.search_indexes[SEEDED_INCOMPATIBLE_INDEX] = SearchIndexState(
            dimensions=source.dimensions + 256,
            vector_count=0,
        )

    def mutate_search_index(self, name: str, *, dimensions: int) -> None:
        current = self.search_indexes.get(name)
        if current is None:
            raise KeyError(name)
        self.search_indexes[name] = replace(current, dimensions=dimensions)

    def prepare_search_index(
        self,
        *,
        knowledge_base: str,
        name: str,
        model: str,
    ) -> SearchIndexState:
        model_state = self.embedding_models.get(model)
        if model_state is None or not model_state.accessible:
            raise ValueError(f"embedding model {model!r} is inaccessible")
        current = self.search_indexes.get(name)
        if current is not None and current.dimensions != model_state.dimensions:
            raise ValueError(
                f"search index {name!r} has {current.dimensions} dimensions; "
                f"{model!r} requires {model_state.dimensions}"
            )
        prepared = (
            SearchIndexState(
                dimensions=model_state.dimensions,
                vector_count=0,
                knowledge_base=knowledge_base,
            )
            if current is None
            else replace(current, knowledge_base=knowledge_base)
        )
        self.search_indexes[name] = prepared
        return prepared

    def prepare_content_bucket(
        self, *, knowledge_base: str, name: str
    ) -> ContentBucketState:
        # Contract fixture: edit-time check says this missing bucket is planned,
        # while act time deterministically fails after the KB has been born.
        if name == "fail-me":
            raise ValueError("forced dev fixture failure preparing bucket 'fail-me'")
        current = self.content_buckets.get(name)
        if current is not None and not current.accessible:
            raise ValueError(f"content bucket {name!r} is inaccessible")
        prepared = (
            ContentBucketState(
                region="eu-west-1",
                encrypted=True,
                knowledge_base=knowledge_base,
            )
            if current is None
            else replace(current, knowledge_base=knowledge_base)
        )
        self.content_buckets[name] = prepared
        return prepared

    def verify_embedding_model(self, name: str) -> EmbeddingModelState:
        current = self.embedding_models.get(name)
        if current is None or not current.accessible:
            raise ValueError(f"embedding model {name!r} is inaccessible")
        return current


def _checked_at() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _required_text(values: dict[str, Any], field: str) -> str:
    value = values.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return value


async def check_search_index(
    resources: DevResources, values: dict[str, Any]
) -> Check:
    name = _required_text(values, "index_name")
    model = _required_text(values, "model")
    index = resources.search_indexes.get(name)
    model_state = resources.embedding_models.get(model)
    if index is None:
        return Check(
            state="planned",
            summary="Not found — will create",
            details=[],
            checked_at=_checked_at(),
        )
    details = [
        f"{index.dimensions} dimensions",
        f"{index.vector_count:,} vectors",
    ]
    if (
        model_state is None
        or not model_state.accessible
        or index.dimensions != model_state.dimensions
    ):
        required = (
            "selected model is inaccessible"
            if model_state is None or not model_state.accessible
            else f"selected model requires {model_state.dimensions} dimensions"
        )
        return Check(
            state="blocked",
            summary="Existing index is incompatible — choose another",
            details=[*details, required],
            checked_at=_checked_at(),
        )
    return Check(
        state="ready",
        summary="Existing index found — compatibility checked on Create",
        details=details,
        checked_at=_checked_at(),
    )


async def check_content_bucket(
    resources: DevResources, values: dict[str, Any]
) -> Check:
    name = _required_text(values, "bucket")
    bucket = resources.content_buckets.get(name)
    if bucket is None:
        return Check(
            state="planned",
            summary="Not found — will create",
            details=["eu-west-1", "encrypted"],
            checked_at=_checked_at(),
        )
    details = [bucket.region, "encrypted" if bucket.encrypted else "not encrypted"]
    if not bucket.accessible:
        return Check(
            state="blocked",
            summary="Existing bucket is inaccessible — choose another",
            details=details,
            checked_at=_checked_at(),
        )
    return Check(
        state="ready",
        summary="Existing bucket found — access checked on Create",
        details=details,
        checked_at=_checked_at(),
    )


async def check_embedding_model(
    resources: DevResources, values: dict[str, Any]
) -> Check:
    name = _required_text(values, "model")
    model = resources.embedding_models.get(name)
    if model is None or not model.accessible:
        return Check(
            state="blocked",
            summary="Model is inaccessible — choose another",
            details=[],
            checked_at=_checked_at(),
        )
    return Check(
        state="ready",
        summary="Existing model found — access checked on Create",
        details=[f"{model.dimensions} dimensions"],
        checked_at=_checked_at(),
    )


CheckFunction = Callable[[DevResources, dict[str, Any]], Awaitable[Check]]

CHECKS: dict[str, CheckFunction] = {
    "search-index": check_search_index,
    "content-bucket": check_content_bucket,
    "embedding-model": check_embedding_model,
}


def create_instance(
    session: HandbookSession,
    *,
    kind: str,
    name: str,
    using: str,
    values: Json | None = None,
    uses: Mapping[str, InstanceVersion | InstanceHandle | None] | None = None,
    reason: str = "",
) -> InstanceVersion:
    """The one creation path shared by deterministic seeding and the Host."""
    created = session.instances.create(
        kind=kind,
        name=name,
        using=using,
        values=values,
        uses=uses,
        scope=sp.ROOT,
        reason=reason or f"seed the studio dev world: {name}",
    )
    print(f"created {kind}/{name}")
    return created


async def _birth_knowledge_base(
    session: HandbookSession,
    name: str,
    index_name: str,
    bucket: str,
    model: str,
) -> InstanceVersion:
    return await asyncio.to_thread(
        create_instance,
        session,
        kind="knowledge-base",
        name=name,
        using=CREATE_KNOWLEDGE_BASE,
        values={
            "name": name,
            "index_name": index_name,
            "bucket": bucket,
            "model": model,
        },
        reason=f"create the {name} knowledge base through the dev Host",
    )


def _prepare_search_index(
    kb: InstanceVersion,
    resources: DevResources,
    index_name: str,
    model: str,
) -> SearchIndexState:
    return resources.prepare_search_index(
        knowledge_base=kb.instance,
        name=index_name,
        model=model,
    )


def _prepare_content_bucket(
    kb: InstanceVersion,
    resources: DevResources,
    bucket: str,
) -> ContentBucketState:
    return resources.prepare_content_bucket(
        knowledge_base=kb.instance,
        name=bucket,
    )


def _verify_embedding_model(
    kb: InstanceVersion,
    resources: DevResources,
    model: str,
) -> EmbeddingModelState:
    del kb
    return resources.verify_embedding_model(model)


def create_knowledge_base_space(hp: HP) -> Graph:
    """Configure the form and return its born-first creation graph."""
    name = hp.text("", name="name")
    index_name = hp.text(
        "",
        name="index_name",
        metadata={"check": "search-index"},
    )
    bucket = hp.text(
        "",
        name="bucket",
        metadata={"check": "content-bucket"},
    )
    model = hp.text(
        SEEDED_MODEL,
        name="model",
        metadata={"check": "embedding-model"},
    )
    create = FunctionNode(
        _birth_knowledge_base,
        name="create_knowledge_base",
        output_name="kb",
    )
    prepare_index = FunctionNode(
        _prepare_search_index,
        name="prepare_search_index",
        output_name="search_index",
    )
    prepare_bucket = FunctionNode(
        _prepare_content_bucket,
        name="prepare_content_bucket",
        output_name="content_bucket",
    )
    verify_model = FunctionNode(
        _verify_embedding_model,
        name="verify_embedding_model",
        output_name="embedding_model",
    )
    return Graph(
        [create, prepare_index, prepare_bucket, verify_model],
        name=CREATE_KNOWLEDGE_BASE,
    ).bind(
        name=name,
        index_name=index_name,
        bucket=bucket,
        model=model,
    )


def attach_creation_host(
    app: Any,
    *,
    resources: DevResources,
    credentials: dict[str, Credential],
    gate_url: str,
    bridge: InMemoryBridge,
) -> None:
    """Attach the dev-only check, mutation, and run Host commands."""

    @app.post("/host/check/{check_name}", response_model=Check)
    async def check(check_name: str, values: dict[str, Any]) -> Check:
        selected = CHECKS.get(check_name)
        if selected is None:
            raise HTTPException(
                status_code=404,
                detail=f"unknown Host check: {check_name!r}",
            )
        try:
            return await selected(resources, values)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    @app.post("/host/test/search-index/{name}")
    def mutate_search_index(name: str, mutation: SearchIndexMutation) -> dict[str, int]:
        """Dev-only C4 hook: change provider reality after an edit-time check."""
        try:
            resources.mutate_search_index(name, dimensions=mutation.dimensions)
        except KeyError as error:
            raise HTTPException(
                status_code=404,
                detail=f"search index does not exist: {name!r}",
            ) from error
        return {"dimensions": mutation.dimensions}

    @app.post("/host/run/{runnable}")
    def run(runnable: str, values: dict[str, Any]) -> StreamingResponse:
        if runnable != CREATE_KNOWLEDGE_BASE:
            raise HTTPException(
                status_code=404,
                detail=f"unknown Host runnable: {runnable!r}",
            )
        credential = credentials.get("dan")
        if credential is None:
            raise HTTPException(status_code=503, detail="dev world is still seeding")

        world = sp.connect(gate_url, bridge=bridge)
        try:
            session = HandbookSession(world, credential)
            configured = session.runnable(
                runnable, space=create_knowledge_base_space
            ).configure(values=values)
        except (SpError, TypeError, ValueError) as error:
            world.close()
            raise HTTPException(status_code=409, detail=str(error)) from error
        except BaseException:
            world.close()
            raise

        async def event_stream() -> AsyncIterator[str]:
            node_error: str | None = None
            try:
                async with AsyncRunner().iter(
                    configured.runtime,
                    {"session": session, "resources": resources},
                ) as handle:
                    async for event in handle:
                        payload: dict[str, Any] | None = None
                        if isinstance(event, NodeStartEvent):
                            payload = {"t": "node_start", "node": event.node_name}
                        elif isinstance(event, NodeEndEvent):
                            payload = {"t": "node_end", "node": event.node_name}
                        elif isinstance(event, NodeErrorEvent):
                            node_error = event.error
                            payload = {
                                "t": "node_error",
                                "node": event.node_name,
                                "error": event.error,
                            }
                        elif isinstance(event, StreamingChunkEvent):
                            payload = {
                                "t": "chunk",
                                "node": event.node_name,
                                "chunk": jsonable_encoder(event.chunk),
                            }
                        elif isinstance(event, RunEndEvent):
                            payload = {
                                "t": "run_end",
                                "dropped_chunks": handle.dropped_chunks,
                            }
                            if event.status == RunStatus.FAILED or node_error is not None:
                                payload["error"] = (
                                    event.error or node_error or "run failed"
                                )
                        if payload is not None:
                            yield "data: " + json.dumps(
                                payload,
                                separators=(",", ":"),
                                ensure_ascii=False,
                            ) + "\n\n"

                    result = await handle.result(raise_on_failure=False)
                    kb = result.values.get("kb")
                    identity = (
                        {
                            "id": kb.id,
                            "address": f"sp://knowledge-base/{kb.instance}",
                        }
                        if isinstance(kb, InstanceVersion)
                        else None
                    )
                    # Event-stream errors are privacy-safe typed projections
                    # (hypergraph #315); the exact exception lives only on
                    # local surfaces like RunResult.error — this Host IS the
                    # local surface, so the final line carries the real detail.
                    final: dict[str, Any] = {"kb": identity}
                    if result.error is not None:
                        final["error"] = str(result.error)
                    yield "data: " + json.dumps(
                        final,
                        separators=(",", ":"),
                        ensure_ascii=False,
                    ) + "\n\n"
            finally:
                world.close()

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache"},
        )
