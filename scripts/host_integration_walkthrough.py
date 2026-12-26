"""Host-integration wave (issues #5 #9 #12-#21) — one in-process world, every shipped capability.

Run: uv run python scripts/host_integration_walkthrough.py  (no API key, no server, ~5s)
"""
import sp
from sp.records import Grant, KindManifest, RecordFilter
from sp.store import GateStore

with sp.local.sandbox(operator="maya") as world:            # #12: no socket, no port
    print("world       :", world)
    maya = world.login()

    # #15 + #14 — actor plane leaves chained manifests; grants carry attributes
    bot = maya.actors.add(name="ops-bot", kind="agent", role="agent", reason="nightly reconciler")
    maya.grant(bot.actor.id, Grant(act="instances.create", scope_id=sp.ROOT, effect="perform",
                                   attributes={"quota": 10, "ticket": "OPS-412"}), reason="ten creates a night")
    quota = [g for g in maya.permissions(bot.actor.id) if g.attributes][0]
    print("grant attrs :", quota.act, quota.attributes)
    try:
        maya.grant(bot.actor.id, Grant(act="instances.create", scope_id=sp.ROOT, effect="perform",
                                       attributes={"quota": 20}), reason="silently widen?")
    except sp.Conflict as e:
        print("re-grant    : Conflict —", str(e).split(": ", 1)[1][:60])
    acts = maya.query(RecordFilter(record="manifest", role="actor"), include_records=True)   # #16 hydrated
    print("actor chain :", [row.payload["state"]["act"] for row in acts.records], "| chain valid:", maya.verify_chain().valid)
    print("resolve     :", maya.resolve(bot.actor.id).state["act"], "←", bot.actor.id[:24] + "…")

    # #18 — two stores on one db agree on a revocation, no restart
    key = bot.reveal_credential()
    a, b = GateStore(world.data_dir), GateStore(world.data_dir)
    assert b.actor_for_token(key) is not None
    a.revoke_actor(world.operator, actor_id=bot.actor.id, reason="rotation")
    try:
        b.actor_for_token(key)
    except Exception as e:
        print("2nd store   :", type(e).__name__, "—", str(e)[:48])

    # #13 / #19 — retire a scope and an instance; names never reborn
    desk = maya.scopes.create(parent=sp.ROOT, path="desk-7", reason="pilot")
    maya.scopes.retire(scope=desk, reason="pilot ended")
    print("scopes      :", [s.display_path for s in maya.scopes.list()], "| retired:", [s.display_path for s in maya.scopes.list(include_retired=True) if s.retired_at])
    try:
        maya.scopes.ensure(parent=sp.ROOT, path="desk-7", reason="reborn?")
    except sp.Conflict:
        print("ensure      : Conflict — the segment stays taken")
    maya.register_kind(KindManifest(kind="definition", family="document-payload"))
    v1 = maya.instances.create(kind="definition", name="incident-2019", content={"body": "old"}, reason="draft", scope=sp.ROOT)
    retired = maya.instances.retire("sp://definition/incident-2019", reason="superseded")
    print("instances   :", [i.name for i in maya.instances.list(kind="definition")], "| retired v", retired.version, retired.state["status"])

    # #17 + #21 — four-eyes on go-live; then take the deployment off by decision
    v = maya.instances.create(kind="definition", name="chapter-1", content={"body": "text"}, reason="seal me", scope=sp.ROOT)
    rel = maya.releases.seal("guide", {"chapter-1": v}, {"evals": "green"}, "ship", sp.ROOT)
    print("releases    :", [r.subject for r in maya.releases.list()], "(one round-trip)")
    maya.set_policy(act="deployments.set-live", scope=sp.ROOT, four_eyes=True, reason="maker ≠ checker")
    d = maya.propose_live(name="prod", release=rel, evidence=["evals"], reason="go", expected_current=sp.NOTHING_LIVE)
    try:
        maya.decide(d, option="set-live", reason="I approve myself")
    except sp.SelfResolutionRefused as e:
        print("four-eyes   : refused —", e.proposed_by == maya.me.actor.id, "| still pending:", maya.decision(d.id).status)
    dan = world.login(maya.actors.add(name="dan", kind="human", role="operator", reason="second operator").credential)
    dan.decide(d, option="set-live", reason="checked")
    print("live        :", maya.live("prod").release.subject)
    off = maya.propose_live(name="prod", release=sp.NOTHING_LIVE, evidence=["incident"], reason="pull it", expected_current=rel)
    dan.decide(off, option="set-live", reason="agreed")
    live = maya.live("prod")
    print("after off   : release =", live.release, "| decision =", live.decision[:24] + "…")
    # #20 — a second name; exact pins untouched
    kb = maya.instances.create(kind="definition", name="chapter-1-v2", content={"body": "text v2"}, reason="rev", scope=sp.ROOT)
    maya.instances.alias("sp://definition/chapter-1-v2", alias="chapter-latest", reason="stable handle")
    print("alias       :", maya.instances.select("sp://definition/chapter-latest").instance.name, "| aliases:", maya.instances.select(kb.instance).instance.aliases)
    print("kinds       :", sp.ParameterKind.__args__[:6], "…")                      # #9
