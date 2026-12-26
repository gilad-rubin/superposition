# Hypergraph cyclic & agentic patterns

Cycles, gates, agent loops, multi-agent, streaming, human-in-the-loop, and the runner semantics behind them. Minimal real code from the Hypergraph docs, cited under `hypergraph/docs/`. For acyclic shapes see [dag-patterns.md](dag-patterns.md); for full API detail see [hypergraph.md](hypergraph.md).

---

## How cycles work (read this first)

There is **no `@cycle` decorator**. A cycle exists whenever a gate (`@route` / `@ifelse`) names an *earlier* node as a target **and** a value is both read and written around the loop (the loop-carried state). The runner discovers this as a strongly-connected region and iterates it to quiescence.

- **Seed it.** A value that is both an input and an output of a cycle is an **entrypoint parameter** — its initial value is passed in the `values` dict on the first `run`. Inspect them with `graph.inputs.entrypoints` → `{node_name: (param, ...)}`. Provide one entrypoint's params per cycle.
- **Terminate it.** The gate returns `END` (quality threshold, max turns, convergence). Safety net: `max_iterations` (per cyclic region / SCC, **default 1000**); exceeding it raises `InfiniteLoopError`.
- **Runner support.** `SyncRunner` and `AsyncRunner` support cycles; `DaftRunner` is DAG-only (no cycles, gates, or interrupts).

```python
from hypergraph import Graph, node, route, END, SyncRunner

@node(output_name="history")
def accumulate_history(history: list, new_item: str) -> list:
    return history + [new_item]

@node(output_name="iteration")
def increment(iteration: int = 0) -> int:
    return iteration + 1

result = SyncRunner().run(graph, {
    "prompt": "...",
    "history": [],     # entrypoint: initial loop-carried value
    "iteration": 0,    # entrypoint: starting counter
}, max_iterations=100)
```

Source: `docs/03-patterns/03-agentic-loops.md`, `docs/03-patterns/02-routing.md`.

---

## Refinement loop (generate → evaluate → critique → repeat)

The core agentic shape: produce, score, critique, and loop back until good enough or out of attempts.

```python
from hypergraph import Graph, node, route, END, SyncRunner

@node(output_name="draft")
def generate(prompt: str, feedback: str = "") -> str:
    full = f"{prompt}\n\nFeedback to address: {feedback}" if feedback else prompt
    return llm.generate(full)

@node(output_name="score")
def evaluate(draft: str) -> float: ...

@node(output_name="feedback")
def critique(draft: str, score: float) -> str:
    return "" if score >= 0.8 else critic_model.generate(f"Critique:\n{draft}")

@node(output_name="attempts")
def count_attempts(attempts: int = 0) -> int:
    return attempts + 1

@route(targets=["generate", END])
def should_continue(score: float, attempts: int) -> str:
    if score >= 0.8 or attempts >= 5:
        return END
    return "generate"                      # loop back

refinement_loop = Graph([generate, evaluate, critique, count_attempts, should_continue])
result = SyncRunner().run(refinement_loop, {"prompt": "Write a haiku about Python"})
```

Source: `docs/03-patterns/03-agentic-loops.md`.

---

## Tool-using agent loop (reason → act → observe)

The literal agent cycle; it ends when the model picks a `finish` tool.

```python
@node(output_name="action")
def decide_action(observation: str, goal: str) -> dict:
    return agent_model.decide(observation, goal)

@node(output_name="observation")
def execute_action(action: dict) -> str:
    return tools[action["tool"]](**action["args"])

@route(targets=["decide_action", END])
def check_goal_achieved(action: dict, observation: str) -> str:
    return END if action["tool"] == "finish" else "decide_action"

agent_loop = Graph([decide_action, execute_action, check_goal_achieved])
```

Source: `docs/03-patterns/03-agentic-loops.md`.

> When the config returns an OpenAI Agents SDK `Agent`, do **not** rebuild this loop — bind the SDK's native `Runner` instead (host wiring: the `superskill`, references/stack-bindings.md). This hand-rolled loop is for cases where you own the reasoning step.

---

## Ordering a cycle: `emit` / `wait_for`

