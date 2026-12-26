# Before → After gallery

Concrete corrections drawn from repeated review comments across hyper-stack projects. Each one is a real tell with a fix and a one-line reason. Code uses the current verified APIs (see [hypster.md](hypster.md) / [hypergraph.md](hypergraph.md) / [hypercache.md](hypercache.md) for full signatures).

---

## Hypster: config functions are factories

### Return the constructed object, not a spec

```python
# BAD — a dict to be "parsed later" is a second stage that earns nothing
def llm_config(hp: HP) -> dict:
    return {"provider": "openai", "model": hp.text("gpt-5.5-nano", name="model")}

# GOOD — instantiate and return the real runtime object
def llm_config(hp: HP) -> StructuredLLM:
    return OpenAIStructuredLLM(model=hp.text("gpt-5.5-nano", name="model"))
```

Why: `instantiate(llm_config, values=...)` should hand back a usable component. A parse-later dict (`KBSpec`, `HypergraphPlan`, `Variant`) is a stage to delete, not build.

### Nest children; don't flatten them into knobs

```python
# BAD — flat flags scattered on the parent
def llm_config(hp: HP):
    cache_enabled = hp.bool(True, name="cache_enabled")
    cache_dir = hp.text(".cache/llm", name="cache_dir")
    return OpenAILLM(cache_enabled=cache_enabled, cache_dir=cache_dir)

# GOOD — a nested cache config under a stable name
def cache_config(hp: HP, *, component: str) -> CachePolicy | None:
    if not hp.bool(True, name="enabled"):
        return None
    return CachePolicy(directory=hp.text(f".cache/{component}", name="directory"))

def llm_config(hp: HP):
    cache = hp.nest(cache_config, name="cache", component="llm")
    return OpenAILLM(cache=cache)
```

Why: this is the single most repeated correction — "use `hp.nest` across the codebase." The params come out as `cache.enabled`, `cache.directory`: hierarchical, replayable, and reusable for every component.

### Swap components with a dict-backed select + nest

```python
# GOOD — the user-facing KEY is logged; the VALUE is a real config function
providers = {"openai": openai_llm_config, "azure": azure_llm_config}

def llm_config(hp: HP) -> StructuredLLM:
    chosen = hp.select(providers, name="provider", default="openai", options_only=True)
    return hp.nest(chosen, name="impl")   # params: provider="openai", impl.model="gpt-5.5-nano"
```

Why: provider/model choice is config, not a graph `if`. Capability lives in the component config; the graph never branches on provider.

### A "Variant" is just values + assets

```python
# BAD — an arbitrary wrapper class around what is really selected values
variant = Variant(index="atlas_pages", top_k=12, prompt="atlas")

# GOOD — selected Hypster values + a prompt/asset folder, replayable and diffable
PINNED = {"kb.index_name": "atlas_pages", "retrieval.top_k": 12, "prompt.profile": "atlas"}
graph = instantiate_with_params(retrieval_config, values=PINNED).value
```

Why: deployment/profile state is selected values plus its markdown/asset folder. Keep it transparent and replayable; don't hide it behind a bespoke object.

---

## Hypergraph: the graph IS the workflow story

### Make hidden steps into real nodes

```python
# BAD — the meaningful steps are buried in private helpers
@node(output_name="prompt")
def build_prompt(query, hits):
    pages = _retrieved_diagram_pages(hits)     # a workflow step, hidden
    return _build_prompt(query, pages)         # another one, hidden

# GOOD — each step is a node you can read, test, and trace
@node(output_name="diagram_pages")
def select_diagram_pages(retrieval: RetrievalResult) -> list[DiagramPage]:
    return retrieval.diagram_pages

@node(output_name="prompt")
def build_prompt(query: str, diagram_pages: list[DiagramPage]) -> Prompt:
    return Prompt.from_pages(query=query, pages=diagram_pages)
```

Why: graph nodes must not call free helper functions. Keep tiny logic inline; promote anything meaningful to a node or a component method. `_functions` modules and `_retrieved_*` helpers are the smell.

### Single-unit logic + map, never a for-loop node

```python
# BAD — a batch loop hidden inside a node
@node(output_name="results")
async def run_all(rows: list[Row], llm: LLM) -> list[Result]:
    return [await process(row, llm) for row in rows]

# GOOD — write the one-item graph, then map over it
single = Graph([process_row], name="process_one").bind(llm=llm)
results = await AsyncRunner().map(single, {"rows": rows}, map_over="rows", concurrency=8)
```

