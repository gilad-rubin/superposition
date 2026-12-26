"""Ensure verbs (ADR 0015): create-or-verify, never a second write door.

Each verb converges the boot ladder — absent creates, present-and-identical
returns the existing record, present-but-different refuses ``sp.Conflict``
without writing anything. Content advancement stays the explicit doors
(``publish``, ``layers.set``, ``decide``); no ensure ever advances.
"""

from __future__ import annotations

import pytest
from hypergraph import Graph
from hypster import HP

import sp
from sp import Conflict
from sp.records import KindManifest, RecordFilter
from tests.test_slice1 import demo_qa_space


def flat_space(hp: HP) -> Graph:
    del hp
    return Graph([], name="ensure-flat")


def _kind_manifest_count(session: sp.Session) -> int:
    return len(
        session.query(RecordFilter(record="manifest", role="kind-manifest")).records
    )


def _instance_version_count(session: sp.Session) -> int:
    return len(
        session.query(RecordFilter(record="manifest", role="instance-version")).records
    )


def test_ensure_kind_registers_verifies_and_refuses_divergence() -> None:
    with sp.local.sandbox(operator="maya") as world:
        session = world.login()
        declaration = KindManifest(kind="definition", family="document-payload")

        born = session.ensure_kind(declaration)
        assert born.kind == "definition"
        after_birth = _kind_manifest_count(session)

        # Identical re-ensure verifies: same declaration back, nothing minted.
        again = session.ensure_kind(
            KindManifest(kind="definition", family="document-payload")
        )
        assert again.model_dump(mode="json") == born.model_dump(mode="json")
        assert _kind_manifest_count(session) == after_birth

        # Present-but-different refuses, typed, and still mints nothing.
        with pytest.raises(Conflict, match="different declaration"):
            session.ensure_kind(
                KindManifest(kind="definition", family="config-backed")
            )
        assert _kind_manifest_count(session) == after_birth
        assert session.kind("definition").family == "document-payload"


def test_ensure_scope_creates_once_and_returns_the_existing_child() -> None:
    with sp.local.sandbox(operator="maya") as world:
        session = world.login()

        child = session.scopes.ensure(
            parent=sp.ROOT, path="projects", reason="converge the boot ladder"
        )
        assert child.parent_id == sp.ROOT
        count = len(session.scopes.list())

        again = session.scopes.ensure(
            parent=sp.ROOT, path="projects", reason="converge the boot ladder"
        )
        assert again.id == child.id
        assert len(session.scopes.list()) == count

        # The same segment under a DIFFERENT parent is a different scope.
        nested = session.scopes.ensure(
            parent=child, path="projects", reason="nest a same-named child"
        )
        assert nested.id != child.id
        assert nested.parent_id == child.id


def test_ensure_instance_creates_verifies_and_refuses_divergence() -> None:
    with sp.local.sandbox(operator="maya") as world:
        session = world.login()
        session.ensure_kind(KindManifest(kind="definition", family="document-payload"))
        content = {"body": "Extract the population column."}

        born = session.instances.ensure(
            kind="definition",
            name="population",
            content=content,
            reason="seed the definition",
            scope=sp.ROOT,
        )
        assert born.version == 1
        after_birth = _instance_version_count(session)

        # Identical re-ensure returns the existing current version.
        again = session.instances.ensure(
            kind="definition",
            name="population",
            content={"body": "Extract the population column."},
            reason="seed the definition",
            scope=sp.ROOT,
        )
        assert again.id == born.id
        assert _instance_version_count(session) == after_birth

        # Present-but-different refuses; the current version never moves —
        # advancing content stays the explicit publish() door.
        with pytest.raises(Conflict, match="publish"):
            session.instances.ensure(
                kind="definition",
                name="population",
                content={"body": "Extract the cohort column."},
                reason="drift the definition",
                scope=sp.ROOT,
            )
        assert _instance_version_count(session) == after_birth
        assert session.instances.select("definition/population").pin == born.id

        # The same name ensured from another scope is divergence, not a match.
        elsewhere = session.scopes.ensure(
            parent=sp.ROOT, path="elsewhere", reason="a sibling scope"
        )
        with pytest.raises(Conflict, match="another scope"):
            session.instances.ensure(
                kind="definition",
                name="population",
                content=content,
                reason="seed the definition",
                scope=elsewhere,
            )


