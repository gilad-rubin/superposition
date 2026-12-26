---
name: superskill
description: 'Superposition (sp) integration doctrine for building product hosts (app layers) on the record-and-authority spine — sessions/actors/grants, Decisions and the four record lifecycles, work-order doors, scopes/layers/promote, instances and custody (configure → Resolution), interrupts (park/decide/resume), kind manifests, adoption thresholds. Use when building or reviewing an sp host or app layer, integrating sp into a product (any stack, Python or not), deciding what should be gated versus a plain domain write, wiring agent authority (propose vs perform), designing suggestion inboxes / approval flows / work orders, or when hyperskill hits a host/authority question. sp assumes NO engine: hypster, hypergraph, the Agents SDK, and Phoenix appear only as optional bindings.'
---

# Building a product on the sp spine

**sp is the record-and-authority library of the Superposition workspace.** It
holds exactly two things no engine or telemetry platform can: the exact
identity of things (manifests, versions, pins) and authorized change (grants,
decisions, receipts). Everything else — execution, domain data, traces — is
someone else's, joined by reference. The **Host** is the app layer: the one
caller-owned process that knows both sides and joins them with a page of
visible code. Products adopt sp; nothing runs inside it.

The mantra: **the product declares and runs; sp remembers and authorizes.**

## The laws (each has an ADR — cite them, don't re-derive them)

1. **sp sees consequences, never attempts** (ADR 0009).
   Never in the call path: an agent session of a hundred tool calls touches
   sp zero or once, at the moment of consequence. No proxying, no tool
   interception — ever. Telemetry observes attempts; sp records outcomes.
2. **Enforcement is two server-side layers, never interception.** The door
   check (authenticate credential → check grants → self-explaining refusal,
   optionally deny-with-park), and the read-path backstop (what a product
   serves is FOLDED from authoritative records at the boundary — an ungated
   edit never becomes real, so nothing needs guarding).
3. **Prompts are for manners; servers are for law.** Receipts are written by
   the door the agent must call, never by the agent. Records name the
   credential on the request (`by: agent, under: human` — ADR 0005 lineage),
   never a claim in a parameter. An agent that ignores every instruction
   gets worse UX, not more power.
4. **Records are exhaust, never a gate in front of conversation.** Authority
   is felt as capabilities, not queues. Within grants: act immediately
   (propose-and-resolve in one breath is ordinary). Beyond them: told
   in-flow, keep working in your own layer, the crossing parks without
   blocking anyone. A design that makes a permitted user wait is wrong.
5. **The grant atom is `(actor, act, scope, effect ∈ perform | propose)`**
   (ADR 0005). Roles are named grant bundles — presets, never the mechanism.
   Kind is attribution, not authority; only the human-hand predicate may
   read it.
6. **The sp-free path is law.** Scratch exploration, local runs, and
   provider-only experiments carry zero sp ceremony. Custody begins when a
   thing becomes named, shared, deployed, or evidence-bearing — never
   before.
