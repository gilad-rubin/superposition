# Host patterns — the app-layer recipes

The Host is the composition root: the one process that knows sp AND the
engines AND the domain tables, joined by ~a page of visible code passing
facts (addresses, pins, typed envelopes), never live objects. Every recipe
below is stack-agnostic — the same shapes work from a Python SDK host or any
service speaking HTTP to the gate.

## 1. One afternoon, all four lifecycles (the proportions to design for)

```
14:02  fix a cell value, one click ......... L4 direct command   sp: —
14:05  flag two suspicious cells ........... L4 direct command   sp: —
14:11  duplicate PDF parks in the PRODUCT's own table (waiting
       lives in the domain, never in sp)
14:30  human clicks "replace" .............. L2 pulled question  sp: 1 born-resolved decision; host applies
14:40  agent: "re-run 14 cells, ~$0.40,
       itemized — go?"  human: "go" ........ L3 work order       sp: 1 decision + receipt; host runs the FROZEN set
14:40–15:10  the agent's ~80 tool calls ......................... sp: — (telemetry sees all)
16:00  nightly agent (propose-only) parks a prompt change (L1
       entry) and a 40-cell backfill (L3) — nobody waits
18:30  ONE inbox shows both species; approve → gate applies the
       version (nothing runs) / worker picks up the backfill
```

Design to these proportions: ~100 unobserved acts per recorded consequence.
If your integration touches sp more often than that, you are proxying.

## 2. The work-order door (propose/apply with a frozen set)

The incident-proof shape for "agent suggests running on these items."
Consent binds to the exact shown set; apply never re-derives it.

```python
@app.post("/api/work-orders")                 # the agent's dry-run
def propose(req):
    actor = authenticate(req)                 # whose key is calling?
    return db.save_frozen_set(req.targets, req.estimate, by=actor)

@app.post("/api/work-orders/{id}/apply")      # the "go"
def apply(id, req):
    actor = authenticate(req)
    order = db.get(id)                        # the SAME frozen set — never re-queried
    gate.check(actor, act="extraction.run")   # 403 if not allowed
    gate.record(actor, approved=order)        # the receipt — written by the DOOR
    worker.run(order.targets)                 # the product's worker, never sp
```

Laws embedded here: receipts by the door, never the agent (an agent that
skips straight to `apply` still leaves the receipt — there is no other
door); the grain of consent is the batch (one decision over an itemized
set, never N per-item decisions — that is an inbox denial-of-service);
whether the world moved since propose-time is the HOST's discovery at apply
time, never the gate's. Without sp, `gate.record` is a row in the product's
own store; with sp it is one HTTP call and the row joins the shared ledger.
The agent never knows the difference.

## 3. Deny-with-park (the refusal that keeps working)

```
agent calls: change_prompt(...)
→ 403 { reason: "requires 'do' on shared-config; you hold 'suggest'",
        parked_as: "suggestion #123 → owner's inbox" }
agent → user: "I can't change the shared prompt — that's the owner's call.
               I filed it as a suggestion; meanwhile I applied it to YOUR
               workspace so your next runs use it."
```

Three moves in one refusal: self-explaining (the agent can relay it
honestly), productive (the denied act parks as a pending decision instead
of dying), and non-blocking (the actor's own layer is theirs to change now
— `layers.set` at their scope; the same act at the shared scope waits).
Authority is felt as capabilities, never as queues.

## 4. Permissions-shaped agents

Two layers, deliberately separate:

- **Knowing (manners, optional)**: at session start, `permissions(actor)`
  into context — or bluntly, authority-shaped tool lists: the student's
  agent holds `suggest_prompt_change` where the owner's holds
  `change_prompt`. The lane is visible before anyone tries.
- **Enforcing (law, unconditional)**: the door check on every consequential
  verb, plus the read-path backstop (§5). Prompts are for manners; servers
  are for law.

## 5. The read-path backstop (why no proxy is ever needed)

```python
def live_extraction_prompt():
    return gate.effective("extract-agent/prompt")   # folded from approved records only
```

What the product serves is folded from authoritative records at the
boundary (`configure(scope=...)` applies the cascade; `live(name)` folds a
deployment from applied decisions). An ungated edit — a file on disk, a
rogue row — never becomes what customers hit, because unapproved means
unread. Enforcement by read path, not interception: this is the reason sp
never needs to see a tool call.

## 6. Who the record names

The credential on the request, never a claim in a parameter. An agent
acting inside Maya's session stamps `by: agent, under: maya` (ADR 0005
lineage, denormalized on every record). Where a human finger must press —
per act × scope — that is the human-hand predicate: the chat path is
refused there and only the card's button satisfies it. Every agent actor
names a Sponsor; offboarding the sponsor revokes its whole mint lineage.

## 7. With / without sp — the honest adoption ladder

