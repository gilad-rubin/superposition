# Pipeline design — the model & node decision tree

How to approach new pipeline work on the hyper stack. Read this *before* writing code.
The parent [SKILL.md](../SKILL.md) states the rules ("Models in HyperTable pipelines");
this file is the decision tree that operationalizes them, plus the smell vocabulary to
self-check against.

## The ordering rule

> **Design the boundaries first, the nodes second, and let everything in between be columns.**

If you start by designing a big dataclass with the end state, you started at the wrong
end. In a HyperTable pipeline it really *is* a table: each node adds one column
(`@node(output_name=…)`), and the flat child row is the accumulator. Typed models
reappear only at the edges — what goes IN, what comes OUT, what crosses to an external
service.

> **Mantra: boundaries get models, steps get columns, nodes get fields.**

## At a glance

```
                     new node / model / step
                               │
              ┌────────────────┴─────────────────┐
        multiple steps,                       one pure
      branching, batching,                   transform
        or a pause?                              │
              │ yes                              │ no
              ▼                                  ▼
    1  name the boundaries             a single @node, or a
       input · output ·                component method — no graph
       schema · seam
              │
              ▼
       per-item work? ───── yes ──▶  input model = map_over schema
              │ no
              ▼
    2  each step = one column        @node(output_name=…)
              │
              ▼
    3  node takes EXACT fields       data coupling, not the record
              │
              ▼
    4  model ONLY at a boundary      otherwise it's just columns
              │
              ▼
    5  wire it                       config · hp.nest · bind · runner · map_over
              │
              ▼
          smell sweep
```

## The spine — ask in this order

**1 · Is this even a graph?**
One pure transform ("embed this text") → a component method, or a single `@node`. Stop.
Multiple steps, branching, batching, or a human/async pause → it's a graph.

**2 · Name the boundaries.** *(Do this before writing any model.)* Walk the data and mark
every place it crosses a line. Each crossing — and *only* these — earns a model:

| Crossing | Model kind | Example |
|---|---|---|
| Data **enters** (caller / `map_over` feed) | input model | `DocumentPageInput` |
| Data **leaves** (stored / returned) | output model | `DocumentPage` |
| Call to an **LLM / store / converter** | one schema per call | `VisualDescription`, `SemanticEnrichment` |
| **Serialize / resume / queue / API** seam | boundary model | an interrupt/checkpoint payload |

If you can't name which boundary a model guards, you don't need the model.

**3 · Per-item?** Yes → your input model *is* the `map_over` schema; design the per-item
graph once, then `.map_over("items", schema=InputModel)`. No → straight pipeline.

**4 · List the steps as "derive one more column."** Each value you compute = one
`@node(output_name=…)`. Those names *are* your columns. Do not invent a struct to hold
the intermediates — the row holds them.

**5 · Fix each node's signature** → Gate B.
**6 · Justify each model** → Gate A.
**7 · Wire it.** `*_config(hp)` returns the `Graph`; compose components with `hp.nest`;
`.bind(…)` the deps; run with a real `AsyncRunner()`; batch with `map_over`. Caching
lives *inside* components (see [hypercache.md](hypercache.md)).
**8 · Smell sweep** → the table below.

## Gate A — does this group of fields deserve a model?

Ask in order; stop at the first that fires.

1. Does it cross a boundary (step 2)? **No → typed params / flat columns. Stop.**
2. Do the fields always travel together *and* fail the delete-one test (one is
   meaningless without the others)? **Yes → small Parameter Object** — e.g. a
   `PageImage(image_bytes, media_type)`: the bytes are meaningless without the media type.
3. Is it just wrapping one stage's output? **No — the graph is the stage**
   (Speculative Generality).
4. Nesting it inside another model? **Only if it's stored intact as a structured column**
   (e.g. a JSONB enrichment retrieved whole). Otherwise flatten.
5. Sharing fields via a base class between input and output? **Prefer repeating the 2–3
   key fields inline** — a mixin saves 2 lines but obscures which model you're reading.

## Gate B — what goes in this node's signature?

**Inputs**
- A single value the graph already produces → declare `name: type` (data coupling).
- A runtime dependency (LLM / store / embedder) → declare it; `.bind()` it in config.
- About to take a model to read **one** field? → **take the field instead** (else: stamp coupling).
- Taking a model and using **most** of it / its methods? → fine, pass it whole.

**Body**
- Just returns / renames its input? → **it's not a node; delete it** (Middle Man).
- Loops over items doing real work (LLM calls, embeds)? → **that's `map_over`** (Hidden Pipeline).
- Does provider IO / retries / caching? → **push it into a component.**

**Output**
- Return the one derived value under `output_name` — never a wrapper struct, never a
  multi-key dict.

## DO / DON'T — the recurring cases

Each ❌ is labelled with its smell. Small, illustrative; the full list is in the index below.

