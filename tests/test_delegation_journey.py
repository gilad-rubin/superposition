"""W17 — the delegation journey, narrated as beats over one world (ADR 0003).

Slice C's falsifiers in ``test_authority_grants`` prove the mechanics in
isolation; this journey tells the story end to end: avery mints fable with a
strict subset, fable performs an act dan cannot, noam stays propose-only, a
superset mint refuses, a human-hand act refuses fable, and revoking avery
cascades — every beat asserting the lineage stamps on the records it creates.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from projects.handbook_demo import demo_qa_space
import sp
from sp import (
    ApprovalRequired,
    AuthenticationError,
    AuthorizationRefused,
    Manifest,
    init_gate,
)
from sp.records import Decision, Grant
from sp.store import GateStore
from sp.local import InProcessGateServer, raw_api_key

ROOT = "sp://scope/root"


def test_w17_delegation_journey(
    tmp_path: Path, gate_server: InProcessGateServer
) -> None:
    data_dir = tmp_path / "delegation"
    bootstrap = init_gate(data_dir, operator="maya")
    server = gate_server.mount(data_dir)
    world = sp.connect(server.url)
    try:
        maya = world.login(bootstrap.credential)
        maya_id = maya.me.actor.id
        maya.runnables.register("demo-qa", space=demo_qa_space, scope=sp.ROOT)

        # Beat: the cast. Maya seeds an expert (dan) and an agent (noam), then
        # mints a human delegate avery with a strict subset of her authority.
        dan_reg = maya.actors.add(reason="delegation journey", name="dan", kind="human", role="expert")
        noam_reg = maya.actors.add(reason="delegation journey", name="noam", kind="agent", role="agent")
        dan = world.login(dan_reg.credential)
        noam = world.login(noam_reg.credential)
        avery_reg = maya.actors.add(reason="delegation journey",
            name="avery",
            kind="human",
            grants=[
                Grant(act="actors.mint", scope_id=ROOT, effect="perform"),
                Grant(act="runnables.register", scope_id=ROOT, effect="perform"),
                Grant(act="resolutions.mint", scope_id=ROOT, effect="perform"),
                Grant(act="deployments.set-live", scope_id=ROOT, effect="perform"),
            ],
        )
        avery = world.login(avery_reg.credential)

        # Beat 1 — avery mints fable with a subset; a superset mint refuses.
        fable_grants = [
            Grant(act="runnables.register", scope_id=ROOT, effect="perform"),
            Grant(act="resolutions.mint", scope_id=ROOT, effect="perform"),
            Grant(act="deployments.set-live", scope_id=ROOT, effect="perform"),
        ]
        fable_reg = avery.actors.add(reason="delegation journey", name="fable", kind="agent", grants=fable_grants)
        fable = world.login(fable_reg.credential)
        # fable's effective permissions are the two acts it can actually perform.
        # deployments.set-live was minted and stored, but an agent can never
        # perform a human-hand act, so it is honestly absent from the read —
        # yet it still reaches (and is refused by) the predicate in beat 4.
        assert {grant.act for grant in maya.permissions(fable_reg.actor.id)} == {
            "runnables.register",
            "resolutions.mint",
        }
        # avery cannot pass on what they never held.
        with pytest.raises(AuthorizationRefused, match="excess.*manifests.recall"):
            avery.actors.add(reason="delegation journey",
                name="over-wide",
                kind="agent",
                grants=[Grant(act="manifests.recall", scope_id=ROOT, effect="perform")],
            )

        # Beat 2 — fable performs an act dan cannot, stamping its lineage.
        with pytest.raises(AuthorizationRefused, match="runnables.register.*missing"):
            dan.runnables.register("dan-runnable", space=demo_qa_space, scope=sp.ROOT)
        fable_runnable = fable.runnables.register(
            "fable-runnable", space=demo_qa_space, scope=sp.ROOT
        ).runnable
        assert fable_runnable.registered_by == fable_reg.actor.id
        assert fable_runnable.under == [avery_reg.actor.id, maya_id]
        # The resolution fable mints carries the same denormalized chain.
        fable_resolution = fable.runnable(
            "fable-runnable", space=demo_qa_space
        ).configure().resolution
        assert fable_resolution.principal == fable_reg.actor.id
        assert fable_resolution.under == [avery_reg.actor.id, maya_id]

        # Beat 3 — noam stays propose-only: a create parks, never applies.
        with pytest.raises(ApprovalRequired) as park_envelope:
            noam.instances.create(scope=sp.ROOT,
                kind="knowledge-base",
                name="noam-kb",
                using="demo-qa",
                reason="agent proposes a knowledge base",
            )
        parked = maya.decision(park_envelope.value.decision.id)
        assert isinstance(parked, Decision)
        assert parked.status == "pending"
        assert parked.proposed_by == noam_reg.actor.id
        assert parked.proposed_by_kind == "agent"
        assert parked.proposed_under == [maya_id]

        # Beat 4 — a human-hand act refuses fable although fable holds the grant.
        # The release and its set-live decision are staged through the store
        # seam (a public seal is disproportionate machinery for this journey,
        # matching slice C's W9); the refusal itself runs through the public API.
        store = GateStore(data_dir)
        maya_actor = store.actor_for_token(raw_api_key(maya))
        assert maya_actor is not None
        release = store.mint_manifest(
            subject="delegation-release",
            role="release",
            state={},
            materials=[],
            provenance=[],
            principal=maya_actor.id,
            authorization_decision=None,
            policy_version=None,
        )
        set_live = store.propose_deployment_transition(
            maya_actor,
            subject="delegation-deployment",
            to_manifest=release.id,
            evidence=["journey-evidence"],
            reason="stage a human-hand transition",
        )
        with pytest.raises(AuthorizationRefused, match="human-hand predicate") as refusal:
            fable.decide(
                set_live.id, option="set-live", reason="an agent must be refused"
            )
        assert "missing grant" not in str(refusal.value)

        # Beat 5 — revoking avery cascades to fable; fable's records survive.
        maya.revoke_actor(avery_reg.actor.id, reason="avery left the team")
        with pytest.raises(AuthenticationError, match="revoked ancestor"):
            world.login(fable_reg.credential).runnables.list()
        # The manifest fable minted before revocation is still readable and
        # still attributed to the full chain.
        preserved = maya.resolve(fable_resolution.id)
        assert preserved.principal == fable_reg.actor.id
        assert preserved.under == [avery_reg.actor.id, maya_id]
        assert isinstance(preserved, Manifest)
        assert any(
            item.name == "fable-runnable" and item.registered_by == fable_reg.actor.id
            for item in maya.runnables.list()
        )
    finally:
        world.close()
        server.terminate()
        server.wait(timeout=10)
