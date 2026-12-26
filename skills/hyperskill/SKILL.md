---
name: hyperskill
description: 'Architecture, graph-thinking doctrine, and API guide for building Python systems on the hyper stack — Hypster config factories, Hypergraph graphs/state machines, Hypercache (host/authority questions belong to the superskill). Use when writing, reviewing, or DESIGNING hyper projects: config functions, graph nodes, state machines or human-in-the-loop gates, knowledge-base/document/ingestion pipelines, eval loops, config-driven UIs (schemas/rules), caching, or provider parity — even if the user only says graph, config, KB, gate, interrupt, or hyper. Bundles per-library API surface references.'
---

# Building on the hyper stack

Four layers, four jobs. Most bad "hyper" code — and most exhausting design
conversations — come from blurring them, or from designing a concept the stack
already has a primitive for.

```
Hypster       declares: config functions construct runtime objects and record the replayable values
Hypergraph    acts:     graphs own workflow, routing, batching, state machines, pauses
HyperTable    remembers: tables own durable facts and provenance-stamped derivations
Superposition records:  sp holds identity + authority — records, grants, decisions; it never executes (the product's Host runs — the superskill's ground)
```

The mantra: **declare / act / remember / record.** If a design puts one layer's
job in another — a class with verbs that are secretly "run", a status enum
that is secretly a pause state, a contract object that is secretly config
values, a private table that is secretly the record plane — it will be
corrected. Find it first.

## Step 0 — the pre-read ritual

Before designing or reviewing anything on this stack, in order:

1. **Local canon**: the repo's root `AGENTS.md`, nearest folder `AGENTS.md`,
   `CONTEXT.md`, and the ADRs touching the area. When local canon and this
   skill disagree, local canon wins — say so out loud.
2. **The capability surfaces**: the reference files below for every library
   the conversation touches. For a *design* conversation, additionally read
   the real export lists in the library repos (`src/hypergraph/__init__.py`,
   `src/hypster/hp.py`) — the export list is the capability map, and it is
   cheaper than one wrong proposal.
3. **Prior art**: search the repos' ADRs and past design docs for the concept
   at hand before proposing a new one.

Done when: **for every concept you are about to propose, you can either name
the existing primitive that covers it, or state affirmatively that none does
and why.** A proposal made before this bar is a guess wearing a design's
clothes.

## Graph thinking

**If it can be a graph, it's a graph.** Workflows, obviously — but also the
things that usually get hand-coded:

- **State machines.** `@interrupt` (return a value → auto-resolve; return
  `None` → pause), `@route`/`@ifelse` on the answer, cycles to re-ask. A
  paused run IS the state; no status enum, no hand-threaded state mutation.
- **Human-in-the-loop doors.** An intake/approval flow is a graph whose
  interrupts pause *before* the commit step. "Pending" is the absence of the
  committed row plus a paused run — never a lifecycle column.
- **Two resume mechanisms — choose deliberately.** *Re-drive*: re-run the
  graph fresh each call, seeding interrupts from durably stored answers
  (`result.pause.response_key` names the resume key); cheap when expensive
  nodes are memoized (`cache=True` + a cache backend) or the work lives in a
  HyperTable; tax: every node must be re-run-safe. *Checkpointers*: a full
  opt-in subsystem (`SqliteCheckpointer` + `workflow_id=`) that persists and
  resumes runs, with fork/retry lineage. Interrupts run on AsyncRunner only.
- **Validation loops.** Checking a human's answer is a node; a bad answer is
  an `@ifelse` edge cycling back to the interrupt with a fresh question.
- **Edits.** Routing a metadata edit through a small graph makes it a
  recorded, validated run for free.

The test, applied to any proposed design element:

| You are about to propose… | It is probably… |
|---|---|
| a class with verbs (`register`, `answer`, `drive`) | operations — each verb is a graph run through the host |
| a status/lifecycle enum | a projection of a run's pause state |
| a contract/declaration object | config values — `hp.schema(...)` (typed field lists) or `hp.rules(...)` (WHEN/THEN) |
| a private questions/pending/audit table | the host's record plane, already there |
| a wrapper function that only forwards | nothing — delete it; parameterize with `functools.partial` or kwargs |
| a hand-built UI form | a rendering of the config schema / graph inputs the backend already exposes |

**DRY across the stack**: the backend *declares* (config spaces, schemas,
rules, graph inputs, emitted question payloads) and every UI *renders* what
introspection exposes. Adding a stage, a field, or an option must never
require a frontend edit. Frontend code that hand-mirrors backend structure is
coupling, and it will drift.

**Two record planes, split by ownership.** Domain facts (source bytes, rows,
curated values) live in the project's tables and must travel with them.
Orchestration facts (runs, pauses, answers, who-decided) live in sp's records.
Both are durable; the split is ownership, never durability. A domain table
holding orchestration state — or sp holding domain bytes — is the smell.

For the API of each layer, read: [references/hypster.md](references/hypster.md) ·
[references/hypergraph.md](references/hypergraph.md) ·
[references/hypercache.md](references/hypercache.md). Host/sp questions
(manifests, records, instances, evals) are the `superskill`'s, not this one's. Graph
recipes: [references/dag-patterns.md](references/dag-patterns.md) and
[references/cyclic-and-agentic-patterns.md](references/cyclic-and-agentic-patterns.md).
Pipeline design: [references/pipeline-design-process.md](references/pipeline-design-process.md).
Before→after gallery: [references/examples.md](references/examples.md).
Doc links + conflict order: [references/sources.md](references/sources.md).

## The golden path (all layers, doing their own job)

```python
from hypster import HP, instantiate_with_params
from hypergraph import node, Graph
from hypergraph.runners import AsyncRunner

# 1. Hypster: a config function is a FACTORY — it returns the constructed object.
def cache_config(hp: HP, *, component: str) -> CachePolicy | None:
    if not hp.bool(True, name="enabled"):
        return None
    return CachePolicy(directory=hp.text(f".cache/{component}", name="directory"))

def llm_config(hp: HP) -> StructuredLLM:
    cache = hp.nest(cache_config, name="cache", component="llm")   # hierarchy via hp.nest
    return OpenAIStructuredLLM(model=hp.text("gpt-5.5-nano", name="model"), cache=cache)

# 2. Hypergraph: nodes are thin and typed; the graph reads like the workflow story.
@node(output_name="context")
async def retrieve_context(query: str, kb: KnowledgeBase) -> RetrievalResult:
    return await kb.retrieve(query)

@node(output_name="answer")
async def generate_answer(query: str, context: RetrievalResult, llm: StructuredLLM) -> Answer:
    return await llm.generate_structured(build_request(query, context), Answer)

def answer_graph_config(hp: HP) -> Graph:
    """Retrieve evidence for a query, then generate a grounded, cited answer."""
    llm = hp.nest(llm_config, name="llm")
    kb = hp.nest(knowledge_base_config, name="kb")
    return Graph([retrieve_context, generate_answer], name="answer").bind(llm=llm, kb=kb)

# 3. Instantiate (records the choices), then run with a REAL runner object.
graph, params = instantiate_with_params(answer_graph_config, values={"llm.model": "gpt-5.5"})
answer = await AsyncRunner().run(graph, query="...")
```

Public Hypster configs stay self-contained and reusable: compose runtime
dependencies with `hp.nest(...)` rather than requiring callers to pass
constructed components. If two configs need coherent access to one backing
resource, a root config nests the resource config once and hands the instance
to sibling child configs as a kwarg — that is the sanctioned sharing shape.

Hypercache lives *inside* the LLM/embedder component, so the graph stays
cache-oblivious — and a method returning a Pydantic model needs explicit
`serialize`/`deserialize` codecs (see [references/examples.md](references/examples.md)).

## Who owns what