def test_ensure_instance_verifies_after_publication_against_current() -> None:
    with sp.local.sandbox(operator="maya") as world:
        session = world.login()
        session.ensure_kind(KindManifest(kind="definition", family="document-payload"))
        session.instances.ensure(
            kind="definition",
            name="population",
            content={"body": "v1"},
            reason="seed the definition",
            scope=sp.ROOT,
        )
        v2 = session.instances.select("definition/population").publish(
            content={"body": "v2"}, reason="advance through the explicit door"
        )

        # Ensure verifies against CURRENT content: the stale seed refuses
        # instead of silently blessing (or reverting) the advanced version.
        with pytest.raises(Conflict, match="different content"):
            session.instances.ensure(
                kind="definition",
                name="population",
                content={"body": "v1"},
                reason="replay the stale seed",
                scope=sp.ROOT,
            )
        assert session.instances.ensure(
            kind="definition",
            name="population",
            content={"body": "v2"},
            reason="converge on the advanced content",
            scope=sp.ROOT,
        ).id == v2.id


def test_ensure_surfaces_a_non_race_refusal_instead_of_not_found() -> None:
    with sp.local.sandbox(operator="maya") as world:
        session = world.login()

        # The create refuses for a reason that is NOT a lost name race; the
        # ensure must surface that refusal, never a masking NotFound.
        with pytest.raises(Conflict, match="kind is not registered"):
            session.instances.ensure(
                kind="definition",
                name="population",
                content={"body": "orphaned"},
                reason="ensure before the kind exists",
                scope=sp.ROOT,
            )
        with pytest.raises(Conflict, match="runnable is not registered"):
            session.ensure_kind(
                KindManifest(
                    kind="definition",
                    family="document-payload",
                    doors={"reconcile": "unregistered-runnable"},
                )
            )


def test_ensure_runnable_registers_verifies_and_refuses_divergence() -> None:
    with sp.local.sandbox(operator="maya") as world:
        session = world.login()

        born = session.runnables.ensure(
            "ensure-demo", space=demo_qa_space, scope=sp.ROOT
        )
        assert born.runnable.name == "ensure-demo"

        again = session.runnables.ensure(
            "ensure-demo", space=demo_qa_space, scope=sp.ROOT
        )
        assert again.runnable.space_ref == born.runnable.space_ref
        assert len(session.runnables.list()) == 1

        with pytest.raises(Conflict, match="different space"):
            session.runnables.ensure("ensure-demo", space=flat_space, scope=sp.ROOT)
        assert len(session.runnables.list()) == 1


def moved_space(hp: HP) -> Graph:
    """``demo_qa_space`` as a later version of the code keeps it, in this module."""
    return demo_qa_space(hp)


OLD_HOME = f"{demo_qa_space.__module__}:{demo_qa_space.__qualname__}"


def test_a_runnable_registered_at_an_earlier_address_opens_from_its_new_home_by_its_alias() -> None:
    with sp.local.sandbox(operator="maya") as world:
        session = world.login()
        session.runnables.ensure("moved-demo", space=demo_qa_space)

        with pytest.raises(Conflict, match="different space"):
            session.runnables.ensure("moved-demo", space=moved_space, ref="moved-demo", aliases=("elsewhere:space",))
        with pytest.raises(Conflict, match="different space"):
            session.runnable("moved-demo", space=moved_space, ref="moved-demo")

        for opened in (
            session.runnables.ensure("moved-demo", space=moved_space, ref="moved-demo", aliases=(OLD_HOME,)),
            session.runnable("moved-demo", space=moved_space, ref="moved-demo", aliases=(OLD_HOME,)),
        ):
            assert opened.space is moved_space
            assert opened.runnable.space_ref == OLD_HOME
        assert [row.space_ref for row in session.runnables.list()] == [OLD_HOME]


def test_a_logical_name_is_what_a_new_row_records_and_every_home_of_its_space_opens_it() -> None:
    with sp.local.sandbox(operator="maya") as world:
        session = world.login()
        born = session.runnables.ensure("named-demo", space=demo_qa_space, ref="named-demo")
        assert born.runnable.space_ref == "named-demo"
        moved = session.runnables.ensure("named-demo", space=moved_space, ref="named-demo")
        assert moved.space is moved_space
        with pytest.raises(Conflict, match="different space"):
            session.runnables.ensure("named-demo", space=demo_qa_space)

        assert session.runnables["named-demo"].space is moved_space
        with pytest.raises(Conflict, match="logical name.*named-demo"):
            world.login().runnables["named-demo"]
