/*
 * Wire types — ported from the LIVE gate surface (src/sp/records.py).
 *
 * Widgets never call fetch — gate.ts is the one fetch boundary.
 */

export type Json = Record<string, unknown>;

export type RecordPlane = "manifest" | "decision" | "instance";

/** One typed filter over record rows — the binding primitive under widgets. */
export interface RecordFilter {
  record?: RecordPlane;
  kind?: string;
  role?: string;
  act?: string;
  status?: string;
  scope?: string;
  subject?: string;
  created_after?: string;
  created_before?: string;
  actionable_by_viewer?: boolean;
  include_retired?: boolean;
}

/** One record projected into the shared row shape a filter selects over. */
export interface RecordRow {
  record: RecordPlane;
  id: string;
  subject: string;
  scope_id: string;
  created_at: string;
  kind?: string | null;
  role?: string | null;
  act?: string | null;
  status?: string | null;
  /** The full record when the query asked for hydration (include_records). */
  payload?: Json | null;
}

export interface QueryResult {
  count: number;
  records: RecordRow[];
  /** Stable keyset cursor over (created_at, id); null when the walk ends. */
  next_cursor?: string | null;
}

export interface MaterialReference {
  name: string;
  digest: string;
  location?: string | null;
  media_type?: string | null;
}

export interface ProvenanceEdge {
  relation: string;
  target: string;
}

export interface Manifest {
  id: string;
  subject: string;
  role: string;
  state: Json;
  materials: MaterialReference[];
  provenance: ProvenanceEdge[];
  principal: string;
  scope_id: string;
  under: string[];
  authorization_decision?: string | null;
  policy_version?: string | null;
  created_at: string;
  legacy_id?: string | null;
}

export interface KindColumn {
  name: string;
  label: string;
  type: string;
}

export interface DecisionOptionSchema {
  name: string;
  label: string;
  effect?: string | null;
}

export interface DecisionSchema {
  act: string;
  options: DecisionOptionSchema[];
  source: "authored" | "graph";
}

export interface KindManifest {
  kind: string;
  family: "config-backed" | "state-backed" | "document-payload";
  /** Display words; null → derived from the kind name. */
  label: string | null;
  label_singular: string | null;
  /** "primary" sits in the main nav; "parked" stays reachable elsewhere. */
  nav: "primary" | "parked";
  columns: KindColumn[];
  lifecycle: string[];
  /** Plain-register one-liners keyed by lifecycle stage. */
  lifecycle_meanings: Record<string, string>;
  actions: string[];
  decision_schemas: DecisionSchema[];
  outcome_vocabulary: string[];
  doors: Record<string, string>;
  meta: Record<string, string>;
  creation_operation: string | null;
  /** UI-vocabulary glyph hint; the UI maps hint→glyph generically. */
  icon: string | null;
}

export interface PendingOption {
  name: string;
  label: string;
  effect?: string | null;
}

/** A pending decision projected for review — the wire shape widgets read. */
export interface PendingWorkItem {
  kind: string;
  ref: string;
  subject: string;
  /** The subject's instance kind (null when not an instance) — chips link home. */
  subject_kind: string | null;
  sentence: string;
  options: PendingOption[];
  record: Json;
  binding_status: "exact" | "unbound" | "observation";
  proposed_by: string;
  proposed_at: string;
}

export interface Actor {
  id: string;
  name: string;
  kind: "human" | "agent";
  role: string;
  sponsor?: string | null;
  expires_at?: string | null;
  revoked_at?: string | null;
  aliases: Record<string, string>;
  created_at: string;
}

export interface Instance {
  name: string;
  kind: string;
  birth_manifest: string;
  current_manifest: string;
  created_at: string;
}

export interface Session {
  actor: Actor;
  channel: "bearer" | "session";
}

/** One recorded event (span) exactly as the gate's bridge recorded it (U10). */
export interface TraceSpan {
  id: string;
  name: string;
  parent_id?: string | null;
  attributes: Record<string, unknown>;
}

export interface Trace {
  trace_id: string;
  spans: TraceSpan[];
}

/** The chat door's posture (U11): which runnable answers, for which targets. */
export interface ChatPosture {
  runnable: string;
  targets: string[];
}

/** One recorded agent run — the chat door's reply IS this run's output. */
export interface AgentRun {
  trace_id: string;
  resolution: string;
  content: string[];
  composed_from: string[];
  answer: string;
}

/** One explored parameter (U12): full declared vocabulary + live-reachable
 * subset — absent options render disabled, never missing. */
