# Hypergraph — API surface + idioms

Part of the `hyperskill` skill. Graph recipes: [dag-patterns.md](dag-patterns.md),
[cyclic-and-agentic-patterns.md](cyclic-and-agentic-patterns.md). Verified
against source 2026-07-07 (`src/hypergraph/`); docs:
<https://gilad-rubin.gitbook.io/hypergraph>. One `Graph` primitive covers DAG
pipelines, cycles, and agentic loops. No state schema — outputs flow to inputs
by **name**. The export list in `src/hypergraph/__init__.py` is the capability
map; read it before designing.

## Core model

```python
from hypergraph import node, Graph
from hypergraph.runners import AsyncRunner

@node(output_name="docs")
def retrieve(embedding: list[float], store: VectorStore) -> list[str]: ...

@node(output_name="answer")
def generate(docs: list[str], query: str, llm: LLM) -> str: ...

graph = Graph([retrieve, generate], name="rag")     # no compile step; immediately runnable
result = await AsyncRunner().run(graph, {"query": "..."})
```

- Edges auto-infer by name; ambiguity is a build-time error. **Explicit
  topology**: `edges=[(a, b)]` *without* `shared=` disables inference;
  *with* `shared=` your edges stack on top of inference. 3-tuples
  `(a, b, "docs")` pin the value name. Prefer explicit edges above ~5 nodes
  or with gates/cycles.
- **Bound-method nodes**: `FunctionNode(component.method, name=..., output_name=...)`
  — `self` is stripped, the instance travels with the node; two configured
  instances = two nodes, no wrappers. Caveat: check whether `definition_hash`
  fingerprints instance state in your checkout before combining with
  `cache=True` — identically-hashing instances poison the cache.
- `graph.inputs` (`.required/.optional/.bound`), `graph.outputs`,
  `graph.describe()` — the runtime input surface. Derive UIs from it; never
  hand-write a competing input model.
- Adapt: `graph.bind(model="gpt-5.5")` (pre-fill, immutable copy),
  `.rename_inputs/.rename_outputs`, `.select("answer")` (limit outputs).

## Control flow — gates, interrupts, END

```python
from hypergraph import ifelse, route, interrupt, END

@ifelse(when_true="rewrite", when_false="generate")       # binary; targets by NODE NAME
def needs_rewrite(query_quality: float) -> bool: ...

@route(targets={"fast": "Quick path", "slow": "Thorough"}, fallback="fast")
def choose(complexity: int) -> str | None: ...            # dict values = viz descriptions
# END terminates a path (identity-compared sentinel; the literal string "END" is rejected)
# multi_target=True → return a LIST of targets (fan-out); incompatible with fallback
# routing fns must be sync + fast — heavy checks go in a FunctionNode BEFORE the gate

@interrupt(output_name="decision")
def approval(draft: str) -> str | None:
    return None            # None → PAUSE for a human · a value → auto-resolve, no pause
```

**Interrupt mechanics (the exact resume contract):**

```python
runner = AsyncRunner()                       # ⚠ interrupts are AsyncRunner-ONLY —
result = await runner.run(graph, {"query": "hi"})   #   SyncRunner raises IncompatibleRunnerError
if result.paused:
    key = result.pause.response_key          # PauseInfo.response_key == the interrupt's output_name
    result = await runner.run(graph, {"query": "hi", key: "approved"})   # re-run IS the resume
```

The emitted `InterruptEvent` carries `node_name`, `value` (the payload),
`response_param` — same concept as `PauseInfo.response_key`, different class;
code resumes via `RunResult.pause`, hosts/UIs read the event.

## State machines (interrupt + route + cycles)

The graph's topology IS the state machine — no separate primitive. A route
target pointing back at an interrupt turns pause/resume into a loop
(ask → answer → validate → re-ask). Proven pattern in
`tests/test_interrupt_node.py` (multi-turn loop re-posing the same interrupt).

**Two real resume mechanisms — choose one:**

1. **Re-drive** (no checkpointer): re-run the graph fresh every call,
   re-supplying all inputs + recorded answers keyed by `response_key`.
   Durability comes from wherever YOU store the answers (tables/records).
   Requires every side-effecting node to be re-run-safe — a design
   discipline, NOT enforced by the library.
2. **Checkpointers** (a full, real subsystem — `Checkpointer` ABC,
   `SqliteCheckpointer`, `MemoryCheckpointer`, `CheckpointPolicy`,
   fork/retry/lineage): opt-in twice — construct the runner with
   `checkpointer=` AND pass `workflow_id=` to `run()`. Steps are the source
   of truth; state folds from steps; guarded by typed errors
   (`WorkflowAlreadyCompletedError`, `GraphChangedError`, …).