**Exact fields, not the fat record — *stamp coupling*** (OO cousin: Feature Envy)
```python
# ✅ portable: drops into any graph that produces an `embedding_text`
@node(output_name="embedding")
async def embed_page(embedder: Any, embedding_text: str) -> list[float]:
    return await embedder.embed_text(embedding_text)

# ❌ welded to a 20-field record to use one field
async def embed_page(embedder: Any, page: DocumentPageInput) -> list[float]:
    return await embedder.embed_text(page.embedding_text)
```

**Pass a boundary model whole — *Data Clump / Preserve Whole Object***
```python
# ✅ VisualDescription's fields travel together; the node uses it as a whole
def build_enrichment_messages(page_text: str, visual: VisualDescription, ...) -> LLMRequest: ...

# ❌ unpacked into loose scalars too early; now two params that always move together
def build_enrichment_messages(page_text: str, visual_description: str, has_visual: bool, ...): ...
```

**One node per value — *Blob / Untyped Return***
```python
# ✅ each output is its own column; downstream takes exactly what it needs
@node(output_name="has_diagrams")
def page_has_diagrams(visual: VisualDescription) -> bool: ...
@node(output_name="summary")
def page_summary(enrichment: SemanticEnrichment) -> str: ...

# ❌ a dict hides the schema from the graph
@node(output_name="page_flags")
def compute_flags(visual, enrichment) -> dict: ...
```

**Split message-builder from LLM-caller — *Large node / mixed concerns***
```python
# ✅ pure builder + thin caller; each is independently cacheable/testable
@node(output_name="visual_messages")
def build_visual_messages(page_number: int, page_text: str, visual_prompt: Prompt) -> LLMRequest: ...
@node(output_name="visual")
async def describe_visuals(vision_llm: Any, visual_messages: LLMRequest, visual_schema) -> VisualDescription: ...

# ❌ builds messages AND calls the LLM in one node
@node(output_name="visual")
async def describe_visuals(page_number, page_text, visual_prompt, vision_llm, visual_schema): ...
```

