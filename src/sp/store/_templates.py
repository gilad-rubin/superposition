"""The templates seam: capture a scope as a template, instantiate it."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from sp.address import format_address
from sp.authz import (
    AuthorizationResponse,
)
from sp.records import (
    Actor,
    Json,
    Manifest,
    ProvenanceEdge,
    Scope,
    utc_now,
)

from sp.store._base import (
    GateRefusal,
)


@dataclass(frozen=True)
class _EdgePlan:
    """One planned edge write: validated target, mode, resolved selector.

    ``selector=None`` marks an in-subtree pin whose clone v1 manifest
    cannot exist until the write phase mints it.
    """

    path: str
    target_kind: str
    target_name: str
    mode: str
    selector: str | None


@dataclass(frozen=True)
class _InstantiationPlan:
    """Everything the instantiation write phase needs, refusals already fired.

    Producing this object is the plan phase's whole contract: nothing that
    builds it can reach a write, so holding one means every deterministic
    refusal has already had its chance to fire.
    """

    template: Manifest
    parent_scope: Scope
    path: str
    reason: str
    layer_name_map: dict[str, str]
    instance_name_map: dict[str, str]
    planned_names: list[tuple[str, str]]
    edge_plans: list[_EdgePlan]


@dataclass(frozen=True)
class _InstantiationReceipts:
    """Constituent authorization receipts, keyed the way the writes look them up."""

    scope_authz: dict[str, AuthorizationResponse]
    layer_authz: dict[str, AuthorizationResponse]
    instance_authz: dict[str, AuthorizationResponse]


class _Templates:
    """templates seam methods of GateStore (composed in sp.store._core)."""

    # --- Templates: materialize structure, kinds, edges, seeded values ---

    def template_scope(self, acting: Actor, *, scope: str, reason: str) -> Manifest:
        """Materialize a scope subtree as a template.

        Captured: structure (child scopes), the kind set (instance kinds and
        names), edges with their modes, and seeded override values. NEVER
        content, documents, history, or actors.
        """
        root = self.get_scope(scope)
        held = self.authorize(
            acting,
            act="scopes.template",
            subject=root.id,
            resource_type="scope",
            scope=root.id,
            perform_only=True,
        )
        with self.borrow() as connection:
            root_segment = str(
                connection.execute(
                    "SELECT segment FROM scopes WHERE id=?", (root.id,)
                ).fetchone()["segment"]
            )
            children_of: dict[str, list[sqlite3.Row]] = {}
            for row in connection.execute(
                "SELECT * FROM scopes ORDER BY segment"
            ).fetchall():
                if row["parent_id"] is not None:
                    children_of.setdefault(str(row["parent_id"]), []).append(row)
            scopes: list[Json] = []
            paths = {root.id: ""}
            frontier = [root.id]
            while frontier:
                node = frontier.pop(0)
                for child in children_of.get(node, []):
                    child_id = str(child["id"])
                    prefix = f"{paths[node]}/" if paths[node] else ""
                    paths[child_id] = f"{prefix}{child['segment']}"
                    scopes.append({"path": paths[child_id]})
                    frontier.append(child_id)
            instances: list[Json] = []
            layers: list[Json] = []
            for node, rel_path in paths.items():
                for row in connection.execute(
                    "SELECT * FROM instances WHERE scope_id=? ORDER BY kind, name",
                    (node,),
                ).fetchall():
                    instance = self._instance(row)
                    if instance.kind == "layer":
                        current = self.resolve(instance.current_manifest)
                        layers.append(
                            {
                                "name": instance.name,
                                "path": rel_path,
                                "space": current.state["space"],
                                "overrides": self._layer_overrides(current),
                                "source_version": current.id,
                            }
                        )
                    else:
                        instances.append(
                            {
                                "kind": instance.kind,
                                "name": instance.name,
                                "path": rel_path,
                            }
                        )
            edges: list[Json] = []
            for node, rel_path in paths.items():
                for row in connection.execute(
                    "SELECT * FROM edges WHERE scope_id=? ORDER BY created_at, id",
                    (node,),
                ).fetchall():
                    edge = self._edge(row)
                    edges.append(
                        {
                            "path": rel_path,
                            "target_kind": edge.target_kind,
                            "target_name": edge.target_name,
                            "mode": edge.mode,
                            "selector": edge.selector,
                        }
                    )
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            authz = self.authorize(
                acting,
                act="scopes.template",
                subject=root.id,
                resource_type="scope",
                scope=root.id,
                perform_only=True,
                connection=connection,
                held=held,
            )
            manifest = self._store_manifest(
                connection,
                subject=root.id,
                role="scope-template",
                state={
                    "scope": root.id,
                    "segment": root_segment,
                    "scopes": scopes,
                    "instances": instances,
                    "layers": layers,
                    "edges": edges,
                    "reason": reason,
                },
                materials=[],
                provenance=[
                    ProvenanceEdge(relation="seeded-from", target=root.id)
                ],
                principal=acting.id,
                scope_id=root.id,
                authorization_decision=authz.context.get(
                    "authorization_decision_id"
                ),
                policy_version=authz.context.get("policy_version"),
                created_at=utc_now(),
                legacy_id=None,
            )
            connection.commit()
        return manifest

    def instantiate_template(
        self, acting: Actor, *, template: str, parent: str, path: str, reason: str
    ) -> Scope:
        """Instantiate a template as a new variant scope, in one verb.

        Structure, kind set, edges (with modes), and seeded override values
        are created fresh; instances birth EMPTY (a knowledge base is born
        empty-but-queryable through its own door), and everything carries
        `seeded-from` provenance.

        Two structural phases. The PLAN computes every deterministic
        refusal and can reach no write; the WRITE phase re-checks
        authorization and the uniqueness preconditions inside ONE
        transaction and lands every write there — a refused or failed
        instantiation leaves no partial variant behind. Constituent
        authorizations are evaluated at the deepest PRE-EXISTING ancestor
        (the parent): no grant or policy can exist at a scope that does
        not exist yet, so the outcome is identical to evaluating at each
        new node, and each created record still carries its own
        authorization receipt.
        """
        plan = self._plan_instantiation(
            acting, template=template, parent=parent, path=path, reason=reason
        )
        return self._write_instantiation(acting, plan)

    def _plan_instantiation(
        self, acting: Actor, *, template: str, parent: str, path: str, reason: str
    ) -> _InstantiationPlan:
        """Compute an instantiation: every deterministic refusal, zero writes.

        Nothing this method calls can reach an INSERT or UPDATE — the
        write phase is a separate method entered only with a finished plan
        in hand, so "every refusal before the first write" is structural
        rather than a maintained discipline. Refusal order is the
        pre-split body's, unchanged: template role, parent scope, segment,
        instantiate authorization, rename collisions, DB collisions, edge
        validations, constituent authorizations.
        """
        manifest = self.resolve(template)
        if manifest.role != "scope-template":
            raise ValueError(f"manifest is not a scope template: {template!r}")
        parent_scope = self.get_scope(parent)
        self._validate_segment(path)
        self.authorize(
            acting,
            act="scopes.instantiate",
            subject=path,
            resource_type="scope",
            scope=parent_scope.id,
            perform_only=True,
        )
        state = manifest.state
        source_segment = str(state["segment"])

        def rename(name: str) -> str:
            if source_segment != "/" and source_segment in name:
                return name.replace(source_segment, path)
            return f"{path}-{name}"

        layer_name_map = {
            str(entry["name"]): rename(str(entry["name"]))
            for entry in state["layers"]
        }
        instance_name_map = {
            str(entry["name"]): rename(str(entry["name"]))
            for entry in state["instances"]
        }
        planned_names = [
            *(("layer", new) for new in layer_name_map.values()),
            *(
                (str(entry["kind"]), instance_name_map[str(entry["name"])])
                for entry in state["instances"]
            ),
        ]
        seen_names: set[tuple[str, str]] = set()
        for kind, name in planned_names:
            # Rename outputs may not collide with each other either — two
            # template entries mapping onto one name refuse by that name.
            if (kind, name) in seen_names:
                raise ValueError(
                    f"template rename maps two entries to the same name: "
                    f"{kind}/{name}"
                )
            seen_names.add((kind, name))
        with self.borrow() as connection:
            self._refuse_instantiation_collisions(
                connection,
                parent_scope=parent_scope,
                path=path,
                planned_names=planned_names,
            )
        edge_plans: list[_EdgePlan] = []
        for entry in state["edges"]:
            target_kind = str(entry["target_kind"])
            target_name = str(entry["target_name"])
            mode = str(entry["mode"])
            selector = str(entry["selector"])
            if target_kind == "layer" and target_name in layer_name_map:
                # The reference stays inside the subtree: repoint it at the
                # cloned layer instead of silently coupling to the source.
                if mode == "track":
                    raise ValueError(
                        "template carries a track edge to an in-subtree tag; "
                        f"move a tag on the cloned layer "
                        f"{layer_name_map[target_name]!r} and recreate the "
                        "edge instead"
                    )
                # The clone's v1 does not exist yet; resolved in-transaction.
                edge_plans.append(
                    _EdgePlan(
                        path=str(entry["path"]),
                        target_kind="layer",
                        target_name=layer_name_map[target_name],
                        mode="pin",
                        selector=None,
                    )
                )
                continue
            # Out-of-subtree references dereference committed records —
            # mirror create_edge's validations without writing anything.
            target_instance = self.get_instance(target_name, kind=target_kind)
            if mode == "pin":
                pinned = self.resolve(selector)
                self._validate_instance_version(target_instance, pinned)
                resolved_selector = pinned.id
            else:
                if (
                    self.tag_position(
                        kind=target_kind, name=target_name, tag=selector
                    )
                    is None
                ):
                    raise GateRefusal(
                        f"track edge references unset tag "
                        f"{target_kind}/{target_name}@{selector}"
                    )
                resolved_selector = selector
            edge_plans.append(
                _EdgePlan(
                    path=str(entry["path"]),
                    target_kind=target_kind,
                    target_name=target_name,
                    mode=mode,
                    selector=resolved_selector,
                )
            )
        plan = _InstantiationPlan(
            template=manifest,
            parent_scope=parent_scope,
            path=path,
            reason=reason,
            layer_name_map=layer_name_map,
            instance_name_map=instance_name_map,
            planned_names=planned_names,
            edge_plans=edge_plans,
        )
        # Constituent authorization: every refusal fires here, pre-write;
        # the write phase re-evaluates the same set inside the transaction
        # and stores THOSE receipts.
        self._instantiation_receipts(acting, plan)
        return plan

    def _refuse_instantiation_collisions(
        self,
        connection: sqlite3.Connection,
        *,
        parent_scope: Scope,
        path: str,
        planned_names: list[tuple[str, str]],
    ) -> None:
        """Refuse the DB uniqueness preconditions an instantiation must clear.

        Runs twice by design: in the plan phase (every refusal before any
        write) and again on the write connection under BEGIN IMMEDIATE —
        the same snapshot the commit applies to, so a collision arranged
        after planning refuses before the first INSERT.
        """
        if (
            connection.execute(
                "SELECT 1 FROM scopes WHERE parent_id=? AND segment=?",
                (parent_scope.id, path),
            ).fetchone()
            is not None
        ):
            raise ValueError(
                f"scope segment already exists under "
                f"{parent_scope.display_path!r}: {path!r}"
            )
        for kind, name in planned_names:
            if (
                connection.execute(
                    "SELECT 1 FROM instances WHERE kind=? AND name=?",
                    (kind, name),
                ).fetchone()
                is not None
            ):
                raise ValueError(
                    f"instance is already registered: {kind}/{name}"
                )

    def _instantiation_receipts(
        self,
        acting: Actor,
        plan: _InstantiationPlan,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> _InstantiationReceipts:
        """Authorize every constituent record at the parent anchor.

        Evaluated once in the plan phase — every refusal fires before any
        write — and again on the write path inside the transaction WITH the
        write ``connection``, so the receipts the records carry were read
        from the exact snapshot the commit applies to. Receipt ids are
        content hashes: an unchanged world yields byte-identical receipts
        on both evaluations.
        """
        state = plan.template.state
        parent = plan.parent_scope.id
        root_authz = self.authorize(
            acting,
            act="scopes.create",
            subject=plan.path,
            resource_type="scope",
            scope=parent,
            perform_only=True,
            connection=connection,
        )
        scope_authz = {"": root_authz}
        for entry in state["scopes"]:
            rel = str(entry["path"])
            scope_authz[rel] = self.authorize(
                acting,
                act="scopes.create",
                subject=rel.rpartition("/")[2],
                resource_type="scope",
                scope=parent,
                perform_only=True,
                connection=connection,
            )
        layer_authz = {
            str(entry["name"]): self.authorize(
                acting,
                act="layers.create",
                subject=plan.layer_name_map[str(entry["name"])],
                resource_type="layer",
                scope=parent,
                perform_only=True,
                connection=connection,
            )
            for entry in state["layers"]
        }
        instance_authz = {
            str(entry["name"]): self.authorize(
                acting,
                act="instances.create",
                subject=plan.instance_name_map[str(entry["name"])],
                resource_type="instance",
                scope=parent,
                perform_only=True,
                connection=connection,
            )
            for entry in state["instances"]
        }
        for edge_plan in plan.edge_plans:
            # Checked, never stored — the edges table carries no
            # authorization columns (pre-existing shape, preserved).
            self.authorize(
                acting,
                act="edges.create",
                subject=f"{edge_plan.target_kind}/{edge_plan.target_name}",
                resource_type="edge",
                scope=parent,
                perform_only=True,
                connection=connection,
            )
        return _InstantiationReceipts(
            scope_authz=scope_authz,
            layer_authz=layer_authz,
            instance_authz=instance_authz,
        )

    def _write_instantiation(
        self, acting: Actor, plan: _InstantiationPlan
    ) -> Scope:
        """Materialize a planned instantiation — one transaction, re-checked.

        Authorization and the uniqueness preconditions are re-checked
        under BEGIN IMMEDIATE before the first INSERT: the check and the
        commit read one snapshot, so a revocation or collision landing
        after the plan phase refuses here and the rollback leaves nothing
        behind (the T09 atomic-boundary shape).
        """
        state = plan.template.state
        reason = plan.reason
        # -- writes: one transaction; a failure rolls everything back --
        created_files: set[Path] = set()
        try:
            with self.borrow() as connection:
                connection.execute("BEGIN IMMEDIATE")
                self.authorize(
                    acting,
                    act="scopes.instantiate",
                    subject=plan.path,
                    resource_type="scope",
                    scope=plan.parent_scope.id,
                    perform_only=True,
                    connection=connection,
                )
                self._refuse_instantiation_collisions(
                    connection,
                    parent_scope=plan.parent_scope,
                    path=plan.path,
                    planned_names=plan.planned_names,
                )
                receipts = self._instantiation_receipts(
                    acting, plan, connection=connection
                )
                scope_by_path: dict[str, str] = {}

                def insert_scope(
                    rel: str,
                    parent_id: str,
                    segment: str,
                    provenance: list[ProvenanceEdge],
                ) -> str:
                    scope_id = format_address("scope", uuid4().hex)
                    try:
                        connection.execute(
                            "INSERT INTO scopes (id, segment, parent_id) "
                            "VALUES (?, ?, ?)",
                            (scope_id, segment, parent_id),
                        )
                    except sqlite3.IntegrityError as error:
                        raise ValueError(
                            f"scope segment already exists: {segment!r}"
                        ) from error
                    authz = receipts.scope_authz[rel]
                    self._store_manifest(
                        connection,
                        subject=scope_id,
                        role="scope",
                        state={
                            "scope": scope_id,
                            "segment": segment,
                            "parent": parent_id,
                            "display_path": self._display_path(
                                connection, scope_id
                            ),
                            "reason": reason,
                        },
                        materials=[],
                        provenance=provenance,
                        principal=acting.id,
                        scope_id=scope_id,
                        authorization_decision=authz.context.get(
                            "authorization_decision_id"
                        ),
                        policy_version=authz.context.get("policy_version"),
                        created_at=utc_now(),
                        legacy_id=None,
                    )
                    return scope_id

                scope_by_path[""] = insert_scope(
                    "",
                    plan.parent_scope.id,
                    plan.path,
                    [
                        ProvenanceEdge(
                            relation="seeded-from", target=plan.template.id
                        )
                    ],
                )
                for entry in state["scopes"]:
                    rel = str(entry["path"])
                    parent_path, _, segment = rel.rpartition("/")
                    scope_by_path[rel] = insert_scope(
                        rel, scope_by_path[parent_path], segment, []
                    )
                clone_layer_v1: dict[str, str] = {}
                for entry in state["layers"]:
                    new_name = plan.layer_name_map[str(entry["name"])]
                    node = scope_by_path[str(entry["path"])]
                    space = str(entry["space"])
                    content_ref = self._write_instance_content(
                        {"space": space, "overrides": dict(entry["overrides"])},
                        created_files=created_files,
                    )
                    authz = receipts.layer_authz[str(entry["name"])]
                    created_at = utc_now()
                    version = self._mint_instance_version(
                        acting,
                        instance=new_name,
                        kind="layer",
                        version=1,
                        reason=reason,
                        authorized_by=None,
                        content_ref=content_ref,
                        scope_id=node,
                        authorization=authz,
                        provenance=[
                            ProvenanceEdge(
                                relation="seeded-from",
                                target=str(entry["source_version"]),
                            )
                        ],
                        extra_state={"space": space},
                        connection=connection,
                        created_at=created_at,
                    )
                    self._register_instance(
                        connection,
                        name=new_name,
                        kind="layer",
                        birth_manifest=version.id,
                        current_manifest=version.id,
                        scope_id=node,
                        created_at=created_at,
                    )
                    clone_layer_v1[new_name] = version.id
                for entry in state["instances"]:
                    new_name = plan.instance_name_map[str(entry["name"])]
                    node = scope_by_path[str(entry["path"])]
                    kind = str(entry["kind"])
                    content_ref = self._write_instance_content(
                        {"instance": new_name, "kind": kind, "items": []},
                        created_files=created_files,
                    )
                    authz = receipts.instance_authz[str(entry["name"])]
                    created_at = utc_now()
                    version = self._mint_instance_version(
                        acting,
                        instance=new_name,
                        kind=kind,
                        version=1,
                        reason=reason,
                        authorized_by=None,
                        content_ref=content_ref,
                        scope_id=node,
                        authorization=authz,
                        provenance=[
                            ProvenanceEdge(
                                relation="seeded-from", target=plan.template.id
                            )
                        ],
                        connection=connection,
                        created_at=created_at,
                    )
                    self._register_instance(
                        connection,
                        name=new_name,
                        kind=kind,
                        birth_manifest=version.id,
                        current_manifest=version.id,
                        scope_id=node,
                        created_at=created_at,
                    )
                for edge_plan in plan.edge_plans:
                    selector = edge_plan.selector
                    if selector is None:
                        selector = clone_layer_v1[edge_plan.target_name]
                    connection.execute(
                        "INSERT INTO edges (id, scope_id, target_kind, "
                        "target_name, mode, selector, created_by, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            format_address("edge", uuid4().hex),
                            scope_by_path[edge_plan.path],
                            edge_plan.target_kind,
                            edge_plan.target_name,
                            edge_plan.mode,
                            selector,
                            acting.id,
                            utc_now(),
                        ),
                    )
                connection.commit()
        except BaseException:
            for blob in created_files:
                blob.unlink(missing_ok=True)
            raise
        return self.get_scope(scope_by_path[""])