| Layer | Owns | Never |
|---|---|---|
| **Hypster config** `*_config(hp)` | Building the runtime object, composing children with `hp.nest`, the replayable `values`, declared schemas (`hp.schema`) and rules (`hp.rules`) | Passive specs / parse-later dicts, wrapper classes, flat knobs where a nested config belongs |
| **Component** (plain class) | Provider SDK calls, retries, response normalization, Hypercache, async `close()` | Workflow branching, orchestration verbs, importing graph modules |
| **Hypergraph graph** | Workflow structure, routing, `map_over` batching, pauses (`@interrupt`), the `graph.inputs` surface | Provider details, file/cache management, hidden `_helper` pipelines, UI-packaging nodes |
| **HyperTable / Table** | Durable rows; derived columns with per-row provenance (recompute exactly what a recipe change staled) | Orchestration state (runs/pauses/answers), display-only copies of served data |
| **Runner** (`AsyncRunner()`) | Execution, concurrency, batch map, events/progress, interrupt resume values | Being a string (`runner="async"`), hand-rolled `for` loops that bypass the graph |
| **Hypercache** | Caching pure expensive calls *in components* | Storing artifacts, caching index/publish/delete/status writes |
| **sp (records/authority)** | Versioned instance identities + full pinned values, decisions + gating (grants: propose\|perform), the pending queue, receipts | Executing anything (the Host runs — ADR 0009), domain logic, domain bytes, knowing what a component IS |
| **Domain surface** (e.g. a KB) | Read/derive verbs over its tables; capabilities *derived* from what actually exists (index registry, graph inputs) | Orchestration verbs (its "register/answer/drive" are graph runs through sp) |
| **Prompt / rules** | Markdown + `hp.text` prompt text, condition evaluation | Taking workflow control away from Hypergraph |

## The corrections that recur

Each is a one-line tell with a fix; the full gallery with reasons is in
[references/examples.md](references/examples.md).

1. **Flat cache knobs → nested config.** `cache_enabled=...; cache_dir=...`
   becomes `cache = hp.nest(cache_config, name="cache", component="llm")`.
2. **Injected low-level params → nested component config.** A graph config
   taking `store=` or `embedder=` from callers is a smell; nest instead.
3. **Free builder function → construction inside a config function.**
   Everything a config returns is built within config functions; the only
   outside entries are shared instances a parent passes via
   `hp.nest(child, name=..., **kwargs)`.
4. **Profile/variant wrapper class → `values={...}`.** A deployment profile
   is selected Hypster values plus its asset folder, never a wrapper class.
5. **Hidden helper / loop in a node → real node or `map_over`.** Nodes must
   not call free helper functions; a `for` loop in a node is `map_over`; a
   node that only renames or forwards is pure indirection — delete it.
6. **Fake / domain-named wrapper component → real generic component.** Use
   real components with generic methods (`generate_structured`, `embed_text`,
   `convert`, `search`) that local and prod share.
7. **Manual experiment loop → graph + runner map.** `for row in rows:
   run_pipeline(row)` becomes `await AsyncRunner().map(graph, {"rows": rows},
   map_over="rows")`; Hypercache makes re-runs pay only for misses.
8. **Side-effecting write in cache → only pure calls cached.** Never
   `@cached` an upload/index/publish/delete.
9. **Duplicate input model → derive from `graph.inputs`.** Don't hand-write a
   form model that competes with the graph's real input surface.
10. **Orchestration verbs on a domain class → operations.** `thing.register/
    answer/drive` are graph runs through the host; the domain class keeps
    read/derive verbs only.
11. **A declared contract class → config values.** Field lists with types,
    vocabularies, and UI editing are `hp.schema(...)`; conditional policy is
    `hp.rules(...)`. Both are versioned, pinnable, and UI-rendered for free.
12. **A no-op wrapper config → `functools.partial`.** A `*_config` whose body
    only forwards `hp.nest` results into a builder is a pass-through; the one
    real config function takes the varying config as a parameter.
