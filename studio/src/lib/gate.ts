/*
 * THE one fetch boundary (U4): exactly one raw fetch lives here (the
 * request() implementation), and every call site names a literal method +
 * route template — tests/test_studio_contract.py enumerates them EXACTLY
 * (SANCTIONED_SEAMS). The session-reachable writes are decisions/{id}/apply,
 * chat (a recorded run), case retirement, and session logout; everything
 * else is a read.
 *
 * All requests ride the HttpOnly session cookie (same-origin via the /gate
 * proxy in dev, or the gate-served build). No bearer key ever exists here.
 */

import type {
  AgentRun,
  ChatPosture,
  Check,
  DecisionRecord,
  Evaluation,
  EvaluationComparison,
  Exploration,
  Json,
  KindManifest,
  Manifest,
  PendingWorkItem,
  QueryResult,
  RecordFilter,
  RefusalContext,
  RunnableRecord,
  Session,
  TestSetVersion,
  Trace,
} from "@/lib/records";

const BASE = "/gate";

/** The gate said no and told us why — the AARP envelope, typed. */
export class GateRefusalError extends Error {
  context: RefusalContext;
  constructor(context: RefusalContext) {
    super(context.reason);
    this.name = "GateRefusalError";
    this.context = context;
  }
}

/** No live session — the shell swaps to the login screen. */
export class GateAuthError extends Error {
  constructor() {
    super("no live session");
    this.name = "GateAuthError";
  }
}

/** A non-refusal HTTP failure with its status — so widgets can tell a
 * CONFIRMED-ABSENT state (presentable as an honest gap) from UNAVAILABLE
 * (transport/outage/integrity errors, which must stay visible as errors —
 * reviews R5 + R8). */
export class GateHttpError extends Error {
  status: number;
  constructor(status: number, detail: string) {
    super(`gate returned ${status}: ${detail}`);
    this.name = "GateHttpError";
    this.status = status;
  }
}

/** True exactly when the gate CONFIRMED absence: the record genuinely is
 * not there (404) or the door/bridge is NOT CONFIGURED (501). Review R8:
 * 503 is deliberately EXCLUDED — it means a configured dependency FAILED
 * (an outage), which must surface as a visible error, never as an honest
 * "not here" gap. */
export function isConfirmedAbsent(error: unknown): boolean {
  return (
    error instanceof GateHttpError && (error.status === 404 || error.status === 501)
  );
}

type AuthListener = () => void;
let onAuthLost: AuthListener | null = null;

export function setAuthLostListener(listener: AuthListener | null): void {
  onAuthLost = listener;
}

/** The ONE network primitive in the studio (contract: exactly one raw call
 * lives here). Both the gate `request()` client below and the dev `host`
 * client at the bottom of the file route through it, so the single-boundary
 * law holds while the host surface stays off the sanctioned gate seams. */
function http(input: string, init?: RequestInit): Promise<Response> {
  return fetch(input, init);
}

async function request<T>(
  method: "GET" | "POST",
  path: string,
  options: { json?: unknown; params?: Record<string, string> } = {},
): Promise<T> {
  const query = options.params
    ? `?${new URLSearchParams(options.params)}`
    : "";
  // P14 transport honesty: every mutating request carries an actor-scoped
  // Idempotency-Key (one per logical call) so an ambiguous timeout retry
  // can never mint two records. The gate ignores it on read-only POSTs.
  const headers: Record<string, string> = {};
  if (options.json !== undefined) headers["Content-Type"] = "application/json";
  if (method === "POST") headers["Idempotency-Key"] = crypto.randomUUID();
  const response = await http(`${BASE}${path}${query}`, {
    method,
    headers,
    body: options.json === undefined ? undefined : JSON.stringify(options.json),
  });
  if (response.status === 401) {
    onAuthLost?.();
    throw new GateAuthError();
  }
  if (!response.ok) {
    let payload: unknown = null;
    try {
      payload = await response.json();
    } catch {
      /* non-JSON error body — fall through to the generic error */
    }
    if (
      payload !== null &&
      typeof payload === "object" &&
      (payload as Json).decision === false &&
      typeof (payload as Json).context === "object"
    ) {
      throw new GateRefusalError((payload as { context: RefusalContext }).context);
    }
    const detail =
      payload !== null && typeof payload === "object" && "detail" in (payload as Json)
        ? String((payload as Json).detail)
        : response.statusText;
    throw new GateHttpError(response.status, detail);
  }
  return (await response.json()) as T;
}