When a gate reads a value that another node in the loop also writes, force ordering so the gate doesn't see stale state. `emit` declares an ordering-only output (auto-produced, not returned by your function); `wait_for` blocks until it's fresh.

```python
@node(output_name="messages", emit="turn_done")
def accumulate(messages: list, response: str) -> list:
    return messages + [{"role": "assistant", "content": response}]

@route(targets=["generate", END], wait_for="turn_done")
def should_continue(messages: list) -> str:
    return END if len(messages) >= 10 else "generate"
```

Source: `docs/03-patterns/03-agentic-loops.md`.

---

## Cycles with shared output names: explicit edges

When two nodes both produce `messages`, auto-inference can't choose — pass `edges=` and declare the cycle edge by hand (`(add_response, add_query)`).

```python
chat = Graph(
    [add_query, generate, add_response, should_continue],
    edges=[
        (add_query, generate),            # messages
        (generate, add_response),         # response
        (add_response, should_continue),  # messages
        (add_response, add_query),        # messages (the cycle edge)
    ],
)
```

| Situation | Use |
|---|---|
| DAG (no cycles) | Auto-inference, no `edges` |
| Cycle, unique output names | Auto-inference + `emit`/`wait_for` for ordering |
| Cycle, shared output names (`messages`, `state`) | Explicit `edges` (or `shared=[...]`) |

Source: `docs/03-patterns/03-agentic-loops.md`, `docs/06-api-reference/graph.md`.

---

## Gates / routing — exact signatures

```python
from hypergraph import route, ifelse, END

@ifelse(when_true="process", when_false="full_retrieval")    # binary; must return exactly True/False
def cache_gate(is_cached: bool) -> bool:
    return is_cached

@route(targets=["simple_path", "visual_path", "complex_path"])   # 3+ targets, named by return value
def choose_path(complexity: str) -> str:
    return {"simple": "simple_path", "visual": "visual_path"}.get(complexity, "complex_path")
```

- `@route(targets, *, fallback=None, multi_target=False, cache=False, default_open=True, name=None, rename_inputs=None, emit=None, wait_for=None)`. Returns a target name, `END`, `None` (→ `fallback`), or `list[str]` (only with `multi_target=True`).
- `@ifelse(when_true, when_false, *, cache=False, default_open=True, name=None, rename_inputs=None, emit=None, wait_for=None)`. Must return exactly `True`/`False` — a truthy `1` raises `TypeError`.
- **`END`** is a singleton `str` subclass; `END == "END"` is `False`. Test with identity: `if target is END:`. Passing the literal string `"END"` as a target raises.
- **`multi_target=True`** fans out to several targets at once (their output names must be unique). **`fallback`** catches `None` returns. Targets can be a `{target: "description"}` dict (including `END` as a key).
- Routing functions **cannot be async** and **cannot be generators**.

Source: `docs/06-api-reference/gates.md`, `docs/03-patterns/02-routing.md`.

---

## Multi-agent composition

Each agent is its own graph; compose with `.as_node()`. An orchestrator gate can loop back for revisions.

```python
researcher = Graph([search, analyze, summarize], name="researcher")
writer     = Graph([draft, refine, format], name="writer")
reviewer   = Graph([check_facts, check_style, score], name="reviewer")

@route(targets=["writer", END])
def review_gate(review_score: float, revision_count: int = 0) -> str:
    if review_score >= 0.9 or revision_count >= 3:
        return END
    return "writer"                         # revise

team = Graph([researcher.as_node(), writer.as_node(), reviewer.as_node(),
              track_revisions, review_gate], name="research_team")
```

Variants: route to one of N specialist subgraphs (`@route(targets=["code_agent", "writing_agent", ...])`), or run independent agents in parallel with `AsyncRunner().run(team, ..., max_concurrency=3)`.

Source: `docs/03-patterns/05-multi-agent.md`.

---

## Streaming

Type-hint `ctx: NodeContext` (auto-injected). `ctx.stream(chunk)` emits a side-channel `StreamingChunkEvent` for live UI — it does **not** change the return value. `ctx.stop_requested` is a cooperative stop.

