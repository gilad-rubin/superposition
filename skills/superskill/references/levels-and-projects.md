# Levels and projects — what a host configures, names, and multiplies

Three levels, three different questions. Most confusion in host design is one
level doing another level's job.

| Level | The question it answers | Verb |
|---|---|---|
| **Runnable** | what COULD this behavior be? — the factory, the option space | `runnables.register` (once) |
| **Instance** | which named, versioned thing IS this? | `instances.create` (+ transition, when built) |
| **Resolution** | what exactly ran, this time? | `configure()` |

A backoffice "create a KB / create an agent" flow lives at the Instance
level. A product's "the agent" lives at the Resolution level. The Runnable is
never the thing — it is the space of possible things.

## The singleton degenerate case is lawful

An opinionated single-product host may skip the middle level entirely: one
runnable, configured at its scope, no named instance — identity rides the
Resolution plus the scope layer. This is not a violation of the instance
model; it is its zero-catalog case. **A named instance earns existence when
there are two.** A "Create X" button before a second X exists is a form with
exactly one possible submission — ceremony, not capability.

## Projects are scopes

When the same behavior must differ per tenant / topic / corpus, the
runnables stay global — registered once, the shared factories — and each
project is a scope:

```
sp://scope/root
└── <product>
    ├── <project-a>
    └── <project-b>
```

- Per-project **behavior**: a layer at the project scope, folding at
  `configure(scope=project)` — same factory, different answers, and the
  cascade REFUSES caller values that contradict layer-owned fields.
- Per-project **definitions**: instances residing at that scope.
- Per-project **data**: the product's own storage, keyed by project — never sp.
- Project N+1: `scopes.template` an existing project, `scopes.instantiate`,
  change what differs.

The moment project #2 appears is exactly when the adoption thresholds trip
("a second product needs the same spine", "joining questions") and singleton
shortcuts stop being right. Design the scope path for projects on day one —
`<product>/<project>` — because a scope rename later is ledger noise, while
one extra `scopes.create` now is a single record.

## Definition staging and the flip trigger

Config-backed definitions (prompts, schemas, recipes) need two verbs: create
v1, and publish v2+ of the same named thing. While the transition verb is
missing — or before the adoption thresholds trip — the honest interim is:
**files govern, recorded verbatim.** Every `configure()` carries their
content as values, so "which prompt produced this" stays answerable from the
Resolution alone. Flip authority to sp-resident definitions only when new
versions can actually be recorded: **governance that cannot accept a v2 is a
freeze, not governance.** Write the flip trigger into the host repo's canon
so nobody mistakes the interim for the target — and so nobody flips early
and freezes a definition that still changes daily.