**What makes re-runs cheap — two separate mechanisms, know which you're
using:** (a) always-on in-run staleness tracking (skips unchanged nodes
*within* one `run()`; does NOT persist across calls); (b) opt-in per-node
memoization — `@node(cache=True)` + `AsyncRunner(cache=DiskCache(...))` —
the one that saves work *across* re-drive calls (key = definition hash +
pickled inputs, so code edits invalidate). For provider-call caching use
hypercache inside components instead ([hypercache.md](hypercache.md)).
HyperTable derivation has its own durable memo (provenance, below).

## Composition and batch

```python
inner = Graph([retrieve, generate], name="rag")
outer = Graph([validate, inner.as_node(), format_out])
batch = inner.as_node().map_over("items", mode="zip", error_handling="continue")
await runner.map(graph, {"x": [1, 2, 3]}, map_over="x")   # NEVER a for-loop node
```

`map_over(*params, mode="zip"|"product", error_handling=, identity=, schema=)`
— `schema=` (a typed model) validates + unpacks fields for child nodes.

## Events, context, observability

`runner.run(..., event_processors=[RichProgressProcessor()])`. Event types:
Run/Node Start/End/Error, `RouteDecisionEvent`, `InterruptEvent`,
`CacheHitEvent`, `InnerCacheEvent` (hypercache calls inside nodes, auto),
`StreamingChunkEvent` (via a `ctx: NodeContext` param → `ctx.stream(chunk)`;
`ctx.stop_requested` for cooperative stop). `current_node_span()` lets a
component attribute its telemetry to the executing node span with zero
coupling. `hypergraph.viz`: `visualize(graph)` (offline HTML widget),
`graph.to_mermaid()`, `VizDebugger`/`validate_graph`.

## Materialization — HyperTable (`from hypergraph.materialization import ...`)

```python
HyperTable(nodes, *, identity="doc_id", store=store, on_error="raise"|"store")
```

- **Derive-on-insert, synchronous**: `insert()` runs the graph inline —
  unchanged fingerprint → skipped; a changed recipe → **column-scoped
  reconciliation** (re-runs only the node whose provenance changed); else a
  full run. `sync(items)` diffs identities: insert/update/delete/skip →
  `SyncResult`. `.status()` is a true dry-run staleness report.
- **Provenance = three SHA-256 fingerprints** (`_fingerprint.py`): row
  (source values + node source via `inspect.getsource` + component configs),
  recipe (how a column derives — no values), column provenance (per-column
  freshness, value-transitive: an upstream change yielding the same value
  stops the cascade).
- **`create_index(name, vector=..., on=, text=)` is a persisted QUERY SPEC,
  not a materialized table** — replayed at `search()` against the store's
  native ANN index, with a staleness fingerprint (`list_indexes()` reports
  `current`).
- **`TableStore`** is an ABC (8 abstract methods) + optional
  `search`/manifests/column-projection. `check_store_conformance(store)` = a
  13-check behavioral harness to run in YOUR test suite per backend.
  `LanceDBStore` lives at the private path
  `hypergraph.materialization._lancedb_store` (the doc page's
  `materialization.stores` import is stale).
- **`Table` is now first-class**: `Table(schema=..., identity=..., store=store)` —
  identity + store + schema, zero derivation, no runner ceremony. It wraps
  the HyperTable machinery (a private `_plain` flag, not subclassing —
  `Table.insert` appends inertly, `HyperTable.insert` derives, so inheritance
  would be a Liskov lie); on-disk shape is byte-identical to the old
  `HyperTable(nodes=[])` mode. **`HyperTable(nodes=[])` now raises at
  construction, naming `Table`** — use it for facts-only tables (upload logs,
  birth-certificate `meta` rows).
