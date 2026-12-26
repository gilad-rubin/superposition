"""The scopes/layers/edges/folds seam."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import TypeVar
from uuid import uuid4

from sp.address import format_address, parse_address
from sp.authz import (
    AuthorizationResponse,
)
from sp.records import (
    Actor,
    Decision,
    Edge,
    ImpactReport,
    Instance,
    Json,
    Manifest,
    ProvenanceEdge,
    Scope,
    ScopeFold,
    utc_now,
)

from sp.store._base import (
    GateRefusal,
    _scope_chain,
)


_Hit = TypeVar("_Hit")


@dataclass(frozen=True)
class _EdgeTarget:
    kind: str
    name: str
    base: str
    selector: str
    is_version: bool


def _cascade_hits(
    nodes: Iterable[str], locate: Callable[[str], _Hit | None]
) -> Iterator[_Hit]:
    """THE scope-cascade ancestor walk (ADR 0006), lazily.

    Evaluates a per-node locator along a scope chain and yields the hits
    in chain order — every cascade precedence rule is this one walk.
    Leaf-first callers take the FIRST hit (the deepest scope wins); the
    fold consumes the walk root-first so deeper overrides land last and
    win per-field. Lazy on purpose: first-hit callers never evaluate
    nodes above their answer.
    """
    for node in nodes:
        found = locate(node)
        if found is not None:
            yield found


class _Scopes:
    """scopes seam methods of GateStore (composed in sp.store._core)."""

    @staticmethod
    def _display_path(connection: sqlite3.Connection, scope_id: str) -> str:
        """Compute a scope's full display path by walking its parent chain.

        Only segments are stored, so a rename edits exactly one field and
        every descendant's path follows automatically.
        """
        segments: list[str] = []
        for node in _scope_chain(connection, scope_id):
            row = connection.execute(
                "SELECT segment, parent_id FROM scopes WHERE id=?", (node,)
            ).fetchone()
            if row is None:
                raise ValueError(f"scope is not registered: {scope_id!r}")
            if row["parent_id"] is None:
                break
            segments.append(str(row["segment"]))
        return "/" + "/".join(reversed(segments)) if segments else "/"

    def _scope(self, connection: sqlite3.Connection, row: sqlite3.Row) -> Scope:
        return Scope(
            id=row["id"],
            display_path=self._display_path(connection, str(row["id"])),
            parent_id=row["parent_id"],
            retired_at=row["retired_at"],
        )

    def list_scopes(self, *, include_retired: bool = False) -> list[Scope]:
        """The scope tree — retired nodes are off by default, never gone."""
        with self.borrow() as connection:
            rows = connection.execute(
                "SELECT * FROM scopes ORDER BY id"
                if include_retired
                else "SELECT * FROM scopes WHERE retired_at IS NULL ORDER BY id"
            ).fetchall()
            return [self._scope(connection, row) for row in rows]

    def get_scope(self, scope_id: str) -> Scope:
        with self.borrow() as connection:
            row = connection.execute(
                "SELECT * FROM scopes WHERE id=?", (scope_id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"scope is not registered: {scope_id!r}")
            return self._scope(connection, row)

    def scope_descendants(self, scope_id: str) -> set[str]:
        """The scope and every scope beneath it — the subtree a filter means.

        An unregistered scope refuses loudly — silently treating it as an
        empty subtree would make a typo look like an empty world.
        """
        self.get_scope(scope_id)
        with self.borrow() as connection:
            children_of: dict[str | None, list[str]] = {}
            for row in connection.execute(
                "SELECT id, parent_id FROM scopes"
            ).fetchall():
                children_of.setdefault(row["parent_id"], []).append(str(row["id"]))
        subtree: set[str] = set()
        frontier = [scope_id]
        while frontier:
            node = frontier.pop()
            if node in subtree:
                continue
            subtree.add(node)
            frontier.extend(children_of.get(node, []))
        return subtree

    @staticmethod
    def _validate_segment(segment: str) -> str:
        if not segment or any(character in segment for character in "/@ "):
            raise ValueError(
                f"scope path segment may not be empty or contain '/', '@', or "
                f"spaces: {segment!r}"
            )
        return segment

    def create_scope(
        self,
        acting: Actor,
        *,
        parent: str,
        path: str,
        reason: str,
    ) -> Scope:
        segment = self._validate_segment(path)
        parent_scope = self.get_scope(parent)
        if parent_scope.retired_at is not None:
            raise ValueError("parent scope is retired")
        # Cheap first refusal; the binding evaluation runs in-transaction.
        held = self.authorize(
            acting,
            act="scopes.create",
            subject=segment,
            resource_type="scope",
            scope=parent_scope.id,
            perform_only=True,
        )
        scope_id = format_address("scope", uuid4().hex)
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            authz = self.authorize(
                acting,
                act="scopes.create",
                subject=segment,
                resource_type="scope",
                scope=parent_scope.id,
                perform_only=True,
                connection=connection,
                held=held,
            )
            try:
                connection.execute(
                    "INSERT INTO scopes (id, segment, parent_id) VALUES (?, ?, ?)",
                    (scope_id, segment, parent_scope.id),
                )
            except sqlite3.IntegrityError as error:
                raise ValueError(
                    f"scope segment already exists under {parent_scope.display_path!r}: "
                    f"{segment!r}"
                ) from error
            self._store_manifest(
                connection,
                subject=scope_id,
                role="scope",
                state={
                    "scope": scope_id,
                    "segment": segment,
                    "parent": parent_scope.id,
                    "display_path": self._display_path(connection, scope_id),
                    "reason": reason,
                },
                materials=[],
                provenance=[],
                principal=acting.id,
                scope_id=scope_id,
                authorization_decision=authz.context.get("authorization_decision_id"),
                policy_version=authz.context.get("policy_version"),
                created_at=utc_now(),
                legacy_id=None,
            )
            connection.commit()
        return self.get_scope(scope_id)

    def rename_scope(
        self, acting: Actor, *, scope: str, path: str, reason: str
    ) -> Scope:
        segment = self._validate_segment(path)
        current = self.get_scope(scope)
        if current.parent_id is None:
            raise ValueError("the root scope cannot be renamed")
        held = self.authorize(
            acting,
            act="scopes.rename",
            subject=scope,
            resource_type="scope",
            scope=scope,
            perform_only=True,
        )
        previous = self.resolve(scope)
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            authz = self.authorize(
                acting,
                act="scopes.rename",
                subject=scope,
                resource_type="scope",
                scope=scope,
                perform_only=True,
                connection=connection,
                held=held,
            )
            try:
                connection.execute(
                    "UPDATE scopes SET segment=? WHERE id=?", (segment, scope)
                )
            except sqlite3.IntegrityError as error:
                raise ValueError(
                    f"scope segment already exists under the same parent: {segment!r}"
                ) from error
            self._store_manifest(
                connection,
                subject=scope,
                role="scope",
                state={
                    "scope": scope,
                    "segment": segment,
                    "parent": current.parent_id,
                    "display_path": self._display_path(connection, scope),
                    "reason": reason,
                },
                materials=[],
                provenance=[ProvenanceEdge(relation="parent", target=previous.id)],
                principal=acting.id,
                scope_id=scope,
                authorization_decision=authz.context.get("authorization_decision_id"),
                policy_version=authz.context.get("policy_version"),
                created_at=utc_now(),
                legacy_id=None,
            )
            connection.commit()
        return self.get_scope(scope)

    def retire_scope(self, acting: Actor, *, scope: str, reason: str) -> Scope:
        """Soft-retire a scope: it leaves default listings, nothing else moves.

        The row survives, so the segment stays taken and the display path can
        never be reborn under a fresh id. Records already stamped beneath it
        stay queryable (`scope_descendants` is untouched — append-only,
        ADR 0003), and the act is a chained scope manifest like create and
        rename. There is no cascade and no un-retire.
        """
        current = self.get_scope(scope)
        if current.parent_id is None:
            raise ValueError("the root scope cannot be retired")
        if current.retired_at is not None:
            raise ValueError("scope is already retired")
        with self.borrow() as connection:
            live_child = connection.execute(
                "SELECT 1 FROM scopes WHERE parent_id=? AND retired_at IS NULL "
                "LIMIT 1",
                (scope,),
            ).fetchone()
        if live_child is not None:
            raise ValueError("scope has live children")
        held = self.authorize(
            acting,
            act="scopes.retire",
            subject=scope,
            resource_type="scope",
            scope=scope,
            perform_only=True,
        )
        previous = self.resolve(scope)
        retired_at = utc_now()
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            authz = self.authorize(
                acting,
                act="scopes.retire",
                subject=scope,
                resource_type="scope",
                scope=scope,
                perform_only=True,
                connection=connection,
                held=held,
            )
            segment = str(
                connection.execute(
                    "SELECT segment FROM scopes WHERE id=?", (scope,)
                ).fetchone()["segment"]
            )
            connection.execute(
                "UPDATE scopes SET retired_at=? WHERE id=?", (retired_at, scope)
            )
            self._store_manifest(
                connection,
                subject=scope,
                role="scope",
                state={
                    "scope": scope,
                    "segment": segment,
                    "parent": current.parent_id,
                    "display_path": current.display_path,
                    "retired_at": retired_at,
                    "reason": reason,
                },
                materials=[],
                provenance=[ProvenanceEdge(relation="parent", target=previous.id)],
                principal=acting.id,
                scope_id=scope,
                authorization_decision=authz.context.get("authorization_decision_id"),
                policy_version=authz.context.get("policy_version"),
                created_at=retired_at,
                legacy_id=None,
            )
            connection.commit()
        return self.get_scope(scope)

    # --- Layers: the override documents the cascade folds (ADR 0006) ---

    @staticmethod
    def _validate_overrides(overrides: Json) -> Json:
        for field, value in overrides.items():
            if not isinstance(field, str) or not field:
                raise ValueError(
                    f"override field names must be non-empty strings: {field!r}"
                )
            if isinstance(value, dict):
                raise ValueError(
                    f"override values must be leaf values, not documents: {field!r}"
                )
        return dict(overrides)

    def _layer_at(self, scope_id: str, space: str) -> tuple[Instance, Manifest] | None:
        """The one layer instance attached at a node for a target space."""
        with self.borrow() as connection:
            return self._layer_at_on(connection, scope_id, space)

    def _layer_at_on(
        self, connection: sqlite3.Connection, scope_id: str, space: str
    ) -> tuple[Instance, Manifest] | None:
        """`_layer_at` against one caller-owned connection (or transaction)."""
        rows = connection.execute(
            "SELECT * FROM instances WHERE kind='layer' AND scope_id=? "
            "ORDER BY name",
            (scope_id,),
        ).fetchall()
        for row in rows:
            instance = self._instance(row)
            manifest_row = connection.execute(
                "SELECT * FROM manifests WHERE id = ?",
                (instance.current_manifest,),
            ).fetchone()
            if manifest_row is None:
                raise ValueError(
                    f"layer current manifest is missing: {instance.current_manifest}"
                )
            current = self._manifest(manifest_row)
            if current.state.get("space") == space:
                return instance, current
        return None

    def _layer_overrides(self, version: Manifest) -> Json:
        return dict(
            self._read_instance_content(version.content_ref).get("overrides", {})
        )

    def create_layer(
        self,
        acting: Actor,
        *,
        name: str,
        scope: str,
        space: str,
        overrides: Json,
        reason: str,
        provenance: list[ProvenanceEdge] | None = None,
    ) -> Manifest:
        scope = self.get_scope(scope).id
        overrides = self._validate_overrides(overrides)
        held = self.authorize(
            acting,
            act="layers.create",
            subject=name,
            resource_type="layer",
            scope=scope,
            perform_only=True,
        )
        created_at = utc_now()
        with self.borrow() as connection:
            # BEGIN IMMEDIATE serializes writers, so the uniqueness checks
            # (name, and one layer per (node, space)) and both inserts are
            # one atomic unit — a synchronized double birth cannot slip two
            # layers past the pre-check.
            connection.execute("BEGIN IMMEDIATE")
            authz = self.authorize(
                acting,
                act="layers.create",
                subject=name,
                resource_type="layer",
                scope=scope,
                perform_only=True,
                connection=connection,
                held=held,
            )
            if (
                connection.execute(
                    "SELECT 1 FROM runnables WHERE name=?", (space,)
                ).fetchone()
                is None
            ):
                raise ValueError(
                    f"layer target space is not a registered runnable: {space!r}"
                )
            if (
                connection.execute(
                    "SELECT 1 FROM instances WHERE kind='layer' AND name=?", (name,)
                ).fetchone()
                is not None
            ):
                raise ValueError(f"instance is already registered: layer/{name}")
            if self._layer_at_on(connection, scope, space) is not None:
                raise ValueError(
                    f"a layer for space {space!r} is already attached at scope "
                    f"{scope!r}; at most one layer per (node, space)"
                )
            content_ref = self._write_instance_content(
                {"space": space, "overrides": overrides}
            )
            version = self._mint_instance_version(
                acting,
                instance=name,
                kind="layer",
                version=1,
                reason=reason,
                authorized_by=None,
                content_ref=content_ref,
                scope_id=scope,
                authorization=authz,
                provenance=list(provenance or []),
                extra_state={"space": space},
                connection=connection,
                created_at=created_at,
            )
            self._register_instance(
                connection,
                name=name,
                kind="layer",
                birth_manifest=version.id,
                current_manifest=version.id,
                scope_id=scope,
                created_at=created_at,
            )
            connection.commit()
        return version

    def set_layer(
        self,
        acting: Actor,
        *,
        scope: str,
        space: str,
        overrides: Json,
        reason: str,
        expected: str | None = None,
    ) -> Manifest:
        """The layer's next version, from the version it is at when the write
        commits; with ``expected``, only from that version (ADR 0021).

        A form saves from the version it showed: when the layer moved since, the
        write refuses as stale, naming both versions, and nothing is written.
        """
        scope = self.get_scope(scope).id
        overrides = self._validate_overrides(overrides)
        located = self._layer_at(scope, space)
        if located is None:
            raise ValueError(
                f"no layer for space {space!r} is attached at scope {scope!r}"
            )
        instance, _ = located
        held = self.authorize(
            acting,
            act="layers.set",
            subject=instance.name,
            resource_type="layer",
            scope=scope,
            perform_only=True,
        )
        with self.borrow() as connection:
            # One boundary: the binding authorization, the next frozen
            # override document, and the layer advance commit together. The
            # current version is read inside it, so two writes never both
            # parent on one version.
            connection.execute("BEGIN IMMEDIATE")
            located = self._layer_at_on(connection, scope, space)
            assert located is not None  # a layer is never detached
            instance, current = located
            if expected is not None and current.id != expected:
                reason_text = (
                    f"stale layer write for layer/{instance.name}: "
                    f"current {current.id!r}, pinned {expected!r}"
                )
                raise GateRefusal(
                    reason_text,
                    context={
                        "reason": reason_text,
                        "code": "stale_subject",
                        "current": current.id,
                        "pinned": expected,
                    },
                )
            authz = self.authorize(
                acting,
                act="layers.set",
                subject=instance.name,
                resource_type="layer",
                scope=scope,
                perform_only=True,
                connection=connection,
                held=held,
            )
            version = self._layer_version_manifest(
                acting,
                instance=instance,
                current=current,
                overrides=overrides,
                reason=reason,
                authorization=authz,
                connection=connection,
                created_at=utc_now(),
            )
            connection.execute(
                "UPDATE instances SET current_manifest=? WHERE kind='layer' AND name=?",
                (version.id, instance.name),
            )
            connection.commit()
        self._park_pin_upgrades(acting, instance=instance, new_version=version)
        return version

    def _layer_version_manifest(
        self,
        acting: Actor,
        *,
        instance: Instance,
        current: Manifest,
        overrides: Json,
        reason: str,
        authorization: AuthorizationResponse,
        authorized_by: str | None = None,
        connection: sqlite3.Connection | None = None,
        created_at: str | None = None,
    ) -> Manifest:
        """Mint the next version manifest WITHOUT advancing the layer.

        ``connection``/``created_at`` mirror ``_mint_instance_version``'s
        two doors: None mints in its own transaction (the pre-minted
        promotion candidates); a caller-owned connection writes inside the
        caller's transaction (set_layer's atomic boundary).
        """
        space = str(current.state["space"])
        content_ref = self._write_instance_content(
            {"space": space, "overrides": overrides}
        )
        version = self._mint_instance_version(
            acting,
            instance=instance.name,
            kind="layer",
            version=current.version + 1,
            reason=reason,
            authorized_by=authorized_by,
            content_ref=content_ref,
            scope_id=instance.scope_id,
            authorization=authorization,
            provenance=[
                ProvenanceEdge(
                    relation="birth-version", target=instance.birth_manifest
                ),
                ProvenanceEdge(relation="parent", target=current.id),
            ],
            extra_state={"space": space},
            connection=connection,
            created_at=created_at,
        )
        return version

    def propose_promotion(
        self, acting: Actor, *, scope: str, space: str, field: str, reason: str
    ) -> Decision:
        """Move one override one layer up, as a single gated decision.

        Both new layer versions are pre-minted as the decision's candidates:
        applied, the field leaves the lower layer's next version and enters
        the upper's; rejected, both layers stay exactly where they were.
        """
        scope = self.get_scope(scope).id
        lower_located = self._layer_at(scope, space)
        if lower_located is None:
            raise ValueError(
                f"no layer for space {space!r} is attached at scope {scope!r}"
            )
        lower, lower_current = lower_located
        lower_overrides = self._layer_overrides(lower_current)
        if field not in lower_overrides:
            raise ValueError(
                f"layer {lower.name!r} carries no override for field {field!r}"
            )
        with self.borrow() as connection:
            chain = _scope_chain(connection, scope)
        upper_located = next(
            _cascade_hits(chain[1:], lambda node: self._layer_at(node, space)),
            None,
        )
        if upper_located is None:
            raise ValueError(
                f"no ancestor layer for space {space!r} exists above scope "
                f"{scope!r} to promote into"
            )
        upper, upper_current = upper_located
        value = lower_overrides[field]
        authz = self.pdp.evaluate(
            self._authorization_request(
                acting,
                act="layers.promote",
                subject=space,
                resource_type="transition",
                scope=upper.scope_id,
            )
        )
        self._require_authorized_or_requestable(authz)
        decision_id = format_address("decision", uuid4().hex)
        demoted = dict(lower_overrides)
        del demoted[field]
        promoted = {**self._layer_overrides(upper_current), field: value}
        lower_next = self._layer_version_manifest(
            acting,
            instance=lower,
            current=lower_current,
            overrides=demoted,
            reason=reason,
            authorization=authz,
            authorized_by=decision_id,
        )
        upper_next = self._layer_version_manifest(
            acting,
            instance=upper,
            current=upper_current,
            overrides=promoted,
            reason=reason,
            authorization=authz,
            authorized_by=decision_id,
        )
        proposal = {
            "kind": "layer",
            "space": space,
            "field": field,
            "value": value,
            "lower": {
                "instance": lower.name,
                "from_version": lower_current.id,
                "to_version": lower_next.id,
            },
            "upper": {
                "instance": upper.name,
                "from_version": upper_current.id,
                "to_version": upper_next.id,
            },
            "options": ["promote", "reject"],
        }
        created_at = utc_now()
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            # Binding evaluation: the decision row parks or refuses on the
            # write snapshot; the pre-minted candidates keep their receipts
            # (content hashes — identical in an unchanged world).
            authz = self._evaluate(
                self._authorization_request(
                    acting,
                    act="layers.promote",
                    subject=space,
                    resource_type="transition",
                    scope=upper.scope_id,
                ),
                connection=connection,
                held=authz,
            )
            self._require_authorized_or_requestable(authz)
            self._insert_decision_row(
                connection,
                decision_id=decision_id,
                act="layers.promote",
                subject=space,
                proposal=proposal,
                status="pending",
                binding_status="exact",
                scope_id=upper.scope_id,
                acting=acting,
                authorization=authz,
                reason=reason,
                created_at=created_at,
                from_manifest=upper_current.id,
                to_manifest=upper_next.id,
                option_targets={
                    "promote": upper_next.id,
                    "reject": upper_current.id,
                },
            )
            connection.commit()
        decision = self.get_decision(decision_id)
        self._emit_parked_access_request(authz, decision_id=decision.id)
        return decision

    def fold_for_scope(self, scope: str, space: str) -> ScopeFold:
        """Fold the cascade for one scope and one space, root to leaf.

        Deeper overrides win per-field; untouched fields stay absent so the
        base space default flows. This runs ONLY at mint time (and for
        previews/impact) — serving folds a sealed release (``fold_for_release``),
        never the current layers.
        """
        scope = self.get_scope(scope).id
        with self.borrow() as connection:
            chain = _scope_chain(connection, scope)
        return self._folded(
            scope,
            space,
            [
                self._fold_layer_version(chain, instance, current)
                for instance, current in _cascade_hits(
                    reversed(chain), lambda node: self._layer_at(node, space)
                )
            ],
        )

    def fold_for_release(self, release: str, space: str) -> ScopeFold:
        """Fold the layer versions a sealed release holds for one space, root
        to the release's scope (ADR 0023).

        The release is the whole answer: its sealed versions fold in the order
        of their scopes on the path to the release's scope (the seal admits no
        material off it), and no current layer, edge or tag is read, so nothing
        written after the seal moves the fold. Two sealed layers of one space
        at one scope are refused: the release gives them no one order.
        """
        sealed = self.resolve(release)
        if sealed.role != "release":
            raise GateRefusal(
                f"{release} is not a sealed release: its role is {sealed.role!r}"
            )
        with self.borrow() as connection:
            chain = _scope_chain(connection, sealed.scope_id)
        return self._fold_of_versions(
            sealed.id,
            sealed.scope_id,
            space,
            [self.resolve(str(material.location)) for material in sealed.materials],
            chain,
        )

    def _fold_of_versions(
        self, release: str, scope: str, space: str, versions: list[Manifest], chain: list[str]
    ) -> ScopeFold:
        """The layers of ``space`` among a release's sealed ``versions``, folded root to its ``scope`` (``chain``, its
        path from the root): read when it is sealed (to check each build it seals) and after."""
        at: dict[str, Manifest] = {}
        for version in versions:
            if version.state.get("kind") != "layer" or version.state.get("space") != space:
                continue
            if version.scope_id in at:
                raise GateRefusal(
                    f"release {release} seals two layers of {space!r} at "
                    f"{version.scope_id}"
                )
            at[version.scope_id] = version
        return self._folded(
            scope,
            space,
            [at[node] for node in reversed(chain) if node in at],
        )

    def _folded(self, scope: str, space: str, versions: list[Manifest]) -> ScopeFold:
        """Layer versions folded root first: a deeper version's field wins,
        and the last version to set a field is its source."""
        values: Json = {}
        sources: dict[str, str] = {}
        for version in versions:
            overrides = self._layer_overrides(version)
            values.update(overrides)
            for field in overrides:
                sources[field] = version.as_instance_version().address
        return ScopeFold(
            scope=scope,
            space=space,
            values=values,
            layers=[version.id for version in versions],
            sources=sources,
        )

    def _fold_layer_version(
        self, chain: list[str], instance: Instance, current: Manifest
    ) -> Manifest:
        """Which version of an attached layer the fold dereferences.

        Without an edge the fold takes the current version; an edge on the
        minted-for path (Track a tag / Pin a version) overrides the
        dereference per referencing scope — the deepest referencing scope
        wins.
        """
        edge = self._edge_on_path(chain, kind=instance.kind, name=instance.name)
        if edge is None:
            return current
        if edge.mode == "pin":
            version = self.resolve(edge.selector)
        else:
            position = self.tag_position(
                kind=instance.kind, name=instance.name, tag=edge.selector
            )
            if position is None:
                raise GateRefusal(
                    f"track edge {edge.id} references unset tag "
                    f"{instance.kind}/{instance.name}@{edge.selector}"
                )
            version = self.resolve(position)
        self._validate_instance_version(instance, version)
        return version

    def _edge_on_path(
        self, chain: list[str], *, kind: str, name: str
    ) -> Edge | None:
        """The deepest edge on a leaf-first scope chain targeting one instance."""
        with self.borrow() as connection:
            rows = connection.execute(
                "SELECT * FROM edges WHERE target_kind=? AND target_name=?",
                (kind, name),
            ).fetchall()
        edges_by_scope = {str(row["scope_id"]): self._edge(row) for row in rows}
        return next(_cascade_hits(chain, edges_by_scope.get), None)

    @staticmethod
    def _edge(row: sqlite3.Row) -> Edge:
        return Edge(
            id=row["id"],
            scope_id=row["scope_id"],
            target_kind=row["target_kind"],
            target_name=row["target_name"],
            mode=row["mode"],
            selector=row["selector"],
            created_by=row["created_by"],
            created_at=row["created_at"],
        )

    def list_edges(self, scope: str | None = None) -> list[Edge]:
        with self.borrow() as connection:
            if scope is None:
                rows = connection.execute(
                    "SELECT * FROM edges ORDER BY created_at, id"
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM edges WHERE scope_id=? ORDER BY created_at, id",
                    (self.get_scope(scope).id,),
                ).fetchall()
        return [self._edge(row) for row in rows]

    def _parse_edge_target(self, target: str) -> _EdgeTarget:
        """Validate the kind/name@selector grammar against a registered layer.

        Only registered things participate: an ephemeral resolution has no
        name, so no edge can point at it.
        """
        try:
            address = parse_address(target)
        except ValueError as error:
            raise ValueError(
                f"edge target must be kind/name@selector: {target!r}"
            ) from error
        kind, name = address.kind, address.name
        base = f"{kind}/{name}"
        try:
            self.get_instance(name, kind=kind)
        except ValueError as error:
            raise GateRefusal(
                f"edge target {base!r} is not a registered instance — "
                "no name → no edge"
            ) from error
        if kind != "layer":
            raise ValueError(
                f"edges reference layer instances in this wave; {base!r} is "
                f"kind {kind!r}"
            )
        selector = address.selector
        if selector is None:
            raise ValueError(
                f"edge target must carry a selector (kind/name@tag or "
                f"kind/name@vN): {target!r}"
            )
        is_version = selector.startswith("v") and selector[1:].isdigit()
        return _EdgeTarget(
            kind=kind,
            name=name,
            base=base,
            selector=selector,
            is_version=is_version,
        )

    def create_edge(
        self, acting: Actor, *, scope: str, target: str, mode: str, reason: str
    ) -> Edge:
        """Reference an upstream registered instance with an explicit mode.

        CREATE-ONLY (P9): an existing edge from this scope to this target
        refuses loudly, whatever its mode — re-choosing the mode or the
        selector is ``repoint_edge``, its own transition record. Only
        registered things participate: an ephemeral resolution has no
        name, so no edge can point at it.
        """
        scope = self.get_scope(scope).id
        if mode not in {"track", "pin"}:
            raise ValueError(f"edge mode must be 'track' or 'pin': {mode!r}")
        parsed = self._parse_edge_target(target)
        if mode == "pin":
            if not parsed.is_version:
                raise ValueError(
                    f"a pin edge references an exact version (@vN): {target!r}"
                )
            selection = self.select_instance(target)
            resolved_selector = selection.version.id
        else:
            if parsed.is_version:
                raise ValueError(
                    f"a track edge references a tag, not a version: {target!r}"
                )
            # The tag must already resolve — a track edge to an unset tag
            # would make every fold refuse later, so refuse loudly now.
            selection = self.select_instance(target)
            resolved_selector = parsed.selector
        # An alias is a second name for ONE instance; the edge records the
        # canonical one, so one target is one edge however it was addressed.
        target_name = selection.instance.name
        held = self.authorize(
            acting,
            act="edges.create",
            subject=parsed.base,
            resource_type="edge",
            scope=scope,
            perform_only=True,
        )
        edge_id = format_address("edge", uuid4().hex)
        created_at = utc_now()
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            # Binding check on the write snapshot; the receipt is checked
            # and discarded — the edges table carries no authorization
            # columns (pre-existing shape, preserved).
            self.authorize(
                acting,
                act="edges.create",
                subject=parsed.base,
                resource_type="edge",
                scope=scope,
                perform_only=True,
                connection=connection,
                held=held,
            )
            existing = connection.execute(
                "SELECT * FROM edges WHERE scope_id=? AND target_kind=? AND "
                "target_name=?",
                (scope, parsed.kind, target_name),
            ).fetchone()
            if existing is not None:
                raise ValueError(
                    f"a {existing['mode']} edge from scope {scope!r} to "
                    f"{f'{parsed.kind}/{target_name}'!r} already exists "
                    f"({existing['id']}); an edge is "
                    "created once — changing its mode or selector is "
                    "edges.repoint"
                )
            connection.execute(
                "INSERT INTO edges (id, scope_id, target_kind, target_name, "
                "mode, selector, created_by, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    edge_id,
                    scope,
                    parsed.kind,
                    target_name,
                    mode,
                    resolved_selector,
                    acting.id,
                    created_at,
                ),
            )
            connection.commit()
        return Edge(
            id=edge_id,
            scope_id=scope,
            target_kind=parsed.kind,
            target_name=target_name,
            mode=mode,
            selector=resolved_selector,
            created_by=acting.id,
            created_at=created_at,
        )

    def repoint_edge(
        self, acting: Actor, *, scope: str, target: str, reason: str
    ) -> Decision:
        """Re-point a scope's existing edge — its OWN transition record (P9).

        The new mode is the selector's shape (@vN pins, @tag tracks). The
        edge row keeps its identity and authorship byte-for-byte — only
        mode and selector move; the returned Decision is the transition
        record carrying the repointing actor, the reason, and the from/to
        modes. Prior authorship is never overwritten in place (user
        story 19).
        """
        scope = self.get_scope(scope).id
        parsed = self._parse_edge_target(target)
        mode = "pin" if parsed.is_version else "track"
        # Either shape must resolve NOW: a pin freezes this exact version;
        # a track edge to an unset tag would make every fold refuse later.
        to_version = self.select_instance(target).version
        resolved_selector = to_version.id if parsed.is_version else parsed.selector
        held = self.authorize(
            acting,
            act="edges.repoint",
            subject=parsed.base,
            resource_type="edge",
            scope=scope,
            perform_only=True,
        )
        decision_id = format_address("decision", uuid4().hex)
        created_at = utc_now()
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            authz = self.authorize(
                acting,
                act="edges.repoint",
                subject=parsed.base,
                resource_type="edge",
                scope=scope,
                perform_only=True,
                connection=connection,
                held=held,
            )
            row = connection.execute(
                "SELECT * FROM edges WHERE scope_id=? AND target_kind=? AND "
                "target_name=?",
                (scope, parsed.kind, parsed.name),
            ).fetchone()
            if row is None:
                raise ValueError(
                    f"no edge from scope {scope!r} to {parsed.base!r} exists to "
                    "repoint; create one with edges.track or edges.pin"
                )
            existing = self._edge(row)
            pending_upgrade = connection.execute(
                "SELECT id FROM decisions WHERE act='edges.upgrade' "
                "AND status='pending' "
                "AND json_extract(proposal, '$.edge')=? "
                "ORDER BY created_at, id LIMIT 1",
                (existing.id,),
            ).fetchone()
            if pending_upgrade is not None:
                raise ValueError(
                    f"edge {existing.id} has pending edges.upgrade Decision "
                    f"{pending_upgrade['id']}; decide it, then repoint"
                )
            if existing.mode == mode and existing.selector == resolved_selector:
                raise ValueError(
                    f"edge {existing.id} already "
                    f"{'pins' if mode == 'pin' else 'tracks'} {target!r}; "
                    "a repoint states a new mode or selector"
                )
            from_manifest = (
                existing.selector
                if existing.mode == "pin"
                else self.tag_position(
                    kind=parsed.kind,
                    name=parsed.name,
                    tag=existing.selector,
                )
            )
            self._insert_decision_row(
                connection,
                decision_id=decision_id,
                act="edges.repoint",
                subject=parsed.base,
                proposal={
                    "edge": existing.id,
                    "kind": parsed.kind,
                    "instance": parsed.name,
                    "scope": scope,
                    "from_mode": existing.mode,
                    "to_mode": mode,
                    "from_selector": existing.selector,
                    "to_selector": resolved_selector,
                },
                status="resolved",
                binding_status="exact",
                scope_id=scope,
                acting=acting,
                authorization=authz,
                reason=reason,
                created_at=created_at,
                from_manifest=from_manifest,
                to_manifest=to_version.id,
                resolution_option="repoint",
                application={
                    "from_manifest": from_manifest,
                    "to_manifest": to_version.id,
                    "applied_by": acting.id,
                },
                resolved_at=created_at,
            )
            # THE repoint transition writer: mode and selector move; the
            # row's identity and authorship (id, created_by, created_at)
            # never do — the transition Decision above carries who and why.
            connection.execute(
                "UPDATE edges SET mode=?, selector=? WHERE id=?",
                (mode, resolved_selector, existing.id),
            )
            connection.commit()
        return self.get_decision(decision_id)

    def seed_layer(
        self, acting: Actor, *, source: str, name: str, scope: str, reason: str
    ) -> Manifest:
        """Create-from: a new layer copies a source version, with provenance
        `seeded-from` and NO edge — upstream never reaches it again."""
        selection = self.select_instance(source)
        if selection.instance.kind != "layer":
            raise ValueError(
                f"layer seeding requires a layer source: {source!r} is "
                f"kind {selection.instance.kind!r}"
            )
        source_version = selection.version
        self.authorize(
            acting,
            act="layers.seed",
            subject=name,
            resource_type="layer",
            scope=self.get_scope(scope).id,
            perform_only=True,
        )
        return self.create_layer(
            acting,
            name=name,
            scope=scope,
            space=str(source_version.state["space"]),
            overrides=self._layer_overrides(source_version),
            reason=reason,
            provenance=[
                ProvenanceEdge(relation="seeded-from", target=source_version.id)
            ],
        )

    @staticmethod
    def _override_diff(before: Json, after: Json) -> Json:
        fields = sorted(set(before) | set(after))
        return {
            field: {"from": before.get(field), "to": after.get(field)}
            for field in fields
            if before.get(field) != after.get(field)
        }

    def _park_pin_upgrades(
        self, acting: Actor, *, instance: Instance, new_version: Manifest
    ) -> None:
        """An upstream release under a pin parks an upgrade suggestion AT THE
        PINNING SCOPE — a decision its owner applies or rejects."""
        with self.borrow() as connection:
            rows = connection.execute(
                "SELECT * FROM edges WHERE mode='pin' AND target_kind=? AND "
                "target_name=? ORDER BY created_at, id",
                (instance.kind, instance.name),
            ).fetchall()
        for row in rows:
            edge = self._edge(row)
            if edge.selector == new_version.id:
                continue
            pinned = self.resolve(edge.selector)
            diff = self._override_diff(
                self._layer_overrides(pinned), self._layer_overrides(new_version)
            )
            decision_id = format_address("decision", uuid4().hex)
            proposal = {
                "kind": instance.kind,
                "instance": instance.name,
                "edge": edge.id,
                "pinning_scope": edge.scope_id,
                "from_version": pinned.id,
                "to_version": new_version.id,
                "diff": diff,
                "options": ["upgrade", "keep"],
            }
            created_at = utc_now()
            with self.borrow() as connection:
                connection.execute("BEGIN IMMEDIATE")
                # System decision: the gate itself parks the suggestion on an
                # upstream release, so there is no authorization receipt —
                # authorization=None keeps both authorization columns NULL.
                self._insert_decision_row(
                    connection,
                    decision_id=decision_id,
                    act="edges.upgrade",
                    subject=f"{instance.kind}/{instance.name}",
                    proposal=proposal,
                    status="pending",
                    binding_status="exact",
                    scope_id=edge.scope_id,
                    acting=acting,
                    authorization=None,
                    reason=f"upstream release {new_version.id} under pin {edge.id}",
                    created_at=created_at,
                    from_manifest=pinned.id,
                    to_manifest=new_version.id,
                    option_targets={"upgrade": new_version.id, "keep": pinned.id},
                )
                connection.commit()

    def impact(self, scope: str) -> ImpactReport:
        """What folds through the layers attached at one scope node."""
        scope = self.get_scope(scope).id
        with self.borrow() as connection:
            layer_rows = connection.execute(
                "SELECT * FROM instances WHERE kind='layer' AND scope_id=? "
                "ORDER BY name",
                (scope,),
            ).fetchall()
            layer_names = [str(row["name"]) for row in layer_rows]
            version_ids: set[str] = set()
            for name in layer_names:
                for row in connection.execute(
                    "SELECT * FROM manifests WHERE role='instance-version' AND subject=?",
                    (name,),
                ).fetchall():
                    manifest = self._manifest(row)
                    if (
                        manifest.state.get("kind") == "layer"
                        and manifest.state.get("instance") == name
                    ):
                        version_ids.add(manifest.id)
            resolutions: list[str] = []
            for row in connection.execute(
                "SELECT * FROM manifests WHERE role='resolution' "
                "ORDER BY created_at, id"
            ).fetchall():
                manifest = self._manifest(row)
                if any(
                    edge.relation == "folded-layer" and edge.target in version_ids
                    for edge in manifest.provenance
                ):
                    resolutions.append(manifest.id)
            affected = set(resolutions)
            instances = [
                f"{row['kind']}/{row['name']}"
                for row in connection.execute(
                    "SELECT * FROM instances ORDER BY kind, name"
                ).fetchall()
                if str(row["birth_manifest"]) in affected
            ]
        return ImpactReport(
            scope=scope,
            layers=[f"layer/{name}" for name in layer_names],
            resolutions=resolutions,
            instances=instances,
            count=len(resolutions),
        )