```python
from hypergraph import node, NodeContext

@node(output_name="response")
async def stream_response(messages: list, ctx: NodeContext) -> str:
    response = ""
    with client.messages.stream(model="claude-sonnet-4-5", messages=messages) as stream:
        for text in stream.text_stream:
            if ctx.stop_requested:
                break
            response += text
            ctx.stream(text)                # emit a chunk for the UI
    return response
```

Consume chunks with a `TypedEventProcessor` (`on_streaming_chunk`) passed as `event_processors=[...]` and match `StreamingChunkEvent`. (`runner.iter()` is PLANNED, not shipped — no runner has an `.iter()` method today; hypergraph ADR 0002 holds the decision. Event processors are the way until it lands.) Stop from elsewhere with `runner.stop(workflow_id, info={...})`.

Source: `docs/03-patterns/06-streaming.md`.

---

## Human-in-the-loop (`@interrupt` + checkpointer)

An `@interrupt` node that returns `None` pauses the run; you resume by passing the value back under `result.pause.response_key`. Only `AsyncRunner` supports interrupts.

```python
from hypergraph import interrupt, AsyncRunner
from hypergraph.checkpointers import SqliteCheckpointer

@interrupt(output_name="decision")
def approval(draft: str) -> str | None:
    return None                              # pause for a human

runner = AsyncRunner(checkpointer=SqliteCheckpointer("./runs.db"))
paused = await runner.run(graph, {"draft": "hello"}, workflow_id="review-1")
assert paused.paused                         # paused.pause.value / .node_name / .response_key
# ...later, possibly another process — same workflow_id resumes from the checkpoint:
done = await runner.run(graph, {paused.pause.response_key: "approved"}, workflow_id="review-1")
```

For multi-turn chat: `shared=["messages"]` accumulates state across the cycle, `entrypoint=` skips the wait node on the first call, `.bind(messages=[], ...)` seeds it, and each turn passes only the new input (state is restored from the checkpoint). Re-running a *completed* `workflow_id` raises `WorkflowAlreadyCompletedError`.

Source: `docs/03-patterns/07-human-in-the-loop.md`.

---

## Real-world recipes

**Evaluation harness** — a cyclic conversation graph nested in a DAG, fanned out over test cases with `runner.map`, then scored. Plain scoring/aggregation functions are called directly via `node.func(...)` outside the graph.

```python
conversation_results = await AsyncRunner().map(
    single_eval, {"test_case": test_cases}, map_over="test_case", max_concurrency=5,
)
report = aggregate_results.func([r["scores"] for r in conversation_results])   # node.func = plain call
```

**Multi-turn RAG** — the inverse nesting: a RAG **DAG** nested inside a conversation **cycle**, with `history` threaded across turns and a gate that ends on end-signals or length.

```python
conversation = Graph([rag_pipeline.as_node(), accumulate_history, should_continue], name="multi_turn_rag")
# driver threads state forward each turn:
state["history"] = (await runner.run(conversation, {**state, "user_input": msg}))["history"]
```

> Doc caveat: `multi-turn-rag.md` shows `result.get("_terminated")`, but no node produces `_terminated` — it's illustrative, not a real field. The real terminal signals are the gate returning `END` and `result.status` (`COMPLETED`/`PAUSED`/`STOPPED`/`FAILED`).

Source: `docs/04-real-world/evaluation-harness.md`, `docs/04-real-world/multi-turn-rag.md`.

---

## Runner / SCC execution semantics

Why seeds apply only on the first iteration, and how a cycle terminates:

- The runner builds a **static plan**: a DAG of strongly-connected components (SCCs). A DAG region runs in one pass; a cyclic region iterates locally until **quiescence** (no node's inputs are fresh) or `max_iterations` (per region, default 1000).
- **Value resolution order: EDGE > PROVIDED (`values`/kwargs) > BOUND (`bind()`) > DEFAULT.** Once a cycle node has an edge value from the previous iteration, the edge value wins over your provided seed — that's exactly why the seed is consumed only on iteration one.
- Capability matrix: `SyncRunner` (sync, cycles, no interrupts), `AsyncRunner` (async, cycles, interrupts), `DaftRunner` (distributed, DAG-only).

Source: `docs/06-api-reference/runners.md`.