export const gate = {
  /** The generic read seam: one typed filter, AND-combined narrowing. */
  query: (filter: RecordFilter) => request<QueryResult>("POST", "/query", { json: filter }),

  /** Typed pending-decision projection for the acting session. */
  pending: () => request<PendingWorkItem[]>("GET", "/pending"),

  /** Registered kind declarations — columns, lifecycle, decision schemas. */
  kinds: () => request<KindManifest[]>("GET", "/kinds"),
  kind: (kind: string) => request<KindManifest>("GET", `/kinds/${kind}`),

  /** One exact record by identifier (manifest, deployment, or instance address). */
  resolve: (identifier: string) =>
    request<Manifest>("GET", "/resolve", { params: { identifier } }),

  /** U10: recorded event sequences for one resolution pin — served from the
   * bridge the GATE holds; a 503 here is the honest no-bridge gap. */
  traces: (resolution: string) =>
    request<Trace[]>("GET", "/traces", { params: { resolution } }),
  trace: (traceId: string) => request<Trace>("GET", `/traces/${traceId}`),

  /** One decision record — the ship ledger's who/when/why. */
  decision: (id: string) => request<DecisionRecord>("GET", `/decisions/${id}`),

  /** U11: the chat door — served by the dev host composition, not the core
   * Gate (#22). Posture names the runnable + servable targets; asking
   * produces a RECORDED run whose actual output is the reply. `values` pins
   * config choices for exactly this run (U12's Run surface): the recorded
   * resolution carries what the user submitted, or the space refuses it
   * loudly — never an editable-but-ignored control. */
  chatPosture: () => request<ChatPosture>("GET", "/chat"),
  chatAsk: (target: string, question: string, values?: Json) =>
    request<AgentRun>("POST", "/chat", {
      json: values ? { target, question, values } : { target, question },
    }),

  /** U12: explore a runnable's config space against one instance's live
   * bindings — options + reachable subsets + bounds, never a kind guess.
   * `values` pins choices so the reached set derives along the branches
   * they select (explore-with-pins). Served by the dev host composition,
   * not the core Gate (#22): exploration instantiates a space, which is a
   * Host Command — the Gate never does. */
  explore: (runnable: string, instance: string, values?: Json) =>
    request<Exploration>("GET", "/explore", {
      params: values
        ? { runnable, instance, values: JSON.stringify(values) }
        : { runnable, instance },
    }),

  /** The registry rows (U14): registered runnables. */
  runnables: () => request<RunnableRecord[]>("GET", "/runnables"),

  /** U14: which runnables the gate can render as their graph's own
   * visualize() HTML (the iframe src is /gate/graphs/{name}). */
  graphs: () => request<string[]>("GET", "/graphs"),

  /** U14: frozen evaluations off the gate's bridge + the ONE comparison
   * implementation (sp.evaluation.compare_evaluations), gate-served. */
  evaluations: () => request<Evaluation[]>("GET", "/evaluations"),
  compareEvaluations: (baseline: string, candidate: string, metric: string) =>
    request<EvaluationComparison>("GET", "/evaluations/compare", {
      params: { baseline, candidate, metric },
    }),

  /** U14: the case-set read (goldens of one version manifest). */
  testSet: (manifestId: string) =>
    request<TestSetVersion>("GET", `/manifests/${manifestId}/test-set`),

  /** U14: retire a case with a reason — a session-actor write through the
   * EXISTING case-lifecycle verb; selection-first like every instance write. */
  retireGolden: (
    instance: string,
    goldenId: string,
    reason: string,
    selection: { kind: string; name: string; version: string },
  ) =>
    request<Manifest>("POST", `/test-sets/${instance}/retire`, {
      json: { golden_id: goldenId, reason, selection },
    }),

  /** The one T1 write: resolve a pending decision as the session actor.
   * Instance decisions are selection-first: the widget passes the subject's
   * current version pin so approving against a moved subject refuses. */
  applyDecision: (
    decisionId: string,
    option: string,
    reason: string,
    selection?: { kind: string; name: string; version: string },
  ) =>
    request<Manifest>("POST", `/decisions/${decisionId}/apply`, {
      json: selection ? { option, reason, selection } : { option, reason },
    }),

  /** Who am I — feeds the identity chip. */
  me: () => request<Session>("GET", "/session/me"),
  logout: () => request<{ logged_out: boolean }>("POST", "/session/logout"),
};

/** A non-check Host failure with its detail — surfaced as a visible error. */
export class HostError extends Error {
  status: number;
  constructor(status: number, detail: string) {
    super(detail);
    this.name = "HostError";
    this.status = status;
  }
}

async function hostDetail(response: Response): Promise<string> {
  try {
    const payload = (await response.json()) as Json;
    if (payload && typeof payload === "object" && "detail" in payload) {
      return String(payload.detail);
    }
  } catch {
    /* non-JSON body */
  }
  return response.statusText;
}

/** The dev creation Host (Slice D) — a SEPARATE surface from the gate seams
 * above, deliberately co-located so the studio keeps one network boundary.
 * These calls do NOT ride the gate's `request()` seam grammar: `check` is a
 * read-only live inspection, `run` is the effectful born-first operation and
 * returns the raw streaming Response for the caller's SSE line reader (POST
 * body stream — EventSource cannot carry it). */
export const host = {
  /** Live inspection of one field's value against reality — the body carries
   * the FULL current form values (checks are cross-field). */
  check: async (check: string, values: Json): Promise<Check> => {
    const response = await http(`/host/check/${encodeURIComponent(check)}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(values),
    });
    if (!response.ok) {
      throw new HostError(response.status, await hostDetail(response));
    }
    return (await response.json()) as Check;
  },

  /** Start the born-first creation operation; returns the streaming Response.
   * The caller reads `response.body` as SSE lines (see lib/host-stream). A
   * non-ok status means the configure step refused before any node ran. */
  run: (runnable: string, values: Json): Promise<Response> =>
    http(`/host/run/${encodeURIComponent(runnable)}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(values),
    }),
};