Why: "think singular, scale with map." The batch path gets concurrency, resume, and per-item error handling for free; a hand-rolled loop gets none of it and duplicates the single-item code.

### Route at the graph level, not with an `if` in a node

```python
# BAD — branching logic stuck inside a node
@node(output_name="answer")
async def answer(query, quality, llm):
    if quality < 0.5:
        query = await rewrite(query, llm)      # routing, disguised as a node body
    return await generate(query, llm)

# GOOD — the branch is visible in the graph
from hypergraph import ifelse

@ifelse(when_true="rewrite_query", when_false="generate")
def needs_rewrite(quality: float) -> bool:
    return quality < 0.5
```

Why: `@ifelse` for binary, `@route` for 3+ branches. An `if` that steers the workflow belongs at graph level where it shows up in the diagram and the diff. Branch targets must share an output contract.

### Inject components; don't make UI-packaging nodes

```python
# BAD — a node whose only job is to shape output for a screen
@node(output_name="studio_payload")
def package_for_studio(answer, context):
    return {"answer": answer.text, "sources": [c.id for c in context.hits]}

# GOOD — the graph exposes meaningful domain outputs; the surface reads them
@node(output_name="answer")
async def generate_answer(query, context, llm) -> Answer: ...
# Answer already carries .text and .sources; Studio derives the view.
```

Why: graphs should expose real domain outputs directly. Formatting/packaging is the surface's job, not a node's.

### Eliminate wrapper nodes with bound methods (when the factory builds both)

```python
# Two differently-configured instances become two nodes — no wrapper functions.
from hypergraph import FunctionNode

fast = FunctionNode(fast_llm.generate, name="draft", output_name="draft")
deep = FunctionNode(deep_llm.generate, name="finalize", output_name="answer")
```

Why: `self` is stripped and the instance travels with the node. Use this when one config factory constructs both components and graph (early binding). Keep components-as-node-parameters + `graph.bind(...)` only when the *same* compiled graph must take different components at run time. See [hypergraph.md](hypergraph.md) for the caching caveat.

---

## Hypercache: cache pure calls, inside the component

The real shape is a production structured-LLM component. A method that returns a plain `str` needs no codec — but a method that returns a **Pydantic model** does: disk persistence can't round-trip a live object, so you pass explicit structured codecs. This is the serialize/deserialize step.

```python
from hypercache import CacheService, cached, deserialize_structured_value, serialize_structured_value

def _llm_cache_config(self) -> dict:        # named function, never a lambda or a magic method
    return {"model": self.settings.model,
            "temperature": self.settings.temperature,
            "reasoning": self.settings.reasoning}

def _structured_llm_inputs(self, input: LLMInput, schema: type[BaseModel]) -> dict:
    # `schema` is a CLASS — not cache-keyable as-is. Key it by its import path instead,
    # and reduce the request to plain JSON so the key is stable across processes.
    return {"input": input.model_dump(mode="json"),
            "schema": f"{schema.__module__}.{schema.__qualname__}"}

class OpenAILLM:
    @cached(config=_llm_cache_config)                       # str return → no codec needed
    async def generate(self, input: LLMInput) -> str: ...

    @cached(
        config=_llm_cache_config,
        inputs=_structured_llm_inputs,                      # override the auto-captured inputs
        serialize=serialize_structured_value,               # model  → self-describing plain JSON
        deserialize=deserialize_structured_value,           # plain JSON → re-validated model
    )
    async def generate_structured(self, input: LLMInput, schema: type[T]) -> T: ...
```

How the codec works (`hypercache/src/hypercache/structured.py`): `serialize_structured_value` dumps the model to plain data tagged with a `__hypercache__` marker plus the type's import path (`"module:Qualname"`); `deserialize_structured_value` reads the marker, re-imports the type, and `model_validate`s it back. It also handles dataclasses, `bytes`, `Path`, `Enum`, `tuple`, `set`, and nested `dict`/`list`.

