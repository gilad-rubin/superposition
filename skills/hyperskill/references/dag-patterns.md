# Hypergraph DAG patterns (acyclic / structural)

Common acyclic graph shapes, with minimal real code from the Hypergraph docs. Each pattern cites its source under `hypergraph/docs/` so you can read deeper. For cycles, gates, agents, streaming, and HITL see [cyclic-and-agentic-patterns.md](cyclic-and-agentic-patterns.md). For full API detail see [hypergraph.md](hypergraph.md).

The one rule under all of these: **edges are inferred by name** — a node with `output_name="docs"` feeds any node that has a `docs` parameter. Ambiguity (two producers of one name) is a build-time error unless you resolve it with explicit `edges=` or `shared=`. Write logic for ONE item; scale with `map`.

---

## Auto-wiring + linear pipeline

A chain where each output name matches the next input name. Use for ETL, single-pass inference, sequential transforms.

```python
from hypergraph import Graph, node

@node(output_name="cleaned")
def clean(raw_data: str) -> str: ...

@node(output_name="features")
def extract_features(cleaned: str) -> dict: ...

@node(output_name="result")
def classify(features: dict) -> str: ...

pipeline = Graph([clean, extract_features, classify])   # clean → extract_features → classify
```

Source: `docs/03-patterns/01-simple-pipeline.md`, `docs/02-core-concepts/getting-started.md`.

---

## Fan-out (one output → many nodes, run in parallel)

Several nodes depend only on the same source value, so they run concurrently under `AsyncRunner`.

```python
@node(output_name="sentiment")
async def analyze_sentiment(text: str) -> float: ...

@node(output_name="topics")
async def extract_topics(text: str) -> list[str]: ...

# analyze_sentiment and extract_topics both depend only on `text` → they run in parallel
graph = Graph([analyze_sentiment, extract_topics, summarize])
result = await AsyncRunner().run(graph, {"text": "..."}, max_concurrency=10)
```

Source: `docs/03-patterns/01-simple-pipeline.md` ("Parallel Branches").

---

## Fan-in / join (one node, many named inputs)

A node declares several parameters, each satisfied by a different upstream producer.

```python
@node(output_name="answer")
def generate(docs: list[str], query: str) -> str:        # joins `docs` (from retrieve) with `query` (user input)
    return llm.generate(f"Context: {chr(10).join(docs)}\n\nQuestion: {query}")
```

Source: `docs/03-patterns/01-simple-pipeline.md`.

---

## Diamond (split then re-join)

One source fans out to parallel branches that re-converge at a single downstream node — fan-out + fan-in together. (`text` → `{analyze_sentiment, extract_topics}` → `summarize`.)

```python
@node(output_name="summary")
async def summarize(text: str, sentiment: float, topics: list) -> dict:
    return {"text": text[:100], "sentiment": sentiment, "topics": topics}

pipeline = Graph([analyze_sentiment, extract_topics, summarize])
```

Source: `docs/03-patterns/01-simple-pipeline.md`. (There's no decorator for "diamond" — it's just the wiring.)

---

## Map / scatter-gather ("think singular, scale with map")

Write the graph for ONE item, then run it over many. **Two mechanisms with a kwarg name that differs — don't mix them up:**

**`runner.map(...)`** — top-level batch, returns N results. Kwarg is **`map_mode`**.

```python
results = runner.map(
    graph,
    {"x": [1, 2, 3, 4, 5]},          # the mapped param is a list
    map_over="x",
    map_mode="zip",                   # "zip" (parallel, equal lengths) | "product" (cartesian)
    error_handling="continue",        # "raise" (default) | "continue"
    max_concurrency=10,
)
```

**`GraphNode.map_over(...)`** — a batch step *inside* a larger graph. Kwarg is **`mode`**.

```python
inner = Graph([double], name="inner")
outer = Graph([inner.as_node().map_over("x", mode="zip", error_handling="continue")])
result = SyncRunner().run(outer, {"x": [1, 2, 3]})
print(result["doubled"])             # [2, 4, 6]
```

Never write a `for`-loop node. Note: `map_over()` can't wrap a nested graph that contains an interrupt — use `AsyncRunner.map()` one item per run instead.

Source: `docs/05-how-to/batch-processing.md`, `docs/06-api-reference/nodes.md`, `docs/02-core-concepts/getting-started.md`.

---