export interface ExploredParameter {
  path: string;
  kind: string;
  default: unknown;
  options?: unknown[] | null;
  reachable?: unknown[] | null;
  minimum?: unknown;
  maximum?: unknown;
  metadata?: Json | null;
}

export interface Exploration {
  runnable: string;
  instance: string;
  version: string;
  parameters: ExploredParameter[];
}

/** A registered runnable — the Library's registry row. */
export interface RunnableRecord {
  name: string;
  space_ref: string;
  input_signature: Record<string, string>;
  registered_by: string;
  registered_by_kind: "human" | "agent";
  created_at: string;
}

/** One frozen evaluation (sp/records.py Evaluation) — U14's Experiments row. */
export interface MetricCell {
  metric: string;
  passed: boolean;
  explanation: string;
}

export interface EvaluationCase {
  golden_id: string;
  question: string;
  expected_answer: string;
  actual_answer: string;
  metrics: MetricCell[];
  answer_trace_id: string;
  target_resolution: string;
  answer_content: string[];
  population: "curated" | "production";
}

export interface EvaluationAggregate {
  metric: string;
  passed: number;
  total: number;
  pass_rate: number;
  case_ids: string[];
}

export interface Evaluation {
  trace_id: string;
  target_resolution: string;
  test_set_version: string;
  judge_resolution: string;
  metrics: string[];
  cases: EvaluationCase[];
  aggregates: EvaluationAggregate[];
}

export interface ParameterChange {
  path: string;
  before: unknown;
  after: unknown;
}

export interface CaseMovement {
  golden_id: string;
  before: boolean;
  after: boolean;
  movement: "improved" | "regressed" | "unchanged";
  metric: string;
}

export interface EvaluationComparison {
  baseline_trace_id: string;
  candidate_trace_id: string;
  changed_parameter: ParameterChange;
  cases: CaseMovement[];
}

/** The gated case-set lifecycle records (U14 Datasets). */
export interface GoldenOrigin {
  kind: "manual" | "chat" | "run" | "agent";
  run?: string | null;
}

export interface Golden {
  id: string;
  source_trace_id: string;
  question: string;
  observed_answer: string;
  expected_answer: string;
  answer_resolution: string;
  proposing_actor: string;
  admission_decision: string;
  origin: GoldenOrigin;
}

export interface TestSetVersion {
  version: Manifest;
  goldens: Golden[];
}

/** The decision record fields the ship ledger reads (sp/records.py Decision). */
export interface DecisionRecord {
  id: string;
  act: string;
  subject: string;
  status: "pending" | "resolved";
  proposed_by: string;
  reason: string;
  from_manifest?: string | null;
  to_manifest?: string | null;
  resolved_by?: string | null;
  resolved_reason?: string | null;
  created_at: string;
  resolved_at?: string | null;
}

/* ---- The dev creation Host wire (Slice D) — the /host surface, distinct
 * from the gate seams. Live inspection while editing (a "check"), then the
 * born-first creation run streamed as node lifecycle events. */

/** One provisional edit-time fact a Host check returns (state affects Create,
 * never disables it — the act fresh-checks reality). Never render bare
 * "Available": summary names the fact AND the intended effect. */
export interface Check {
  state: "ready" | "planned" | "blocked";
  summary: string;
  details: string[];
  /** ISO instant the Host read reality — shown as a quiet "checked HH:MM:SS". */
  checkedAt: string;
}

/** The authoritative identity of a born instance — the Host maps the created
 * object to its address; the UI never reconstructs identity from the name. */
export interface CreatedInstanceIdentity {
  id: string;
  address: string;
}

/** One line of the creation run's SSE stream (POST body stream, not
 * EventSource). Lifecycle events drive the stepper; chunks are a lossy
 * preview. States are driven ONLY by these real events. */
export type CreationEvent =
  | { t: "node_start"; node: string }
  | { t: "node_end"; node: string }
  | { t: "node_error"; node: string; error: string }
  | { t: "chunk"; node: string; chunk: unknown }
  | { t: "run_end"; dropped_chunks: number; error?: string };

/** The stream also carries a final identity line ({"kb": …}); the reader
 * surfaces it as this synthesized message so consumers see one union. */
export type CreationMessage =
  | CreationEvent
  | { t: "identity"; instance: CreatedInstanceIdentity | null };

/** The AARP refusal envelope's context (decision:false + context on the wire). */
export interface RefusalContext {
  reason: string;
  actor?: string;
  act?: string;
  scope?: string;
  missing?: string;
  channel?: string;
  [key: string]: unknown;
}
