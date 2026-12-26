"""The instances/manifests seam: the record spine's writers and readers."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from pathlib import Path
from typing import Any
from uuid import uuid4

from sp.address import format_address, parse_address
from sp.authz import (
    AuthorizationResponse,
)
from sp.identity import fingerprint_effective_configuration
from sp.mint import moved_since, sealed_build
from sp.records import (
    Actor,
    ChainVerification,
    ContentRevision,
    ContentRevisionHead,
    ContentRevisionSnapshot,
    Decision,
    Instance,
    InstanceSelection,
    InstanceWritePin,
    Json,
    KindManifest,
    Manifest,
    MaterialReference,
    ProvenanceEdge,
    ResidenceTransfer,
    ResidenceTransferImport,
    ResidenceTransferItem,
    ResidenceTransferReceipt,
    ResolutionDraft,
    Runnable,
    utc_now,
)

from sp.store._base import (
    ROOT_SCOPE,
    SEEDED_KIND_MANIFESTS,
    GateRefusal,
    _canonical,
    _scope_chain,
)


def _publication_options(selection: InstanceWritePin, target: Manifest) -> dict[str, str]:
    """A parked next version is published or refused: `keep` leaves the version it was proposed from current."""
    return {"publish": target.id, "keep": selection.version}


class _Instances:
    """instances seam methods of GateStore (composed in sp.store._core)."""

    def _seed_kind_manifests(self, connection: sqlite3.Connection) -> None:
        """Mint the existing kinds' manifests once; content-addressed and idempotent."""
        operator = connection.execute(
            "SELECT id FROM actors WHERE role = 'operator' ORDER BY seq LIMIT 1"
        ).fetchone()
        if operator is None:
            return
        principal = str(operator["id"])
        created_at = utc_now()
        if (
            connection.execute(
                "SELECT 1 FROM manifests WHERE role='scope' AND subject=?",
                (ROOT_SCOPE,),
            ).fetchone()
            is None
        ):
            self._store_manifest(
                connection,
                subject=ROOT_SCOPE,
                role="scope",
                state={
                    "scope": ROOT_SCOPE,
                    "segment": "/",
                    "parent": None,
                    "display_path": "/",
                    "reason": "gate initialization",
                },
                materials=[],
                provenance=[],
                principal=principal,
                scope_id=ROOT_SCOPE,
                authorization_decision=None,
                policy_version=None,
                created_at=created_at,
                legacy_id=None,
            )
        for declaration in SEEDED_KIND_MANIFESTS:
            self._store_kind_manifest_row(
                connection,
                declaration=declaration,
                principal=principal,
                created_at=created_at,
            )

    def _store_kind_manifest_row(
        self,
        connection: sqlite3.Connection,
        *,
        declaration: KindManifest,
        principal: str,
        created_at: str,
    ) -> Manifest:
        body = {
            "subject": declaration.kind,
            "role": "kind-manifest",
            "state": declaration.model_dump(mode="json"),
            "materials": [],
            "provenance": [],
            "principal": principal,
            "scope_id": ROOT_SCOPE,
            "under": self._lineage(connection, principal),
            "authorization_decision": None,
            "policy_version": None,
        }
        encoded = _canonical(body)
        digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        manifest_id = format_address("manifest", digest)
        connection.execute(
            "INSERT OR IGNORE INTO manifests "
            "(id, subject, role, body, body_digest, created_at, legacy_id, predecessor_digest) "
            "VALUES (?, ?, ?, ?, ?, ?, NULL, ?)",
            (
                manifest_id,
                declaration.kind,
                "kind-manifest",
                encoded,
                digest,
                created_at,
                (lambda row: None if row is None else str(row[0]))(
                    connection.execute(
                        "SELECT body_digest FROM manifests ORDER BY rowid DESC LIMIT 1"
                    ).fetchone()
                ),
            ),
        )
        return self._manifest(
            connection.execute(
                "SELECT * FROM manifests WHERE id = ?", (manifest_id,)
            ).fetchone()
        )

    @staticmethod
    def _materials_for_content_ref(content_ref: str) -> list[MaterialReference]:
        if re.fullmatch(r"sha256:[0-9a-f]{64}", content_ref) is not None:
            return [
                MaterialReference(
                    name="content",
                    digest=content_ref.removeprefix("sha256:"),
                    location=content_ref,
                    media_type="application/json",
                )
            ]
        return []

    def register_runnable(
        self,
        acting: Actor,
        *,
        name: str,
        space_ref: str,
        input_signature: dict[str, str],
        scope: str,
    ) -> Runnable:
        scope = self.get_scope(scope).id
        held = self.authorize(
            acting,
            act="runnables.register",
            subject=name,
            resource_type="runnable",
            scope=scope,
        )
        created_at = utc_now()
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self.authorize(
                acting,
                act="runnables.register",
                subject=name,
                resource_type="runnable",
                scope=scope,
                connection=connection,
                held=held,
            )
            try:
                connection.execute(
                    "INSERT INTO runnables "
                    "(name, space_ref, input_signature, registered_by, registered_by_kind, scope_id, under, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        name,
                        space_ref,
                        _canonical(input_signature),
                        acting.id,
                        acting.kind,
                        scope,
                        _canonical(self._lineage(connection, acting.id)),
                        created_at,
                    ),
                )
            except sqlite3.IntegrityError as error:
                # A runnable name is registered once; a repeat (or a lost
                # race for the name) is a conflict the route renders as 409,
                # never a crash.
                raise ValueError(
                    f"runnable is already registered: {name!r}"
                ) from error
            connection.commit()
        return Runnable(
            name=name,
            space_ref=space_ref,
            input_signature=input_signature,
            registered_by=acting.id,
            registered_by_kind=acting.kind,
            scope_id=scope,
            under=self.lineage(acting.id),
            created_at=created_at,
        )

    @staticmethod
    def _runnable(row: sqlite3.Row) -> Runnable:
        return Runnable(
            name=row["name"],
            space_ref=row["space_ref"],
            input_signature=json.loads(row["input_signature"]),
            registered_by=row["registered_by"],
            registered_by_kind=row["registered_by_kind"],
            scope_id=row["scope_id"],
            under=json.loads(row["under"]),
            created_at=row["created_at"],
        )

    def list_runnables(self) -> list[Runnable]:
        with self.borrow() as connection:
            rows = connection.execute(
                "SELECT * FROM runnables ORDER BY name"
            ).fetchall()
        return [self._runnable(row) for row in rows]

    def get_runnable(self, name: str) -> Runnable:
        """One phone-book row by name — the indexed read, never a scan."""
        with self.borrow() as connection:
            row = connection.execute(
                "SELECT * FROM runnables WHERE name = ?", (name,)
            ).fetchone()
        if row is None:
            raise ValueError(f"runnable is not registered: {name!r}")
        return self._runnable(row)

    def register_kind_manifest(
        self, acting: Actor, *, declaration: KindManifest
    ) -> Manifest:
        """Mint a kind manifest into the registry — a declaration, never behavior."""
        held = self.authorize(
            acting,
            act="kinds.register",
            subject=declaration.kind,
            resource_type="kind",
        )
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            authz = self.authorize(
                acting,
                act="kinds.register",
                subject=declaration.kind,
                resource_type="kind",
                connection=connection,
                held=held,
            )
            if self._kind_manifest(connection, declaration.kind) is not None:
                raise ValueError(f"kind is already registered: {declaration.kind!r}")
            for door, runnable in sorted(declaration.doors.items()):
                if (
                    connection.execute(
                        "SELECT 1 FROM runnables WHERE name = ?", (runnable,)
                    ).fetchone()
                    is None
                ):
                    raise ValueError(
                        f"kind {declaration.kind!r} declares door {door!r} "
                        f"for runnable {runnable!r}, but that runnable is not registered"
                    )
            if declaration.creation_operation is not None:
                if (
                    connection.execute(
                        "SELECT 1 FROM runnables WHERE name = ?",
                        (declaration.creation_operation,),
                    ).fetchone()
                    is None
                ):
                    raise ValueError(
                        f"kind {declaration.kind!r} declares creation operation "
                        f"{declaration.creation_operation!r}, but that runnable "
                        "is not registered"
                    )
            manifest = self._store_manifest(
                connection,
                subject=declaration.kind,
                role="kind-manifest",
                state=declaration.model_dump(mode="json"),
                materials=[],
                provenance=[],
                principal=acting.id,
                authorization_decision=authz.context.get("authorization_decision_id"),
                policy_version=authz.context.get("policy_version"),
                created_at=utc_now(),
                legacy_id=None,
            )
            connection.commit()
        return manifest

    def _kind_manifest(
        self, connection: sqlite3.Connection, kind: str
    ) -> KindManifest | None:
        row = connection.execute(
            "SELECT * FROM manifests WHERE role = 'kind-manifest' AND subject = ? "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (kind,),
        ).fetchone()
        if row is None:
            return None
        return KindManifest.model_validate(self._manifest(row).state)

    def kind_manifest(self, kind: str) -> KindManifest:
        with self.borrow() as connection:
            manifest = self._kind_manifest(connection, kind)
        if manifest is None:
            raise ValueError(f"kind is not registered: {kind!r}")
        return manifest

    def list_kind_manifests(self) -> list[KindManifest]:
        with self.borrow() as connection:
            subjects = [
                str(row["subject"])
                for row in connection.execute(
                    "SELECT DISTINCT subject FROM manifests "
                    "WHERE role = 'kind-manifest' ORDER BY subject"
                ).fetchall()
            ]
            return [
                manifest
                for subject in subjects
                if (manifest := self._kind_manifest(connection, subject)) is not None
            ]

    def verify_chain(self) -> ChainVerification:
        """Verify the manifest ledger and name the first edited/deleted row."""
        previous: str | None = None
        with self.borrow() as connection:
            rows = connection.execute(
                "SELECT rowid, * FROM manifests ORDER BY rowid"
            ).fetchall()
        for row in rows:
            row_id = str(row["id"])
            actual = hashlib.sha256(str(row["body"]).encode("utf-8")).hexdigest()
            if actual != row["body_digest"] or row["predecessor_digest"] != previous:
                return ChainVerification(valid=False, first_break=row_id)
            previous = str(row["body_digest"])
        return ChainVerification(valid=True)

    def mint_manifest(
        self,
        *,
        subject: str,
        role: str,
        state: Json,
        materials: list[MaterialReference],
        provenance: list[ProvenanceEdge],
        principal: str,
        authorization_decision: str | None,
        policy_version: str | None,
        scope_id: str = ROOT_SCOPE,
        legacy_id: str | None = None,
    ) -> Manifest:
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            manifest = self._store_manifest(
                connection,
                subject=subject,
                role=role,
                state=state,
                materials=materials,
                provenance=provenance,
                principal=principal,
                scope_id=scope_id,
                authorization_decision=authorization_decision,
                policy_version=policy_version,
                created_at=utc_now(),
                legacy_id=legacy_id,
            )
            connection.commit()
        return manifest

    def seal_release(
        self,
        acting: Actor,
        *,
        subject: str,
        materials: list[tuple[str, str]],
        evidence: Json,
        reason: str,
        scope: str,
        builds: list[str] | None = None,
    ) -> Manifest:
        """Seal exact local Instance Version Pins into one Release Manifest.

        This is the reusable authority seam beneath product-specific release
        composition. Resolution, authorization, Scope checks, and the write
        share one ``BEGIN IMMEDIATE`` snapshot; callers never reach the
        generic Manifest mint door.

        ``builds`` are build records (Resolutions), at most one per runnable,
        each a build of exactly what the release seals: minted at its scope,
        folding exactly the layer versions it seals for that runnable, binding
        only content it seals, and trying no value. The release holds each by
        its runnable (``state["builds"]``), so every value the build recorded,
        defaults included, is sealed with it (ADR
        0026-a-release-seals-what-its-runnables-were-built-with).
        """
        if not subject.strip():
            raise ValueError("release subject must not be empty")
        if not reason.strip():
            raise ValueError("release seal reason must not be empty")
        if not materials:
            raise ValueError("release seal requires at least one material")
        names = [name for name, _pin in materials]
        if any(not name.strip() for name in names):
            raise ValueError("release material names must not be empty")
        if len(names) != len(set(names)):
            raise ValueError("release material names must be unique")

        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute(
                "SELECT 1 FROM scopes WHERE id=?", (scope,)
            ).fetchone() is None:
                raise ValueError(f"scope is not registered: {scope!r}")
            authorization = self.authorize(
                acting,
                act="releases.seal",
                subject=subject,
                resource_type="release",
                scope=scope,
                perform_only=True,
                connection=connection,
            )
            chain = _scope_chain(connection, scope)
            allowed_scopes = set(chain)
            resolved: list[tuple[str, Manifest, str]] = []
            for name, pin in materials:
                version, instance_scope, digest = self._resolve_release_material(
                    connection, pin
                )
                if instance_scope not in allowed_scopes:
                    raise GateRefusal(
                        f"release material {name!r} at scope {instance_scope!r} "
                        f"is not at release scope {scope!r} or one of its ancestors"
                    )
                self._refuse_recalled_target(connection, version.id)
                resolved.append((name, version, digest))

            resolved.sort(key=lambda item: item[0])
            sealed_builds = self._sealed_builds(
                builds or [],
                subject=subject,
                scope=scope,
                chain=chain,
                versions=[version for _name, version, _digest in resolved],
            )
            manifest = self._store_manifest(
                connection,
                subject=subject,
                role="release",
                state={
                    "materials": {name: version.id for name, version, _ in resolved},
                    "evidence": evidence,
                    "reason": reason,
                    # Absent when none is sealed, so a release of content alone keeps its exact bytes.
                    **({"builds": sealed_builds} if sealed_builds else {}),
                },
                materials=[
                    MaterialReference(
                        name=name,
                        digest=digest,
                        location=version.id,
                        media_type="application/vnd.superposition.manifest+json",
                    )
                    for name, version, digest in resolved
                ],
                provenance=[
                    *(
                        ProvenanceEdge(relation="material", target=version.id)
                        for _name, version, _digest in resolved
                    ),
                    *(
                        ProvenanceEdge(relation="sealed-build", target=build)
                        for build in sealed_builds.values()
                    ),
                ],
                principal=acting.id,
                scope_id=scope,
                authorization_decision=authorization.context.get(
                    "authorization_decision_id"
                ),
                policy_version=authorization.context.get("policy_version"),
                created_at=utc_now(),
                legacy_id=None,
            )
            connection.commit()
        return manifest

    def _sealed_builds(
        self, builds: list[str], *, subject: str, scope: str, chain: list[str], versions: list[Manifest]
    ) -> dict[str, str]:
        """Each build record a release seals, by its runnable, once it is a build of exactly what the release seals.

        Raises:
            ValueError: a record is no build, tries a value, is a second build of one runnable, or builds anything
                but the release's own selection (another scope, other layer versions, content it does not seal).
        """
        held: dict[str, str] = {}
        sealed = {version.id for version in versions}
        for identifier in builds:
            record = self.resolve(identifier)
            if record.role != "resolution":
                raise ValueError(f"a release seals build records; {identifier} is a {record.role!r}")
            build = record.as_resolution()
            if build.trial:
                raise ValueError(
                    f"build {build.id} of {build.runnable!r} tried {sorted(build.trial)!r}: a trial is never sealed "
                    "into a release"
                )
            if build.runnable in held:
                raise ValueError(f"release {subject!r} seals two builds of {build.runnable!r}")
            fold = self._fold_of_versions(subject, scope, build.runnable, versions, chain)
            claimed = [edge.target for edge in build.provenance if edge.relation == "folded-layer"]
            if build.scope_id != scope or claimed != fold.layers:
                raise ValueError(
                    f"build {build.id} of {build.runnable!r} is not a build of what release {subject!r} seals: it "
                    f"folds {claimed!r} at {build.scope_id}, the release seals {fold.layers!r} at {scope}"
                )
            unsealed = sorted(
                binding.instance_version
                for binding in build.bindings
                if binding.instance_version is not None and binding.instance_version not in sealed
            )
            if unsealed:
                raise ValueError(
                    f"build {build.id} of {build.runnable!r} binds {unsealed!r}, which release {subject!r} does not seal"
                )
            held[build.runnable] = build.id
        return dict(sorted(held.items()))

    def _resolve_release_material(
        self, connection: sqlite3.Connection, pin: str
    ) -> tuple[Manifest, str, str]:
        """Resolve one exact Pin through its registered local Instance lineage."""
        try:
            address = parse_address(pin)
        except ValueError as error:
            raise ValueError(f"release material Pin is invalid: {pin!r}") from error
        requested_version: int | None = None
        if address.kind == "manifest" and address.selector is None:
            canonical_pin = format_address(address.kind, address.name)
            row = connection.execute(
                "SELECT * FROM manifests WHERE id=?", (canonical_pin,)
            ).fetchone()
            if row is None:
                raise ValueError(f"exact local Instance Version Pin not found: {pin!r}")
            selected = self._manifest(row)
            if selected.role != "instance-version":
                raise GateRefusal(
                    f"release material must be an Instance Version Pin; "
                    f"{pin!r} has role {selected.role!r}"
                )
            kind = str(selected.state.get("kind", ""))
            name = selected.subject
            selected_id = selected.id
        else:
            if (
                address.kind == "manifest" or address.selector is None
                or re.fullmatch(r"v[1-9][0-9]*", address.selector) is None
            ):
                raise ValueError(
                    "release materials require exact Instance Version Pins "
                    f"('sp://…@vN' or 'sp://manifest/…'); got {pin!r}"
                )
            kind = address.kind
            name = address.name
            requested_version = int(address.selector[1:])
            selected_id = None

        instance_row = connection.execute(
            "SELECT * FROM instances WHERE kind=? AND name=?", (kind, name)
        ).fetchone()
        if instance_row is None:
            raise ValueError(f"release material Instance is not registered: {kind}/{name}")
        instance = self._instance(instance_row)
        current_id = instance.current_manifest
        seen: set[str] = set()
        selected_version: Manifest | None = None
        while current_id is not None:
            if current_id in seen:
                raise GateRefusal(
                    f"instance history contains a parent cycle: {kind}/{name}"
                )
            seen.add(current_id)
            current_row = connection.execute(
                "SELECT * FROM manifests WHERE id=?", (current_id,)
            ).fetchone()
            if current_row is None:
                raise GateRefusal(
                    f"instance history names a missing Manifest: {current_id}"
                )
            current = self._manifest(current_row)
            self._validate_instance_version(instance, current)
            if current.scope_id != instance.scope_id:
                raise GateRefusal(
                    f"Instance Version {current.id} has scope {current.scope_id!r}, "
                    f"expected {instance.scope_id!r}"
                )
            if current.id == selected_id or (
                requested_version is not None
                and int(current.state.get("version", 0)) == requested_version
            ):
                selected_version = current
                break
            current_id = current.parent
        if selected_version is None:
            raise ValueError(f"exact local Instance Version Pin not found: {pin!r}")
        selected_row = connection.execute(
            "SELECT body_digest FROM manifests WHERE id=?", (selected_version.id,)
        ).fetchone()
        return selected_version, instance.scope_id, str(selected_row["body_digest"])

    def _store_manifest(
        self,
        connection: sqlite3.Connection,
        *,
        subject: str,
        role: str,
        state: Json,
        materials: list[MaterialReference],
        provenance: list[ProvenanceEdge],
        principal: str,
        authorization_decision: str | None,
        policy_version: str | None,
        created_at: str,
        legacy_id: str | None,
        scope_id: str = ROOT_SCOPE,
    ) -> Manifest:
        body = {
            "subject": subject,
            "role": role,
            "state": state,
            "materials": [item.model_dump(mode="json") for item in materials],
            "provenance": [item.model_dump(mode="json") for item in provenance],
            "principal": principal,
            "scope_id": scope_id,
            "under": self._lineage(connection, principal),
            "authorization_decision": authorization_decision,
            "policy_version": policy_version,
        }
        encoded = _canonical(body)
        digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        manifest_id = format_address("manifest", digest)
        existing = connection.execute(
            "SELECT * FROM manifests WHERE id = ?", (manifest_id,)
        ).fetchone()
        if existing is not None:
            if str(existing["body"]) != encoded:
                raise ValueError(f"manifest digest collision: {manifest_id}")
            if legacy_id and not existing["legacy_id"]:
                connection.execute(
                    "UPDATE manifests SET legacy_id = ? WHERE id = ?",
                    (legacy_id, manifest_id),
                )
            return self._manifest(
                connection.execute(
                    "SELECT * FROM manifests WHERE id = ?", (manifest_id,)
                ).fetchone()
            )
        connection.execute(
            "INSERT INTO manifests "
            "(id, subject, role, body, body_digest, created_at, legacy_id, predecessor_digest) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                manifest_id,
                subject,
                role,
                encoded,
                digest,
                created_at,
                legacy_id,
                (lambda row: None if row is None else str(row[0]))(
                    connection.execute(
                        "SELECT body_digest FROM manifests ORDER BY rowid DESC LIMIT 1"
                    ).fetchone()
                ),
            ),
        )
        return self._manifest(
            connection.execute(
                "SELECT * FROM manifests WHERE id = ?", (manifest_id,)
            ).fetchone()
        )

    def _mint_instance_version(
        self,
        acting: Actor,
        *,
        instance: str,
        kind: str,
        version: int,
        reason: str,
        authorized_by: str | None,
        content_ref: str,
        scope_id: str,
        authorization: AuthorizationResponse,
        provenance: list[ProvenanceEdge],
        extra_state: Json | None = None,
        connection: sqlite3.Connection | None = None,
        created_at: str | None = None,
    ) -> Manifest:
        """THE builder for role='instance-version' manifests — every hand-built
        instance-version state dict routes through here.

        ``extra_state`` carries the per-kind fields (status, space, cases,
        configured values) spliced between ``version`` and ``reason`` — state
        is stored canonically (sorted keys), so only content matters, never
        Python dict order. ``connection`` mirrors the mint_manifest /
        _store_manifest two-door shape: None mints in its own transaction; a
        caller-owned connection writes inside the caller's transaction and
        requires ``created_at``.
        """
        state: Json = {
            "instance": instance,
            "kind": kind,
            "version": version,
            **(extra_state or {}),
            "reason": reason,
            "authorized_by": authorized_by,
            "content_ref": content_ref,
            "by_kind": acting.kind,
        }
        materials = self._materials_for_content_ref(content_ref)
        authorization_decision = authorization.context.get("authorization_decision_id")
        policy_version = authorization.context.get("policy_version")
        if connection is None:
            return self.mint_manifest(
                subject=instance,
                role="instance-version",
                state=state,
                materials=materials,
                provenance=provenance,
                principal=acting.id,
                scope_id=scope_id,
                authorization_decision=authorization_decision,
                policy_version=policy_version,
            )
        if created_at is None:
            raise ValueError(
                "an in-transaction instance-version mint requires created_at"
            )
        return self._store_manifest(
            connection,
            subject=instance,
            role="instance-version",
            state=state,
            materials=materials,
            provenance=provenance,
            principal=acting.id,
            scope_id=scope_id,
            authorization_decision=authorization_decision,
            policy_version=policy_version,
            created_at=created_at,
            legacy_id=None,
        )

    def mint_resolution(
        self,
        acting: Actor,
        draft: ResolutionDraft,
        *,
        scope: str | None = None,
        folded_layers: list[str] | None = None,
        release: str | None = None,
    ) -> Manifest:
        """Mint one resolution; a scoped mint folds the cascade, verified here.

        With ``release``, the mint is the build a sealed release holds: its fold is the release's own
        (``fold_for_release``), verified the same way, at the release's scope, its content only the release's
        materials, and its provenance names the release (``built-from-release``). No current layer is read, so a
        layer moved since the seal never refuses it.

        `scope=None` is a scope-less mint (stamped at root, nothing folds).
        A scoped mint re-derives the fold server-side: the client's claimed
        layer versions must be exactly the current fold, and every folded
        field must have been minted with its folded value, unless the draft
        marks it as a trial (tried over the layer for this resolution alone)
        or the space read nothing there (``folded`` keeps the layer's value).
        The exact layer versions become provenance edges — after ANY folded
        layer cuts a new version, the same call produces a different
        resolution.
        """
        self._validate_resolution_draft(draft)
        with self.borrow() as connection:
            if (
                connection.execute(
                    "SELECT 1 FROM runnables WHERE name = ?", (draft.runnable,)
                ).fetchone()
                is None
            ):
                raise ValueError(f"runnable is not registered: {draft.runnable!r}")
        provenance: list[ProvenanceEdge] = []
        state: Json = draft.model_dump(mode="json")
        if release is not None:
            if scope is not None or draft.trial:
                raise GateRefusal("a mint of a release's build takes the release's scope and tries no value")
            sealed = self.resolve(release)
            fold = self.fold_for_release(sealed.id, draft.runnable)
            scope = fold.scope
            if fold.layers != list(folded_layers or []):
                raise GateRefusal(
                    f"a mint of release {sealed.id}'s build must fold the layers it seals: "
                    f"expected {fold.layers!r}, claimed {list(folded_layers or [])!r}"
                )
            sealed_versions = {str(material.location) for material in sealed.materials}
            unsealed = sorted(
                binding.instance_version for binding in draft.bindings if binding.instance_version not in sealed_versions
            )
            if unsealed:
                raise GateRefusal(f"release {sealed.id} seals no content {unsealed!r}")
            built = sealed_build(sealed, draft.runnable)
            if built is not None:
                # Every value the sealed build recorded that this code still reads is minted as recorded, so a default
                # the code moved since the seal moves nothing; what moved is derived here and kept on the record.
                sealed_record = self.resolve(built).as_resolution()
                recorded = {parameter.path: parameter.selected for parameter in sealed_record.parameters}
                differ = sorted(
                    parameter.path
                    for parameter in draft.parameters
                    if parameter.path in recorded and recorded[parameter.path] != parameter.selected
                )
                if differ:
                    raise GateRefusal(
                        f"a mint of release {sealed.id}'s build must hold the values its sealed build {built} "
                        f"recorded: {differ!r} differ"
                    )
                moved = moved_since(sealed_record, draft)
                if moved:
                    state["moved"] = moved.model_dump(mode="json")
        elif scope is not None:
            fold = self.fold_for_scope(scope, draft.runnable)
            scope = fold.scope
            if fold.layers != list(folded_layers or []):
                raise GateRefusal(
                    f"a mint for scope {scope!r} must fold its current cascade: "
                    f"expected layer versions {fold.layers!r}, "
                    f"claimed {list(folded_layers or [])!r}"
                )
        if scope is not None:
            read = {parameter.path for parameter in draft.parameters}
            for field, value in fold.values.items():
                if field in draft.trial or field not in read | draft.submitted.keys():
                    continue
                if field not in draft.submitted or draft.submitted[field] != value:
                    raise GateRefusal(
                        f"cascade field {field!r} must be minted with its "
                        f"folded value {value!r}, got "
                        f"{draft.submitted.get(field)!r}"
                    )
            provenance = [
                ProvenanceEdge(relation="folded-layer", target=layer_version)
                for layer_version in fold.layers
            ]
            if release is not None:
                provenance.append(ProvenanceEdge(relation="built-from-release", target=sealed.id))
            # Per-field cascade provenance, server-derived at the mint:
            # `.provenance_of(field)` reads exactly this — the folded value
            # and the exact layer VERSION (by address) that supplied it.
            # Absence is identity: an empty fold records NO key, so a mint
            # through an empty cascade stays byte-identical to a scope-less
            # mint of the same draft.
            if fold.values:
                state["folded"] = fold.folded
        held = self.authorize(
            acting,
            act="resolutions.mint",
            subject=draft.runnable,
            resource_type="runnable",
            scope=scope or ROOT_SCOPE,
        )
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            authz = self.authorize(
                acting,
                act="resolutions.mint",
                subject=draft.runnable,
                resource_type="runnable",
                scope=scope or ROOT_SCOPE,
                connection=connection,
                held=held,
            )
            materials = self._resolution_materials(connection, draft)
            manifest = self._store_manifest(
                connection,
                subject=draft.runnable,
                role="resolution",
                state=state,
                materials=materials,
                provenance=provenance,
                principal=acting.id,
                scope_id=scope or ROOT_SCOPE,
                authorization_decision=authz.context.get("authorization_decision_id"),
                policy_version=authz.context.get("policy_version"),
                created_at=utc_now(),
                legacy_id=None,
            )
            connection.commit()
        return manifest

    @staticmethod
    def _validate_resolution_draft(draft: ResolutionDraft) -> None:
        recomputed_fingerprint = fingerprint_effective_configuration(
            draft.configured_behavior_digest,
            [(parameter.path, parameter.selected) for parameter in draft.parameters],
            [
                (binding.name, binding.instance_version)
                for binding in draft.bindings
            ],
        )
        if draft.effective_fingerprint != recomputed_fingerprint:
            raise ValueError(
                "resolution effective fingerprint does not match configured "
                "behavior and reached values"
            )

    def _resolution_materials(
        self, connection: sqlite3.Connection, draft: ResolutionDraft
    ) -> list[MaterialReference]:
        materials = [MaterialReference(name="code", digest=draft.code_digest)]
        for binding in sorted(draft.bindings, key=lambda item: item.name):
            if binding.instance_version is None:
                continue
            row = connection.execute(
                "SELECT * FROM manifests WHERE id = ?",
                (binding.instance_version,),
            ).fetchone()
            if row is None or self._manifest(row).role != "instance-version":
                raise ValueError(
                    f"uses binding {binding.name!r} does not name an "
                    f"instance-version manifest: {binding.instance_version!r}"
                )
            materials.append(
                MaterialReference(
                    name=f"use:{binding.name}",
                    digest=str(row["body_digest"]),
                    location=binding.instance_version,
                )
            )
        return materials

    def resolution_for_draft(self, draft: ResolutionDraft) -> Manifest:
        """Return an exact configured resolution only when it already exists."""
        self._validate_resolution_draft(draft)
        with self.borrow() as connection:
            rows = connection.execute(
                "SELECT * FROM manifests WHERE role='resolution' "
                "AND subject=? ORDER BY created_at, id",
                (draft.runnable,),
            ).fetchall()
        for row in rows:
            candidate = self._manifest(row)
            # A scoped mint carries server-derived per-field fold provenance
            # alongside the draft; the exact-match is on the draft portion.
            draft_state = {
                key: value for key, value in candidate.state.items() if key != "folded"
            }
            exact_state = draft_state == draft.model_dump(mode="json")
            with self.borrow() as connection:
                expected_materials = self._resolution_materials(connection, draft)
            exact_materials = candidate.materials == expected_materials
            if exact_state and exact_materials:
                return candidate
        raise GateRefusal(
            "exact release resolution is not already minted; preview or evaluate "
            "the configured candidate before sealing"
        )

    def list_resolutions(self) -> list[Manifest]:
        with self.borrow() as connection:
            rows = connection.execute(
                "SELECT * FROM manifests WHERE role = 'resolution' ORDER BY created_at, id"
            ).fetchall()
        return [self._manifest(row) for row in rows]

    @staticmethod
    def _register_instance(
        connection: sqlite3.Connection,
        *,
        name: str,
        kind: str,
        birth_manifest: str,
        current_manifest: str,
        scope_id: str,
        created_at: str,
    ) -> None:
        """THE instances-row writer — every INSERT INTO instances goes through
        here, inside the caller's transaction.

        It is also where a lost birth race refuses. A caller's "is this name
        taken?" pre-check does not always share this INSERT's transaction
        (`create_instance` stages the birth on its own connection first), so a
        concurrent birth of the same (kind, name) can commit inside that
        window; the loser meets PRIMARY KEY (kind, name) here. Both orderings
        must refuse identically — the same already-registered ValueError the
        pre-check raises, which every create route translates to 409. Any
        other integrity failure (a dangling manifest reference) is a real
        fault and stays one.
        """
        try:
            connection.execute(
                "INSERT INTO instances "
                "(name, kind, birth_manifest, current_manifest, scope_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (name, kind, birth_manifest, current_manifest, scope_id, created_at),
            )
        except sqlite3.IntegrityError as error:
            if "UNIQUE constraint failed" not in str(error):
                raise
            raise ValueError(
                f"instance is already registered: {kind}/{name}"
            ) from error

    def create_instance_registry(
        self,
        *,
        name: str,
        kind: str,
        birth: Manifest,
        current: Manifest,
        scope: str = ROOT_SCOPE,
    ) -> Instance:
        created_at = utc_now()
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._register_instance(
                connection,
                name=name,
                kind=kind,
                birth_manifest=birth.id,
                current_manifest=current.id,
                scope_id=scope,
                created_at=created_at,
            )
            connection.commit()
        return Instance(
            name=name,
            kind=kind,
            birth_manifest=birth.id,
            current_manifest=current.id,
            scope_id=scope,
            created_at=created_at,
        )

    def revise_instance(
        self,
        acting: Actor,
        *,
        selection: InstanceWritePin,
        digest: str,
        reason: str,
    ) -> ContentRevision:
        """Append one gated content receipt without moving the version pointer."""

        if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
            raise ValueError("content revision digest must be 64 lowercase hex chars")
        if not reason.strip():
            raise ValueError("content revision reason must not be empty")
        instance = self.get_instance(selection.name, kind=selection.kind)
        held = self.authorize(
            acting,
            act="instances.revise",
            subject=instance.address,
            resource_type="instance",
            scope=instance.scope_id,
            perform_only=True,
        )
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            authorization = self.authorize(
                acting,
                act="instances.revise",
                subject=instance.address,
                resource_type="instance",
                scope=instance.scope_id,
                perform_only=True,
                connection=connection,
                held=held,
            )
            self.require_current_selection(connection, selection)
            version_row = connection.execute(
                "SELECT * FROM manifests WHERE id = ?",
                (selection.version,),
            ).fetchone()
            if version_row is None:
                raise ValueError(
                    f"instance version is not registered: {selection.version!r}"
                )
            version = self._manifest(version_row).as_instance_version()
            previous_row = connection.execute(
                "SELECT * FROM manifests WHERE role='content-revision' "
                "AND subject=? ORDER BY "
                "CAST(json_extract(body, '$.state.revision') AS INTEGER) DESC, "
                "created_at DESC, id DESC LIMIT 1",
                (instance.address,),
            ).fetchone()
            previous = (
                None
                if previous_row is None
                else self._manifest(previous_row).as_content_revision()
            )
            revision = self._store_manifest(
                connection,
                subject=instance.address,
                role="content-revision",
                state={
                    "parent": None if previous is None else previous.id,
                    "instance_version": version.id,
                    "content_digest": digest,
                    "revision": 1 if previous is None else previous.revision + 1,
                    "version": version.version,
                    "reason": reason,
                },
                materials=[MaterialReference(name="content", digest=digest)],
                provenance=[
                    ProvenanceEdge(relation="instance-version", target=version.id),
                    *(
                        []
                        if previous is None
                        else [
                            ProvenanceEdge(
                                relation="content-revision-parent",
                                target=previous.id,
                            )
                        ]
                    ),
                ],
                principal=acting.id,
                scope_id=instance.scope_id,
                authorization_decision=authorization.context.get(
                    "authorization_decision_id"
                ),
                policy_version=authorization.context.get("policy_version"),
                created_at=utc_now(),
                legacy_id=None,
            ).as_content_revision()
            connection.commit()
        return revision

    def content_revision_snapshot(
        self, instance_versions: list[str]
    ) -> ContentRevisionSnapshot:
        """Read ordered revision heads in one SQLite snapshot for run entry."""

        heads: list[ContentRevisionHead] = []
        with self.borrow() as connection:
            connection.execute("BEGIN")
            for instance_version in instance_versions:
                version_row = connection.execute(
                    "SELECT * FROM manifests WHERE id = ?",
                    (instance_version,),
                ).fetchone()
                if (
                    version_row is None
                    or self._manifest(version_row).role != "instance-version"
                ):
                    raise ValueError(
                        "content revision snapshot requires instance-version "
                        f"manifests; got {instance_version!r}"
                    )
                revision_row = connection.execute(
                    "SELECT * FROM manifests WHERE role='content-revision' "
                    "AND json_extract(body, '$.state.instance_version')=? "
                    "ORDER BY "
                    "CAST(json_extract(body, '$.state.revision') AS INTEGER) DESC, "
                    "created_at DESC, id DESC LIMIT 1",
                    (instance_version,),
                ).fetchone()
                heads.append(
                    ContentRevisionHead(
                        instance_version=instance_version,
                        revision=(
                            None
                            if revision_row is None
                            else self._manifest(revision_row)
                            .as_content_revision()
                            .id
                        ),
                    )
                )
            connection.commit()
        return ContentRevisionSnapshot(heads=heads)

    def _stage_instance_birth(
        self,
        acting: Actor,
        *,
        name: str,
        kind: str,
        draft: ResolutionDraft | None,
        content: Json | None,
        reason: str,
        scope: str,
        folded_layers: list[str] | None,
        authz: AuthorizationResponse,
        decision_id: str | None,
    ) -> tuple[Manifest, Manifest, Json]:
        """Validate and mint the birth record, target version, and proposal.

        Shared by the apply path (create), the authorization park, and the
        deliberate propose — the candidate v1 manifest is minted here so a
        Decision always binds an exact target (W1: apply lands the exact
        pre-minted candidate, never a status-only flip).
        """
        with self.borrow() as connection:
            manifest = self._kind_manifest(connection, kind)
            if manifest is None:
                registered = sorted(
                    str(row["subject"])
                    for row in connection.execute(
                        "SELECT DISTINCT subject FROM manifests "
                        "WHERE role = 'kind-manifest'"
                    ).fetchall()
                )
                raise ValueError(
                    f"instance kind is not registered: {kind!r}; "
                    f"registered kinds are {registered}"
                )
            if (
                connection.execute(
                    "SELECT 1 FROM instances WHERE kind = ? AND name = ?",
                    (kind, name),
                ).fetchone()
                is not None
            ):
                raise ValueError(f"instance is already registered: {kind}/{name}")
        if (draft is None) == (content is None):
            raise ValueError(
                "instance birth requires exactly one of resolution or content"
            )

        resolution: Manifest | None = None
        if content is not None:
            if manifest.family != "document-payload":
                raise ValueError(
                    f"instance kind {kind!r} has family {manifest.family!r}; "
                    "content birth requires 'document-payload'"
                )
            if folded_layers is not None:
                raise ValueError("folded layers are only valid for resolution birth")
            content_ref = self._write_instance_content(content)
            provenance: list[ProvenanceEdge] = []
            declared_state: Json = {}
            proposal: Json = {
                "name": name,
                "kind": kind,
                "content_ref": content_ref,
            }
        else:
            assert draft is not None
            # Preserve existing Runnable-backed birth: its Resolution and
            # internal empty v1 payload remain unchanged.
            resolution = self.mint_resolution(
                acting, draft, scope=scope, folded_layers=folded_layers
            )
            initial_content = {
                "instance": name,
                "kind": kind,
                "birth_resolution": resolution.id,
                "items": [],
            }
            content_ref = self._write_instance_content(initial_content)
            configured = {**draft.defaulted, **draft.submitted, **draft.chosen}
            declared_state = {
                column.name: configured[column.name]
                for column in manifest.columns
                if column.name in configured
            }
            if kind == "knowledge-base":
                declared_state["documents"] = 0
            elif kind == "test-set":
                declared_state["cases"] = 0
            provenance = [
                ProvenanceEdge(relation="birth-resolution", target=resolution.id)
            ]
            proposal = {
                "name": name,
                "kind": kind,
                "resolution": draft.model_dump(mode="json"),
            }
        version_state: Json = {
            "status": manifest.lifecycle[0] if manifest.lifecycle else "registered",
            **declared_state,
        }
        if draft is not None:
            version_state.update(
                submitted=draft.submitted,
                chosen=draft.chosen,
                defaulted=draft.defaulted,
            )
        target = self._mint_instance_version(
            acting,
            instance=name,
            kind=kind,
            version=1,
            reason=reason,
            authorized_by=decision_id,
            content_ref=content_ref,
            scope_id=scope,
            authorization=authz,
            provenance=provenance,
            extra_state=version_state,
        )
        proposal["target_manifest"] = target.id
        birth = target if resolution is None else resolution
        return birth, target, proposal

    def _authorize_instance_create(
        self, acting: Actor, *, name: str, scope: str
    ) -> AuthorizationResponse:
        return self.pdp.evaluate(
            self._authorization_request(
                acting,
                act="instances.create",
                subject=name,
                resource_type="instance",
                scope=scope,
            )
        )

    def create_instance(
        self,
        acting: Actor,
        *,
        name: str,
        kind: str,
        draft: ResolutionDraft | None,
        content: Json | None = None,
        reason: str,
        scope: str,
        folded_layers: list[str] | None = None,
    ) -> Manifest:
        """Create an Instance — returns the applied v1 Manifest, always.

        An unauthorized-but-requestable actor parks a pending Decision and
        leaves through the kept AARP refusal envelope; the Decision | Manifest
        return union is dead (P4).
        """
        scope = self.get_scope(scope).id
        authz = self._authorize_instance_create(acting, name=name, scope=scope)
        decision_id: str | None = None
        if not authz.decision:
            self._require_authorized_or_requestable(authz)
            decision_id = format_address("decision", uuid4().hex)
        birth, target, proposal = self._stage_instance_birth(
            acting,
            name=name,
            kind=kind,
            draft=draft,
            content=content,
            reason=reason,
            scope=scope,
            folded_layers=folded_layers,
            authz=authz,
            decision_id=decision_id,
        )
        if not authz.decision:
            decision = self.park_transition(
                acting,
                act="instances.create",
                subject=name,
                proposal=proposal,
                from_manifest=None,
                to_manifest=target.id,
                reason=reason,
                decision_id=decision_id,
                scope=scope,
            )
            self._emit_parked_access_request(authz, decision_id=decision.id)
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            # Binding check for the direct-create branch: a perform grant
            # revoked (or downgraded to propose) since the pre-transaction
            # evaluation refuses here — the direct write never retro-parks.
            self.authorize(
                acting,
                act="instances.create",
                subject=name,
                resource_type="instance",
                scope=scope,
                perform_only=True,
                connection=connection,
                held=authz,
            )
            self._register_instance(
                connection,
                name=name,
                kind=kind,
                birth_manifest=birth.id,
                current_manifest=target.id,
                scope_id=scope,
                created_at=utc_now(),
            )
            connection.commit()
        return target

    def propose_instance(
        self,
        acting: Actor,
        *,
        name: str,
        kind: str,
        draft: ResolutionDraft | None,
        content: Json | None = None,
        reason: str,
        scope: str,
        folded_layers: list[str] | None = None,
    ) -> Decision:
        """Park an Instance-creation Decision and return it — ALWAYS (P4).

        Intent-first: even an actor holding perform authority gets a pending
        Decision; the instance is born only when decide() applies it. A hard
        (non-requestable) refusal still refuses.
        """
        scope = self.get_scope(scope).id
        authz = self._authorize_instance_create(acting, name=name, scope=scope)
        self._require_authorized_or_requestable(authz)
        decision_id = format_address("decision", uuid4().hex)
        _birth, target, proposal = self._stage_instance_birth(
            acting,
            name=name,
            kind=kind,
            draft=draft,
            content=content,
            reason=reason,
            scope=scope,
            folded_layers=folded_layers,
            authz=authz,
            decision_id=decision_id,
        )
        return self.park_transition(
            acting,
            act="instances.create",
            subject=name,
            proposal=proposal,
            from_manifest=None,
            to_manifest=target.id,
            reason=reason,
            decision_id=decision_id,
            scope=scope,
        )

    def _stage_instance_publication(
        self,
        connection: sqlite3.Connection,
        acting: Actor,
        *,
        instance: Instance,
        selection: InstanceWritePin,
        content: Json,
        reason: str,
        authorization: AuthorizationResponse,
        decision_id: str | None,
        created_files: set[Path],
    ) -> tuple[Manifest, Json]:
        """Validate one current Pin and pre-mint its exact next-version target."""
        if not reason.strip():
            raise ValueError("instance publication reason must not be empty")
        declaration = self._kind_manifest(connection, instance.kind)
        if declaration is None:
            raise ValueError(f"instance kind is not registered: {instance.kind!r}")
        if declaration.family != "document-payload":
            raise ValueError(
                f"instance kind {instance.kind!r} has family {declaration.family!r}; "
                "content publication requires 'document-payload'"
            )
        self.require_current_selection(connection, selection)
        parent_row = connection.execute(
            "SELECT * FROM manifests WHERE id = ?", (selection.version,)
        ).fetchone()
        if parent_row is None:
            raise GateRefusal(
                f"instance version is not registered: {selection.version!r}"
            )
        parent = self._manifest(parent_row).as_instance_version()
        self._validate_instance_version(instance, parent)
        content_ref = self._write_instance_content(
            content, created_files=created_files
        )
        inherited_state = self._inherited_instance_state(parent)
        target = self._mint_instance_version(
            acting,
            instance=instance.name,
            kind=instance.kind,
            version=parent.version + 1,
            reason=reason,
            authorized_by=decision_id,
            content_ref=content_ref,
            scope_id=instance.scope_id,
            authorization=authorization,
            provenance=[
                ProvenanceEdge(relation="parent", target=parent.id),
                ProvenanceEdge(
                    relation="birth-version", target=instance.birth_manifest
                ),
            ],
            extra_state=inherited_state,
            connection=connection,
            created_at=utc_now(),
        )
        return target, {
            "kind": instance.kind,
            "instance": instance.name,
            "content_ref": content_ref,
            "from_version": parent.id,
            "target_manifest": target.id,
        }

    def retire_instance(
        self, acting: Actor, *, selection: InstanceWritePin, reason: str
    ) -> Manifest:
        """Retire an Instance: soft, recorded, and the name never reborn.

        The end of an active life is one more Instance Version — the next
        number, the current version's content_ref and inherited state, and
        ``status='retired'`` — so the chain records the retirement the way it
        records every other transition (append-only, ADR 0003). The
        ``(kind, name)`` row survives with a ``retired_at`` stamp, which is
        what keeps the name taken forever; every pin still resolves, the
        instance still selects, and edges pointing at it are untouched.

        ``status='retired'`` is universal — a terminal state no kind manifest
        declares. After it, ``require_current_selection`` refuses every write
        against the instance, and there is no un-retire.
        """
        if not reason.strip():
            raise ValueError("instance retirement reason must not be empty")
        instance = self.get_instance(selection.name, kind=selection.kind)
        if instance.retired_at is not None:
            raise ValueError(f"instance is already retired: {instance.address}")
        held = self.authorize(
            acting,
            act="instances.retire",
            subject=instance.name,
            resource_type="instance",
            scope=instance.scope_id,
            perform_only=True,
        )
        retired_at = utc_now()
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            authz = self.authorize(
                acting,
                act="instances.retire",
                subject=instance.name,
                resource_type="instance",
                scope=instance.scope_id,
                perform_only=True,
                connection=connection,
                held=held,
            )
            self.require_current_selection(connection, selection)
            current_row = connection.execute(
                "SELECT * FROM manifests WHERE id = ?", (selection.version,)
            ).fetchone()
            if current_row is None:
                raise GateRefusal(
                    f"instance version is not registered: {selection.version!r}"
                )
            current = self._manifest(current_row).as_instance_version()
            self._validate_instance_version(instance, current)
            # The terminal version keeps the birth anchor its parent carries
            # (a resolution for a runnable-born instance, the v1 manifest for
            # a content-born one) — retirement ends a life, never re-roots it.
            birth = next(
                (
                    edge
                    for edge in current.provenance
                    if edge.relation in ("birth-resolution", "birth-version")
                ),
                ProvenanceEdge(
                    relation="birth-version", target=instance.birth_manifest
                ),
            )
            target = self._mint_instance_version(
                acting,
                instance=instance.name,
                kind=instance.kind,
                version=current.version + 1,
                reason=reason,
                authorized_by=None,
                content_ref=current.content_ref,
                scope_id=instance.scope_id,
                authorization=authz,
                provenance=[
                    ProvenanceEdge(relation="parent", target=current.id),
                    birth,
                ],
                extra_state={
                    **self._inherited_instance_state(current),
                    "status": "retired",
                },
                connection=connection,
                created_at=retired_at,
            )
            connection.execute(
                "UPDATE instances SET current_manifest = ?, retired_at = ? "
                "WHERE kind = ? AND name = ?",
                (target.id, retired_at, instance.kind, instance.name),
            )
            connection.commit()
        return target

    @staticmethod
    def _validate_alias(kind: str, alias: str) -> None:
        """An alias IS a name, so it obeys the one name grammar and no other."""
        try:
            parsed = parse_address(format_address(kind, alias))
        except ValueError as error:
            raise ValueError(f"invalid instance alias: {alias!r}") from error
        if parsed.name != alias or parsed.selector is not None:
            raise ValueError(f"invalid instance alias: {alias!r}")

    def alias_instance(
        self, acting: Actor, *, kind: str, name: str, alias: str, reason: str
    ) -> Instance:
        """Give an Instance a second name — additive, recorded, never a shadow.

        The alias lives in its own table, so the registered names always win
        the lookup and an alias can never take a real name's traffic. Nothing
        already written moves: an exact pin is a Manifest id and never went
        through a name at all, and every record — edges included — keeps
        storing the canonical ``(kind, name)``. Aliases are per kind, and
        there is no un-alias.
        """
        if not reason.strip():
            raise ValueError("instance alias reason must not be empty")
        self._validate_alias(kind, alias)
        instance = self.get_instance(name, kind=kind)
        if alias == instance.name:
            raise ValueError(
                f"instance already answers to that name: {instance.address}"
            )
        held = self.authorize(
            acting,
            act="instances.alias",
            subject=instance.name,
            resource_type="instance",
            scope=instance.scope_id,
            perform_only=True,
        )
        created_at = utc_now()
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            authz = self.authorize(
                acting,
                act="instances.alias",
                subject=instance.name,
                resource_type="instance",
                scope=instance.scope_id,
                perform_only=True,
                connection=connection,
                held=held,
            )
            registered = connection.execute(
                "SELECT 1 FROM instances WHERE kind = ? AND name = ?",
                (instance.kind, alias),
            ).fetchone()
            if registered is not None:
                raise ValueError(
                    f"instance alias {alias!r} is a registered instance name "
                    f"under kind {instance.kind!r}; an alias never shadows a "
                    "real name"
                )
            taken = connection.execute(
                "SELECT name FROM instance_aliases WHERE kind = ? AND alias = ?",
                (instance.kind, alias),
            ).fetchone()
            if taken is not None:
                raise ValueError(
                    f"instance alias {alias!r} already names "
                    f"{instance.kind}/{taken['name']}"
                )
            connection.execute(
                "INSERT INTO instance_aliases (kind, alias, name, created_at) "
                "VALUES (?, ?, ?, ?)",
                (instance.kind, alias, instance.name, created_at),
            )
            self._store_manifest(
                connection,
                subject=format_address(instance.kind, instance.name),
                role="alias",
                state={
                    "kind": instance.kind,
                    "name": instance.name,
                    "alias": alias,
                    "reason": reason,
                },
                materials=[],
                provenance=[],
                principal=acting.id,
                scope_id=instance.scope_id,
                authorization_decision=authz.context.get(
                    "authorization_decision_id"
                ),
                policy_version=authz.context.get("policy_version"),
                created_at=created_at,
                legacy_id=None,
            )
            named = self._instance(
                connection.execute(
                    "SELECT * FROM instances WHERE kind = ? AND name = ?",
                    (instance.kind, instance.name),
                ).fetchone(),
                connection,
            )
            connection.commit()
        return named

    def _instance_publication_request(
        self, acting: Actor, *, instance: Instance
    ) -> Any:
        return self._authorization_request(
            acting,
            act="instances.publish",
            subject=instance.name,
            resource_type="transition",
            scope=instance.scope_id,
        )

    def publish_instance(
        self,
        acting: Actor,
        *,
        selection: InstanceWritePin,
        content: Json,
        reason: str,
    ) -> Manifest:
        """Publish a next version or park the exact target for propose authority."""
        instance = self.get_instance(selection.name, kind=selection.kind)
        request = self._instance_publication_request(acting, instance=instance)
        held = self.pdp.evaluate(request)
        self._require_authorized_or_requestable(held)
        authorization = held
        decision_id = (
            None if held.decision else format_address("decision", uuid4().hex)
        )
        created_files: set[Path] = set()
        try:
            with self.borrow() as connection:
                connection.execute("BEGIN IMMEDIATE")
                authorization = self._evaluate(
                    request, connection=connection, held=held
                )
                self._require_authorized_or_requestable(authorization)
                if authorization.decision != held.decision:
                    raise GateRefusal(
                        "instance publication authority changed during the write"
                    )
                target, proposal = self._stage_instance_publication(
                    connection,
                    acting,
                    instance=instance,
                    selection=selection,
                    content=content,
                    reason=reason,
                    authorization=authorization,
                    decision_id=decision_id,
                    created_files=created_files,
                )
                if authorization.decision:
                    connection.execute(
                        "UPDATE instances SET current_manifest = ? "
                        "WHERE kind = ? AND name = ?",
                        (target.id, instance.kind, instance.name),
                    )
                else:
                    assert decision_id is not None
                    self._insert_decision_row(
                        connection,
                        decision_id=decision_id,
                        act="instances.publish",
                        subject=instance.name,
                        proposal=proposal,
                        status="pending",
                        binding_status="exact",
                        scope_id=instance.scope_id,
                        acting=acting,
                        authorization=authorization,
                        reason=reason,
                        created_at=utc_now(),
                        from_manifest=selection.version,
                        to_manifest=target.id,
                        option_targets=_publication_options(selection, target),
                    )
                connection.commit()
                created_files.clear()
        except BaseException:
            for blob in created_files:
                blob.unlink(missing_ok=True)
            raise
        if not held.decision:
            assert decision_id is not None
            self._emit_parked_access_request(
                authorization, decision_id=decision_id
            )
        return target

    def publish_together(
        self, acting: Actor, *, items: list[tuple[str, Json]], reason: str
    ) -> list[Manifest]:
        """Several instances' next versions, each from the exact version it was
        edited at, in one transaction: all of them, or none (ADR 0021).

        A layer is one of them like any instance: its content is what it holds
        (its space, unchanged, and its overrides). One stale pin refuses the
        whole write with ``stale_subject``, naming that instance's current
        version and the pin; nothing is written. Publishing together is
        performing: an actor that may only propose one of them is refused.
        """
        if not items:
            raise ValueError("publishing together needs at least one instance")
        staged: list[tuple[Instance, Manifest, Json, Any]] = []
        for pin, content in items:
            version = self.resolve(pin)
            if version.role != "instance-version":
                raise ValueError(f"not an instance version: {pin!r}")
            parent = version.as_instance_version()
            instance = self.get_instance(parent.instance, kind=parent.kind)
            if any(held.kind == instance.kind and held.name == instance.name for held, *_ in staged):
                raise ValueError(f"{instance.kind}/{instance.name} is named twice")
            if instance.kind == "layer":
                if content.get("space") != parent.state["space"]:
                    raise ValueError(f"layer {instance.name!r} keeps its space {parent.state['space']!r}")
                overrides = self._validate_overrides(content.get("overrides", {}))
                held = self.authorize(
                    acting, act="layers.set", subject=instance.name, resource_type="layer",
                    scope=instance.scope_id, perform_only=True,
                )
                staged.append((instance, parent, {"overrides": overrides}, held))
                continue
            request = self._instance_publication_request(acting, instance=instance)
            held = self.pdp.evaluate(request)
            self._require_authorized_or_requestable(held)
            if not held.decision:
                raise GateRefusal(
                    f"publishing {instance.kind}/{instance.name} together needs the right to publish it; "
                    "propose it on its own"
                )
            staged.append((instance, parent, content, (request, held)))
        targets: list[Manifest] = []
        created_files: set[Path] = set()
        try:
            with self.borrow() as connection:
                connection.execute("BEGIN IMMEDIATE")
                for instance, parent, content, held in staged:
                    if instance.kind == "layer":
                        located = self._layer_at_on(connection, instance.scope_id, str(parent.state["space"]))
                        assert located is not None  # a layer is never detached
                        _, current = located
                        if current.id != parent.id:
                            stale = (
                                f"stale layer write for layer/{instance.name}: "
                                f"current {current.id!r}, pinned {parent.id!r}"
                            )
                            raise GateRefusal(
                                stale,
                                context={"reason": stale, "code": "stale_subject", "current": current.id,
                                         "pinned": parent.id},
                            )
                        authorization = self.authorize(
                            acting, act="layers.set", subject=instance.name, resource_type="layer",
                            scope=instance.scope_id, perform_only=True, connection=connection, held=held,
                        )
                        target = self._layer_version_manifest(
                            acting, instance=instance, current=current, overrides=content["overrides"],
                            reason=reason, authorization=authorization, connection=connection,
                            created_at=utc_now(),
                        )
                    else:
                        request, evaluated = held
                        authorization = self._evaluate(request, connection=connection, held=evaluated)
                        if not authorization.decision:
                            raise GateRefusal("instance publication authority changed during the write")
                        target, _ = self._stage_instance_publication(
                            connection, acting, instance=instance,
                            selection=InstanceWritePin(kind=instance.kind, name=instance.name, version=parent.id),
                            content=content, reason=reason, authorization=authorization, decision_id=None,
                            created_files=created_files,
                        )
                    connection.execute(
                        "UPDATE instances SET current_manifest = ? WHERE kind = ? AND name = ?",
                        (target.id, instance.kind, instance.name),
                    )
                    targets.append(target)
                connection.commit()
                created_files.clear()
        except BaseException:
            for blob in created_files:
                blob.unlink(missing_ok=True)
            raise
        for (instance, *_), target in zip(staged, targets):
            if instance.kind == "layer":
                self._park_pin_upgrades(acting, instance=instance, new_version=target)
        return targets

    def propose_instance_publication(
        self,
        acting: Actor,
        *,
        selection: InstanceWritePin,
        content: Json,
        reason: str,
    ) -> Decision:
        """Always park one exact next-version target from the selected Pin."""
        instance = self.get_instance(selection.name, kind=selection.kind)
        request = self._instance_publication_request(acting, instance=instance)
        held = self.pdp.evaluate(request)
        self._require_authorized_or_requestable(held)
        decision_id = format_address("decision", uuid4().hex)
        created_files: set[Path] = set()
        try:
            with self.borrow() as connection:
                connection.execute("BEGIN IMMEDIATE")
                authorization = self._evaluate(
                    request, connection=connection, held=held
                )
                self._require_authorized_or_requestable(authorization)
                target, proposal = self._stage_instance_publication(
                    connection,
                    acting,
                    instance=instance,
                    selection=selection,
                    content=content,
                    reason=reason,
                    authorization=authorization,
                    decision_id=decision_id,
                    created_files=created_files,
                )
                self._insert_decision_row(
                    connection,
                    decision_id=decision_id,
                    act="instances.publish",
                    subject=instance.name,
                    proposal=proposal,
                    status="pending",
                    binding_status="exact",
                    scope_id=instance.scope_id,
                    acting=acting,
                    authorization=authorization,
                    reason=reason,
                    created_at=utc_now(),
                    from_manifest=selection.version,
                    to_manifest=target.id,
                    option_targets=_publication_options(selection, target),
                )
                row = connection.execute(
                    "SELECT * FROM decisions WHERE id = ?", (decision_id,)
                ).fetchone()
                connection.commit()
                created_files.clear()
        except BaseException:
            for blob in created_files:
                blob.unlink(missing_ok=True)
            raise
        return self._decision(row)

    def _residence_id(
        self, connection: sqlite3.Connection | None = None
    ) -> str:
        if connection is None:
            with self.borrow() as owned:
                return self._residence_id(owned)
        row = connection.execute(
            "SELECT value FROM meta WHERE key='residence_id'"
        ).fetchone()
        if row is None:
            raise GateRefusal("Residence identity is not recorded")
        return str(row["value"])

    @staticmethod
    def _transfer_content_ref(item: ResidenceTransferItem) -> str:
        manifest = item.manifest
        if item.source_pin != manifest.id:
            raise ValueError(
                f"transfer item Pin {item.source_pin!r} does not match its "
                f"Manifest {manifest.id!r}"
            )
        if manifest.id != format_address("manifest", manifest.body_digest):
            raise ValueError(
                f"transfer source Manifest digest does not match its Pin: {manifest.id}"
            )
        if manifest.role != "instance-version":
            raise ValueError(
                f"transfer source Pin must name an Instance Version: {manifest.id}"
            )
        if manifest.state.get("instance") != manifest.instance:
            raise ValueError(
                f"transfer source Manifest does not certify its subject: {manifest.id}"
            )
        if manifest.version < 1:
            raise ValueError(
                f"transfer source Manifest has invalid version: {manifest.id}"
            )
        encoded = _canonical(item.content)
        content_digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        content_ref = f"sha256:{content_digest}"
        if manifest.content_ref != content_ref:
            raise ValueError(
                f"transfer content digest does not match source Pin {manifest.id}"
            )
        materials = [
            material for material in manifest.materials if material.name == "content"
        ]
        if len(materials) != 1:
            raise ValueError(
                f"transfer source Pin {manifest.id} must carry one content material"
            )
        material = materials[0]
        if (
            material.digest != content_digest
            or material.location != content_ref
            or material.media_type != "application/json"
        ):
            raise ValueError(
                f"transfer source Pin {manifest.id} has inconsistent content material"
            )
        if manifest.version == 1 and manifest.parent is not None:
            raise ValueError(
                f"transfer source birth version has a parent: {manifest.id}"
            )
        if manifest.version > 1 and manifest.parent is None:
            raise ValueError(
                f"transfer source version has no parent: {manifest.id}"
            )
        return content_ref

    def _validate_residence_transfer(self, transfer: ResidenceTransfer) -> None:
        if transfer.digest != transfer.computed_digest():
            raise ValueError("Residence transfer digest does not match its payload")
        if not transfer.items:
            raise ValueError("Residence transfer must contain at least one Pin")
        source_pins: set[str] = set()
        instances: set[tuple[str, str]] = set()
        for item in transfer.items:
            self._transfer_content_ref(item)
            if item.source_pin in source_pins:
                raise ValueError(
                    f"Residence transfer repeats source Pin: {item.source_pin}"
                )
            source_pins.add(item.source_pin)
            coordinate = (item.manifest.kind, item.manifest.instance)
            if coordinate in instances:
                raise ValueError(
                    "Residence transfer may carry only one Pin per Instance: "
                    f"{format_address(*coordinate)}"
                )
            instances.add(coordinate)

    def export_residence_transfer(self, *, pins: list[str]) -> ResidenceTransfer:
        """Export an ordered set of exact, applied document-payload Pins."""
        if not pins:
            raise ValueError("Residence transfer export requires at least one Pin")
        if len(pins) != len(set(pins)):
            raise ValueError("Residence transfer export contains a duplicate Pin")
        items: list[ResidenceTransferItem] = []
        instances: set[tuple[str, str]] = set()
        with self.borrow() as connection:
            residence_id = self._residence_id(connection)
            for pin in pins:
                row = connection.execute(
                    "SELECT * FROM manifests WHERE id=?", (pin,)
                ).fetchone()
                if row is None:
                    raise ValueError(f"Instance Version Pin not found: {pin}")
                manifest = self._manifest(row)
                if manifest.role != "instance-version":
                    raise GateRefusal(
                        f"Residence transfer export requires Instance Version Pins; "
                        f"{pin} has role {manifest.role!r}"
                    )
                version = manifest.as_instance_version()
                coordinate = (version.kind, version.instance)
                if coordinate in instances:
                    raise ValueError(
                        "Residence transfer may carry only one Pin per Instance: "
                        f"{format_address(*coordinate)}"
                    )
                instances.add(coordinate)
                instance = self.get_instance(version.instance, kind=version.kind)
                self._validate_instance_version(instance, version)
                applied = {
                    candidate.id
                    for candidate in self._instance_version_history(
                        version.instance, kind=version.kind
                    )
                }
                if pin not in applied:
                    raise GateRefusal(
                        f"Residence transfer source Pin is not applied: {pin}"
                    )
                declaration = self._kind_manifest(connection, version.kind)
                if declaration is None or declaration.family != "document-payload":
                    family = None if declaration is None else declaration.family
                    raise GateRefusal(
                        f"instance kind {version.kind!r} has family {family!r}; "
                        "Residence transfer requires 'document-payload'"
                    )
                self._refuse_recalled_target(connection, pin)
                items.append(
                    ResidenceTransferItem(
                        source_pin=pin,
                        manifest=version,
                        content=self.instance_content(pin),
                    )
                )
        unsigned: Json = {
            "format_version": 1,
            "source_residence": residence_id,
            "items": [item.model_dump(mode="json") for item in items],
        }
        digest = hashlib.sha256(_canonical(unsigned).encode("utf-8")).hexdigest()
        return ResidenceTransfer(
            **unsigned,
            digest=f"sha256:{digest}",
        )

    def _matching_residence_import(
        self,
        connection: sqlite3.Connection,
        *,
        item: ResidenceTransferItem,
        source_residence: str,
    ) -> Manifest | None:
        matches: list[Manifest] = []
        rows = connection.execute(
            "SELECT * FROM manifests WHERE role='instance-version' AND subject=?",
            (item.manifest.instance,),
        ).fetchall()
        for row in rows:
            candidate = self._manifest(row).as_instance_version()
            if candidate.kind != item.manifest.kind:
                continue
            promoted = [
                edge.target
                for edge in candidate.provenance
                if edge.relation == "promoted-from"
            ]
            residences = [
                edge.target
                for edge in candidate.provenance
                if edge.relation == "source-residence"
            ]
            if promoted != [item.source_pin] or residences != [source_residence]:
                continue
            if candidate.content_ref != item.manifest.content_ref:
                raise GateRefusal(
                    f"destination source provenance has divergent content: "
                    f"{item.source_pin}"
                )
            if self._read_instance_content(candidate.content_ref) != item.content:
                raise GateRefusal(
                    f"destination retained content differs for source Pin: "
                    f"{item.source_pin}"
                )
            matches.append(candidate)
        if len(matches) > 1:
            raise GateRefusal(
                f"destination has duplicate imports for source Pin: {item.source_pin}"
            )
        return matches[0] if matches else None

    @staticmethod
    def _inherited_instance_state(version: Manifest) -> Json:
        return {
            key: value
            for key, value in version.state.items()
            if key
            not in {
                "instance",
                "kind",
                "version",
                "reason",
                "authorized_by",
                "content_ref",
                "by_kind",
            }
        }

    def import_residence_transfer(
        self,
        acting: Actor,
        *,
        transfer: ResidenceTransfer,
        scope: str,
        expected_parents: dict[str, str | None],
        reason: str,
    ) -> ResidenceTransferReceipt:
        """Validate all source Pins, then atomically birth or advance locally."""
        if not reason.strip():
            raise ValueError("Residence transfer import reason must not be empty")
        self._validate_residence_transfer(transfer)
        scope = self.get_scope(scope).id
        addresses = [
            format_address(item.manifest.kind, item.manifest.instance)
            for item in transfer.items
        ]
        if set(expected_parents) != set(addresses):
            missing = sorted(set(addresses) - set(expected_parents))
            extra = sorted(set(expected_parents) - set(addresses))
            raise ValueError(
                "Residence transfer expected parents must name every item exactly; "
                f"missing={missing}, extra={extra}"
            )
        created_files: set[Path] = set()
        receipts: list[ResidenceTransferImport] = []
        try:
            with self.borrow() as connection:
                connection.execute("BEGIN IMMEDIATE")
                destination_residence = self._residence_id(connection)
                if destination_residence == transfer.source_residence:
                    raise ValueError(
                        "Residence transfer source and destination must be independent"
                    )
                plans: list[tuple[
                    ResidenceTransferItem,
                    KindManifest,
                    Instance | None,
                    Manifest | None,
                    AuthorizationResponse | None,
                    Manifest | None,
                ]] = []
                for item, address in zip(transfer.items, addresses, strict=True):
                    declaration = self._kind_manifest(connection, item.manifest.kind)
                    if declaration is None:
                        raise ValueError(
                            f"instance kind is not registered: {item.manifest.kind!r}"
                        )
                    if declaration.family != "document-payload":
                        raise ValueError(
                            f"instance kind {item.manifest.kind!r} has family "
                            f"{declaration.family!r}; Residence transfer requires "
                            "'document-payload'"
                        )
                    instance_row = connection.execute(
                        "SELECT * FROM instances WHERE kind=? AND name=?",
                        (item.manifest.kind, item.manifest.instance),
                    ).fetchone()
                    instance = (
                        None if instance_row is None else self._instance(instance_row)
                    )
                    if instance is not None and instance.scope_id != scope:
                        raise GateRefusal(
                            f"destination Instance {address} resides at "
                            f"{instance.scope_id}, not requested Scope {scope}"
                        )
                    replay = (
                        None
                        if instance is None
                        else self._matching_residence_import(
                            connection,
                            item=item,
                            source_residence=transfer.source_residence,
                        )
                    )
                    if replay is not None:
                        plans.append(
                            (item, declaration, instance, None, None, replay)
                        )
                        continue
                    expected = expected_parents[address]
                    if instance is None:
                        if expected is not None:
                            raise GateRefusal(
                                f"divergent destination parent for {address}: "
                                f"current None, expected {expected!r}"
                            )
                        authorization = self.authorize(
                            acting,
                            act="instances.create",
                            subject=item.manifest.instance,
                            resource_type="instance",
                            scope=scope,
                            perform_only=True,
                            connection=connection,
                        )
                        parent = None
                    else:
                        current = instance.current_manifest
                        if current != expected:
                            reason_text = (
                                f"divergent destination parent for {address}: "
                                f"current {current!r}, expected {expected!r}"
                            )
                            raise GateRefusal(
                                reason_text,
                                context={
                                    "reason": reason_text,
                                    "code": "stale_subject",
                                    "current": current,
                                    "pinned": expected,
                                },
                            )
                        parent_row = connection.execute(
                            "SELECT * FROM manifests WHERE id=?", (current,)
                        ).fetchone()
                        if parent_row is None:
                            raise GateRefusal(
                                f"destination parent Manifest is missing: {current}"
                            )
                        parent = self._manifest(parent_row).as_instance_version()
                        self._validate_instance_version(instance, parent)
                        authorization = self.authorize(
                            acting,
                            act="instances.publish",
                            subject=item.manifest.instance,
                            resource_type="transition",
                            scope=scope,
                            perform_only=True,
                            connection=connection,
                        )
                    plans.append(
                        (
                            item,
                            declaration,
                            instance,
                            parent,
                            authorization,
                            None,
                        )
                    )

                for (
                    item,
                    declaration,
                    instance,
                    parent,
                    authorization,
                    replay,
                ) in plans:
                    if replay is not None:
                        receipts.append(
                            ResidenceTransferImport(
                                source_pin=item.source_pin,
                                destination_pin=replay.id,
                                outcome="existing",
                            )
                        )
                        continue
                    assert authorization is not None
                    content_ref = self._write_instance_content(
                        item.content, created_files=created_files
                    )
                    if content_ref != item.manifest.content_ref:
                        raise GateRefusal(
                            f"imported content changed after validation: {item.source_pin}"
                        )
                    if parent is None:
                        version_number = 1
                        inherited_state = {
                            "status": (
                                declaration.lifecycle[0]
                                if declaration.lifecycle
                                else "registered"
                            )
                        }
                        provenance: list[ProvenanceEdge] = []
                    else:
                        assert instance is not None
                        version_number = parent.version + 1
                        inherited_state = self._inherited_instance_state(parent)
                        provenance = [
                            ProvenanceEdge(relation="parent", target=parent.id),
                            ProvenanceEdge(
                                relation="birth-version",
                                target=instance.birth_manifest,
                            ),
                        ]
                    provenance.extend(
                        [
                            ProvenanceEdge(
                                relation="promoted-from", target=item.source_pin
                            ),
                            ProvenanceEdge(
                                relation="source-residence",
                                target=transfer.source_residence,
                            ),
                        ]
                    )
                    target = self._mint_instance_version(
                        acting,
                        instance=item.manifest.instance,
                        kind=item.manifest.kind,
                        version=version_number,
                        reason=reason,
                        authorized_by=None,
                        content_ref=content_ref,
                        scope_id=scope,
                        authorization=authorization,
                        provenance=provenance,
                        extra_state=inherited_state,
                        connection=connection,
                        created_at=utc_now(),
                    )
                    if instance is None:
                        self._register_instance(
                            connection,
                            name=item.manifest.instance,
                            kind=item.manifest.kind,
                            birth_manifest=target.id,
                            current_manifest=target.id,
                            scope_id=scope,
                            created_at=utc_now(),
                        )
                        outcome = "born"
                    else:
                        connection.execute(
                            "UPDATE instances SET current_manifest=? "
                            "WHERE kind=? AND name=?",
                            (target.id, instance.kind, instance.name),
                        )
                        outcome = "published"
                    receipts.append(
                        ResidenceTransferImport(
                            source_pin=item.source_pin,
                            destination_pin=target.id,
                            outcome=outcome,
                        )
                    )
                result = ResidenceTransferReceipt(
                    transfer_digest=transfer.digest,
                    destination_residence=destination_residence,
                    items=receipts,
                )
                connection.commit()
                created_files.clear()
        except BaseException:
            for blob in created_files:
                blob.unlink(missing_ok=True)
            raise
        return result

    def get_instance(self, name: str, *, kind: str | None = None) -> Instance:
        """THE name→Instance door; a second name gets its turn only after the
        real ones had theirs.

        An alias never shadows a registered instance name: the ``instances``
        lookup runs first and, when it matches anything, the aliases table is
        never consulted. Ambiguity rules are the same either way — a bare
        name matching two kinds refuses with both candidates.
        """
        with self.borrow() as connection:
            rows = connection.execute(
                "SELECT * FROM instances WHERE name = ? "
                + ("AND kind = ? " if kind is not None else "")
                + "ORDER BY kind",
                (name, kind) if kind is not None else (name,),
            ).fetchall()
            if not rows:
                rows = connection.execute(
                    "SELECT instances.* FROM instance_aliases "
                    "JOIN instances ON instances.kind = instance_aliases.kind "
                    "AND instances.name = instance_aliases.name "
                    "WHERE instance_aliases.alias = ? "
                    + ("AND instance_aliases.kind = ? " if kind is not None else "")
                    + "ORDER BY instances.kind",
                    (name, kind) if kind is not None else (name,),
                ).fetchall()
            if not rows:
                address = f"{kind}/{name}" if kind is not None else name
                raise ValueError(f"instance is not registered: {address!r}")
            if len(rows) > 1:
                candidates = ", ".join(f"{row['kind']}/{row['name']}" for row in rows)
                raise ValueError(
                    f"ambiguous instance name {name!r}; candidates: {candidates}"
                )
            return self._instance(rows[0], connection)

    @staticmethod
    def require_current_selection(
        connection: sqlite3.Connection, selection: InstanceWritePin
    ) -> None:
        """THE write door for a pinned Instance: current, and still living.

        Retirement is terminal, so this refuses a write against a retired
        instance with a plain ValueError — every instance write route
        translates that to 409, which the client reads as ``sp.Conflict``.
        A stale pin keeps its own typed ``stale_subject`` refusal.
        """
        row = connection.execute(
            "SELECT current_manifest, retired_at FROM instances "
            "WHERE kind = ? AND name = ?",
            (selection.kind, selection.name),
        ).fetchone()
        if row is not None and row["retired_at"] is not None:
            raise ValueError(
                f"instance is retired: {selection.kind}/{selection.name}; "
                "a retired instance takes no further versions"
            )
        current = None if row is None else str(row["current_manifest"])
        if current != selection.version:
            reason = (
                f"stale instance write for {selection.kind}/{selection.name}: "
                f"current {current!r}, pinned {selection.version!r}"
            )
            raise GateRefusal(
                reason,
                context={
                    "reason": reason,
                    "code": "stale_subject",
                    "current": current,
                    "pinned": selection.version,
                },
            )

    def select_instance(
        self, address: str, *, at: str | None = None
    ) -> InstanceSelection:
        if "/" in address.removeprefix("sp://"):
            try:
                parsed = parse_address(address)
            except ValueError as error:
                raise ValueError(f"invalid instance address: {address!r}") from error
            instance = self.get_instance(parsed.name, kind=parsed.kind)
            selector = parsed.selector or ""
            marker = parsed.selector is not None
        else:
            if address.startswith("sp://"):
                raise ValueError(f"invalid instance address: {address!r}")
            # A bare name is the grammar minus kind — legal only while unique.
            base, at_marker, selector = address.partition("@")
            if not base or (at_marker and (not selector or "@" in selector)):
                raise ValueError(f"invalid instance address: {address!r}")
            instance = self.get_instance(base)
            marker = bool(at_marker)
        is_tag = marker and not (selector.startswith("v") and selector[1:].isdigit())
        if at is not None and not is_tag:
            raise ValueError(
                f"historical resolution requires a tag address: {address!r}"
            )
        if not marker:
            version = self.resolve(instance.current_manifest)
        elif not is_tag:
            number = int(selector[1:])
            version = next(
                (
                    candidate
                    for candidate in self._instance_version_history(
                        instance.name, kind=instance.kind
                    )
                    if candidate.version == number
                ),
                None,
            )
            if version is None:
                raise ValueError(
                    f"instance version is not registered: "
                    f"{instance.kind}/{instance.name}@{selector}"
                )
        else:
            position = self.tag_position(
                kind=instance.kind, name=instance.name, tag=selector, at=at
            )
            if position is None:
                raise ValueError(
                    f"instance tag is not registered: "
                    f"{instance.kind}/{instance.name}@{selector}"
                )
            version = self.resolve(position)
        self._validate_instance_version(instance, version)
        return InstanceSelection(instance=instance, version=version)

    def instance_content(self, version_id: str) -> Json:
        with self.borrow() as connection:
            row = connection.execute(
                "SELECT * FROM manifests WHERE id=?", (version_id,)
            ).fetchone()
        if row is None:
            raise ValueError(f"instance-version Pin not found: {version_id}")
        manifest = self._manifest(row)
        if manifest.role != "instance-version":
            raise GateRefusal(
                f"content read requires an instance-version Pin; got {manifest.role!r}"
            )
        version = manifest.as_instance_version()
        instance = self.get_instance(version.instance, kind=version.kind)
        self._validate_instance_version(instance, version)
        declaration = self.kind_manifest(version.kind)
        if declaration.family != "document-payload":
            raise GateRefusal(
                f"instance kind {version.kind!r} has family {declaration.family!r}; "
                "exact content read requires 'document-payload'"
            )
        materials = [item for item in version.materials if item.name == "content"]
        if len(materials) != 1:
            raise GateRefusal(
                f"instance version {version.id} must carry exactly one content material"
            )
        content_ref = version.content_ref
        digest = content_ref.removeprefix("sha256:")
        material = materials[0]
        if (
            material.location != content_ref
            or material.digest != digest
            or material.media_type != "application/json"
        ):
            raise GateRefusal(
                f"instance version {version.id} content material does not match its Pin"
            )
        try:
            return self._read_instance_content(content_ref)
        except ValueError as error:
            raise GateRefusal(str(error)) from error

    def tag_position(
        self, *, kind: str, name: str, tag: str, at: str | None = None
    ) -> str | None:
        """Fold the resolved tag moves for one instance tag, oldest first.

        There is no stored tag pointer to edit or drift — the position IS the
        fold of the applied ``tags.move`` decisions (the ADR 0002 shape, on the
        general tag mechanism). ``at`` folds only moves resolved at or before
        that time, so history resolves exactly as it stood then.
        """
        with self.borrow() as connection:
            rows = connection.execute(
                "SELECT * FROM decisions WHERE act='tags.move' AND subject=? "
                "AND status='resolved' ORDER BY resolved_at, id",
                (f"{kind}/{name}",),
            ).fetchall()
        current: str | None = None
        for row in rows:
            proposal = json.loads(row["proposal"])
            if proposal.get("tag") != tag:
                continue
            if at is not None and str(row["resolved_at"]) > at:
                break
            if proposal.get("from_version") != current:
                raise GateRefusal(
                    f"tag fold is inconsistent at {row['id']}: expected "
                    f"{current!r}, recorded {proposal.get('from_version')!r}"
                )
            current = str(proposal["to_version"])
        return current

    def move_tag(
        self, acting: Actor, *, address: str, tag: str, reason: str
    ) -> Decision:
        """Move a named instance tag to the version an address selects.

        The move is a decision with who/why; the tag itself is never copied
        and never stored as a pointer.
        """
        self._validate_segment(tag)
        if tag.startswith("v") and tag[1:].isdigit():
            raise ValueError(f"tag may not shadow a version selector: {tag!r}")
        selection = self.select_instance(address)
        instance, version = selection.instance, selection.version
        previous = self.tag_position(kind=instance.kind, name=instance.name, tag=tag)
        if previous == version.id:
            raise ValueError(
                f"tag {tag!r} already names {instance.kind}/{instance.name} "
                f"version {version.id}"
            )
        held = self.authorize(
            acting,
            act="tags.move",
            subject=f"{instance.kind}/{instance.name}",
            resource_type="tag",
            scope=instance.scope_id,
            perform_only=True,
        )
        decision_id = format_address("decision", uuid4().hex)
        now = utc_now()
        proposal = {
            "kind": instance.kind,
            "instance": instance.name,
            "tag": tag,
            "from_version": previous,
            "to_version": version.id,
        }
        application = {
            "from_manifest": previous,
            "to_manifest": version.id,
            "applied_by": acting.id,
        }
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            authz = self.authorize(
                acting,
                act="tags.move",
                subject=f"{instance.kind}/{instance.name}",
                resource_type="tag",
                scope=instance.scope_id,
                perform_only=True,
                connection=connection,
                held=held,
            )
            self._insert_decision_row(
                connection,
                decision_id=decision_id,
                act="tags.move",
                subject=f"{instance.kind}/{instance.name}",
                proposal=proposal,
                status="resolved",
                binding_status="exact",
                scope_id=instance.scope_id,
                acting=acting,
                authorization=authz,
                reason=reason,
                created_at=now,
                from_manifest=previous,
                to_manifest=version.id,
                resolution_option="move",
                application=application,
                resolved_at=now,
            )
            connection.commit()
        return self.get_decision(decision_id)

    @staticmethod
    def _validate_instance_version(instance: Instance, version: Manifest) -> None:
        address = f"{instance.kind}/{instance.name}"
        if version.role != "instance-version":
            raise GateRefusal(
                f"selected manifest for {address} has role {version.role!r}"
            )
        if version.subject != instance.name:
            raise GateRefusal(
                f"selected manifest {version.id} names subject {version.subject!r}, "
                f"expected {instance.name!r}"
            )
        if version.state.get("instance") != instance.name:
            raise GateRefusal(
                f"selected manifest {version.id} does not certify instance {address}"
            )
        if version.state.get("kind") != instance.kind:
            raise GateRefusal(
                f"selected manifest {version.id} has kind "
                f"{version.state.get('kind')!r}, expected {instance.kind!r}"
            )
        birth_pins = [
            edge.target
            for edge in version.provenance
            if edge.relation == "birth-resolution"
        ]
        if birth_pins:
            if birth_pins != [instance.birth_manifest]:
                raise GateRefusal(
                    f"selected manifest {version.id} has birth pins {birth_pins}, "
                    f"expected [{instance.birth_manifest!r}]"
                )
            return
        # Document-payload births mint no resolution: the v1 version manifest
        # IS the birth record, and every later version anchors to it.
        if int(version.state.get("version", 0)) == 1:
            if version.id != instance.birth_manifest:
                raise GateRefusal(
                    f"selected manifest {version.id} is not the birth version "
                    f"of {address}"
                )
            return
        anchors = [
            edge.target
            for edge in version.provenance
            if edge.relation == "birth-version"
        ]
        if anchors != [instance.birth_manifest]:
            raise GateRefusal(
                f"selected manifest {version.id} has birth anchors {anchors}, "
                f"expected [{instance.birth_manifest!r}]"
            )

    def _instance_version_history(self, name: str, *, kind: str) -> list[Manifest]:
        instance = self.get_instance(name, kind=kind)
        history: list[Manifest] = []
        seen: set[str] = set()
        manifest = self.resolve(instance.current_manifest)
        while True:
            if manifest.id in seen:
                raise GateRefusal(
                    f"instance history contains a parent cycle: {kind}/{name}"
                )
            seen.add(manifest.id)
            self._validate_instance_version(instance, manifest)
            history.append(manifest)
            if manifest.parent is None:
                return list(reversed(history))
            manifest = self.resolve(manifest.parent)

    def instance_history(self, name: str, *, kind: str) -> list[Manifest]:
        versions = self._instance_version_history(name, kind=kind)
        version_ids = {version.id for version in versions}
        instance = self.get_instance(name, kind=kind)
        with self.borrow() as connection:
            rows = connection.execute(
                "SELECT * FROM manifests WHERE role='content-revision' "
                "AND subject=? ORDER BY created_at, id",
                (instance.address,),
            ).fetchall()
        revisions = [self._manifest(row).as_content_revision() for row in rows]
        if any(revision.instance_version not in version_ids for revision in revisions):
            raise GateRefusal(
                f"content revision history escapes instance versions: {kind}/{name}"
            )
        return sorted(
            [*versions, *revisions], key=lambda item: (item.created_at, item.id)
        )

    def list_instances(self, *, include_retired: bool = False) -> list[Instance]:
        """Every registered Instance — retired ones off by default, never gone."""
        with self.borrow() as connection:
            rows = connection.execute(
                "SELECT * FROM instances ORDER BY kind, name"
                if include_retired
                else "SELECT * FROM instances WHERE retired_at IS NULL "
                "ORDER BY kind, name"
            ).fetchall()
            return [self._instance(row, connection) for row in rows]

    def resolve(self, identifier: str) -> Manifest:
        with self.borrow() as connection:
            row = connection.execute(
                "SELECT * FROM manifests WHERE id = ? OR legacy_id = ?",
                (identifier, identifier),
            ).fetchone()
            if row is not None:
                return self._manifest(row)
            if identifier.startswith("sp://scope/"):
                # A scope id dereferences to its latest role="scope" manifest —
                # the recorded fact behind the registry row.
                scope_row = connection.execute(
                    "SELECT * FROM manifests WHERE role = 'scope' AND subject = ? "
                    "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                    (identifier,),
                ).fetchone()
                if scope_row is not None:
                    return self._manifest(scope_row)
            if identifier.startswith("sp://actor/"):
                # An actor id dereferences to its latest role="actor" manifest —
                # the most recent recorded act on that actor.
                actor_row = connection.execute(
                    "SELECT * FROM manifests WHERE role = 'actor' AND subject = ? "
                    "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                    (identifier,),
                ).fetchone()
                if actor_row is not None:
                    return self._manifest(actor_row)
            if not identifier.startswith("sp://"):
                manifest_id = self._deployment_manifest_id(connection, identifier)
                if manifest_id is not None:
                    target = connection.execute(
                        "SELECT * FROM manifests WHERE id = ?", (manifest_id,)
                    ).fetchone()
                    return self._manifest(target)
        # An instance address is a sanctioned record identifier too. Selection
        # stays an internal validation operation; clients receive only the
        # immutable version manifest through the shared resolve seam.
        if identifier.startswith("sp://"):
            parsed = parse_address(identifier)
            if parsed.kind in {"manifest", "decision", "scope", "edge"}:
                raise ValueError(f"manifest not found: {identifier}")
            try:
                return self.select_instance(identifier).version
            except ValueError as error:
                # The resolver fails uniformly: any unknown sp:// identifier
                # is one loud "not found", whatever plane it missed.
                raise ValueError(f"record not found: {identifier}") from error
        return self.select_instance(identifier).version

    def _write_instance_content(
        self, content: Json, *, created_files: set[Path] | None = None
    ) -> str:
        encoded = _canonical(content)
        digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        path = self.data_dir / "blobs" / f"{digest}.json"
        if path.exists():
            if path.read_text(encoding="utf-8") != encoded:
                raise ValueError(f"content digest collision: {digest}")
        else:
            if created_files is not None:
                created_files.add(path)
            path.write_text(encoded, encoding="utf-8")
            if self.records is not None:
                self.records.put_blob(digest, encoded.encode("utf-8"))
        return f"sha256:{digest}"

    def _read_instance_content(self, content_ref: str) -> Json:
        if re.fullmatch(r"sha256:[0-9a-f]{64}", content_ref) is None:
            raise ValueError(f"unsupported content reference: {content_ref}")
        digest = content_ref.removeprefix("sha256:")
        path = self.data_dir / "blobs" / f"{digest}.json"
        if not path.is_file() and self.records is not None:
            held = self.records.get_blob(digest)
            if held is not None:
                path.write_bytes(held)
        if not path.is_file():
            raise ValueError(f"instance content is not retained: {content_ref}")
        encoded = path.read_bytes()
        if hashlib.sha256(encoded).hexdigest() != digest:
            raise ValueError(f"instance content digest mismatch: {content_ref}")
        try:
            content = json.loads(encoded.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError(f"instance content is not valid JSON: {content_ref}") from error
        if not isinstance(content, dict):
            raise ValueError(f"instance content is not a JSON object: {content_ref}")
        if _canonical(content).encode("utf-8") != encoded:
            raise ValueError(f"instance content is not canonical JSON: {content_ref}")
        return content

    @staticmethod
    def _manifest(row: sqlite3.Row) -> Manifest:
        body = json.loads(row["body"])
        # The role-discriminated parse: the store hands back the same typed
        # views the SDK sees, so off-role reads fail loudly server-side too.
        return Manifest.from_wire(
            {
                "id": row["id"],
                "subject": body["subject"],
                "role": body["role"],
                "state": body["state"],
                "materials": body["materials"],
                "provenance": body["provenance"],
                "principal": body["principal"],
                "scope_id": body.get("scope_id", ROOT_SCOPE),
                "under": body.get("under", []),
                "authorization_decision": body["authorization_decision"],
                "policy_version": body["policy_version"],
                "created_at": row["created_at"],
                "legacy_id": row["legacy_id"],
                "predecessor_digest": (
                    row["predecessor_digest"]
                    if "predecessor_digest" in row.keys()
                    else None
                ),
            }
        )

    def _instance(
        self, row: sqlite3.Row, connection: sqlite3.Connection | None = None
    ) -> Instance:
        """THE instances-row reader — the second names ride every read.

        Callers already holding a connection hand it over; the rest borrow
        one, so ``aliases`` is never a field a caller can forget to fill.
        """
        if connection is None:
            with self.borrow() as borrowed:
                aliases = self._instance_aliases(borrowed, row["kind"], row["name"])
        else:
            aliases = self._instance_aliases(connection, row["kind"], row["name"])
        return Instance(
            name=row["name"],
            kind=row["kind"],
            birth_manifest=row["birth_manifest"],
            current_manifest=row["current_manifest"],
            scope_id=row["scope_id"],
            created_at=row["created_at"],
            retired_at=row["retired_at"],
            aliases=aliases,
        )

    @staticmethod
    def _instance_aliases(
        connection: sqlite3.Connection, kind: str, name: str
    ) -> list[str]:
        """Every second name this instance answers to, oldest first."""
        return [
            str(row["alias"])
            for row in connection.execute(
                "SELECT alias FROM instance_aliases WHERE kind = ? AND name = ? "
                "ORDER BY created_at, alias",
                (kind, name),
            ).fetchall()
        ]
