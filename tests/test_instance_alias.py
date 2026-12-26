"""instances.alias (#20) — a second name, and every exact pin untouched.

An alias is one more way to say the same instance: ``select`` answers with
the canonical record, the version it hands back is the version the real name
hands back, and nothing already written moves — a Pin is a Manifest id and
never went through a name at all. A registered name always wins the lookup,
so an alias can never shadow one, and there is no un-alias.
"""

from __future__ import annotations

import pytest

from projects.handbook_demo import demo_qa_space
import sp
from sp import AuthorizationRefused, Conflict
from sp.records import Manifest, RecordFilter
from sp.store import GateStore

from tests.test_t14_content_coordinate import qa_space, seed_space


def _knowledge_world(session: sp.Session) -> None:
    """The seeded `knowledge-base` kind is state-backed, so birth runs a space."""
    session.runnables.register("demo-qa", space=demo_qa_space, scope=sp.ROOT)


def _born(session: sp.Session, name: str):
    return session.instances.create(
        scope=sp.ROOT,
        kind="knowledge-base",
        name=name,
        using="demo-qa",
        reason=f"birth {name}",
    )


def test_the_alias_answers_with_the_canonical_instance() -> None:
    """`sp://knowledge-base/kb` resolves to the `kb-2` instance, exactly."""
    with sp.local.sandbox(operator="maya") as world:
        maya = world.login()
        _knowledge_world(maya)
        born = _born(maya, "kb-2")

        # A pin taken BEFORE the alias — the falsifier that names never
        # entered it.
        pin_before = maya.instances.select("knowledge-base/kb-2").pin
        assert pin_before == born.id

        named = maya.instances.alias(
            "knowledge-base/kb-2",
            alias="kb",
            reason="the short name the team says",
        )
        assert named.name == "kb-2"
        assert named.aliases == ["kb"]

        by_alias = maya.instances.select("sp://knowledge-base/kb")
        by_name = maya.instances.select("sp://knowledge-base/kb-2")
        assert by_alias.instance.name == "kb-2"
        assert by_alias.version.id == by_name.version.id
        # The address a handle reports is the canonical one, never the alias.
        assert by_alias.address == "sp://knowledge-base/kb-2"
        assert by_alias.instance.aliases == ["kb"]

        # The pin taken before the alias still resolves to the same version.
        assert maya.resolve(pin_before).id == by_alias.version.id

        # A selector rides the alias too — an alias IS a name, and a name is
        # half an address.
        assert maya.instances.select("knowledge-base/kb@v1").pin == born.id

        # The act is recorded: one role="alias" manifest, and the chain holds.
        rows = maya.query(
            RecordFilter(record="manifest", role="alias"), include_records=True
        ).records
        assert len(rows) == 1
        recorded = Manifest.from_wire(rows[0].payload)
        assert recorded.subject == "sp://knowledge-base/kb-2"
        assert recorded.state == {
            "kind": "knowledge-base",
            "name": "kb-2",
            "alias": "kb",
            "reason": "the short name the team says",
        }
        assert maya.verify_chain().valid


def test_a_second_alias_is_one_more_name_and_the_first_still_works() -> None:
    with sp.local.sandbox(operator="maya") as world:
        maya = world.login()
        _knowledge_world(maya)
        born = _born(maya, "kb-2")

        maya.instances.alias("knowledge-base/kb-2", alias="kb", reason="short")
        named = maya.instances.alias(
            "knowledge-base/kb-2", alias="handbook-kb", reason="the spoken name"
        )
        assert named.aliases == ["kb", "handbook-kb"]

        for address in ("kb", "handbook-kb", "kb-2"):
            selected = maya.instances.select(f"knowledge-base/{address}")
            assert selected.instance.name == "kb-2"
            assert selected.pin == born.id

        # The listing still reports one instance under its one real name.
        assert [
            (instance.name, instance.aliases)
            for instance in maya.instances.list()
            if instance.kind == "knowledge-base"
        ] == [("kb-2", ["kb", "handbook-kb"])]