13. **A status enum for async work → pause-state projection.** Buckets like
    needs-you / working / done project from where runs are paused, never from
    hand-maintained columns.
14. **Constructing by path/id with defaults → construct from registered
    values.** Any function shaped `path -> Component` readmits default-shaped
    construction; the host resolves an instance's FULL pinned values and the
    factory interprets them. Enum-like selects take `options_only=True` so a
    retired pinned option fails loudly instead of falling into an `else`.

## Models in HyperTable pipelines

**Boundaries get models, steps get columns, nodes get fields.** Models exist
where data crosses a boundary — entering the graph (`map_over` input model),
going to/from an external service (LLM output schemas), leaving storage at
read time (output model). Everything between is typed function parameters on
nodes (`page_markdown: str`, never `item: dict`). One model per pipeline
stage, shared field-mixin base classes, and models nested for structure's
sake are all smells. The storage row between input and output models is flat
— that's HyperTable's concern, don't fight it. Full decision tree, gates, and
before→after gallery: [references/pipeline-design-process.md](references/pipeline-design-process.md).

## Knowledge bases and retrieval

- **The KB owns durable truth** (documents, versions, curated metadata); the
  **vector index is a derived projection** with a named, empirical recipe.
  The ownership test: an expert changes it and expert judgment says whether
  the change was good → KB. Engineers change it and eval scores judge it →
  index.
- **Query embedding lives inside the KB/index adapter** — callers ask for
  retrieval *results*. Retrieval config exposes only query-time strategy;
  creation-time settings (backend, embedder, segmentation, citation unit) are
  never re-exposed at query time.
- **A stateful instance exposes its query-time config as a bound method** —
  `hp.nest(kb.retriever_config, name="retriever")` — with knobs gated by
  explicit capability checks on the instance (one `if` per capability, never
  a loop manufacturing knobs, and capabilities *derived* from what exists).
- **Deployment inputs become recorded config, never bare kwargs.** A
  behavior-affecting argument smuggled past the config space makes two
  different systems record identically. Promote it into the space, sourcing
  options from the instance's own capabilities:

  ```python
  # ❌ invisible to the record — two runs filtered differently look the same:
  def rag_config(hp, *, kb, filter_stations: tuple[str, ...] = ()): ...

  # ✅ recorded, capability-sourced, UI-rendered for free:
  def rag_config(hp: HP, *, kb: KnowledgeBase) -> Graph:
      filter_stations = hp.multi_select(
          kb.capabilities()["stations"], default=[],
          name="filter_stations", options_only=True, metadata={"ui": True},
      )
      ...
  ```
- **Local and prod share one component interface** — real local components
  (real calls, not fakes); provider swaps are config selections, not
  scattered conditionals.
- **No doorpaint.** No fake traces/metrics, no UI/API claim without a real
  path behind it; anything temporary is isolated and labeled.

## Review checklist

- Does every `*_config(hp)` return a real constructed object, with children
  composed via `hp.nest(...)` under stable names?
- Can `explore`/introspection run with zero network calls or writes?
- Does the graph read as the workflow story — thin typed nodes, no hidden
  helpers, batch as `map_over`, pauses as `@interrupt`, branching as
  `@route`/`@ifelse`?
- Is anything hand-coded that the stack has a primitive for (state machine,
  schema, rules, pending queue, provenance)? — the Step-0 bar, re-checked.
- Are provider details + Hypercache inside components; is the runner a real
  object?
- Do domain classes hold only read/derive verbs, with every user act an
  operation run through the host?
- Do HyperTable pipelines have typed models at the boundaries only?
- Are the two record planes clean — no orchestration state in domain tables,
  no domain bytes in host records?
- Did canon docs get updated in the same change, with before→after evidence?

## Conflicts

Deliberate per-repo deviations exist; never "correct" a repo to match this
skill — its own `AGENTS.md` states its exceptions. Priority order: newest
explicit user decision → current repo canon → this skill → older docs.
