"""Handbook knowledge-base domain storage composed beside the generic Gate."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import uuid4

import httpx

from projects.handbook_demo.embedding import SeededHashEmbedder, cosine_similarity
from projects.handbook_demo.files import RetainedKBFiles
from projects.handbook_demo.records import (
    HandbookReleaseState,
    Document,
    DocumentPage,
    NamedIndex,
    PreparedIndex,
    SearchHit,
    Upload,
)
from projects.handbook_demo.serve import handbook_agent_space
from sp.mint import ResolvedContentBinding, mint_resolution
from sp.records import (
    Actor,
    Decision,
    InstanceWritePin,
    Json,
    Manifest,
    MaterialReference,
    ProvenanceEdge,
    utc_now,
)
from sp.bridge import PhoenixBridge
from sp.store import GateRefusal, GateStore, _canonical


HANDBOOK_SCHEMA = """
CREATE TABLE IF NOT EXISTS uploads (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    instance_name TEXT NOT NULL,
    filename TEXT NOT NULL,
    title TEXT NOT NULL,
    station TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('parked', 'applied')),
    resolution_id TEXT NOT NULL REFERENCES manifests(id),
    trace_id TEXT NOT NULL,
    decision_id TEXT,
    applied_version TEXT REFERENCES manifests(id),
    prepared_ref TEXT NOT NULL,
    by_actor TEXT NOT NULL REFERENCES actors(id),
    by_kind TEXT NOT NULL,
    scope_id TEXT NOT NULL DEFAULT 'sp://scope/root',
    under TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kb_indexes (
    instance_name TEXT NOT NULL,
    name TEXT NOT NULL,
    prepared_id TEXT NOT NULL,
    resolution_id TEXT NOT NULL REFERENCES manifests(id),
    instance_version TEXT NOT NULL REFERENCES manifests(id),
    vector_count INTEGER NOT NULL,
    dimensions INTEGER NOT NULL,
    storage_ref TEXT NOT NULL,
    by_actor TEXT NOT NULL REFERENCES actors(id),
    by_kind TEXT NOT NULL,
    scope_id TEXT NOT NULL DEFAULT 'sp://scope/root',
    under TEXT NOT NULL DEFAULT '[]',
    reason TEXT NOT NULL,
    trace_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (instance_name, name)
);
"""


@dataclass(frozen=True)
class RetainedReleaseSearch:
    release: Manifest
    state: HandbookReleaseState
    content: Json
    vectors: list[Json]
    seed: str
    dimensions: int


class KnowledgeBaseStore:
    """Persist handbook content, parked uploads, and prepared indexes."""

    def __init__(self, gate: GateStore) -> None:
        self.gate = gate
        self.files = RetainedKBFiles(gate.data_dir)
        with closing(gate.connect()) as connection:
            connection.executescript(HANDBOOK_SCHEMA)

    def upload(
        self,
        acting: Actor,
        *,
        instance: str,
        filename: str,
        content_base64: str,
        station: str,
        reason: str,
        resolution_id: str,
        trace_id: str,
        index_rows: list[Json],
        selection: InstanceWritePin,
    ) -> Upload:
        if Path(filename).name != filename or not filename.lower().endswith(".pdf"):
            raise ValueError("filename must be one PDF basename")
        try:
            content = base64.b64decode(content_base64, validate=True)
        except (binascii.Error, ValueError) as error:
            raise ValueError("upload content is not valid base64") from error
        if not content.startswith(b"%PDF"):
            raise ValueError(f"{filename}: upload is not a PDF")
        if selection.kind != "knowledge-base" or selection.name != instance:
            raise GateRefusal(
                f"upload targets knowledge-base/{instance}, not "
                f"{selection.kind}/{selection.name}"
            )
        target_instance = self.gate.get_instance(instance, kind="knowledge-base")
        # The upload acts where the knowledge base lives — authorize there,
        # so the receipt and every minted version carry the KB's scope.
        authz = self.gate.authorize(
            acting,
            act="instances.upload",
            subject=instance,
            resource_type="instance",
            scope=target_instance.scope_id,
        )
        with closing(self.gate.connect()) as connection:
            self.gate.require_current_selection(connection, selection)
        resolution = self.gate.resolve(resolution_id)
        if resolution.role != "resolution":
            raise ValueError(f"preparation pin is not a resolution: {resolution_id}")
        current = self.gate.resolve(target_instance.current_manifest)
        state = self._content(current)
        seed, dimensions = self._embedding_settings(resolution)
        pages = self._validated_pages(index_rows, dimensions=dimensions)
        title = Path(filename).stem
        sha256 = hashlib.sha256(content).hexdigest()
        upload_id = f"sp://upload/{uuid4().hex}"
        upload_ref = self.files.write_upload(
            instance=instance,
            upload_id=upload_id,
            filename=filename,
            content=content,
            pages=pages,
            seed=seed,
            dimensions=dimensions,
        )
        collision = next(
            (
                document
                for document in state["documents"]
                if document["active"] and document["title"] == title
            ),
            None,
        )
        created_at = utc_now()
        if collision is not None:
            return self._park_collision(
                acting=acting,
                instance=target_instance.name,
                instance_kind=target_instance.kind,
                current=current,
                resolution=resolution,
                trace_id=trace_id,
                reason=reason,
                upload_id=upload_id,
                upload_ref=upload_ref,
                filename=filename,
                title=title,
                station=station,
                sha256=sha256,
                collision=collision,
                state=state,
                pages=pages,
                dimensions=dimensions,
                created_at=created_at,
                authorization_decision=authz.context.get("authorization_decision_id"),
                policy_version=authz.context.get("policy_version"),
                selection=selection,
            )
        document_id = f"sp://document/{uuid4().hex}"
        document = self._candidate_document(
            document_id=document_id,
            filename=filename,
            title=title,
            station=station,
            sha256=sha256,
            pages=pages,
        )
        next_state = {"documents": [*state["documents"], document]}
        manifest = self._mint_version(
            instance=instance,
            kind=target_instance.kind,
            current=current,
            next_state=next_state,
            acting=acting,
            reason=reason,
            authorized_by=None,
            authorization_decision=authz.context.get("authorization_decision_id"),
            policy_version=authz.context.get("policy_version"),
        )
        previous = self._index_row(instance, "default")
        vectors = (
            self.files.read_vectors(previous, index_name="default") if previous else []
        )
        if previous is not None and previous["resolution_id"] != resolution.id:
            raise ValueError(
                f"default index was prepared with resolution {previous['resolution_id']}; "
                f"upload used {resolution.id}"
            )
        vectors.extend(
            {
                "document_id": document_id,
                "page_number": page["page_number"],
                "vector": page["vector"],
            }
            for page in pages
        )
        prepared_id, storage_ref = self.files.write_index(
            instance=instance,
            name="default",
            resolution_id=resolution.id,
            instance_version=manifest.id,
            dimensions=dimensions,
            vectors=vectors,
        )
        with closing(self.gate.connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            self.gate.require_current_selection(connection, selection)
            connection.execute(
                "UPDATE instances SET current_manifest=? "
                "WHERE kind='knowledge-base' AND name=?",
                (manifest.id, instance),
            )
            self._upsert_index(
                connection,
                instance=instance,
                name="default",
                prepared_id=prepared_id,
                resolution_id=resolution.id,
                manifest_id=manifest.id,
                vector_count=len(vectors),
                dimensions=dimensions,
                storage_ref=storage_ref,
                acting=acting,
                reason=reason,
                trace_id=trace_id,
                created_at=created_at,
            )
            connection.execute(
                "INSERT INTO uploads "
                "(id, instance_name, filename, title, station, sha256, status, resolution_id, "
                "trace_id, decision_id, applied_version, prepared_ref, by_actor, by_kind, scope_id, under, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'applied', ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?)",
                (
                    upload_id,
                    instance,
                    filename,
                    title,
                    station,
                    sha256,
                    resolution.id,
                    trace_id,
                    manifest.id,
                    upload_ref,
                    acting.id,
                    acting.kind,
                    "sp://scope/root",
                    _canonical(self.gate.attribution(connection, acting)["under"]),
                    created_at,
                ),
            )
            connection.commit()
        return Upload(
            id=upload_id,
            instance=instance,
            filename=filename,
            title=title,
            station=station,
            sha256=sha256,
            status="applied",
            resolution=resolution.id,
            trace_id=trace_id,
            applied_version=manifest.id,
            created_at=created_at,
        )

    def _park_collision(
        self,
        *,
        acting: Actor,
        instance: str,
        instance_kind: str,
        current: Manifest,
        resolution: Manifest,
        trace_id: str,
        reason: str,
        upload_id: str,
        upload_ref: str,
        filename: str,
        title: str,
        station: str,
        sha256: str,
        collision: Json,
        state: Json,
        pages: list[Json],
        dimensions: int,
        created_at: str,
        authorization_decision: str | None,
        policy_version: str | None,
        selection: InstanceWritePin,
    ) -> Upload:
        default_index = self._index_row(instance, "default")
        if default_index is None:
            raise ValueError(f"instance {instance!r} has no default index to update")
        if default_index["resolution_id"] != resolution.id:
            raise ValueError(
                "default index and parked upload use different resolutions"
            )
        existing_vectors = self.files.read_vectors(default_index, index_name="default")
        decision_id = f"sp://decision/{uuid4().hex}"
        option_targets: dict[str, str] = {}
        option_indexes: dict[str, Json] = {}
        for option in ("replace", "keep-both", "archive-old"):
            candidate_id = (
                collision["id"]
                if option == "replace"
                else f"sp://document/{uuid4().hex}"
            )
            candidate = self._candidate_document(
                document_id=candidate_id,
                filename=filename,
                title=title,
                station=station,
                sha256=sha256,
                pages=pages,
            )
            if option == "replace":
                documents = [
                    candidate if document["id"] == collision["id"] else dict(document)
                    for document in state["documents"]
                ]
            else:
                documents = [dict(document) for document in state["documents"]]
                if option == "archive-old":
                    documents = [
                        {**document, "active": False}
                        if document["id"] == collision["id"]
                        else document
                        for document in documents
                    ]
                documents.append(candidate)
            target = self._mint_version(
                instance=instance,
                kind=instance_kind,
                current=current,
                next_state={"documents": documents},
                acting=acting,
                reason=reason,
                authorized_by=decision_id,
                authorization_decision=authorization_decision,
                policy_version=policy_version,
            )
            vectors = list(existing_vectors)
            if option in {"replace", "archive-old"}:
                vectors = [
                    row for row in vectors if row["document_id"] != collision["id"]
                ]
            vectors.extend(
                {
                    "document_id": candidate_id,
                    "page_number": page["page_number"],
                    "vector": page["vector"],
                }
                for page in pages
            )
            prepared_id, storage_ref = self.files.write_index(
                instance=instance,
                name="default",
                resolution_id=resolution.id,
                instance_version=target.id,
                dimensions=dimensions,
                vectors=vectors,
            )
            option_targets[option] = target.id
            option_indexes[option] = {
                "prepared_id": prepared_id,
                "storage_ref": storage_ref,
                "vector_count": len(vectors),
                "dimensions": dimensions,
            }
        proposal = {
            "instance": instance,
            "upload": upload_id,
            "existing_document": collision["id"],
            "current_instance_version": current.id,
            "options": ["replace", "keep-both", "archive-old"],
            "option_targets": option_targets,
            "option_indexes": option_indexes,
            "run": {"trace_id": trace_id, "resolution": resolution.id},
        }
        decision = self.gate.propose_option_transition(
            acting,
            act="instances.upload",
            subject=instance,
            proposal=proposal,
            from_manifest=current.id,
            option_targets=option_targets,
            reason=reason,
            decision_id=decision_id,
            selection=selection,
        )
        with closing(self.gate.connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "INSERT INTO uploads "
                "(id, instance_name, filename, title, station, sha256, status, resolution_id, "
                "trace_id, decision_id, applied_version, prepared_ref, by_actor, by_kind, scope_id, under, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'parked', ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?)",
                (
                    upload_id,
                    instance,
                    filename,
                    title,
                    station,
                    sha256,
                    resolution.id,
                    trace_id,
                    decision.id,
                    upload_ref,
                    acting.id,
                    acting.kind,
                    "sp://scope/root",
                    _canonical(self.gate.attribution(connection, acting)["under"]),
                    created_at,
                ),
            )
            connection.commit()
        return Upload(
            id=upload_id,
            instance=instance,
            filename=filename,
            title=title,
            station=station,
            sha256=sha256,
            status="parked",
            resolution=resolution.id,
            trace_id=trace_id,
            decision=decision.id,
            created_at=created_at,
        )

    def apply_decision(
        self,
        acting: Actor,
        *,
        decision_id: str,
        option: Literal["replace", "keep-both", "archive-old"],
        reason: str,
        selection: InstanceWritePin | None = None,
    ) -> Manifest:
        resolved_at = utc_now()
        with closing(self.gate.connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM decisions WHERE id=?", (decision_id,)
            ).fetchone()
            if row is None or row["act"] != "instances.upload":
                raise ValueError(f"decision is not an upload decision: {decision_id}")
            if row["status"] != "pending":
                raise ValueError(f"decision is already resolved: {decision_id}")
            if selection is None:
                raise GateRefusal(
                    f"instance decision {decision_id} must be applied through "
                    "an InstanceHandle selection"
                )
            if selection.kind != "knowledge-base" or row["subject"] != selection.name:
                raise GateRefusal(
                    f"decision {decision_id} targets knowledge-base/{row['subject']}, "
                    f"not {selection.kind}/{selection.name}"
                )
            self.gate.require_current_selection(connection, selection)
            authz = self.gate.pdp.evaluate(
                self.gate._authorization_request(
                    acting,
                    act="instances.upload",
                    subject=str(row["subject"]),
                    resource_type="transition",
                    scope=str(row["scope_id"]),
                )
            )
            if not authz.decision:
                raise GateRefusal(
                    f"actor {acting.id!r} may not perform act 'instances.upload' at "
                    f"scope {row['subject']!r}; missing perform grant"
                )
            targets = json.loads(row["option_targets"])
            target_id = targets.get(option)
            if target_id is None:
                raise ValueError(
                    f"decision {decision_id} does not offer option {option!r}"
                )
            instance_row = connection.execute(
                "SELECT * FROM instances WHERE kind='knowledge-base' AND name=?",
                (row["subject"],),
            ).fetchone()
            if (
                instance_row is None
                or instance_row["current_manifest"] != row["from_manifest"]
            ):
                current = (
                    None if instance_row is None else instance_row["current_manifest"]
                )
                reason = (
                    f"stale decision {decision_id}: subject is {current!r}, "
                    f"expected {row['from_manifest']!r}"
                )
                raise GateRefusal(
                    reason,
                    context={
                        "reason": reason,
                        "code": "stale_subject",
                        "current": current,
                        "pinned": row["from_manifest"],
                    },
                )
            target_row = connection.execute(
                "SELECT * FROM manifests WHERE id=?", (target_id,)
            ).fetchone()
            if target_row is None:
                raise GateRefusal(f"bound target manifest does not exist: {target_id}")
            proposal = json.loads(row["proposal"])
            index = proposal["option_indexes"][option]
            upload_row = connection.execute(
                "SELECT * FROM uploads WHERE id=? AND decision_id=? AND status='parked'",
                (proposal["upload"], decision_id),
            ).fetchone()
            if upload_row is None:
                raise ValueError(f"decision {decision_id} has no parked upload")
            connection.execute(
                "UPDATE instances SET current_manifest=? "
                "WHERE kind='knowledge-base' AND name=?",
                (target_id, row["subject"]),
            )
            self._upsert_index(
                connection,
                instance=str(row["subject"]),
                name="default",
                prepared_id=index["prepared_id"],
                resolution_id=upload_row["resolution_id"],
                manifest_id=target_id,
                vector_count=index["vector_count"],
                dimensions=index["dimensions"],
                storage_ref=index["storage_ref"],
                acting=acting,
                reason=reason,
                trace_id=upload_row["trace_id"],
                created_at=resolved_at,
            )
            connection.execute(
                "UPDATE uploads SET status='applied', applied_version=? WHERE id=?",
                (target_id, upload_row["id"]),
            )
            application = {
                "from_manifest": row["from_manifest"],
                "to_manifest": target_id,
                "instance_version": target_id,
                "upload": upload_row["id"],
                "applied_by": acting.id,
            }
            connection.execute(
                "UPDATE decisions SET status='resolved', resolution=?, resolved_by=?, "
                "resolved_by_kind=?, resolution_authorization_decision=?, "
                "resolution_policy_version=?, resolved_reason=?, application=?, resolved_at=? "
                "WHERE id=?",
                (
                    _canonical({"option": option}),
                    acting.id,
                    acting.kind,
                    authz.context.get("authorization_decision_id"),
                    authz.context.get("policy_version"),
                    reason,
                    _canonical(application),
                    resolved_at,
                    decision_id,
                ),
            )
            connection.commit()
        return self.gate.resolve(target_id)

    def list_documents(self, instance: str) -> list[Document]:
        return [
            self._document(item)
            for item in self._current_content(instance)["documents"]
        ]

    def get_document(self, instance: str, document_id: str) -> Document:
        document = next(
            (item for item in self.list_documents(instance) if item.id == document_id),
            None,
        )
        if document is None:
            raise ValueError(f"document does not exist: {document_id}")
        return document

    def list_uploads(self, instance: str) -> list[Upload]:
        self.gate.get_instance(instance, kind="knowledge-base")
        with closing(self.gate.connect()) as connection:
            rows = connection.execute(
                "SELECT * FROM uploads WHERE instance_name=? ORDER BY seq", (instance,)
            ).fetchall()
        return [self._upload(row) for row in rows]

    def list_indexes(self, instance: str) -> list[NamedIndex]:
        self.gate.get_instance(instance, kind="knowledge-base")
        with closing(self.gate.connect()) as connection:
            rows = connection.execute(
                "SELECT * FROM kb_indexes WHERE instance_name=? ORDER BY name",
                (instance,),
            ).fetchall()
        return [self._named_index(row) for row in rows]

    def seal_release(
        self,
        acting: Actor,
        *,
        runnable: str,
        profile: str,
        values: Json | None,
        reason: str,
    ) -> Manifest:
        if not reason.strip():
            raise ValueError("seal reason must not be empty")
        with closing(self.gate.connect()) as connection:
            runnable_row = connection.execute(
                "SELECT scope_id FROM runnables WHERE name=?", (runnable,)
            ).fetchone()
        # An absent runnable is refused by the registered-space check below;
        # until then it has no scope of its own, so evaluate at root.
        seal_scope = (
            runnable_row["scope_id"]
            if runnable_row is not None
            else "sp://scope/root"
        )
        try:
            authz = self.gate.authorize(
                acting,
                act="releases.seal",
                subject=runnable,
                resource_type="runnable",
                scope=seal_scope,
            )
        except GateRefusal as error:
            raise GateRefusal("release sealing requires a human operator") from error
        with closing(self.gate.connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            registered = connection.execute(
                "SELECT space_ref FROM runnables WHERE name=?", (runnable,)
            ).fetchone()
            expected_space = (
                f"{handbook_agent_space.__module__}:{handbook_agent_space.__qualname__}"
            )
            if registered is None or registered["space_ref"] != expected_space:
                raise ValueError(
                    f"runnable {runnable!r} is not the registered handbook agent space"
                )
            profile_row = connection.execute(
                "SELECT current_manifest FROM instances "
                "WHERE name=? AND kind='product-variant'",
                (profile,),
            ).fetchone()
            if profile_row is None:
                raise ValueError(f"profile instance is not registered: {profile!r}")
            profile_manifest_row = connection.execute(
                "SELECT * FROM manifests WHERE id=?",
                (profile_row["current_manifest"],),
            ).fetchone()
            profile_manifest = self.gate._manifest(profile_manifest_row)
            profile_resolution_row = connection.execute(
                "SELECT * FROM manifests WHERE id=?",
                (profile_manifest.birth_resolution,),
            ).fetchone()
            profile_resolution = self.gate._manifest(profile_resolution_row)
            if profile_resolution.role != "resolution":
                raise ValueError("profile birth pin is not a resolution manifest")
            # The profile BINDS its knowledge base at birth; sealing follows
            # that instance to its current version — exactly the snapshot a
            # preview's configure(uses=) froze, so the door below finds the
            # resolution the operator already previewed.
            born_against = profile_resolution.as_resolution().uses.get("kb")
            if born_against is None:
                raise ValueError(f"profile binds no knowledge base: {profile!r}")
            knowledge_base = self.gate._manifest(
                connection.execute(
                    "SELECT * FROM manifests WHERE id=?", (born_against,)
                ).fetchone()
            ).subject
            kb_row = connection.execute(
                "SELECT current_manifest FROM instances "
                "WHERE name=? AND kind='knowledge-base'",
                (knowledge_base,),
            ).fetchone()
            if kb_row is None:
                raise ValueError(
                    f"profile refers to missing knowledge base: {knowledge_base!r}"
                )
            kb_version = self.gate._manifest(
                connection.execute(
                    "SELECT * FROM manifests WHERE id=?",
                    (kb_row["current_manifest"],),
                ).fetchone()
            ).as_instance_version()
            composition, resolution_draft = mint_resolution(
                handbook_agent_space,
                runnable=runnable,
                values={**profile_resolution.submitted, **(values or {})},
                bindings=(
                    ResolvedContentBinding(
                        name="kb", snapshot=kb_version, source="chosen"
                    ),
                ),
            )
            index_name = getattr(composition, "index", None)
            if not isinstance(index_name, str):
                raise ValueError("release runtime must select a named index")
            row = connection.execute(
                "SELECT knowledge_base.current_manifest AS knowledge_base_manifest, "
                "profile.current_manifest AS profile_manifest, "
                "prepared.name AS index_name, prepared.prepared_id, "
                "prepared.resolution_id, prepared.instance_version, "
                "prepared.dimensions "
                "FROM instances AS knowledge_base "
                "JOIN kb_indexes AS prepared "
                "ON prepared.instance_name=knowledge_base.name "
                "JOIN instances AS profile ON profile.name=? "
                "WHERE knowledge_base.name=? AND prepared.name=? "
                "AND knowledge_base.kind='knowledge-base' "
                "AND profile.kind='product-variant'",
                (profile, knowledge_base, index_name),
            ).fetchone()
            connection.commit()
        if row is None:
            raise ValueError(
                f"release composition is unavailable for {knowledge_base}/{index_name} "
                f"and profile {profile!r}"
            )
        resolution = self.gate.resolution_for_draft(resolution_draft)
        if row["instance_version"] != row["knowledge_base_manifest"]:
            raise ValueError(
                f"prepared index {index_name!r} is stale for knowledge base "
                f"{row['knowledge_base_manifest']}"
            )
        knowledge_base_manifest = self.gate.resolve(str(row["knowledge_base_manifest"]))
        knowledge_base_digest = knowledge_base_manifest.content_ref.removeprefix(
            "sha256:"
        )
        prepared_id = str(row["prepared_id"])
        prepared_digest = prepared_id.removeprefix("sp://prepared-index/")
        prepared = PreparedIndex(
            name=str(row["index_name"]),
            id=prepared_id,
            resolution=str(row["resolution_id"]),
            instance_version=str(row["instance_version"]),
            dimensions=int(row["dimensions"]),
            prepared_digest=prepared_digest,
            knowledge_base_digest=knowledge_base_digest,
        )
        self.files.read_prepared_index(knowledge_base, prepared)
        state = HandbookReleaseState(
            runnable=runnable,
            resolution=resolution.id,
            profile=profile,
            reason=reason,
            content=[
                str(row["knowledge_base_manifest"]),
                str(row["profile_manifest"]),
            ],
            prepared_index=prepared,
        )
        return self.gate.mint_manifest(
            subject=runnable,
            role="release",
            state=state.model_dump(mode="json"),
            materials=[
                MaterialReference(name="prepared-index", digest=prepared_digest),
                MaterialReference(name="knowledge-base", digest=knowledge_base_digest),
            ],
            provenance=[
                ProvenanceEdge(relation="resolution", target=resolution.id),
                *(
                    ProvenanceEdge(relation="content", target=manifest_id)
                    for manifest_id in state.content
                ),
            ],
            principal=acting.id,
            authorization_decision=authz.context.get("authorization_decision_id"),
            policy_version=authz.context.get("policy_version"),
        )

    def propose_live(
        self,
        acting: Actor,
        *,
        name: str,
        release_id: str,
        evidence: list[str],
        reason: str,
        bridge: PhoenixBridge,
    ) -> Decision:
        if not evidence:
            raise ValueError(
                "live proposal requires one or more evaluation evidence traces"
            )
        release = self.gate.resolve(release_id)
        if release.role != "release":
            raise ValueError(f"live target is not a release manifest: {release_id}")
        state = HandbookReleaseState.model_validate(release.state)
        for trace_id in evidence:
            try:
                evaluation = bridge.evaluation(trace_id)
            except (ValueError, httpx.HTTPError) as error:
                raise ValueError(
                    f"evaluation evidence trace is not present or valid: {trace_id}"
                ) from error
            if evaluation.target_resolution != state.resolution:
                raise ValueError(
                    f"evaluation target resolution {evaluation.target_resolution} does not "
                    f"match release resolution {state.resolution}"
                )
            for case in evaluation.cases:
                if case.target_resolution != state.resolution:
                    raise ValueError(
                        "evaluation case target resolution does not match the release"
                    )
                if case.answer_content != state.content:
                    raise ValueError(
                        "evaluation case content does not match release knowledge base/profile"
                    )
                try:
                    answer = bridge.answer_trace(case.answer_trace_id)
                except (ValueError, httpx.HTTPError) as error:
                    raise ValueError(
                        f"evaluation answer trace is not present or valid: "
                        f"{case.answer_trace_id}"
                    ) from error
                if answer.resolution != case.target_resolution:
                    raise ValueError(
                        "evaluation answer trace resolution does not match its frozen case"
                    )
                if answer.content != case.answer_content:
                    raise ValueError(
                        "evaluation answer trace content does not match its frozen case"
                    )
                if answer.question != case.question:
                    raise ValueError(
                        "evaluation answer trace question does not match its frozen case"
                    )
                if answer.answer != case.actual_answer:
                    raise ValueError(
                        "evaluation answer trace answer does not match its frozen case"
                    )
        return self.gate.propose_deployment_transition(
            acting,
            subject=name,
            to_manifest=release.id,
            evidence=evidence,
            reason=reason,
        )

    def add_index(
        self,
        acting: Actor,
        *,
        instance: str,
        name: str,
        resolution_id: str,
        trace_id: str,
        reason: str,
        index_rows: list[Json],
        selection: InstanceWritePin,
    ) -> NamedIndex:
        if selection.kind != "knowledge-base" or selection.name != instance:
            raise GateRefusal(
                f"add_index targets knowledge-base/{instance}, not "
                f"{selection.kind}/{selection.name}"
            )
        target = self.gate.get_instance(instance, kind="knowledge-base")
        self.gate.authorize(
            acting,
            act="instances.add-index",
            subject=instance,
            resource_type="instance",
            scope=target.scope_id,
        )
        with closing(self.gate.connect()) as connection:
            self.gate.require_current_selection(connection, selection)
        resolution = self.gate.resolve(resolution_id)
        _seed, dimensions = self._embedding_settings(resolution)
        documents = {
            document.id: document
            for document in self.list_documents(instance)
            if document.active
        }
        vectors = self._validated_vectors(index_rows, documents, dimensions=dimensions)
        prepared_id, storage_ref = self.files.write_index(
            instance=instance,
            name=name,
            resolution_id=resolution.id,
            instance_version=target.current_manifest,
            dimensions=dimensions,
            vectors=vectors,
        )
        with closing(self.gate.connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            self.gate.require_current_selection(connection, selection)
            self._upsert_index(
                connection,
                instance=instance,
                name=name,
                prepared_id=prepared_id,
                resolution_id=resolution.id,
                manifest_id=target.current_manifest,
                vector_count=len(vectors),
                dimensions=dimensions,
                storage_ref=storage_ref,
                acting=acting,
                reason=reason,
                trace_id=trace_id,
                created_at=utc_now(),
            )
            connection.commit()
        return self._named_index(self._index_row(instance, name))

    def search(
        self,
        instance: str,
        *,
        query: str,
        index: str,
        limit: int = 5,
        expected_instance_version: str | None = None,
    ) -> list[SearchHit]:
        target = self.gate.get_instance(instance, kind="knowledge-base")
        if (
            expected_instance_version
            and expected_instance_version != target.current_manifest
        ):
            raise ValueError(
                f"instance {instance!r} changed from expected {expected_instance_version} "
                f"to {target.current_manifest}"
            )
        index_row = self._index_row(instance, index)
        if index_row is None:
            raise ValueError(f"index does not exist: {instance}/{index}")
        if index_row["instance_version"] != target.current_manifest:
            raise ValueError(f"index {index!r} is stale for {target.current_manifest}")
        resolution = self.gate.resolve(index_row["resolution_id"])
        seed, dimensions = self._embedding_settings(resolution)
        query_vector = SeededHashEmbedder(seed=seed, dimensions=dimensions).embed_text(
            query
        )
        documents = {
            document.id: document
            for document in self.list_documents(instance)
            if document.active
        }
        hits: list[SearchHit] = []
        for row in self.files.read_vectors(index_row, index_name=index):
            document = documents.get(row["document_id"])
            if document is None:
                continue
            page = next(
                page
                for page in document.pages
                if page.page_number == row["page_number"]
            )
            hits.append(
                SearchHit(
                    index=index,
                    document_id=document.id,
                    title=document.title,
                    station=document.station,
                    page_number=page.page_number,
                    text=page.text,
                    score=cosine_similarity(query_vector, row["vector"]),
                )
            )
        return sorted(
            hits, key=lambda item: (-item.score, item.document_id, item.page_number)
        )[:limit]

    def search_release(
        self,
        release_id: str,
        *,
        query: str,
        limit: int,
    ) -> list[SearchHit]:
        retained = self._read_release_search(release_id)
        prepared = retained.state.prepared_index
        query_vector = SeededHashEmbedder(
            seed=retained.seed, dimensions=retained.dimensions
        ).embed_text(query)
        documents = {
            document.id: document
            for document in (
                self._document(item) for item in retained.content["documents"]
            )
            if document.active
        }
        hits: list[SearchHit] = []
        for row in retained.vectors:
            document = documents.get(row.get("document_id"))
            if document is None:
                continue
            page = next(
                (
                    item
                    for item in document.pages
                    if item.page_number == row.get("page_number")
                ),
                None,
            )
            vector = row.get("vector")
            if (
                page is None
                or not isinstance(vector, list)
                or len(vector) != retained.dimensions
            ):
                raise ValueError(
                    "release prepared index vector composition is malformed"
                )
            hits.append(
                SearchHit(
                    index=prepared.name,
                    document_id=document.id,
                    title=document.title,
                    station=document.station,
                    page_number=page.page_number,
                    text=page.text,
                    score=cosine_similarity(query_vector, vector),
                )
            )
        return sorted(
            hits, key=lambda item: (-item.score, item.document_id, item.page_number)
        )[:limit]

    def _read_release_search(self, release_id: str) -> RetainedReleaseSearch:
        release = self.gate.resolve(release_id)
        if release.role != "release":
            raise ValueError(f"search target is not a release manifest: {release_id}")
        state = HandbookReleaseState.model_validate(release.state)
        knowledge_base = self._validate_release_composition(release, state)
        prepared = state.prepared_index
        retained_digest = knowledge_base.content_ref.removeprefix("sha256:")
        if retained_digest != prepared.knowledge_base_digest:
            raise ValueError(
                "release knowledge base digest does not match its instance version"
            )
        content = self.files.read_content_digest(prepared.knowledge_base_digest)
        vectors = self.files.read_prepared_index(knowledge_base.subject, prepared)
        preparation_resolution = self.gate.resolve(prepared.resolution)
        seed, dimensions = self._embedding_settings(preparation_resolution)
        if dimensions != prepared.dimensions:
            raise ValueError(
                "release prepared index dimensions do not match resolution"
            )
        return RetainedReleaseSearch(
            release=release,
            state=state,
            content=content,
            vectors=vectors,
            seed=seed,
            dimensions=dimensions,
        )

    def _validate_release_composition(
        self, release: Manifest, state: HandbookReleaseState
    ) -> Manifest:
        prepared = state.prepared_index
        if len(state.content) != 2:
            raise ValueError(
                "release content composition must contain exactly one knowledge "
                "base and one profile"
            )
        knowledge_base_id, profile_id = state.content
        if knowledge_base_id == profile_id:
            raise ValueError("release knowledge base and profile pins must be distinct")
        if prepared.instance_version != knowledge_base_id:
            raise ValueError(
                "release composition prepared index instance version does not match "
                "its knowledge base"
            )
        if prepared.id != f"sp://prepared-index/{prepared.prepared_digest}":
            raise ValueError("release prepared index id does not match its digest")
        expected_materials = [
            MaterialReference(name="prepared-index", digest=prepared.prepared_digest),
            MaterialReference(
                name="knowledge-base",
                digest=prepared.knowledge_base_digest,
            ),
        ]
        if release.materials != expected_materials:
            raise ValueError(
                "release materials must be exactly ordered prepared-index and "
                "knowledge-base digests"
            )

        resolution = self.gate.resolve(state.resolution)
        if resolution.role != "resolution":
            raise ValueError("release resolution pin is not a resolution manifest")
        selected = {
            parameter.path: parameter.selected for parameter in resolution.parameters
        }
        expected_index = selected.get("index")
        # The KB is the resolution's content coordinate, so the release's own
        # content pin must BE the version the resolution was configured
        # against — an exact version identity, not a name that agrees.
        expected_knowledge_base = resolution.as_resolution().uses.get("kb")
        if expected_knowledge_base is None or not isinstance(expected_index, str):
            raise ValueError(
                "release resolution must bind a knowledge base and select a "
                "named index"
            )
        if expected_knowledge_base != knowledge_base_id:
            raise ValueError(
                "release knowledge base pin is not the version its resolution "
                "was configured against"
            )
        if prepared.name != expected_index:
            raise ValueError(
                "release prepared index does not match its resolution selection"
            )

        knowledge_base = self.gate.resolve(knowledge_base_id)
        if (
            knowledge_base.role != "instance-version"
            or knowledge_base.state.get("kind") != "knowledge-base"
        ):
            raise ValueError(
                "release knowledge base pin is not the expected knowledge-base "
                "instance version"
            )
        profile = self.gate.resolve(profile_id)
        if (
            profile.role != "instance-version"
            or profile.subject != state.profile
            or profile.state.get("kind") != "product-variant"
        ):
            raise ValueError(
                "release profile pin is not the expected product-variant "
                "instance version"
            )
        return knowledge_base

    def verify_release(self, release_id: str) -> Manifest:
        """Refuse before execution when any retained release material is unusable."""
        return self._read_release_search(release_id).release

    def release_documents(self, release_id: str) -> list[Document]:
        """Read the exact documents retained by one release."""
        retained = self._read_release_search(release_id)
        return [
            document
            for document in (
                self._document(item) for item in retained.content["documents"]
            )
            if document.active
        ]

    def _mint_version(
        self,
        *,
        instance: str,
        kind: str,
        current: Manifest,
        next_state: Json,
        acting: Actor,
        reason: str,
        authorized_by: str | None,
        authorization_decision: str | None,
        policy_version: str | None,
    ) -> Manifest:
        content_ref = self.gate._write_instance_content(next_state)
        documents = [
            document
            for document in next_state.get("documents", [])
            if document.get("active", True)
        ]
        return self.gate.mint_manifest(
            subject=instance,
            role="instance-version",
            state={
                "instance": instance,
                "kind": kind,
                "version": current.version + 1,
                "documents": len(documents),
                "status": "prepared" if documents else "empty",
                "reason": reason,
                "authorized_by": authorized_by,
                "content_ref": content_ref,
                "by_kind": acting.kind,
            },
            materials=self.gate._materials_for_content_ref(content_ref),
            provenance=[
                ProvenanceEdge(
                    relation="birth-resolution", target=current.birth_resolution
                ),
                ProvenanceEdge(relation="parent", target=current.id),
            ],
            principal=acting.id,
            # A version lives where its instance lives — derived, never
            # caller-claimed.
            scope_id=self.gate.get_instance(instance, kind=kind).scope_id,
            authorization_decision=authorization_decision,
            policy_version=policy_version,
        )

    def _current_content(self, instance: str) -> Json:
        return self._content(
            self.gate.resolve(
                self.gate.get_instance(
                    instance, kind="knowledge-base"
                ).current_manifest
            )
        )

    def _content(self, manifest: Manifest) -> Json:
        content = self.gate._read_instance_content(manifest.content_ref)
        return {"documents": list(content.get("documents", []))}

    def _index_row(self, instance: str, name: str) -> sqlite3.Row | None:
        with closing(self.gate.connect()) as connection:
            return connection.execute(
                "SELECT * FROM kb_indexes WHERE instance_name=? AND name=?",
                (instance, name),
            ).fetchone()

    def _upsert_index(
        self,
        connection: sqlite3.Connection,
        *,
        instance: str,
        name: str,
        prepared_id: str,
        resolution_id: str,
        manifest_id: str,
        vector_count: int,
        dimensions: int,
        storage_ref: str,
        acting: Actor,
        reason: str,
        trace_id: str,
        created_at: str,
    ) -> None:
        connection.execute(
            "INSERT INTO kb_indexes "
            "(instance_name, name, prepared_id, resolution_id, instance_version, vector_count, "
            "dimensions, storage_ref, by_actor, by_kind, scope_id, under, reason, trace_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(instance_name, name) DO UPDATE SET prepared_id=excluded.prepared_id, "
            "resolution_id=excluded.resolution_id, instance_version=excluded.instance_version, "
            "vector_count=excluded.vector_count, dimensions=excluded.dimensions, "
            "storage_ref=excluded.storage_ref, by_actor=excluded.by_actor, by_kind=excluded.by_kind, "
            "scope_id=excluded.scope_id, under=excluded.under, "
            "reason=excluded.reason, trace_id=excluded.trace_id, created_at=excluded.created_at",
            (
                instance,
                name,
                prepared_id,
                resolution_id,
                manifest_id,
                vector_count,
                dimensions,
                storage_ref,
                acting.id,
                acting.kind,
                "sp://scope/root",
                _canonical(self.gate.attribution(connection, acting)["under"]),
                reason,
                trace_id,
                created_at,
            ),
        )

    @staticmethod
    def _embedding_settings(resolution: Manifest) -> tuple[str, int]:
        values = {
            parameter.path: parameter.selected for parameter in resolution.parameters
        }
        seed = values.get("embedding.seed")
        dimensions = values.get("embedding.dimensions")
        if not isinstance(seed, str) or not isinstance(dimensions, int):
            raise ValueError(f"resolution {resolution.id} lacks embedding settings")
        return seed, dimensions

    @staticmethod
    def _validated_pages(index_rows: list[Json], *, dimensions: int) -> list[Json]:
        pages: list[Json] = []
        for row in index_rows:
            page_number = row.get("page_number")
            text = row.get("text")
            vector = row.get("vector")
            if not isinstance(page_number, int) or page_number < 1:
                raise ValueError("prepared page_number must be a positive integer")
            if not isinstance(text, str) or not text:
                raise ValueError("prepared page text must be non-empty")
            if not isinstance(vector, list) or len(vector) != dimensions:
                raise ValueError(f"prepared vector must have {dimensions} dimensions")
            pages.append({"page_number": page_number, "text": text, "vector": vector})
        if not pages:
            raise ValueError("upload preparation produced no pages")
        return pages

    @staticmethod
    def _validated_vectors(
        rows: list[Json], documents: dict[str, Document], *, dimensions: int
    ) -> list[Json]:
        vectors: list[Json] = []
        for row in rows:
            document_id = row.get("document_id")
            page_number = row.get("page_number")
            vector = row.get("vector")
            document = documents.get(document_id)
            if document is None:
                raise ValueError(
                    f"prepared vector names unknown document: {document_id}"
                )
            if page_number not in {page.page_number for page in document.pages}:
                raise ValueError(
                    f"prepared vector names unknown page: {document_id}/{page_number}"
                )
            if not isinstance(vector, list) or len(vector) != dimensions:
                raise ValueError(f"prepared vector must have {dimensions} dimensions")
            vectors.append(
                {
                    "document_id": document_id,
                    "page_number": page_number,
                    "vector": vector,
                }
            )
        return vectors

    @staticmethod
    def _candidate_document(
        *,
        document_id: str,
        filename: str,
        title: str,
        station: str,
        sha256: str,
        pages: list[Json],
    ) -> Json:
        return {
            "id": document_id,
            "title": title,
            "filename": filename,
            "station": station,
            "sha256": sha256,
            "active": True,
            "pages": [
                {"page_number": page["page_number"], "text": page["text"]}
                for page in pages
            ],
        }

    @staticmethod
    def _document(value: Json) -> Document:
        return Document(
            **{
                key: value[key]
                for key in ("id", "title", "filename", "station", "sha256", "active")
            },
            pages=[DocumentPage.model_validate(page) for page in value["pages"]],
        )

    @staticmethod
    def _named_index(row: sqlite3.Row) -> NamedIndex:
        return NamedIndex(
            name=row["name"],
            prepared_id=row["prepared_id"],
            resolution=row["resolution_id"],
            instance_version=row["instance_version"],
            vector_count=row["vector_count"],
            dimensions=row["dimensions"],
            storage_ref=row["storage_ref"],
        )

    @staticmethod
    def _upload(row: sqlite3.Row) -> Upload:
        return Upload(
            id=row["id"],
            instance=row["instance_name"],
            filename=row["filename"],
            title=row["title"],
            station=row["station"],
            sha256=row["sha256"],
            status=row["status"],
            resolution=row["resolution_id"],
            trace_id=row["trace_id"],
            decision=row["decision_id"],
            applied_version=row["applied_version"],
            created_at=row["created_at"],
        )
