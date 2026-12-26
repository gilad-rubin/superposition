# Sources, docs, and conflict resolution

Read this when you need primary docs, want to resolve a contradiction, or are
updating this skill. Prefer current repo canon over anything here when they
disagree.

## Library docs (git + GitBook)

### Hypster
- Repo: <https://github.com/gilad-rubin/hypster> (branch `master`)
- Docs tree: <https://github.com/gilad-rubin/hypster/tree/master/docs>
- GitBook: <https://gilad-rubin.gitbook.io/hypster> · agent text: <https://gilad-rubin.gitbook.io/hypster/llms-full.txt>
- API reference: <https://github.com/gilad-rubin/hypster/blob/master/docs/reference/api.md>
- Defining a config space: <https://github.com/gilad-rubin/hypster/blob/master/docs/getting-started/defining-a-configuration-space.md>
- Instantiating: <https://github.com/gilad-rubin/hypster/blob/master/docs/getting-started/instantiating-a-configuration-space.md>
- Best practices: <https://github.com/gilad-rubin/hypster/blob/master/docs/in-depth/basic-best-practices.md>
- Nesting: <https://github.com/gilad-rubin/hypster/blob/master/docs/in-depth/nest.md>
- Values & overrides: <https://github.com/gilad-rubin/hypster/blob/master/docs/in-depth/values-and-overrides.md>
- In the repo, start with `AGENTS.md`, `CONTEXT.md`; the public API surface is `src/hypster/hp.py`

### Hypergraph
- Repo: <https://github.com/gilad-rubin/hypergraph> (branch `master`)
- Docs tree: <https://github.com/gilad-rubin/hypergraph/tree/master/docs>
- GitBook: <https://gilad-rubin.gitbook.io/hypergraph>
- Install: `uv add git+https://github.com/gilad-rubin/hypergraph.git`
- What is Hypergraph: <https://github.com/gilad-rubin/hypergraph/blob/master/docs/01-introduction/what-is-hypergraph.md>
- Hierarchical graphs: <https://github.com/gilad-rubin/hypergraph/blob/master/docs/03-patterns/04-hierarchical.md>
- Caching: <https://github.com/gilad-rubin/hypergraph/blob/master/docs/03-patterns/08-caching.md>
- Batch processing: <https://github.com/gilad-rubin/hypergraph/blob/master/docs/05-how-to/batch-processing.md>
- LLM integration: <https://github.com/gilad-rubin/hypergraph/blob/master/docs/05-how-to/integrate-with-llms.md>
- Test without framework: <https://github.com/gilad-rubin/hypergraph/blob/master/docs/05-how-to/test-without-framework.md>
- Graph API / InputSpec / Runners: <https://github.com/gilad-rubin/hypergraph/tree/master/docs/06-api-reference>
- Guiding principles: <https://github.com/gilad-rubin/hypergraph/blob/master/docs/07-design/guiding-principles.md>
- In the repo, start with `AGENTS.md`; the export list `src/hypergraph/__init__.py` is the capability map

### Hypercache
- Repo: <https://github.com/gilad-rubin/hypercache>
- Docs tree: <https://github.com/gilad-rubin/hypercache/tree/main/docs>
- Quickstart: <https://github.com/gilad-rubin/hypercache/blob/main/docs/quickstart.md>
- API: <https://github.com/gilad-rubin/hypercache/blob/main/docs/api.md>
- Design (why `config=` beats magic methods): <https://github.com/gilad-rubin/hypercache/blob/main/docs/design.md>
- In the repo, start with `AGENTS.md`, `README.md`

### Superposition (`sp`) — the host/authority layer (not this skill's ground)
- Repo: <https://github.com/gilad-rubin/superposition> — start with
  `CONTEXT.md`, `CLAUDE.md`, and the `superskill` (its references carry the
  verified sp API surface and host patterns).

## Per-library API references (in this skill)

[hypster.md](hypster.md) · [hypergraph.md](hypergraph.md) ·
[hypercache.md](hypercache.md)

## Conflict-resolution order

When sources disagree, resolve in this order and keep the disagreement visible
rather than smoothing it away:

1. The newest explicit user comment.
2. The current repo's canon (`AGENTS.md`, `CONTEXT.md`, ADRs).
3. Older repo docs.
4. Archived / historical references — contrast only, never the default.

Deliberate per-repo deviations exist (some repos exclude whole libraries on
purpose). Each repo's own `AGENTS.md` states its exceptions; respect them over
this skill and do not "fix" them.

## Open questions this skill intentionally leaves to the repo

Decide these per repo from local canon; don't invent a global rule:

- Whether a disabled cache config returns `None`, a disabled policy, or an
  always-present service in disabled mode.
- Exactly what owns the embedder (KB, index adapter, or an injected component)
  and how update/delete/versioning span KB truth vs. the derived projection.
- When prompt-building should be a node vs. a component method vs. a nested
  graph.
- How much of a conditional-prompt / rules system belongs in a reusable
  package vs. staying design context (latest direction: rules own
  conditionals, Hypergraph owns flow).