7. **The Host is templated, never framework-ized** (ADR 0009).
   No wrapper framework owns `main()`: framework the invariant (sp SDK),
   template the variant (each product's joining file, ~a page, severable).

## The four lifecycles (one calculus decides all; the lifecycle is what happens after "allowed")

| Lifecycle | Example | Approving means | Who applies |
|---|---|---|---|
| 1 — definition transition | new prompt / version / schema / KB | a record moves | the Gate |
| 2 — pulled question | "duplicate PDF — replace / keep / skip?" | the answer lands (decision born resolved, perform-only) | the host, later |
| 3 — raised proposal (work order) | "re-run 14 cells, ~$0.40, itemized" | an execution is authorized | the host, later |
| 4 — direct host command | correct a cell, flag, dismiss | — none — | nobody; it just happened |

Lifecycle 4 is the unrecorded majority. **The boundary test** — an act earns
a Decision only when the actor holds propose-but-not-perform, or policy
demands a second actor / a human hand, AND the act is consequential enough
to need durable authorization. **Gate where the risk lives**: identity risk →
the definition; spend/attention risk → the run (grain of consent = the
batch, never the item); correctness risk → the landing. Cheap runs whose
outputs land in a review queue may need no run gate at all.

## Building the Host

The joining file passes FACTS — sp addresses, pins, typed envelopes — never
live objects. sp never imports the engine; the engine never imports sp; the
Host is the one place that knows both, and deleting its sp lines leaves a
running product. Severability is an ARCHITECTURE property — the seam is one
deletable file — and a host may still hard-require the gate at runtime the
way it requires its database: fail at startup, branchlessly.

Reach the references by situation:
- Writing or reviewing host code (doors, bootstrap, custody, value
  placement): [references/host-patterns.md](references/host-patterns.md).
- Deciding what gets a name, a version, or its own scope — backoffice
  creation flows, multi-project/tenant shape, definition staging:
  [references/levels-and-projects.md](references/levels-and-projects.md).
- Running it anywhere — tests, a laptop, a platform:
  [references/deployment.md](references/deployment.md).

A clock, webhook, queue, or user command also belongs on the Host side of this
line. It may start a registered Runnable through the product's ordinary
runner, but it does not turn sp into a scheduler or automation engine. sp is
touched only if the start needs durable authorization or the consequence
needs a record.

Adoption is threshold-gated, never a tax — integrate sp when one trips:
two authority levels exist · a second product needs the same spine ·
joining questions ("approved against which version, by whom") · one inbox
across suggestion species. Below every threshold (one person, one
credential), the sp-free path is the correct recommendation.

## Stack posture

sp assumes no engine, no config library, no telemetry vendor, and no
language — a Host can be a Python process using the SDK or any service
speaking HTTP to the gate. Hypster (config spaces), hypergraph (graph
runtimes + interrupts), the OpenAI Agents SDK (tool-approval pauses), and
Phoenix (telemetry/evals) are OPTIONAL bindings with worked examples in
[references/stack-bindings.md](references/stack-bindings.md) — read the
plain-stack example first; it is the contract the bindings decorate.

## Step 0 — the pre-read ritual

1. **Local canon wins**: the repo's `AGENTS.md`, `CONTEXT.md` (binding
   vocabulary — use its words exactly), and the ADRs touching the area
   (0005 authority, 0006 scopes/layers/edges, 0009 records-not-execution
   with its addenda).
2. **Verify the surface in source before claiming it.** This is a
   multi-agent, fast-moving codebase: [references/sp-api.md](references/sp-api.md)
   is stamped with its verification date and keeps the current
   canon-vs-code holes list at its top — when in doubt,
   `rg -n "def " src/sp/api.py` beats memory.
3. **Design-stage discipline**: argue the happy path. Crash windows, races,
   and retry choreography are OUT OF SCOPE until a design is validated end
   to end — an edge case earns one ticket line, never machinery.

## Review checklist for any sp integration

- Is sp anywhere in a call path or tool loop? (Automatic fail — law 1.)
- Does any receipt depend on an agent remembering to write it? (Law 3.)
- Does a permitted actor ever wait, or re-state chat in a form? (Law 4.)
- Is an apply re-deriving its target set instead of running the frozen,
  shown set?
- Is anything gated that lands in a reviewed queue anyway — or ungated
  where spend/identity risk lives? (Gate where the risk lives.)
- Does a trigger or schedule live in the Host/external service that invokes
  the Runnable, with sp seeing only authorization or consequence? (Putting a
  clock or job runner in sp fails law 1.)
- Does anything configure() per request, or register runnables from startup
  code? (Configure once per pin-set and cache; registration is an explicit,
  convergent bootstrap — host-patterns §10–11.)
- Is a free-text note parked as an interrupt? (park is for resumable work;
  notes are product records until they carry an executable consequence —
  host-patterns §12.)
- Is a machine path, credential, or client recorded as a value — or does a
  space function touch the filesystem? (The four categories, host-patterns
  §13; env reads inside components at call time are fine.)
- Does the joining file exceed ~a page, or does a "shared helper" need
  product-specific config? (Both falsifiers of law 7 — the first is
  evidence to promote patterns, the second evidence you promoted too much.)
- Is a per-item decision spamming an inbox where one batch work-order
  belongs?
- Does serving read anything not folded from authoritative records?
