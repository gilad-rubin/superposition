"""Handbook FastAPI composition over the generic Superposition Gate."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Annotated, Any

import uvicorn
from fastapi import Header, HTTPException
from pydantic import BaseModel, ConfigDict

from projects.handbook_demo.records import Document, NamedIndex, SearchHit, Upload
from projects.handbook_demo.store import KnowledgeBaseStore
from sp.bridge import PhoenixBridge
from sp.gate import create_app as create_core_app
from sp.records import Actor, Decision, InstanceWritePin, Manifest
from sp.store import GateRefusal, GateStore


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PreparedPageRequest(Request):
    page_number: int
    text: str
    vector: list[float]


class UploadRequest(Request):
    filename: str
    content_base64: str
    station: str
    reason: str
    resolution: str
    trace_id: str
    index_rows: list[PreparedPageRequest]
    selection: InstanceWritePin


class SearchRequest(Request):
    query: str
    index: str
    limit: int = 5
    expected_instance_version: str | None = None


class PreparedVectorRequest(Request):
    document_id: str
    page_number: int
    vector: list[float]


class AddIndexRequest(Request):
    name: str
    resolution: str
    trace_id: str
    reason: str
    index_rows: list[PreparedVectorRequest]
    selection: InstanceWritePin


class SealReleaseRequest(Request):
    profile: str
    values: dict[str, Any] | None = None
    reason: str


class ProposeLiveRequest(Request):
    release: str
    evidence: list[str]
    reason: str


class SearchReleaseRequest(Request):
    query: str
    limit: int = 5


def create_app(data_dir: str | Path) -> Any:
    store = GateStore(data_dir)
    knowledge_bases = KnowledgeBaseStore(store)

    def apply_decision(
        acting: Actor,
        decision_id: str,
        option: str,
        reason: str,
        selection: InstanceWritePin | None,
    ) -> Manifest:
        decision = store.get_decision(decision_id)
        if decision.act == "instances.upload":
            if option not in {"replace", "keep-both", "archive-old"}:
                raise ValueError(f"unknown upload option: {option!r}")
            return knowledge_bases.apply_decision(
                acting,
                decision_id=decision_id,
                option=option,  # type: ignore[arg-type]
                reason=reason,
                selection=selection,
            )
        return store.apply_decision(
            acting,
            decision_id=decision_id,
            option=option,
            reason=reason,
            selection=selection,
        )

    app = create_core_app(
        data_dir,
        gate_store=store,
        decision_applier=apply_decision,
    )
    # P14: the handbook searches are read-only POSTs (like the core /query);
    # the idempotency middleware reads this composition-owned exempt set.
    app.state.sp_idempotency_exempt = frozenset({"search", "search_release"})
    phoenix_url = os.environ.get("SP_PHOENIX_URL")
    phoenix = (
        PhoenixBridge(
            phoenix_url,
            project_name=os.environ.get("SP_PHOENIX_PROJECT", "superposition"),
            api_key=os.environ.get("SP_PHOENIX_API_KEY"),
        )
        if phoenix_url
        else None
    )

    def acting_actor(
        authorization: Annotated[str | None, Header()] = None,
    ) -> Actor:
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="missing bearer credential")
        actor = store.actor_for_token(authorization.removeprefix("Bearer "))
        if actor is None:
            raise HTTPException(status_code=401, detail="invalid bearer credential")
        return actor

    @app.post("/instances/{instance}/uploads", response_model=Upload)
    def upload(
        instance: str,
        request: UploadRequest,
        authorization: Annotated[str | None, Header()] = None,
    ) -> Upload:
        acting = acting_actor(authorization)
        try:
            return knowledge_bases.upload(
                acting,
                instance=instance,
                filename=request.filename,
                content_base64=request.content_base64,
                station=request.station,
                reason=request.reason,
                resolution_id=request.resolution,
                trace_id=request.trace_id,
                index_rows=[row.model_dump(mode="json") for row in request.index_rows],
                selection=request.selection,
            )
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @app.get("/instances/{instance}/uploads", response_model=list[Upload])
    def list_uploads(
        instance: str, authorization: Annotated[str | None, Header()] = None
    ) -> list[Upload]:
        acting_actor(authorization)
        return knowledge_bases.list_uploads(instance)

    @app.get("/instances/{instance}/documents", response_model=list[Document])
    def list_documents(
        instance: str, authorization: Annotated[str | None, Header()] = None
    ) -> list[Document]:
        acting_actor(authorization)
        return knowledge_bases.list_documents(instance)

    @app.get(
        "/instances/{instance}/documents/{document_id:path}", response_model=Document
    )
    def get_document(
        instance: str,
        document_id: str,
        authorization: Annotated[str | None, Header()] = None,
    ) -> Document:
        acting_actor(authorization)
        return knowledge_bases.get_document(instance, document_id)

    @app.get("/instances/{instance}/indexes", response_model=list[NamedIndex])
    def list_indexes(
        instance: str, authorization: Annotated[str | None, Header()] = None
    ) -> list[NamedIndex]:
        acting_actor(authorization)
        return knowledge_bases.list_indexes(instance)

    @app.post("/instances/{instance}/indexes", response_model=NamedIndex)
    def add_index(
        instance: str,
        request: AddIndexRequest,
        authorization: Annotated[str | None, Header()] = None,
    ) -> NamedIndex:
        acting = acting_actor(authorization)
        try:
            return knowledge_bases.add_index(
                acting,
                instance=instance,
                name=request.name,
                resolution_id=request.resolution,
                trace_id=request.trace_id,
                reason=request.reason,
                index_rows=[row.model_dump(mode="json") for row in request.index_rows],
                selection=request.selection,
            )
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @app.post("/runnables/{runnable}/seal", response_model=Manifest)
    def seal_release(
        runnable: str,
        request: SealReleaseRequest,
        authorization: Annotated[str | None, Header()] = None,
    ) -> Manifest:
        acting = acting_actor(authorization)
        if not request.reason.strip():
            raise HTTPException(status_code=422, detail="seal reason must not be empty")
        try:
            return knowledge_bases.seal_release(
                acting,
                runnable=runnable,
                profile=request.profile,
                values=request.values,
                reason=request.reason,
            )
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @app.post("/deployments/{name}/proposals", response_model=Decision)
    def propose_live(
        name: str,
        request: ProposeLiveRequest,
        authorization: Annotated[str | None, Header()] = None,
    ) -> Decision:
        if phoenix is None:
            raise HTTPException(
                status_code=503, detail="Phoenix bridge is not configured"
            )
        acting = acting_actor(authorization)
        try:
            return knowledge_bases.propose_live(
                acting,
                name=name,
                release_id=request.release,
                evidence=request.evidence,
                reason=request.reason,
                bridge=phoenix,
            )
        except GateRefusal:
            raise
        except (ValueError, RuntimeError, TimeoutError) as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @app.post("/releases/{release_id:path}/search", response_model=list[SearchHit])
    def search_release(
        release_id: str,
        request: SearchReleaseRequest,
        authorization: Annotated[str | None, Header()] = None,
    ) -> list[SearchHit]:
        acting_actor(authorization)
        try:
            return knowledge_bases.search_release(
                release_id,
                query=request.query,
                limit=request.limit,
            )
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @app.get("/releases/{release_id:path}/verify", response_model=Manifest)
    def verify_release(
        release_id: str,
        authorization: Annotated[str | None, Header()] = None,
    ) -> Manifest:
        acting_actor(authorization)
        try:
            return knowledge_bases.verify_release(release_id)
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @app.get("/releases/{release_id:path}/documents", response_model=list[Document])
    def release_documents(
        release_id: str,
        authorization: Annotated[str | None, Header()] = None,
    ) -> list[Document]:
        acting_actor(authorization)
        try:
            return knowledge_bases.release_documents(release_id)
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @app.post("/instances/{instance}/search", response_model=list[SearchHit])
    def search(
        instance: str,
        request: SearchRequest,
        authorization: Annotated[str | None, Header()] = None,
    ) -> list[SearchHit]:
        acting_actor(authorization)
        try:
            return knowledge_bases.search(
                instance,
                query=request.query,
                index=request.index,
                limit=request.limit,
                expected_instance_version=request.expected_instance_version,
            )
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    return app


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m projects.handbook_demo.gate")
    parser.add_argument("command", nargs="?", default="serve", choices=["serve"])
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    args = parser.parse_args()
    uvicorn.run(create_app(args.data_dir), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
