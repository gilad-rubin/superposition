"""One authority: `gate.db` is the only place authority lives.

Two ``GateStore`` objects opened on the same ``gate.db`` are two views of one
Gate — a notebook beside a serving process, two workers in the same host. A
revocation, a new grant, or a new actor committed through one of them is
honoured by the other on its very next call, because no store and no PDP
keeps actors, tokens, grants, or policies in process memory.

FALSIFIER — every assertion below is red if the per-instance caches come
back (`_actors_by_id`/`_actors_by_token_hash` on the store,
`_grants`/`_policies` on ``LocalPolicyDecisionPoint``), i.e. on main @
f4c7507:

- (1) ``b`` booted its actor cache before the revocation, so
  ``b.actor_for_token`` returns the stale un-revoked actor and the write
  through ``b`` COMMITS a scope for a revoked operator.
- (2) ``b``'s PDP seeded every actor's grants at construction, so the grant
  ``a`` just committed is invisible and ``b.authorize`` refuses.
- (3) the sponsor is missing from ``b``'s boot cache, so the credential walk
  refuses a perfectly valid minted agent with "missing ancestor".
"""

from __future__ import annotations

from pathlib import Path

import pytest

from sp import GateRefusal, init_gate
from sp.records import Actor, Grant
from sp.store import GateStore

ROOT = "sp://scope/root"


def _write_through(store: GateStore, key: str, *, path: str) -> None:
    """One gated write the way a host performs it: authenticate the raw
    credential on THIS store, then act with the actor it names."""
    actor = store.actor_for_token(key)
    assert actor is not None
    store.create_scope(actor, parent=ROOT, path=path, reason="two-store probe")


@pytest.fixture()
def two_stores(tmp_path: Path) -> tuple[GateStore, GateStore, Actor]:
    """Two stores on one initialized gate, plus the root operator on ``a``."""
    bootstrap = init_gate(tmp_path, operator="maya")
    a = GateStore(tmp_path)
    operator = a.actor_for_id(bootstrap.actor.id)
    assert operator is not None
    return a, GateStore(tmp_path), operator


def test_a_revocation_through_one_store_shuts_the_other_store_door(
    two_stores: tuple[GateStore, GateStore, Actor],
) -> None:
    a, b, operator = two_stores
    dan = a.register_actor(
        operator, name="dan", kind="human", role="operator", reason="two-store witness"
    )
    dan_key = dan.key
    # Both stores agree while dan is live: b authenticates and writes for him.
    _write_through(b, dan_key, path="dan-was-here")

    a.revoke_actor(operator, actor_id=dan.actor.id, reason="revoked on store a")

    with pytest.raises(GateRefusal) as refused:
        b.actor_for_token(dan_key)
    assert refused.value.context["code"] == "authentication"
    assert "is revoked" in refused.value.context["reason"]

    with pytest.raises(GateRefusal) as refused_write:
        _write_through(b, dan_key, path="ghost-north")
    assert refused_write.value.context["code"] == "authentication"
    assert all(
        scope.display_path != "ghost-north" for scope in b.list_scopes()
    ), "the revoked operator wrote a scope through the other store"


def test_a_grant_through_one_store_is_authority_on_the_other(
    two_stores: tuple[GateStore, GateStore, Actor],
) -> None:
    a, b, operator = two_stores
    noa = a.register_actor(
        operator, name="noa", kind="agent", role="agent", reason="two-store witness"
    )
    # The agent bundle carries no scopes.create, and b has already met noa.
    noa_on_b = b.actor_for_id(noa.actor.id)
    assert noa_on_b is not None
    with pytest.raises(GateRefusal, match="scopes.create"):
        b.authorize(noa_on_b, act="scopes.create")

    grant = Grant(act="scopes.create", scope_id=ROOT, effect="perform")
    a.grant(
        operator, actor_id=noa.actor.id, grants=[grant], reason="granted on store a"
    )

    assert b.authorize(noa_on_b, act=grant.act).decision is True
    assert grant in b.permissions(noa.actor.id)


def test_an_actor_born_on_one_store_authenticates_on_the_other(
    two_stores: tuple[GateStore, GateStore, Actor],
) -> None:
    a, b, operator = two_stores
    # Born entirely after b opened — actor, credential, AND the Sponsor the
    # credential walk has to climb to.
    rafi = a.register_actor(
        operator, name="rafi", kind="human", role="operator", reason="two-store witness"
    )
    bot = a.mint_actor(
        rafi.actor, name="rafi-bot", kind="agent", grants=[], reason="two-store witness"
    )

    authenticated = b.actor_for_token(bot.key)
    assert authenticated is not None
    assert (authenticated.id, authenticated.sponsor) == (
        bot.actor.id,
        rafi.actor.id,
    )
    assert b.lineage(bot.actor.id) == [rafi.actor.id]
    assert {actor.name for actor in b.list_actors()} == {"maya", "rafi", "rafi-bot"}
    # A never-issued credential is still a plain None — the 401 at the route,
    # not a refusal envelope.
    assert b.actor_for_token("sp_ak_" + "A" * 43) is None