**Fan out with map_over, not a loop — *Hidden Pipeline***
```python
# ✅ node returns the list; downstream maps the per-item graph
@node(output_name="pages")
def build_page_inputs(...) -> list[DocumentPageInput]: ...
process = page_graph.as_node().map_over("pages", identity="page_id", schema=DocumentPageInput)

# ❌ per-item LLM work hidden in a loop — no concurrency, cache, or progress
@node(output_name="pages")
async def process_all(converted, vision_llm, embedder) -> list[dict]:
    for cp in converted: ...      # the runner should be doing this
```
*(A `for` loop that only assembles the input list is fine — that's one transform, not hidden per-item workflow.)*

**Bind the component, don't import it — *Hidden Dependency / Service Locator***
```python
# ✅ declared in the signature, bound at config time
@node(output_name="embedding")
async def embed_page(embedder: Any, embedding_text: str) -> list[float]: ...

# ❌ module import / singleton inside the node
async def embed_page(embedding_text: str) -> list[float]:
    from app.ai import get_embedder
    return await get_embedder().embed_text(embedding_text)
```

**Input model = source fields only — *God Object / Divergent Change***
```python
# ✅ only what's needed to START processing
class DocumentPageInput(BaseModel):
    page_id: str; doc_id: int; page_number: int; page_text: str
    page_image_bytes: bytes = b""

# ❌ pre-declaring fields the nodes will produce later
class DocumentPageInput(BaseModel):
    doc_id: int; page_text: str
    embedding: list[float] = []     # not known at input time
    summary: str = ""               # not known at input time
```

**Delete the rename-only node — *Middle Man***
```python
# ❌ renames a column and nothing else
@node(output_name="markdown")
def page_markdown_node(page_text: str) -> str:
    return page_text
# ✅ drop it; alias the column on the read-boundary model instead
```

## Smell index

| If you catch yourself… | Smell | Fix |
|---|---|---|
| Passing a model to read 1 field | **Stamp coupling** | Take the field as a param |
| Unpacking a boundary model into loose scalars | **Data Clump** | Pass the model whole (Preserve Whole Object) |
| Building one struct that holds everything (half `Optional`) | **God Object / Context Object** | Flat columns wired by name |
| Input model pre-declaring derived fields, or one model for in + out | **Divergent Change** | Separate, source-only models |
| Typing a boundary as `dict[str, Any]` | **Primitive Obsession** (untyped dict) | Typed input/output model |
| Comparing magic strings (`decision == "replace"`) | **Primitive Obsession** (magic strings) | `Literal[…]` + route table |
| A node that returns / renames its input | **Middle Man** | Delete it; alias at the read model |
| Looping per-item inside a node (LLM/embed calls) | **Hidden Pipeline** | `map_over` + sub-graph |
| A model per pipeline stage | **Speculative Generality** | The graph is the stages |
| Wrapping an LLM schema in a carrier | **Unnecessary Indirection** | Use the schema directly |
| A node returning a dict of several values | **Blob / Untyped Return** | One node per output |
| Message-building + LLM-calling in one node | **Large node / mixed concerns** | Split into builder + caller |
| Sharing a base class between input and output | **Premature Abstraction** | Repeat the key fields inline |
| Node importing / constructing its own service | **Hidden Dependency / Service Locator** | Bind the component at config time |

## When flat params are fine (don't over-model)

A node signature with 5–7 params from different sources (some from `map_over`, some
bound at config time) is normal and readable. Wrapping them in a dataclass just to "tidy
the signature" creates **Speculative Generality** (a type nobody else uses) plus a
**Middle Man** assembly node. The parameter-count smell threshold is usually 7–10+, and
only when the *same* group travels to multiple callees (that's a **Data Clump**).

The graph's auto-wiring is doing Interface Segregation for you: each node declares only
the field names it needs, and the framework resolves each from the right source. The
function signature *is* the narrow interface — a wrapping dataclass would undo that.

## The three model slots — quick reference

| Model | Boundary it guards | What goes in it |
|---|---|---|
| Input model | Data entering the graph via `map_over` | Only the fields needed to START processing |
| LLM output schema | Structured response from an external service | Fields with `Field(description=…)` — descriptions are part of the prompt |
| Output model | Data leaving the store at retrieval time | Fields the consumer needs; `model_validate(row)` from the store |

Everything else is typed function parameters on nodes. **If you can't name which of these
three boundaries your model guards, you don't need the model.**

## Dataclass or Pydantic?

One more axis on the same boundary test: **does it get validated, JSON-schema'd, or
(de)serialized at a trust boundary?**

**Pydantic `BaseModel`** — it crosses a boundary that needs validation, a JSON schema, or
a JSON round-trip:
- the three model slots above (input / LLM schema / output) — *always* Pydantic.
- anything `model_validate`'d from a store row, or parsed from API / untrusted input.
- anything serialized across a serialize/resume/queue seam and re-coerced (interrupt and
  checkpoint payloads).

**`@dataclass`** (usually `frozen=True, slots=True`) — a value object you build and consume
in-process, with no validation, schema, or untrusted JSON:
- component settings built by `*_config(hp)` and held inside a component (`LLMSettings`,
  `EmbedderSettings`).
- internal return / value objects (`IngestionOutcome`, a `WorkItem`).
- behaviour-rich domain objects assembled from already-trusted data (a serving-layer
  `DocumentPage` with computed `@property`s and `to_*` methods).

**LLM schemas are non-negotiable.** `generate_structured(schema: type[T]) -> T` binds
`T: BaseModel`; the provider needs `schema.model_json_schema()`, and each
`Field(description=…)` is part of the prompt. A stdlib dataclass has no equivalent that
flows into the schema — LLM input/output schemas are *always* Pydantic. (You *can*, in
other contexts, derive a schema from a dataclass via `TypeAdapter`, but you lose the
description→prompt path and validation-into-the-type; in this stack the `bound=BaseModel`
closes the door.)

**Two things that trip people up:**
- *Behaviour doesn't decide it.* A Pydantic model can carry methods (an enrichment model's
  `.flatten()`); a dataclass can be a plain bag. The boundary decides, not the methods.
- *The "don't nest models" rule was about pipeline boundary/storage models.* In-process
  domain dataclasses may nest freely (a serving `DocumentPage` wrapping a `DocumentInfo`).

**Rule of thumb:** validated / schema'd / (de)serialized at a trust boundary → Pydantic; a
value object you construct and consume in-process → dataclass; **unsure → Pydantic**
(boundary creep is real, and `model_dump` / `model_validate` are there when you need them).

## Design-pattern vocabulary

The established names from the literature for the tensions this process resolves — useful
when arguing a review.

**Argue against one big shared model**
- **Stamp coupling** (structured design) — passing a composite record when the callee uses
  only a few of its fields; renaming an unused field still breaks the callee.
- **Feature Envy** (Fowler) — a function uses more fields of another object than its own.
- **Interface Segregation Principle** (SOLID) — consumers shouldn't depend on fields they
  don't use.
- **Data Clump** (Fowler) — a group of fields that always travel together; extract them
  *only* when they pass the delete-one test.

**Argue for a shared, accumulating store**
- **Context Object / Token** (e.g. Elixir `Plug.Conn`) — one struct flows through every
  step, each enriching it. Powerful, but decays into a God Object if unguarded.
- **Blackboard** (POSA Vol. 1) — independent knowledge sources read/write one shared
  structure, building the solution incrementally.
- **Accretion** (Hickey) — data grows by adding keys, never removing; breakage is the
  anti-pattern.

**Neutral on model size — how data flows**
- **Pipes and Filters** (POSA Vol. 1) — a chain of independent stages, each transforming.
- **Builder / Step Builder** (GoF) — build a complex object step-by-step.
- **Make illegal states unrepresentable / Typestate** — distinct types per stage instead
  of one struct with `Optional` everywhere. In a Hypergraph pipeline you usually *don't*
  need this: the graph edges already encode the stage order, so per-stage types would be a
  second description of the same thing.

**Hypergraph's resolution:** flat columns wired by name — the Blackboard/Accretion shape
for *storage*, with Interface Segregation enforced at the *node* level by auto-wiring.
Each node declares exactly the fields it needs; the framework provides them. No `Protocol`
classes or role interfaces required.
