# The sp SDK surface — verified against `src/sp/api.py`, 2026-07-17; re-swept 2026-07-20

Every verb below was read from source on the stamp date. This codebase moves
under multiple agents: before citing a signature in a design or a build,
re-verify (`rg -n "def " src/sp/api.py`). Known canon-vs-code holes
(2026-07-20 sweep): `sp.use_workspace()` appears in older docs but does NOT
exist — notebooks use `connect()` or `sp.local.sandbox()`; resolutions are
NOT deduplicated server-side (every `configure()` mints a record); the
release/deployment WRITE lifecycle is unbuilt; `uses=` still injects raw sp
records into spaces pre-T26; no transition verb exists for v2+ of an
existing instance.

## Session and identity

- `Credential.from_file(path)` / `Credential.from_env()` — key-file
  credentials; enforcement is server-side only (ADR 0005).
- `World(...).login(credential) -> Session` — the entry point. A Session is
  bound to ONE real Actor; a Host performs governed acts through it.
- `session.at(scope) -> ScopedSession` — same surface, scope pre-bound.
- `session.my_grants()` / `session.permissions(actor_id)` — inspectable
  governance; feed these into agent context / tool-list shaping.
- `session.actors.add(...)` — mint an actor (delegation = principal's
  effective grants ∩ requested, frozen at mint; lineage stamped on every
  act). `session.grant(actor_id, grant)` / `session.revoke_actor(actor_id)`.
- `session.actors.renew_key(actor_id, reason=)` — a new key for a standing
  actor (a lost one); the old key is refused from then on. Needs what minting
  the actor with its grants would need.
- `session.set_actor_alias(actor_id, system=, alias=)` — join external
  identities (telemetry login, OS user).

## Authority — decisions, pending, integrity

- `session.pending() -> [KnownPending | UnknownPending]` — the inbox read
  path; typed proposals render from the registry.
- `session.decide(...)` — resolve a Decision (requires perform; the
  option + typed `answer` land as the application receipt).
- `session.decisions.list(...)` / `.get(id)`; `session.decision(id)`.
- `session.recall(manifest_id, reason=)` — permanently condemn a manifest.
- `session.verify_chain()` — ledger integrity (today chains MANIFESTS only;
  decisions are updated in place).
- `session.interrupts.park(kind=, prompt=, options=, payload=,
  response_key=, resume=, scope=, reason=, source=None) -> Decision` — parks
  a pending Decision with a registry-first resume recipe. `source` is
  OPTIONAL: a paused run's fact or an agent-initiated ask both fit.
- `session.interrupts.resumable(scope=) -> [Decision]` — resolved parks
  whose recipes await an executor. Deciding never executes (ADR 0009); the
  product Host re-runs/resumes.
- Not shipped yet: a first-class work-order entry
  (`session.propose(act, subject, payload)`-shaped) — until it lands,
  agent-raised work rides `interrupts.park` or `instances.propose`.

## Registries — runnables, kinds, instances

- `session.runnable(name, space=fn, ref=, aliases=) -> RegisteredRunnable` —
  LOOKUP-ONLY: one phone-book GET verifying the registered `space_ref` names
  `fn`: by `ref` (its logical name), its `module:qualname` today, or one of
  `aliases` (earlier addresses); Conflict otherwise (ADR 0028). Give every
  runnable a `ref`, so its function can move. Registration is the separate one-time act
  `session.runnables.register(name, space=fn, scope=, ref=)` — never a startup
  side effect; hosts bootstrap explicitly and converge partial runs
  (host-patterns §10).
- `session.register_kind(declaration)` / `session.kind(name)` /
  `session.kinds()` — Kind Manifests: columns, lifecycle states, decision
  schemas, door pointers (doors are DISCOVERY metadata, never invocation —
  ADR 0009).
- `session.instances.create(...)` / `.list(...)` / `.select(...)` /
  `.revise(...)`; `.propose(kind=, name=, using=, values=, reason=,
  scope=) -> Decision` — intent-first: even a perform-holding actor gets a
  pending Decision; nothing applies until `decide()`.
- `InstanceHandle`: `.address` / `.ref` / `.at(version)` / `.at_tag(tag)` /
  `.pin()` / `.write_pin()` / `.current()` / `.history()` / `.doors()` /
  `.decide(...)` / `.retire_case(golden_id, reason=)`.

## Custody and running (the Host's side)

- `registered.configure(scope=, values=, uses={name: handle/ref/version})
  -> Configured` — the custody act: applies the layer cascade exactly here
  (deeper layers win per-field; caller values fill unowned fields) and
  mints the Resolution with folded layer versions as provenance. Serving
  never folds ad hoc. Scope-less configure mints an anonymous resolution.
  `retirable=[path, ...]` names the settings of a part that may be switched
  off: one the space does not reach is skipped, with the scope and the folded
  layers kept (`folded` still states it); a tried value is never skipped.
  `Reading.runnable(...).rebuild(..., retirable=)` takes the same.
- The returned `Configured` carries the Resolution manifest and the native
  runtime — the caller runs it with any runner, wherever they are. sp never
  executes (ADR 0009). `CapturedRun` carries the recorded outcome.
- `configure()` mints a NEW Resolution EVERY call — no server-side dedup
  (caching recipe: host-patterns §11). Every space parameter after the
  Hypster context is a `uses=` binding name, and pre-T26 the space receives
  the raw `InstanceVersion` record (interim placement of pins: host-patterns
  §13).
- Engine stamping: hypergraph runtimes come back pin-instrumented when the
  World holds a bridge (`with_processors`); non-Graph runtimes (an Agents
  SDK agent) come back untouched — their runs are stamped by passing
  `bridge.run_hooks(resolution=…, content=…, end_user_id=…, composed_from=…)`
  to the SDK runner. Put that hook construction behind ONE host door.
- Refusals arrive typed: `ApprovalRequired` carries the parked Decision;
  `AuthorizationRefused` names actor/act/scope/missing; `StaleSubject`
  carries current vs pinned. Relay them typed.
- `session.resolve(...)` — resolve recorded values; `session.explore(...)`
  — read-only exploration; `session.list_resolutions()`.
- `session.trace(trace_id)` / `session.traces(resolution)` — join telemetry
  by reference; `session.live(name) -> LiveDeployment` — a deployment name
  folds to exactly one release from applied decisions (ADR 0002).

## Scopes, layers, edges (ADR 0006)

- `session.scopes.list()/create(parent=, path=, reason=)/rename(...)/
  template(scope=, reason=)/instantiate(...)` — creating a scope is itself
  a gated act.
- `session.layers.create(...)/set(...)/seed(...)` — sparse per-scope
  overrides.
- `session.edges.track(...)/pin(...)/repoint(...)/list(scope=)` —
  cross-layer references; an upstream release parks an upgrade suggestion
  at a Pin edge's scope. Track follows a tag (`kind/name@tag`) an older store
  already holds; nothing moves tags any more, so pin in a new one.

## Judgment

- Gold sets, rubrics and labels are ordinary gated documents. A `test-set`
  holds its cases as the `items` of its content: publish the next version, or
  `handle.propose(content=, reason=)` it for a person to decide ("case" is
  the surface word; records say golden). `session.test_set(manifest_id)`
  reads the cases, `handle.retire_case(golden_id, reason=)` drops one.
- Evaluation results belong to the product. `session.group_evaluations(...)`
  groups the ones it hands in by effective configuration.
- `session.query(filter)` — the generic typed read seam (record filters).