- **Gotcha:** the output type must be a **top-level importable class**. A model defined inside a function (`<locals>`) raises `TypeError` — its path can't be re-imported. Define your structured-output models at module level.
- **Why a custom `inputs=`:** by default hypercache auto-captures the signature, but `schema: type[T]` is a class and the request is a rich object; mapping them to an import-path string + `model_dump(mode="json")` keeps the key deterministic. Drop incidental args elsewhere with `exclude=frozenset({...})`.
- **Invalidate** with `version=` (e.g. `@cached(version="structured:v1", ...)`) bumped after a prompt/logic change.

```python
# BAD — caching a side effect; the request cache is not artifact storage
@cached(...)
async def index_pages(self, pages): ...     # writes to the vector DB — never cache this
```

Why: cache only deterministic expensive calls (`generate`, `embed`, `convert`, `search`); the vector DB stays authoritative for indexed embeddings. Two cache layers stay separate: Hypercache for provider calls inside components; `@node(cache=True)` for whole-node result reuse in a graph (see [cyclic-and-agentic-patterns.md](cyclic-and-agentic-patterns.md) and [hypergraph.md](hypergraph.md)).

---

## RAG / KB: truth vs. derived projection

```python
# GOOD — KB owns durable truth; the vector adapter owns the derived retrieval projection
class KnowledgeBase:
    async def retrieve(self, query: str, policy: RetrievalPolicy) -> RetrievalResult:
        # The adapter embeds the query and searches the derived index.
        return await self.vector_store.search(query=query, policy=policy)
```

```python
# BAD — query embedding leaked into calling graph/service code
emb = await embedder.embed_text(query)       # caller should not see vectors
hits = await vector_store.search_vectors(emb)

# BAD — retrieval config duplicating KB creation-time settings
def retrieval_config(hp: HP):
    return RetrievalPolicy(
        embedding_model=hp.text("text-embedding-3-large", name="embedding_model"),  # KB owns this
        top_k=hp.int(12, name="top_k"),                                              # query-time: OK
    )
```

Why: callers ask for retrieval *results*. Query embedding lives in the KB/vector adapter. Retrieval config exposes only query-time strategy (`top_k`, rerank, filters) supported by the selected KB — never the embedder/backend/segmentation that the KB instance already owns. Split responsibilities: a retriever retrieves; sorting, aggregating, limiting, and formatting are different jobs.

---

## Local / prod parity: one interface, provider in config

```text
components/
  llm.py                # production/default provider (OpenAI, then Azure-swappable)
  document_converter.py # production converter (Document Intelligence)
  local/
    llm.py              # local OpenAI-compatible impl, if it differs
    document_converter.py  # local PyMuPDF impl
```

```python
# BAD — prod code dirtied with scattered local/remote conditionals
async def convert(self, doc):
    if os.getenv("ENV") == "local":
        return pymupdf_convert(doc)
    return await azure_convert(doc)

# GOOD — same interface, the implementation is selected in the config function
def converter_config(hp: HP) -> DocumentConverter:
    impl = hp.select({"local": local_converter_config, "azure": azure_converter_config},
                     name="impl", default="local", options_only=True)
    return hp.nest(impl, name="converter")
```

Why: local must be real (real OpenAI / PyMuPDF / local storage — no fakes), and prod swaps Azure / Document Intelligence / S3 behind the *same* component interface. The swap is a config selection, not a maze of `if env ==` branches. New code should be copy-pasteable into prod with only the provider selection changing.

---

## Prompts & structured LLM

```python
# GOOD — markdown prompt text via hp.text/profile values; structured call returns a typed model
class RetrievalAnswer(BaseModel):
    answer: str = Field(description="Customer-facing answer grounded in retrieved evidence.")
    cited_pages: list[str] = Field(description="Page IDs used as evidence.")

@node(output_name="answer")
async def generate_answer(llm: StructuredLLM, prompt: Prompt, retrieval: RetrievalEnrichment) -> RetrievalAnswer:
    request = LLMRequest(prompt=prompt.render(retrieval=retrieval.flatten()), image_detail=prompt.image_detail)
    return await llm.generate_structured(request, RetrievalAnswer)
```

Why: structured LLM calls return Pydantic models directly (callers never parse provider dicts); `Field(description=...)` matters for behavior. Prompt text lives in markdown, chosen by Hypster values / profile additions. A "vision enricher" or "retrieval enricher" that is really just an LLM call should be a structured graph step with a markdown prompt, not a domain-named component.
