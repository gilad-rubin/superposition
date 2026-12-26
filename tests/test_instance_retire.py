"""instances.retire (#19) — a terminal version, the name never reborn.

Retirement is the soft, recorded end of an Instance's active life: one more
Instance Version whose ``status`` is ``retired``, a ``retired_at`` stamp on
the ``(kind, name)`` row that keeps the name taken forever, and nothing
deleted. Default listings drop it, every pin still resolves, and there is no
un-retire (CONTEXT.md "Retire"; append-only, ADR 0003).
"""

from __future__ import annotations

import pytest

import sp
from sp import AuthorizationRefused, Conflict
from sp.records import KindManifest, RecordFilter


def _definition_world(session: sp.Session) -> None:
    session.ensure_kind(KindManifest(kind="definition", family="document-payload"))


def test_retire_ends_the_life_and_the_name_is_never_reborn() -> None:
    with sp.local.sandbox(operator="maya") as world:
        maya = world.login()
        _definition_world(maya)

        born = maya.instances.create(
            scope=sp.ROOT,
            kind="definition",
            name="pricing",
            content={"text": "the first word"},
            reason="birth the definition",
        )
        published = maya.instances.select("definition/pricing").publish(
            content={"text": "the second word"}, reason="advance the definition"
        )
        assert published.version == born.version + 1

        listed = maya.instances.list()
        assert "pricing" in {instance.name for instance in listed}
        assert all(instance.retired_at is None for instance in listed)

        retired = maya.instances.retire(
            "definition/pricing", reason="the runbook was withdrawn"
        )

        # The end of the life is one more Instance Version — the next number,
        # status retired, and the parent it came from.
        assert retired.version == published.version + 1
        assert retired.state["status"] == "retired"
        assert retired.kind == "definition"
        assert retired.instance == "pricing"
        assert retired.reason == "the runbook was withdrawn"
        assert [
            (edge.relation, edge.target) for edge in retired.provenance
        ] == [("parent", published.id), ("birth-version", born.id)]

        # Off default listings, present when asked for — never gone.
        assert "pricing" not in {
            instance.name for instance in maya.instances.list()
        }
        by_name = {
            instance.name: instance
            for instance in maya.instances.list(include_retired=True)
        }
        assert by_name["pricing"].retired_at is not None
        assert by_name["pricing"].current_manifest == retired.id
        assert by_name["pricing"].birth_manifest == born.id

        # select() still hands back the instance and its terminal version.
        selected = maya.instances.select("definition/pricing")
        assert selected.version.state["status"] == "retired"
        assert selected.version.version == published.version + 1
        assert selected.pin == retired.id

        # No further versions: the publish door refuses, typed.
        with pytest.raises(Conflict, match="instance is retired"):
            selected.publish(content={"text": "a third word"}, reason="too late")

        # The name is never reborn — not fresh, and not through ensure.
        with pytest.raises(Conflict):
            maya.instances.create(
                scope=sp.ROOT,
                kind="definition",
                name="pricing",
                content={"text": "a second life"},
                reason="the name may not be reborn",
            )
        with pytest.raises(Conflict):
            maya.instances.ensure(
                scope=sp.ROOT,
                kind="definition",
                name="pricing",
                content={"text": "the first word"},
                reason="nor resurrected by an ensure",
            )

        # Records survive: every pin still resolves and the chain is whole.
        assert maya.resolve(born.id).id == born.id
        assert maya.resolve(published.id).id == published.id
        assert maya.resolve(retired.id).state["status"] == "retired"
        assert maya.instances.select("definition/pricing@v1").pin == born.id
        assert maya.verify_chain().valid

        # Retirement is terminal: no second retirement, and no un-retire verb.
        with pytest.raises(Conflict, match="already retired"):
            maya.instances.retire(
                "definition/pricing", reason="a second retirement"
            )
        assert not hasattr(maya.instances, "unretire")


def test_retired_instances_leave_the_instance_plane_until_asked_for() -> None:
    """The falsifier: the filter field carries it, not a list-verb special case."""
    with sp.local.sandbox(operator="maya") as world:
        maya = world.login()
        _definition_world(maya)
        maya.instances.create(
            scope=sp.ROOT,
            kind="definition",
            name="kept",
            content={"text": "still live"},
            reason="birth the kept definition",
        )
        maya.instances.create(
            scope=sp.ROOT,
            kind="definition",
            name="ended",
            content={"text": "not for long"},
            reason="birth the doomed definition",
        )
        maya.instances.retire("definition/ended", reason="withdrawn")

        default = maya.query(RecordFilter(record="instance"))
        assert "ended" not in {row.subject for row in default.records}
        assert "kept" in {row.subject for row in default.records}

        asked = maya.query(RecordFilter(record="instance", include_retired=True))
        assert {"kept", "ended"} <= {row.subject for row in asked.records}
        assert asked.count == default.count + 1

        # Its manifests never left the manifest plane — retire hides a row,
        # never a record (append-only, ADR 0003).
        versions = maya.query(
            RecordFilter(record="manifest", role="instance-version", subject="ended")
        )
        assert len(versions.records) == 2


def test_an_expert_may_retire_and_an_agent_is_refused() -> None:
    """Retire belongs to the hands that publish content, never to an agent."""
    with sp.local.sandbox(operator="maya") as world:
        maya = world.login()
        _definition_world(maya)
        for name in ("by-expert", "by-agent"):
            maya.instances.create(
                scope=sp.ROOT,
                kind="definition",
                name=name,
                content={"text": name},
                reason="birth the definition",
            )

        dan = maya.actors.add(
            name="dan", kind="human", role="expert", reason="test: the expert"
        )
        noam = maya.actors.add(
            name="noam", kind="agent", role="agent", reason="test: the agent"
        )
        expert = world.login(dan.credential)
        agent = world.login(noam.credential)

        retired = expert.instances.retire(
            "definition/by-expert", reason="the expert ends it"
        )
        assert retired.state["status"] == "retired"
        assert retired.principal == dan.actor.id

        with pytest.raises(AuthorizationRefused, match="instances.retire"):
            agent.instances.retire(
                "definition/by-agent", reason="an agent may not end a life"
            )
        assert "by-agent" in {
            instance.name for instance in maya.instances.list()
        }