- **Reviewer-with-authority chatting with their agent** (the common case):
  identical UX either way; sp's delta is one receipt row. Small value —
  say so.
- **"Students can't change the prompt"**: unwritable with a shared
  credential; with sp it is a grant row. The whole value.
- **"What changed this month and who said yes?"**: archaeology across
  chat logs and N homemade tables vs one query.

Thresholds that justify integrating (any one): two authority levels · a
second product needing the spine · joining questions across records · one
inbox across suggestion species. Below all of them, recommend the sp-free
path — custody begins when things become named, shared, deployed, or
evidence-bearing.

## 8. Anti-patterns (each is an automatic review flag)

- sp in a tool loop or middleware chain (proxying — ADR 0009 violation).
- An agent prompt instructed to "remember to log the receipt."
- Apply re-deriving its target set from a live query (stale flags swept into an
  approved batch).
- A permitted user waiting on an inbox, or re-typing chat into a form.
- Per-item decisions where one batch work order belongs.
- Gating cheap runs whose outputs already land in a reviewed queue —
  double ceremony; gate where the risk lives (identity → definition,
  spend → run, correctness → landing).
- Domain bytes or framework state (checkpoints, RunState) stored in sp;
  waiting states stored in sp (waiting lives in the engine/product; sp
  holds the decision).
- A "shared host helper" that needs product-specific config (not
  invariant — keep it in the app), or a joining file over ~a page
  (promote patterns to the SDK — the graduation law).

## 9. Configuration form → operation (creation surfaces)

The body test decides the surface: config-backed = born whole in one record
write (plain form; zero-step degenerate case); state-backed = becomes whole
over time (the full grammar below). The KIND declares which — the UI never
hardcodes per product.

```
Edit time    provisional live CHECK — metadata on the field names a host
             check (code register: check/CHECKS/useCheck; "live
             inspection" is the doc-register umbrella); debounced;
             fact+intent wording ("Existing
             index found — compatibility checked on Create"), never bare
             "Available"; ready / planned / blocked
Submit time  the server validates the exact submitted values
Act time     fresh-check immediately before effects — NEVER trust a
             cached green
Form         owns correctable pre-birth values
Operation    owns post-birth setup failures (born-first: the object
             exists, "setup needs attention", nothing erased)
Stepper      renders actual executor events only — never invent progress
```

Boundaries that keep it honest: explore()/config spaces stay PURE (zero
network — inspection is a parallel host channel); the Gate holds identity
and authority only; the HOST runs inspectors and the creation graph
(`inspect(inspector, values)` + `run(operation, values)` as typed host
commands, per ADR 0004's live-pane family). Same grammar covers document
ingestion — one lifecycle vocabulary, never a shared ingestion engine.

## 10. Convergent bootstrap (registration is never a startup side effect)

Lifespan looks up: `session.runnable(name, space=…)` verifies the space ref;
NotFound ⇒ fail startup loudly, naming the bootstrap door. A guarded,
explicit bootstrap performs the one-time acts — and CONVERGES: every step is
check-then-create (scope, registrations, seed layer), so a partial earlier
run completes instead of wedging. Refuse as already-ran only when the
COMPLETE expected state exists. Startup that registers keeps a typo'd deploy
one restart away from minting registrations nobody decided on — lookups are
the whole of lifespan's authority.

## 11. Configure once per pin-set — the gate does not dedupe

Every `configure()` mints a NEW Resolution record (verified 2026-07-20). A
host that configures per request is spamming the ledger and breaking the
~100-acts-per-record proportion. Configure at boot for each distinct
pin-set, cache the `Configured`, run its runtime many times; re-configure
only when values or pins actually change (an experiment, a new release).

## 12. Park is for resumable work; notes are product records

`interrupts.park` demands the full contract — prompt, options, payload,
response_key, and a runnable-resume recipe — because it exists for work an
executor can RESUME. An agent's free-text note ("a unit tool would help")
has no resume target: it lives in the PRODUCT's own suggestion records with
open/dismiss, and graduates to an sp decision the day it carries an
executable consequence (a work order over a frozen set).

## 13. The four value categories, applied (pre-T26 posture)

- `values=` — behavior identity; recorded. The test: "would two machines
  with different values here produce different RESULTS?" No ⇒ it is not a
  value.
- Definition pins — identity; until the pin-only materializer lands (T26),
  record them AS values (`{"schema_pin": "kind/name@vN"}`) and let the host
  resolve content — `uses=` currently injects raw sp records into spaces.
- Host resources — credentials, clients, cache DIRECTORIES: env-read at
  CALL time inside components is fine; file I/O inside a space function is
  the smell; and a machine path recorded as identity is pollution (the
  classic miss: a cache root as an hp value).
- Run inputs — per-call data, through the runner, never the record.
