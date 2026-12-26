# Stack bindings — sp assumes none of these

sp's contract is stack-free: records, addresses, actors/grants, decisions,
custody. A Host can be any process in any language. Read §1 first — it IS
the contract; everything after is an optional binding that decorates it.
Extras split by axis (`sp[gate]`, `sp[hypster]`, `sp[hypergraph]`,
`sp[agents]`, `sp[phoenix]`) and are never welded together — a config space
may produce a hypergraph, an Agents SDK runtime, or plain code.

## 1. Plain stack — no hyper anything (the contract itself)

A FastAPI product with its own Postgres and a hand-rolled pipeline:

```python
sp_session = World(url=GATE_URL).login(Credential.from_env())  # startup, once

@app.post("/api/reindex/{id}/apply")          # the work-order door (host-patterns §2)
def apply(id, req):
    actor = authenticate(req)                  # the product's OWN auth → actor alias
    order = db.get(id)                         # frozen set in the PRODUCT's tables
    decision = sp_session.decide(order.decision_id, option="approve",
                                 reason=req.reason)     # the recorded yes
    run_reindex(order.targets)                 # the product's own executor
```

Non-Python is the same contract over HTTP: the gate is a server; a
TypeScript/Next product POSTs the same verbs (`/interrupts`, decisions,
queries) from its route handlers. No sp code runs inside the product's
process at all — the joints are HTTP calls passing facts. (A packaged TS
client does not exist yet; scope it before promising it.)

## 2. Hypster (optional) — config spaces feed custody

A hypster config function IS the space; `configure` records the Resolution:

```python
reg = session.runnable("answer", space=answer_graph_config)   # register once
configured = reg.configure(scope=workspace_scope,
                           values={"llm.model": "gpt-5.5"},
                           uses={"kb": kb.at(7)})             # pins, not objects
graph = configured.runtime                                    # native object, caller-owned
```

The cascade folds at `configure` (deeper layers win per-field); the minted
Resolution carries the folded layer versions as provenance. Without
hypster, `values=` is whatever your own factory interprets — the record
shape is identical.

## 3. Hypergraph (optional) — interrupts become parked decisions

A graph pauses (`@interrupt`); the runtime returns its native pause fact to
whoever ran it; the HOST parks it as data:

```python
result = await AsyncRunner().run(graph, **inputs)
if result.pause:
    fact = runtime_adapter.extract(result.pause)      # lossless, typed
    session.interrupts.park(kind="question", prompt=fact.prompt,
                            options=fact.options, payload=fact.payload,
                            response_key=fact.response_key,
                            resume=fact.resume_recipe,  # references, never state bytes
                            scope=scope, reason="ingestion curation")
# later, any host process:
for d in session.interrupts.resumable(scope=scope):
    await resume_from_recipe(d)                        # the HOST executes, never sp
```

sp never stores framework state bytes (checkpoints stay host-owned; the
recipe carries references — ADR 0009 addendum). Deciding never executes.

## 4. OpenAI Agents SDK (optional) — tool approval bridges to park

The SDK's `needsApproval` pause surfaces `interruptions` on the run state;
the adapter preserves the provider-native request and normalizes it:

```python
result = await runner.run(agent, input)
for item in result.interruptions:                      # RunToolApprovalItem
    session.interrupts.park(kind="approval",
                            prompt=f"{item.tool_name} on {item.subject}",
                            options=["approve", "deny"],
                            payload=adapter.preserve(item),   # provider fact, lossless
                            response_key=item.id,
                            resume={"state_ref": host_state_ptr},  # pointer, not bytes
                            scope=scope, reason="agent tool permission")
```

The in-process permission callback (Claude SDK `canUseTool`, synchronous
UX) and the durable parked decision are different layers — the harness
gates the attempt, sp records the consequential question and its answer.

An agent can also BE the configured runtime: a space may return an Agents
SDK agent, and `configure()` mints its Resolution like any engine's.
`instrument()` touches only engine Graphs, so agent runs are stamped by
handing `bridge.run_hooks(resolution=configured.resolution.id, …)` to the
SDK runner — build that hook in ONE host door (a `run_agent(...)` on the
host's registry), never at call sites. Durable conversations ride the SDK's
own session store (`SQLiteSession(session_id=…, db_path=…)`) on the host's
volume — engine state, never sp's.

## 5. Phoenix / telemetry (optional) — join by reference, never copy

Runs stamp sp coordinates (pins, decision ids) INTO spans; sp stores no
trace rows and no metrics (ADR 0010). The Bridge reads back by typed
trace-filter queries; sp copies only when minting an authoritative artifact
(a published golden, frozen evidence). Authority verbs never sit on a
provider interface. "What did the agent do" is telemetry's question; "what
became real and who authorized it" is sp's — keep the two joins separate
and thin.

## The test for any binding

Delete the sp lines: the product must still run (severability). Delete the
engine: sp's records must still make sense (reference, not containment).
If either deletion breaks the other side, the binding welded planes that
must stay peers.