- **The recipe journal**: at write time, the recipe fingerprint's payload
  (node source via `inspect.getsource`, component config reprs, bound
  plain-value payloads) is persisted into a `recipe_journal` table in the
  same store — keyed by the payload's own hash, one row per distinct recipe,
  append-once (an in-memory seen-set skips the store write for rows 2..N
  under the same recipe). `HyperTable.explain(identity_value)` returns each
  derived column's `{provenance: <node def hash>, source: <node source
  verbatim>}`; `HyperTable.resolve_provenance(stamp)` resolves any hash
  (current or historical) back to its payload text with no git dependency —
  the durable "what was this derived under" answer. Journal-silent on every
  read path (`status()` included).
- **Per-row recipe stamp + `recipe_drift()`**: every derived row stamps
  `_recipe_fingerprint` at derive time — the recipe-only hash (node
  definitions + component/bound-value hashes, deliberately no input values),
  so all rows sharing a recipe share a stamp; child rows stamp their own
  scoped recipe. `recipe_drift()` answers "how many rows were derived under
  an older recipe" with **zero content reads** (column-projected: identity +
  `_write_gen` + `_parent_id` + `_recipe_fingerprint` only). Unstamped rows
  (written before this feature) read as **UNKNOWN** — honestly stale, never
  silently "current". `sync` re-stamps rows a fingerprint match proves
  current even when nothing re-derives, so drift can reach a true zero on
  pre-existing stores. Strictly additive on disk: existing tables gain the
  column via idempotent schema evolution on first stamped write; plain
  `Table`s (no derivation) never grow the column.
- **GraphNode column producers**: a HyperTable column may now be produced by
  a wrapped subgraph (e.g. a validation cycle — propose → check → `@ifelse`
  re-ask — as one atomic producer), not only a plain function. Provenance
  stamping degrades gracefully for function-less producers (a node's own
  `definition_hash` substitutes for `inspect.signature`); a selective `sync`
  recompute re-runs the WHOLE wrapped cycle, so a validation failure inside
  it re-asks rather than landing a rejected answer as the stored value.
- **Interrupts inside `map_over` vs runner-level `map()` — different rules.**
  `GraphNode.map_over` with an interrupt inside still **raises at build time**
  (no per-item pause story there). Runner-level `AsyncRunner().map(graph,
  {...}, map_over="x")` now **supports per-item interrupts**: a paused item
  yields `[completed, paused, completed]` in `MapResult`, the paused item
  carries its own hierarchical child `workflow_id` and full pause payload,
  and is re-drivable ALONE as a fresh checkpointer-free run with the answer
  seeded up front — the re-drive door pattern (fresh run, interrupts seeded
  from durable truth). In-place resume of a paused map child is deliberately
  NOT built (a batch is N independent admissions in that model).

## Design principles (battle-tested)

1. **Story-first**: the graph narrates top-to-bottom; write the story in the
   graph config's docstring.
2. **Nodes stay thin (1–3 lines); components own complexity.** No free helper
   calls from nodes; inline tiny logic or promote to a component method.
3. **Single-unit first**; batch with `map_over`.
4. **Meaningful domain outputs** — no UI-packaging nodes.
5. **Bind components early via bound methods** when the config factory builds
   both; inject-as-parameter only when one compiled graph must serve
   different components at run time.

## Pitfalls

- Wiring is by name — renaming an output silently rewires topology;
  `strict_types=True` + `graph.describe()` are the guards.
- Interrupts: AsyncRunner only. Async nodes: AsyncRunner only.
- **Cyclic graphs require an explicit `entrypoint=`** (build-time error
  otherwise), and an interrupt node inside a cycle must itself be an
  entrypoint — or it silently never runs (live-verified footgun).
- `@route` targets-dict KEYS are node names; the VALUES are only viz
  descriptions — swapping them fails at build time, not silently.
- `map_over` clone/product semantics are under-documented; test small first.
- Don't wrap an agent runtime in a graph — bind the agent SDK's native runner
  directly (host wiring: the `superskill`).
- `hypergraph.integrations` is (today) only a Daft shim — there is no generic
  agent-SDK/tool-conversion layer in the library itself.

## Docs pointers

Nav: `docs/SUMMARY.md`. Key pages: `03-patterns/02-routing.md`,
`03-patterns/07-human-in-the-loop.md`, `06-api-reference/{nodes,gates,
runners,events}.md`, `08-hypertable/{overview,getting-started,api-reference,
implementing-a-store}.md`, `05-how-to/batch-processing.md`.

Doc gaps closed 2026-07-06 (docs round, PR #173 + #174): checkpointers now
have a dedicated api-reference page (incl. `close()` — skipping it hangs the
process); the AsyncRunner-only gate and cycle-entrypoint footguns are called
out in the HITL page; provenance hashing has a section; index-is-a-query-spec
is stated in prose; daft-workflows is in the nav; the stale import path is
fixed. `HyperTable(nodes=[])` is now TEST-PINNED (insert-if-absent semantics;
`update()` is the change verb) but still undocumented as a supported mode —
the plain-`Table` promotion remains the honest fix.
