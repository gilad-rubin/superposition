from __future__ import annotations

import sqlite3

import pytest

import sp
from sp import AuthorizationRefused, Conflict, StaleSubject
from sp.records import KindManifest, RecordFilter


def _definitions(session: sp.Session, *, count: int = 8, scope: str = sp.ROOT):
    session.register_kind(KindManifest(kind="definition", family="document-payload"))
    return [
        session.instances.create(
            kind="definition",
            name=f"definition-{index}",
            content={"index": index, "body": f"Definition {index}"},
            reason="record the evaluated Definition",
            scope=scope,
        )
        for index in range(count)
    ]


def _release_count(session: sp.Session) -> int:
    return len(session.query(RecordFilter(record="manifest", role="release")).records)


def test_eight_dynamic_definition_versions_seal_idempotently_and_activate() -> None:
    with sp.local.sandbox(operator="maya") as world:
        operator = world.login()
        versions = _definitions(operator)
        materials = {f"chapter-{index}": version for index, version in enumerate(versions)}
        evidence = {
            "phoenix": {"experiment": "research-agent-eight", "passed": True},
            "judges": ["citation", "coverage"],
        }

        release = operator.releases.seal(
            "research-agent-definition",
            materials,
            evidence,
            "seal the evaluated Definition",
            sp.ROOT,
        )
        retried = operator.releases.seal(
            "research-agent-definition",
            list(
                reversed(
                    [
                        (name, sp.VersionRef(version.kind, version.instance, "v1"))
                        for name, version in materials.items()
                    ]
                )
            ),
            {"judges": ["citation", "coverage"], "phoenix": evidence["phoenix"]},
            "seal the evaluated Definition",
            sp.ROOT,
        )

        assert release.role == "release"
        assert retried.id == release.id
        assert release.principal == operator.me.actor.id
        assert release.state["evidence"] == evidence
        assert release.state["materials"] == {
            name: version.id for name, version in materials.items()
        }
        assert [(item.name, item.location) for item in release.materials] == sorted(
            (name, version.id) for name, version in materials.items()
        )

        changed = operator.releases.seal(
            "research-agent-definition",
            {**materials, "appendix": versions[0]},
            evidence,
            "seal the evaluated Definition",
            sp.ROOT,
        )
        assert changed.id != release.id

        first = operator.propose_live(
            name="research-agent-prod",
            release=release,
            evidence=["evaluation:research-agent-eight"],
            reason="propose the evaluated Definition",
        )
        stale = operator.propose_live(
            name="research-agent-prod",
            release=changed,
            evidence=["evaluation:research-agent-changed"],
            reason="stage a competing complete Definition",
        )
        applied = operator.decide(
            first, option="set-live", reason="human sets the Definition live"
        )
        assert applied.id == release.id
        decision = operator.decision(first.id)
        assert decision.resolved_by == operator.me.actor.id
        assert operator.live("research-agent-prod").release.id == release.id

        with pytest.raises(StaleSubject):
            operator.decide(
                stale,
                option="set-live",
                reason="stale application must not replace production",
            )
        assert operator.live("research-agent-prod").release.id == release.id


def test_release_seal_refuses_invalid_materials_without_a_manifest() -> None:
    with sp.local.sandbox(operator="maya") as world:
        operator = world.login()
        versions = _definitions(operator, count=2)
        kind_manifest_id = next(
            item.id
            for item in operator.query(
                RecordFilter(record="manifest", role="kind-manifest")
            ).records
            if item.subject == "definition"
        )
        spoofed_legacy_pin = "sp://definition/spoofed@v1"
        with sqlite3.connect(world.data_dir / "gate.db") as connection:
            connection.execute(
                "UPDATE manifests SET legacy_id=? WHERE id=?",
                (spoofed_legacy_pin, versions[0].id),
            )
            connection.commit()
        before = _release_count(operator)

        invalid_materials = [
            [],
            [("same", versions[0]), ("same", versions[1])],
            [("missing", "sp://definition/absent@v1")],
            [("non-version", kind_manifest_id)],
            [("mutable", "sp://definition/definition-0")],
            [("legacy-alias", spoofed_legacy_pin)],
        ]
        for materials in invalid_materials:
            with pytest.raises((AuthorizationRefused, Conflict, ValueError)):
                operator.releases.seal(
                    "invalid-release",
                    materials,
                    {"checked": True},
                    "this request must be refused",
                    sp.ROOT,
                )
            assert _release_count(operator) == before

        operator.recall(versions[0].id, reason="this Definition is invalid")
        with pytest.raises(AuthorizationRefused, match="condemned by recall"):
            operator.releases.seal(
                "recalled-release",
                {"recalled": versions[0]},
                {"checked": True},
                "must refuse recalled material",
                sp.ROOT,
            )
        assert _release_count(operator) == before


def test_release_seal_is_human_hand_and_enforces_same_or_ancestor_scope() -> None:
    with sp.local.sandbox(operator="maya") as world:
        operator = world.login()
        workspace = operator.scopes.create(
            parent=sp.ROOT, path="workspace", reason="create workspace Scope"
        )
        station = operator.scopes.create(
            parent=workspace, path="station", reason="create station Scope"
        )
        versions = _definitions(operator, count=1, scope=workspace.id)
        agent_created = operator.actors.add(
            name="research-agent",
            kind="agent",
            role="operator",
            reason="sponsor the Research Agent",
        )
        agent = world.login(agent_created.credential)

        before = _release_count(operator)
        with pytest.raises(AuthorizationRefused, match="human-hand predicate"):
            agent.releases.seal(
                "agent-release",
                {"definition": versions[0]},
                {"checked": True},
                "agent attempts production sealing",
                station,
            )
        assert _release_count(operator) == before

        release = operator.releases.seal(
            "station-release",
            {"definition": versions[0]},
            {"checked": True},
            "workspace material is legal at its station",
            station,
        )
        assert release.scope_id == station.id

        station_version = operator.instances.create(
            kind="definition",
            name="station-definition",
            content={"body": "station only"},
            reason="record station Definition",
            scope=station,
        )
        with pytest.raises(AuthorizationRefused, match="not at release scope"):
            operator.releases.seal(
                "workspace-release",
                {"definition": station_version},
                {"checked": True},
                "a descendant cannot flow upward",
                workspace,
            )
