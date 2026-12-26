# Superposition

**Superposition** is the workspace around a native AI stack — ingestion, retrieval, chat, evaluation, and review connected over one record spine, composed by each product's own Hosts and surfaces. **sp** is its record-and-authority library: it holds what the other categories (configuration spaces, runnable engines, telemetry/eval platforms) structurally cannot — exact identity of things, and authorized change. The **Gate** is sp's durable authority module; a **Host** is any caller-owned process that composes the native stack and owns execution. sp is central by reference, never by containment: nothing runs inside it, and nothing native crosses into it.

## Language

Two registers share this language. Records keep their canon nouns everywhere —
Resolution, Decision, Scope, Layer, Grant. Public API **verbs** use the plain
register: words a domain expert would say aloud (configure, propose, decide,
add, release, pin, track, upload). Terms of art like *mint* and *fold* belong
to docs and internals, never to a public signature.

### Registries — the phone books

**Runnable**:
A registered, named, invocable definition: code reference, optional configuration space, input signature. Listable before it has ever run.
_Avoid_: task, pipeline, job

**Instance**:
A registered, named thing born from a space — a KB, an agent, a test set, a product variant. Accumulates versions over its life. Every kind belongs to one of three families: **config-backed** (named identity, no durable state — an agent, an eval composition; creating one saves a named point in a config space, v1 exists immediately, no run), **document-payload** (its content is the version — a layer, a test set, a rubric; each publish is the next version) or **state-backed** (identity plus durable state — a KB; creating one runs the kind's creation operation, a recorded run). A state-backed instance's version is a deliberate shape change; its content revision is a run-time stamp, never the version identity.
_Avoid_: asset, object

**Actor**:
A registered identity holding a credential, of kind human or agent — the species of the credential, never its authority. Aliases map it into external systems (telemetry login, OS user, API key). Every record's `by:` field points at one. Authority comes from grants; kind's only policy consumer is the human-hand predicate.
_Avoid_: user, member

**Judge**:
A contract, not a kind: anything that reads records and writes verdicts is a judge. Fulfilled by a human actor working a queue (verdicts source: human), an agent credential running a judging harness (source: machine, chain recorded), or — most commonly — an in-process judge runnable whose identity is its resolution pin (`judge_resolution`), with no credential at all.
_Avoid_: judge as an actor kind, evaluator class

### Records — the facts

**Manifest**:
The one stored record kind: an immutable, content-addressed statement "subject X was exactly this" — subject, kind, effective state, digests of every material, provenance edges. Resolution, instance version, and release are roles of a manifest, not separate record kinds; only the vocabulary distinguishes them, never the storage. No manifest mechanism may require git — materials are referenced by digest, whatever store holds them.
_Avoid_: bundle, snapshot (as record names)

**Resolution**:
The frozen record of one instantiation: chosen values, defaults filled, branches taken, pins to dependencies, and each value tried as a trial. Created by the instantiation itself, never assembled by hand; never records a resource. A manifest in its config role.
_Avoid_: variant (collides with Product Variant), config, build

**Resource**:
A live object the Host hands a Space by name when it configures, explores, replays or rebuilds it — a model client, a lane, an opened corpus (ADR 0019). Every parameter of a Space after its Hypster context that is not typed `InstanceVersion` is one. It reaches the runtime and never the Resolution: identity names it and never reads it, so the same code and values give the same record whichever objects the Host built.
_Avoid_: dependency, injection, part (as sp words)

**Trial**:
A value tried for one Resolution alone (`configure(trial=…)`, ADR 0019): it wins over a layer's committed value, the Resolution records it as tried beside the folded one, and no layer moves.
_Avoid_: override (a layer's word), experiment value, draft value

**Instance Version**:
One immutable state of an instance, created by an applied change; carries parent, author, reason, and the authorizing decision when one was required. A manifest in its content role.
_Avoid_: snapshot, revision

**Verdict**:
One actor's structured judgment about one exact subject under one exact rubric version. An observation — it changes nothing by itself. sp has no verdict record of its own: the product keeps its labels, as ordinary gated documents or in its own store.
_Avoid_: feedback, score, annotation (platform words)

**Decision**:
A gated transition record: proposal, options, required authority, resolution (who/why), application receipt. A manifest-transition decision binds the exact starting and proposed manifests — approving against a subject that has since moved refuses to apply. A pulled-question decision (a question answered where it lives, in an engine's own table) instead records the question's opaque provenance; whether the row has since moved is the host's discovery at apply time, never the gate's. Authorization and application are two separate recorded facts. An unresolved decision *is* the waiting state — and a pulled question's waiting state lives in the engine, so its decision is born already resolved.
_Avoid_: approval, change request

**Recall**:
A decision kind that permanently condemns a manifest ("this release gives wrong guidance — never deploy it again"). Rollback moves production off it; recall keeps it off: the gate refuses any future decision proposing a recalled manifest.
_Avoid_: blacklist, invalidation (as record names)

**Run**:
One execution. Lives as a telemetry trace carrying pins; not a table of its own.
_Avoid_: invocation, call

**Operation**:
The durable coordinator row for the minority of work that must survive crashes, resume, or wait on a decision. Ordinary runs never get one.
_Avoid_: workflow, task

### Composition and identity

**Space**:
A plain function describing a family of possible configurations — choices, defaults, conditional branches. Instantiating it returns real objects.

**Pin**:
An immutable reference from a run or record to the exact resolution and instance versions it used. A run pins one point in each of the three spaces: code, config, content.

**Built object**:
What a Space returns that the engine has no shape for and whose state is not all values (an Agents SDK agent: its tools refer back to themselves, its client holds a pool), as opposed to a hypergraph `Graph` or a plain value. It is identified by the Space that built it and its class: its Resolution's values, content bindings and named resources say what it holds (ADR 0021).

**Minted**:
Said of a record created by the act itself — the instantiation writes the resolution, the gate write stamps the actor. The opposite of a hand-assembled label.

**Release**:
A sealed, ready-to-run bundle pinning one point in each space, with its artifacts retained so rollback never rebuilds. A manifest in its deploy role — its materials are other manifests (code, config, content). Content here means AUTHORED content — prompts, instructions, layer overrides. Domain state (a KB's corpus) is never release content: it keeps flowing under its own gates after a ship; a run may stamp the revision it served, and that stamp is the domain system's own optional, opt-in fact — some dependencies (an external API) have no revision history at all, and absence stays honest. A release may also seal the **sealed build** of each runnable it holds: that runnable's build record of exactly the release's selection, every value it read with defaults included, so a rebuild on later code states those values and names what moved (`Moved`) instead of taking a moved default (ADR 0026).
_Avoid_: materialization, AgentRelease, corpus-as-release-content

**Deployment**:
A name customers hit; resolves to exactly one release by folding the applied decisions for that name — there is no stored pointer to edit or drift. Moved only by a decision; resolved once per run, at the boundary. It lives at one scope (a workspace's), placed by its first proposal: every proposal and decision for it is checked there (ADR 0020).
_Avoid_: environment, live label

### Content and retrieval

**Content Collection**:
The durable source material and required human metadata from which queryable projections can be rebuilt. It may exist without a search index and is therefore not yet a Knowledge Base.
_Avoid_: zero-index KB, document store

**Knowledge Base**:
A Content Collection paired with at least one named Search Index. At least one index is declared at birth, though none may be available yet while its projections are being prepared.
_Avoid_: content collection (when queryability is promised), corpus

**Search Index**:
A named, rebuildable query projection of one Content Collection. A logical root into the shared derivation graph — it owns its identity, its Resolution reference, and its query binding; never documents, and never the storage of shared derivations. Building one never makes it live (serving belongs to the Retrieval Profile). Availability belongs to an item-index pair; an index failure never removes or invalidates the accepted source item. Record type: SearchIndexRecord (being named is a property, not the kind).
_Avoid_: Search Profile, vector store, NamedIndex, "the index" for its storage

**Materialization Branch**:
One Search Index's lineage map from its Content Collection through its recipe — a set of references to materialized work, shared where recipes and upstream lineage match, exclusive from the first divergent step. It owns edges, never cells.
_Avoid_: per-index copy, stage-table chain

**Materialized Artifact**:
One stored derived column or child table at one grain. Owned by nobody: kept while any live Search Index can reach it, deletable only when unreachable from every one — ownership is computed from reachability, never stamped (the Materialize/OCI/Nix/DVC law). Removing a document is the other direction: the Content Collection's delete cascades that row through every branch.
_Avoid_: owner_index_id, index-owned column, cache entry

**Query Index Spec**:
The low-level query surface over a branch's final text/vector columns — built on the projection, never the projection itself.
_Avoid_: calling this "the index" in records

**Retrieval Profile**:
A named query policy choosing one or more Search Indexes and the query-time behavior over them. It says how a consumer searches; it is not an index and does not own content. Serving changes by one explicit pointer act — build → verify → switch → retire (the alias law); "live" is derived from being pointed at, never stored on an index.
_Avoid_: index, default index, is_live flag

### Authority

**Scope**:
A registered record (`sp://scope/…`) with a display path and a nullable parent — the node grants, decisions, and instances attach to. Grants and records store the scope id, never the path string, so renames are one field edit and history stays joined. Hierarchy is live (PRD 0013): scopes are created under parents, and serving folds layers along the root→leaf path. Creating a scope is itself a gated act.

**Layer**:
An ordinary registered instance attached to a scope node, holding that node's sparse config/instruction overrides. Serving resolves the cascade by walking the scope path root→leaf and folding layers per-field — overrides win, everything untouched keeps flowing from below. Never copies.

**Track / Pin / Seed**:
The three modes a cross-layer reference can carry, chosen per edge. **Track** — reference a tag (`helpdesk@prod`); an existing store's track edges still read and fold, but no act moves a tag any more, so a new one is refused. **Pin** — reference a version (`helpdesk@v7`); nothing moves, and an upstream release parks an upgrade suggestion at your scope for your owner to decide. **Seed** — create-from with provenance; a new identity that never hears from upstream again. Pinning costs no duplication — records are content-addressed; copy semantics over link storage. Only registered things participate: an ephemeral resolution has no name, so no edge can point at it.
_Avoid_: symlink, hard copy, fork (except for deliberate new-operation forks at the code plane)

**Variant** (long form: Product Variant):
A scope node plus its attached layer and native content — one named deployment of the product (a workspace: Beacon, Atlas) with its own documents, its own overrides, its own releases. Owned by someone, evolving for months. Variants diverge by configuration, never by copy-pasted code; a genuinely different flow is a new registered operation, a visible fork on the record.
_Avoid_: tenant, client copy

**Sub-part**:
A conditional content page inside a variant, activated by context (station, document type, user role).

**Permission Template**:
A named set of rights (acts and their effects) for people who need the same things — End user, Admin — given at a scope as plain Grants (`template.at(scope)`). Nothing records which template a grant came from: an actor holds grants, never a saved role, and taking a template back is taking back its grants (ADR 0020). The role bundles `register` seeds at the root are the fixed presets beside them.
_Avoid_: role (as a saved name on an actor), group

**Host Act**:
An act a host declared (`helpdesk.chat.ask`: a member asks in the host's chat), which sp grants, takes back and answers `may` for like its own, and never performs: the host checks it and acts. Its declarer, the root operator, holds it at the root and hands it on (ADR 0022).
_Avoid_: custom permission, app role

**Gate**:
The single write door — sp's durable authority module. Actors hold authority through Grants; the Gate authenticates the acting actor, enforces those Grants and the transition's invariants, and either persists an authoritative record or refuses. It never calls user code, never executes anything, and holds no native objects. The one invariant it enforces everywhere: an agent credential can never satisfy a human-only policy.

**Reading**:
A world's records read where they are kept (a bucket's prefix, a folder), with no key and no write (`sp.read`, ADR 0017): how a deployment that runs no Gate follows what another decided, as a production host moves only to the release its staging experts made live. Its authority is the read access to those records, which hold every row already; it signs in as no one, grants nothing, and answers a Session's read verbs by their names, as the records stood when it opened or last refreshed (`refresh()` follows the log, ADR 0018). It rebuilds a runnable as a sealed release holds it, with the Host's resources (`runnable(name, space=).rebuild`, ADR 0023), and records nothing. It also exports one scope with its people (their keys as hashes), their rights there and the decisions made there, for another world's root operator to take in under a scope of its own (`export_scope`, `scopes.import_transfer`, ADR 0027).
_Avoid_: replica, mirror, read-only gate, export

**Rebuild**:
A runnable built as a sealed release holds it, with no key and nothing minted (`Reading.runnable(name, space=).rebuild`, ADR 0023): the layer versions the release seals, folded as a scoped configure folds the current ones, its content by material name, and the Host's resources. It equals the build record of that selection on the same code, without the stamp; the code is the Host's, so a code deploy rebuilds the same release on the new code or refuses by name (`RebuildRefused`).
_Avoid_: replay (a Resolution's, a Session's), redeploy, restore

**Command id**:
The caller's own id for one act it may retry (`with sp.command(id):`, ADR 0018): every write inside carries it as its Idempotency-Key, so a retry after a lost answer, from any process on the same records, gets the first answer back and acts once.
_Avoid_: request id, nonce

**Host**:
A role played by a caller-owned process or interactive environment — a product's serving process, a notebook, an eval worker. A product may have several. A Host owns native objects, live exploration, execution, and engine state; it performs governed acts through a Session bound to one real Actor. Neither an sp base class nor an Actor.
_Avoid_: sp.Application, executor-inside-sp, a Host cast as an actor

**Sponsor**:
The one accountable human every agent actor names. Offboarding the sponsor revokes the authority of every agent registered under them in one act — no agent exists without a responsible person.

**Chained**:
Said of the ledger: every record stores the digest of its predecessor, so editing or deleting any row breaks the chain visibly. "Nobody edited the log" is a property, not a claim.

**Retire**:
The soft, recorded end of a registered thing's active life — a scope, an instance. The row and its name stay forever (a retired scope's path and a retired instance's name are never reborn under a fresh identity); default listings drop it; records already stamped beneath or against it stay queryable and every pin keeps resolving. Recorded as one more manifest in the thing's own chain — a scope manifest, an Instance Version whose status is `retired`. Not a Recall (which condemns one manifest) and not an Erasure (which removes content). A deployment is never retired: it goes off by a decision whose target is absence (ADR 0002, ADR 0014).
_Avoid_: delete, archive, tombstone-by-rename

**Erasure**:
The rare, supervised exception to append-only, for legal deletion of content (e.g. a customer-identifying document). The content's history is rewritten under a decision, and a visible erasure record — when, on whose authority, over which subject — remains where the content was. Records never silently disappear; an erasure is the one sanctioned chain-break, itself recorded.

**Bridge**:
The adapter PACKAGE connecting superposition to one team's chosen external platform (telemetry, eval, flags). Not one interface: a bridge implements a subset of the narrow provider interfaces — Telemetry Reader (typed trace-filter queries), Dataset Materializer (one-way materialization + version reads), Experiment Reader (read-only normalized drafts) — each answering one question. Stamps pins outward, reads by reference inward; copies only when sp mints an authoritative artifact (a published Golden, frozen evidence). Authority verbs (freeze, ship) never sit on a provider interface. Superposition commits to no platform; metrics derived from runs belong to the observability platform — queried through the bridge, never copied.
_Avoid_: integration, sync, Bridge-as-one-fat-interface

**Principal Expert**:
The one human accountable for a project's quality; owns shared instructions and resolves expert conflicts.

**Golden**:
A curated test example: one item of a test set, which is an ordinary gated document. It enters in a published version of the set, or in one an agent proposes and a person decides. **Case** is the plain-register surface word for a test-set member — UI copy says "case"; docs and records say golden.

### Surfaces

**Widget**:
A record-bound surface component with declared size variants (small, medium, large). Data enters through a record filter or a single record id for authority/history panes, or through a typed Host/provider interface for live/domain panes — joined by sp addresses. Every action inside it belongs to one of two typed families: a Gate verb (authoritative transition, performed as the viewing actor) or a Host Command (exploration/execution — never bypassing a required Decision). A generated layout can compose widgets; it can never compose a write. One implementation per surface-concept — for EVERY widget, no exceptions: a full page is the same widget mounted at large, never a sibling implementation (the Chat page IS the chat widget at L; the Runs & Traces page IS the trace-story widget at L; the Inbox IS the decision card at L). A widget declares which sizes it supports and may decline one rather than fake it. At review time, a second implementation of an existing surface-concept is rejected on sight — legal diffs mount the existing widget at a size or extend its declared sizes.
_Avoid_: component, card, page-specific forks

**Kit**:
A named bundle of widgets covering one workflow (e.g. the Ingestion Kit), rendered from a project's declarations — its graph, its decision schemas, its ports — never from project-written UI code.

**Board**:
A saved arrangement of widget instances — bindings, sizes, layout. A board is a record: versioned, shareable, and scoped like any instance. Live generation ("ask for a screen") is an authoring flow whose output may be retained as a board.
_Avoid_: dashboard, page

**Record Filter**:
The binding primitive under authority/history panes: a typed filter over record rows (kind, scope, act, status, time) plus an optional aggregation. A widget's record-bound panes are presentations of a record filter — or of one resolved record id — at a size. Views, KPIs, alerts, and queues are all saved record filters wearing different presentations. (Live/domain panes bind typed Host interfaces instead.)

**Host Command**:
The second widget action family: a typed request to a Host to explore, execute, or effect a domain change (run, explore, ingest, archive). Never fabricates or bypasses a required Decision; acts on named governed subjects; joins back through stamped telemetry, or a Gate attestation only when a governed subject changes.
_Avoid_: routing execution through the Gate, untyped side-channels, a write that dodges a required decision

**Trace Filter**:
The telemetry twin of the Record Filter: a typed filter over spans and traces (sp.* tags, eval scores, project, time window, status), executed through the Bridge, never by the Gate. Queues, alerts, and Query Sets on the telemetry side all bind through it.
_Avoid_: per-surface span-query dialects, sp storing trace rows

**Query Set**:
A registered instance kind: a named, gated, query-defined dataset — a Trace Filter plus a case mapping and a dedupe policy — whose membership is computed whenever it is read. Never frozen; the gated thing is the rule itself. Browsing is free and unrecorded; an Experiment that uses one materializes an immutable snapshot, which the frozen Evaluation cites. The curated counterpart is the test set: rule membership versus decided membership. **Dataset** is the plain-register surface word covering both membership styles — UI copy says "dataset" (Curated / From traces); records say test-set and query-set.
_Avoid_: bare "view" (a record-filter presentation), segment (document segmentation), cohort (a tracked group of people), a frozen query set

**Selection**:
Board-owned shared context. A widget publishes the record id the user picked; widgets bound to the selection re-render from it. Widgets never address each other directly.

**Kind Manifest**:
A registered declaration of an instance kind's shape — columns, lifecycle states, allowed actions, decision schemas, validated metadata fields, and discovery-only door pointers to registered Runnables. Authored in code, minted into the registry at registration (the same authoring-vs-storage split as space→resolution). Declarations only, never behavior: a door names the Runnable for the caller's ordinary configure→run loop; it is not an invocation surface. Anything needing code is a catalog widget, not a manifest entry.
