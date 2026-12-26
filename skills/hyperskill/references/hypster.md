# Hypster — API surface + idioms

Part of the `hyperskill` skill; architecture/judgment in [../SKILL.md](../SKILL.md).
Verified against source v0.7.0 + 2026-07-07 (`src/hypster/hp.py`,
`src/hypster/schema_field.py`); docs:
<https://gilad-rubin.gitbook.io/hypster> (agent text: `llms-full.txt`).

**The one rule that matters:** a config function is a FACTORY — first param
`hp: HP`, returns the constructed runtime object (a component, a `Graph`, an
agent), never a passive spec/plan/dict to be parsed later. You never construct
`HP` yourself — `instantiate`/`explore`/`interact` do.

## Top-level functions

| Call | Purpose |
|---|---|
| `instantiate(func, *, values=None, on_unknown="raise", **kwargs) -> T` | Run a config function; `**kwargs` forward to it as plain Python args |
| `instantiate_with_params(func, ...) -> InstantiationOutput` | Same + `.params`: the JSON-safe selected values (the pin/replay sidecar) |
| `explore(func, *, values=None, return_schema=False, **kwargs)` | Trace without side effects; `return_schema=True` → `ConfigSchema` tree — what config-form UIs render |
| `interact(func, ...)` | Live notebook widget session (`viz` extra) |

`on_unknown="raise"` (default) fails loudly on `values=` keys never reached —
typos AND keys targeting untaken branches — with did-you-mean suggestions
(top-3, similarity ≥ 0.6). `"warn"`/`"ignore"` for notebook iteration.

## HP calls

| Call | Essentials |
|---|---|
| `hp.int / hp.float` | `(default, *, name, min=, max=, strict=, allow_none=, hpo_spec=, description=, metadata=)` |
| `hp.text` | `(default, *, name, multiline=False, ...)` — `multiline=True` tells UIs to render an editor |
| `hp.bool` | `(default, *, name, ...)` |
| `hp.select` | `(options, *, name, default=, options_only=False, ...)` — options list OR dict (below) |
| `hp.multi_select / multi_int / multi_float / multi_text / multi_bool` | list-valued variants (`allow_none` only on `multi_select`) |
| `hp.nest` | `(child, *, name, values=None, metadata=None, **kwargs)` — child params become `name.param`; `metadata=` lands on the GROUP schema node (UI hints); `**kwargs` forward as plain Python args (how runtime objects pass down) |
| `hp.rules` | `(*, when: list[FieldSpec], then, name, combinators=, default=)` — WHEN/THEN policy as a config value |
| `hp.schema` | `(*, name, default: list[SchemaField])` — typed field definitions as a config value |
| `hp.collect` | `(locals(), exclude=[...])` — build the return dict from locals |

Key semantics:

- **`options_only=True` makes a select a hard enum** — a value outside the
  options raises, naming the allowed set. Use it for anything whose retired
  values must fail loudly instead of falling into an `else` branch.
- **Dict-backed select**: `hp.select({"small": {...}, "large": {...}}, ...)` —
  selected params record the JSON-safe KEY; the config receives the mapped
  VALUE. The standard way to keep runtime objects out of replay logs.
- **Values normalize both ways**: `{"child.title": x}` ≡ `{"child": {"title": x}}`.
- **Conditional config is just Python**: an option list may depend on an
  earlier param's value via ordinary `if`; keys into the untaken branch are
  handled by `on_unknown`.
- **`functools.partial(config, env="prod")` IS a config function** —
  `inspect.signature` sees through it. The idiom for pre-binding execution
  kwargs; use it instead of no-op wrapper configs.
- **Pin + replay**: `run = instantiate_with_params(cfg)`; save `run.params`
  (JSON-safe); `instantiate(cfg, values=run.params)` replays deterministically
  — this is what an instance registry snapshots.

## `hp.rules` — policy as data

Conditions come from `hypster.field` specs (`field.select/multi_select/bool/
int/float/text(..., name=...)`); a spec builds `Leaf`s via
`.eq/.neq/.is_in/.not_in/.is_true/.is_false/.gt/.lt/.contains`, combined with
`And/Or/Not`, paid off with `.then(payload)`:

```python
from hypster import HP, field
audience = field.select(["reader", "editor"], name="audience")
prompt   = field.text(name="prompt", multiline=True)

def config(hp: HP):
    return hp.rules(when=[audience], then=prompt, name="prompt_rules",
                    default=[audience.eq("reader").then("Use plain language.")])
```

Returns real `Rule` objects; selected params are JSON dicts (free round-trip).
The explore schema carries `field_specs`/`then_specs`/`combinators` — exactly
what a rule-builder UI renders. Use for policy a user should edit without code
changes: conditional prompts, conditional requirements, conditional routing
payloads.

## `hp.schema` — typed field lists as config

`SchemaField(key, value_type: "text"|"enum"|"number"|"date", description,
label, multi_valued, possible_values, unit, required=False)`, with
`.to_json_schema()` (one field → a JSON Schema property, ready for a
structured-LLM call) and `.to_dict()/.from_dict()`:

```python
from hypster.schema_field import SchemaField
def config(hp: HP):
    return hp.schema(name="extraction_fields", default=[
        SchemaField(key="invoice_number", value_type="text", label="Invoice Number"),
        SchemaField(key="total_amount", value_type="number", unit="USD"),
        SchemaField(key="status", value_type="enum", possible_values=["paid", "unpaid", "overdue"]),
    ])
```

Use whenever "which fields, what types, what vocabulary" should be a
versioned, UI-editable VALUE rather than a hardcoded contract class:
extraction targets, curated-metadata contracts, form definitions. The explore
schema records `kind="schema"` + `field_specs` metadata — a form UI renders it
for free. NOTE: `SchemaField` (output/extraction fields) ≠ `FieldSpec` (rules
condition vocabulary) — no shared code path; don't conflate.

- **`required: bool = False` lives ON the field itself** (not a parallel
  `required_fields` list elsewhere in config) — round-trips through
  `to_dict()`/`from_dict()` (so a snapshot pin carries it) but is deliberately
  NOT emitted by `to_json_schema()` (JSON Schema expresses required as an
  array on the PARENT object; a schema assembler reads the flag per field and
  builds that array itself). A consumer gating on requiredness (a curation
  gate, a publish-blocker check) reads `field.required` directly — renaming
  the field can never orphan its requiredness in a second, unsynced list.

## One-liners (odd ones included)

1. Hard enum: `hp.select([...], name="model", options_only=True)`.
2. Pin + replay: `instantiate(cfg, values=instantiate_with_params(cfg).params)`.
3. Dict-backed select: JSON-safe logs, rich runtime values.
4. UI-editable extraction fields: `hp.schema(...)`.
5. UI-editable conditional policy: `hp.rules(...)`.
6. Nested override: `instantiate(pipeline, values={"retriever.top_k": 10})`.
7. Multiline prompt for UIs: `hp.text(..., multiline=True)`.
8. Notebook-friendly strays: `on_unknown="warn"` (did-you-mean hints).
9. Pre-bound execution args: `instantiate(functools.partial(cfg, env="prod"))`.
10. Return-dict shorthand: `return hp.collect(locals(), exclude=["helper"])`.
11. HPO: `hpo_spec=` on int/float/select + the Optuna adapter (`docs/reference/optuna-hpo.md`).

## Docs pointers

Nav: `docs/SUMMARY.md`. Highest-value pages: `reference/api.md` (one-page
reference — everything EXCEPT `hp.schema`), `in-depth/hp-call-types/rules.md`
(the rules deep dive), `in-depth/values-and-overrides.md`, `in-depth/nest.md`,
`how-to/create-a-replayable-config.md`, `reference/optuna-hpo.md`.

Doc gaps closed 2026-07-06 (PRs #72/#73/#75): `hp.schema`/`SchemaField` have
a full page + api.md section; `hp.nest(metadata=)` is in `in-depth/nest.md`;
FieldSpec has a method/operator table in `rules.md`; `functools.partial`,
conditional options, and custom `metadata=` have worked sections. Behavior
change (PR #76): FieldSpec condition methods now VALIDATE against the
field's declared operators (out-of-vocabulary raises naming the allowed
set); raw `Leaf(...)` stays unrestricted as the escape hatch.