## Reduce / aggregate after a map (scatter → gather)

A mapped GraphNode emits `list[...]`; a downstream node consumes the list and aggregates.

```python
item_processor = Graph([clean, extract, classify], name="processor")

batch_pipeline = Graph([
    load_items,                                    # -> items: list[str]
    item_processor.as_node().map_over("item"),     # fan out, one per item -> results: list[dict]
    summarize,                                      # def summarize(results: list[dict]) -> dict  (gather)
])
```

Source: `docs/05-how-to/batch-processing.md`, `docs/03-patterns/04-hierarchical.md`.

---

## Nested graphs (`as_node`)

Build a graph for one task; drop it into a larger graph as a single node. Composes to any depth.

```python
rag = Graph([embed, retrieve, generate], name="rag")     # inner graph needs a name...
workflow = Graph([validate, rag.as_node(), format_output])  # ...or pass as_node(name="...")
```

- Default boundary is **flat**: the wrapped graph's ports appear un-prefixed in the parent (flat siblings sharing an input name share one value). Use `as_node(namespaced=True)` for isolation, then `.expose("query", answer="final_answer")` to selectively re-surface ports.
- `as_node(*, name=None, namespaced=False, runner=None, complete_on_stop=False)`. You can give a subgraph its own runner (`as_node(runner=DaftRunner())`).
- An unnamed inner graph with no `as_node(name=...)` raises `ValueError`.

Source: `docs/03-patterns/04-hierarchical.md`, `docs/06-api-reference/graph.md`.

---

## Reuse / adapt (rename, bind, select, slice)

Wire the same function or graph differently without writing new functions — every method returns a new immutable instance.

```python
# Two specialized nodes from one function
embed_query = embed.with_name("embed_query").rename_inputs(text="query").rename_outputs(embedding="query_vec")
embed_doc   = embed.with_name("embed_doc").rename_inputs(text="document").rename_outputs(embedding="doc_vec")
compare_graph = Graph([embed_query, embed_doc, compare])   # compare(query_vec, doc_vec)

bound    = graph.bind(a=10)                # pre-fill an input → moves it from required to optional
selected = graph.select("a_val")           # narrow OUTPUTS — and the inputs needed to produce them
sliced   = graph.with_entrypoint("retrieve")  # skip upstream nodes; their outputs become user inputs
```

`with_inputs(...)` / `with_outputs(...)` are **aliases** of `rename_inputs` / `rename_outputs`, not separate methods. A node can emit multiple outputs with a tuple: `@node(output_name=("mean", "std"))`.

Source: `docs/05-how-to/rename-and-adapt.md`, `docs/06-api-reference/graph.md`, `docs/02-core-concepts/getting-started.md`.

---

## Multiple producers: `shared=` and explicit `edges=`

When two nodes produce the same output name, auto-inference can't choose — declare it.

```python
# Explicit edges disable auto-inference; 2-tuple auto-detects the value, 3-tuple pins it
chat = Graph([add_query, generate, add_response],
             edges=[(add_query, generate), (generate, add_response), (add_response, add_query)])

# `shared=` allows multiple producers of one param; latest value wins, required at run() unless bound
graph = Graph([add_user_message, generate, add_response, should_continue],
              shared=["messages"], entrypoint="add_user_message",
              edges=[(add_user_message, generate), (add_response, should_continue)])
```

Source: `docs/06-api-reference/graph.md`. (This is also how cycles are wired — see [cyclic-and-agentic-patterns.md](cyclic-and-agentic-patterns.md).)

---

## The runtime input surface

Don't hand-write a Pydantic input model — derive UIs and run inputs from the graph. `graph.inputs` distinguishes required vs optional:

```python
print(pipeline.inputs.required)   # ('raw_data',)
print(pipeline.inputs.optional)   # params with a default, or bound via bind()
print(pipeline.outputs)           # ('cleaned', 'features', 'result')
print(pipeline.has_cycles)        # False
print(graph.describe())           # human-readable inputs/outputs/nodes with types
```

Classification: a param with **no incoming edge and no default and not bound** is *required*; with a default or bound it's *optional*; a param fed by another node isn't an input at all. When several sources can supply a value, resolution order is **EDGE > PROVIDED > BOUND > DEFAULT**.

Source: `docs/06-api-reference/inputspec.md`, `docs/06-api-reference/graph.md`.