def test_an_alias_never_shadows_a_real_name() -> None:
    with sp.local.sandbox(operator="maya") as world:
        maya = world.login()
        _knowledge_world(maya)
        _born(maya, "kb-2")
        older = _born(maya, "kb")

        with pytest.raises(Conflict, match="never shadows a real name"):
            maya.instances.alias(
                "knowledge-base/kb-2", alias="kb", reason="try to take the name"
            )
        # The registered name still answers for itself.
        assert maya.instances.select("knowledge-base/kb").pin == older.id

        # Nor may one alias be handed to two instances.
        maya.instances.alias(
            "knowledge-base/kb-2", alias="corpus", reason="the short name"
        )
        with pytest.raises(Conflict, match="already names"):
            maya.instances.alias(
                "knowledge-base/kb", alias="corpus", reason="take it over"
            )
        assert (
            maya.instances.select("knowledge-base/corpus").instance.name == "kb-2"
        )

        # An alias obeys the name grammar, and an instance never aliases itself.
        with pytest.raises(Conflict, match="invalid instance alias"):
            maya.instances.alias(
                "knowledge-base/kb-2", alias="two/words", reason="not a name"
            )
        with pytest.raises(Conflict, match="already answers to that name"):
            maya.instances.alias(
                "knowledge-base/kb-2", alias="kb-2", reason="already itself"
            )


def test_the_alias_survives_a_restart_of_the_store(tmp_path) -> None:
    """Falsifier: the second name is on disk, not in one process's memory."""
    data_dir = tmp_path / "aliased"
    with sp.local.sandbox(operator="maya", data_dir=data_dir) as world:
        maya = world.login()
        _knowledge_world(maya)
        born = _born(maya, "kb-2")
        maya.instances.alias(
            "knowledge-base/kb-2", alias="kb", reason="the short name"
        )
        before = maya.instances.select("sp://knowledge-base/kb").version.id

    with GateStore(data_dir) as first:
        assert first.select_instance("sp://knowledge-base/kb").version.id == born.id

    with GateStore(data_dir) as second:
        after = second.select_instance("sp://knowledge-base/kb")
        assert after.instance.name == "kb-2"
        assert after.instance.aliases == ["kb"]
        assert after.version.id == before


def test_a_configure_through_the_alias_records_the_canonical_version() -> None:
    """The content coordinate freezes to the instance-version, not the name."""
    with sp.local.sandbox(operator="maya") as world:
        maya = world.login()
        maya.runnables.register("content-source", space=seed_space, scope=sp.ROOT)
        qa = maya.runnables.register("content-qa", space=qa_space, scope=sp.ROOT)
        kb = maya.layers.create(
            name="kb-2",
            scope=sp.ROOT,
            space="content-source",
            overrides={"generation": 1},
            reason="the content the profile is born against",
        )
        maya.instances.alias("layer/kb-2", alias="kb", reason="the short name")

        by_name = qa.configure(uses={"kb": maya.instances.select("layer/kb-2")})
        by_alias = qa.configure(uses={"kb": maya.instances.select("layer/kb")})
        assert by_alias.resolution.uses == {"kb": kb.id}
        assert by_alias.resolution.id == by_name.resolution.id


def test_an_edge_through_the_alias_stores_the_canonical_name() -> None:
    with sp.local.sandbox(operator="maya") as world:
        maya = world.login()
        maya.runnables.register("demo-qa", space=demo_qa_space, scope=sp.ROOT)
        maya.layers.create(
            name="base-config",
            scope=sp.ROOT,
            space="demo-qa",
            overrides={"top_k": 3},
            reason="the layer the edge points at",
        )
        maya.instances.alias(
            "layer/base-config", alias="base", reason="the short name"
        )
        team = maya.scopes.create(parent=sp.ROOT, path="team", reason="a child scope")

        edge = maya.edges.pin(
            scope=team.id, target="layer/base@v1", reason="pin through the alias"
        )
        assert edge.target_name == "base-config"

        # One target is one edge, however it was addressed.
        with pytest.raises(Conflict, match="already exists"):
            maya.edges.pin(
                scope=team.id,
                target="layer/base-config@v1",
                reason="the very same target",
            )


def test_only_the_hands_that_publish_may_name() -> None:
    with sp.local.sandbox(operator="maya") as world:
        maya = world.login()
        _knowledge_world(maya)
        _born(maya, "by-expert")
        _born(maya, "by-agent")

        dan = maya.actors.add(
            name="dan", kind="human", role="expert", reason="test: the expert"
        )
        noam = maya.actors.add(
            name="noam", kind="agent", role="agent", reason="test: the agent"
        )
        expert = world.login(dan.credential)
        agent = world.login(noam.credential)

        named = expert.instances.alias(
            "knowledge-base/by-expert",
            alias="expert-kb",
            reason="the expert names it",
        )
        assert named.aliases == ["expert-kb"]

        with pytest.raises(AuthorizationRefused, match="instances.alias"):
            agent.instances.alias(
                "knowledge-base/by-agent",
                alias="agent-kb",
                reason="an agent may not name",
            )
        assert maya.instances.select("knowledge-base/by-agent").instance.aliases == []
