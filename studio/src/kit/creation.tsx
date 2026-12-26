/*
 * Creation (Slice D) — the ONE creation surface, driven entirely by manifest
 * + exploration data (no per-product code). It renders the three moments of
 * ADR 0013 / the live-inspection design:
 *
 *   edit    → live CHECKS beside each field carrying `metadata.check`
 *             (debounced, cross-field, provisional; never bare "Available");
 *   submit  → Create is ALWAYS pressable (F-1: a blocked check warns loudly
 *             but never silently disables — the act fresh-checks reality);
 *   execute → the born-first CreationStepper: one row per node, states driven
 *             ONLY by real graph events, chunks as a lossy live preview.
 *
 * End states (the law of the slice, ADR 0013):
 *   born             — identity present, no step failed → offer the home link;
 *   needs attention  — identity present AND a step failed → the instance
 *                      EXISTS and is queryable; say exactly that, keep every
 *                      step's truth visible, link to its home;
 *   failed           — no identity → nothing was born; show the error verbatim.
 *
 * The explore-derived controls are the SAME ParameterControl the run surface
 * uses — no parallel form system.
 */

import { useEffect, useMemo, useRef, useState } from "react";
import { Link, useNavigate } from "react-router-dom";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { ParameterControl } from "@/kit/run-form";
import { gate, host } from "@/lib/gate";
import { readCreationStream } from "@/lib/host-stream";
import { kindLabelSingular } from "@/lib/format";
import type {
  Check,
  CreatedInstanceIdentity,
  Exploration,
  ExploredParameter,
  Json,
} from "@/lib/records";
import { useGate } from "@/lib/use-gate";

/* ------------------------------------------------------------------ checks */

type CheckOutcome =
  | { status: "checking" }
  | { status: "done"; check: Check }
  | { status: "error"; message: string };

interface CheckField {
  path: string;
  check: string;
}

function checkFieldsOf(exploration: Exploration): CheckField[] {
  return exploration.parameters
    .map((parameter) => ({
      path: parameter.path,
      check: parameter.metadata?.check,
    }))
    .filter((field): field is CheckField => typeof field.check === "string");
}

function useDebounced<T>(value: T, ms: number): T {
  const [debounced, setDebounced] = useState(value);
  useEffect(() => {
    const id = setTimeout(() => setDebounced(value), ms);
    return () => clearTimeout(id);
  }, [value, ms]);
  return debounced;
}

/** Cross-field live checks: on any edit, debounce, then re-run every check
 * whose own field has a value with the FULL current values (a check may
 * depend on a later field, so no prefix cache applies). A stale response can
 * never overwrite a newer one (generation guard); the old result disappears
 * the moment a value changes (the caller shows "Checking…", never stale
 * green). */
function useChecks(
  fields: CheckField[],
  effective: Json,
): { results: Record<string, CheckOutcome>; typing: boolean } {
  const serialized = JSON.stringify(effective);
  const debounced = useDebounced(serialized, 400);
  const [results, setResults] = useState<Record<string, CheckOutcome>>({});
  const genRef = useRef(0);

  useEffect(() => {
    const values = JSON.parse(debounced) as Json;
    const generation = (genRef.current += 1);
    for (const field of fields) {
      const primary = values[field.path];
      if (typeof primary !== "string" || primary.trim() === "") {
        setResults((prev) => {
          if (!(field.path in prev)) return prev;
          const next = { ...prev };
          delete next[field.path];
          return next;
        });
        continue;
      }
      setResults((prev) => ({ ...prev, [field.path]: { status: "checking" } }));
      host
        .check(field.check, values)
        .then((check) => {
          if (generation !== genRef.current) return;
          setResults((prev) => ({ ...prev, [field.path]: { status: "done", check } }));
        })
        .catch((error: unknown) => {
          if (generation !== genRef.current) return;
          const message = error instanceof Error ? error.message : String(error);
          setResults((prev) => ({ ...prev, [field.path]: { status: "error", message } }));
        });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [debounced]);

  return { results, typing: serialized !== debounced };
}

const CHECK_CHIP: Record<Check["state"], { label: string; color: "green" | "blue" | "red" }> = {
  ready: { label: "Ready", color: "green" },
  planned: { label: "Planned", color: "blue" },
  blocked: { label: "Blocked", color: "red" },
};

function checkedTime(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  return date.toLocaleTimeString(undefined, {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

/** One field's live-inspection strip: a quiet checking state while in flight,
 * else the state chip + fact/intent summary, a "checked HH:MM:SS" timestamp,
 * and details behind a disclosure. Never the bare word "Available". */
function CheckStrip({ outcome, showChecking }: { outcome: CheckOutcome | undefined; showChecking: boolean }) {
  if (showChecking || outcome?.status === "checking") {
    return (
      <p className="mt-1 flex items-center gap-1.5 text-micro text-muted-foreground">
        <span className="size-1.5 animate-pulse rounded-full bg-soft-foreground" aria-hidden />
        Checking…
      </p>
    );
  }
  if (!outcome) return null;
  if (outcome.status === "error") {
    return (
      <p
        role="alert"
        className="mt-1 text-micro text-(--badge-red-text-strong)"
      >
        Couldn't check this value: {outcome.message}
      </p>
    );
  }
  const chip = CHECK_CHIP[outcome.check.state];
  return (
    <div className="mt-1 flex flex-col gap-0.5">
      <div className="flex flex-wrap items-center gap-2">
        <Badge color={chip.color}>{chip.label}</Badge>
        <span
          className={
            outcome.check.state === "blocked"
              ? "text-caption font-medium text-(--badge-red-text-strong)"
              : "text-caption text-foreground/80"
          }
        >
          {outcome.check.summary}
        </span>
        {checkedTime(outcome.check.checkedAt) && (
          <span className="ml-auto shrink-0 text-micro text-soft-foreground">
            checked {checkedTime(outcome.check.checkedAt)}
          </span>
        )}
      </div>
      {outcome.check.details.length > 0 && (
        <details className="text-micro text-muted-foreground">
          <summary className="w-fit cursor-pointer select-none text-soft-foreground hover:text-foreground">
            details
          </summary>
          <ul className="mt-0.5 flex flex-wrap gap-x-3 gap-y-0.5 pl-1">
            {outcome.check.details.map((detail, index) => (
              <li key={index} className="font-mono">
                {detail}
              </li>
            ))}
          </ul>
        </details>
      )}
    </div>
  );
}

/* ------------------------------------------------------------------ stepper */

type StepStatus = "running" | "done" | "failed";

interface Step {
  node: string;
  status: StepStatus;
  error?: string;
  chunks: string[];
}

/** deliberately-authored node name → sentence: prepare_search_index →
 * "Prepare search index". Never a second label registry, never a kind name. */
function humanizeNode(node: string): string {
  const words = node.replace(/[_-]+/g, " ").trim();
  return words ? words[0].toUpperCase() + words.slice(1) : node;
}

function chunkText(chunk: unknown): string {
  return typeof chunk === "string" ? chunk : JSON.stringify(chunk);
}

function StepRow({ step }: { step: Step }) {
  const mark =
    step.status === "done" ? (
      <span className="text-(--badge-green-text)" aria-hidden>✓</span>
    ) : step.status === "failed" ? (
      <span className="text-(--badge-red-text)" aria-hidden>✕</span>
    ) : (
      <span className="size-2 animate-pulse rounded-full bg-primary" aria-hidden />
    );
  return (
    <div className="flex items-start gap-3 border-b py-2.5 last:border-b-0">
      <span className="mt-0.5 flex size-4 shrink-0 items-center justify-center text-caption">
        {mark}
      </span>
      <div className="min-w-0 flex-1">
        <div className="flex items-center gap-2">
          <span
            className={
              step.status === "failed"
                ? "text-label font-medium text-(--badge-red-text-strong)"
                : "text-label"
            }
          >
            {humanizeNode(step.node)}
          </span>
          {step.status === "running" && (
            <span className="text-micro text-muted-foreground">running…</span>
          )}
        </div>
        {step.status === "failed" && step.error && (
          <p className="mt-0.5 text-caption text-(--badge-red-text-strong)">{step.error}</p>
        )}
        {step.chunks.length > 0 && (
          <p className="mt-0.5 whitespace-pre-wrap font-mono text-micro text-muted-foreground">
            {step.chunks.join("")}
          </p>
        )}
      </div>
    </div>
  );
}

/* -------------------------------------------------------------- run phases */

type RunPhase =
  | { phase: "idle" }
  | { phase: "streaming" }
  | { phase: "born"; identity: CreatedInstanceIdentity }
  | { phase: "needs_attention"; identity: CreatedInstanceIdentity }
  | { phase: "failed"; message: string };

/** sp://<kind>/<name> → /k/<kind>/<name> — kind and name derived from the
 * authoritative address, never reconstructed from the submitted name. */
function instancePath(address: string): string {
  const tail = address.replace(/^sp:\/\//, "");
  const slash = tail.indexOf("/");
  if (slash === -1) return "/";
  const kind = tail.slice(0, slash);
  const name = tail.slice(slash + 1);
  return `/k/${kind}/${encodeURIComponent(name)}`;
}

function instanceName(address: string): string {
  const tail = address.replace(/^sp:\/\//, "");
  const slash = tail.indexOf("/");
  return slash === -1 ? tail : tail.slice(slash + 1);
}

/* ------------------------------------------------------------------ editor */

function defaultsOf(exploration: Exploration): Json {
  return Object.fromEntries(
    exploration.parameters.map((parameter) => [parameter.path, parameter.default]),
  );
}

function CreationEditor({
  exploration,
  creationOperation,
  kindTitle,
}: {
  exploration: Exploration;
  creationOperation: string;
  kindTitle: string;
}) {
  const defaults = useMemo(() => defaultsOf(exploration), [exploration]);
  const checkFields = useMemo(() => checkFieldsOf(exploration), [exploration]);
  const [edited, setEdited] = useState<Json>({});
  const effective = useMemo<Json>(() => ({ ...defaults, ...edited }), [defaults, edited]);

  const { results, typing } = useChecks(checkFields, effective);

  const navigate = useNavigate();
  const [run, setRun] = useState<RunPhase>({ phase: "idle" });
  const [steps, setSteps] = useState<Step[]>([]);

  // Create-with-name lands INSIDE the new instance's workspace
  // (create, then configure): a clean birth navigates straight into the
  // instance the moment it exists. A birth that needs attention does NOT
  // auto-navigate — its failed step stays on screen for the operator to see
  // first (born-first law: needs-attention is never hidden).
  useEffect(() => {
    if (run.phase === "born") navigate(instancePath(run.identity.address));
  }, [run, navigate]);

  const submittedName =
    typeof effective["name"] === "string" && effective["name"].trim()
      ? String(effective["name"]).trim()
      : kindTitle;

  const anyBlocked = checkFields.some(
    (field) => results[field.path]?.status === "done" &&
      (results[field.path] as { check: Check }).check.state === "blocked",
  );

  function pin(path: string, value: unknown) {
    setEdited((prev) => {
      const next = { ...prev };
      if (value === undefined) delete next[path];
      else next[path] = value;
      return next;
    });
  }

  async function create() {
    setRun({ phase: "streaming" });
    setSteps([]);
    const order = new Map<string, Step>();
    const push = (node: string, patch: Partial<Step>) => {
      const existing = order.get(node) ?? { node, status: "running", chunks: [] };
      order.set(node, { ...existing, ...patch });
      setSteps([...order.values()]);
    };

    let response: Response;
    try {
      response = await host.run(creationOperation, effective);
    } catch (caught) {
      setRun({
        phase: "failed",
        message: caught instanceof Error ? caught.message : String(caught),
      });
      return;
    }
    if (!response.ok) {
      let detail = response.statusText;
      try {
        const payload = (await response.json()) as Json;
        if (payload && typeof payload === "object" && "detail" in payload) {
          detail = String(payload.detail);
        }
      } catch {
        /* non-JSON error body */
      }
      setRun({ phase: "failed", message: detail });
      return;
    }

    let identity: CreatedInstanceIdentity | null = null;
    let runError: string | undefined;
    let anyFailed = false;
    try {
      for await (const message of readCreationStream(response)) {
        switch (message.t) {
          case "node_start":
            push(message.node, { status: "running" });
            break;
          case "node_end":
            push(message.node, { status: "done" });
            break;
          case "node_error":
            anyFailed = true;
            push(message.node, { status: "failed", error: message.error });
            break;
          case "chunk": {
            const current = order.get(message.node);
            push(message.node, {
              chunks: [...(current?.chunks ?? []), chunkText(message.chunk)],
            });
            break;
          }
          case "run_end":
            if (message.error) runError = message.error;
            break;
          case "identity":
            identity = message.instance;
            break;
        }
      }
    } catch (caught) {
      setRun({
        phase: "failed",
        message: caught instanceof Error ? caught.message : String(caught),
      });
      return;
    }

    if (identity === null) {
      setRun({ phase: "failed", message: runError ?? "Nothing was created." });
    } else if (anyFailed || runError) {
      setRun({ phase: "needs_attention", identity });
    } else {
      setRun({ phase: "born", identity });
    }
  }

  if (run.phase !== "idle") {
    return (
      <CreationRunView
        run={run}
        steps={steps}
        submittedName={submittedName}
        onEdit={() => {
          setRun({ phase: "idle" });
          setSteps([]);
        }}
      />
    );
  }

  return (
    <div className="flex max-w-2xl flex-col gap-3">
      <Card>
        <div className="text-micro font-bold uppercase tracking-[0.05em] text-muted-foreground">
          New {kindTitle}
        </div>
        <div className="mt-1 flex flex-col">
          {exploration.parameters.map((parameter) => (
            <ParameterField
              key={parameter.path}
              parameter={parameter}
              value={edited[parameter.path]}
              onPin={pin}
              outcome={results[parameter.path]}
              typing={typing && isCheckField(parameter, checkFields) && hasValue(effective[parameter.path])}
            />
          ))}
        </div>
        <p className="mt-2 text-micro text-pretty text-muted-foreground">
          Fields are checked live against reality while you type — the result is
          provisional. Create checks reality again for real before it acts.
        </p>
      </Card>

      {anyBlocked && (
        <p
          role="alert"
          className="text-caption text-(--badge-red-text-strong)"
        >
          A value above is blocked. You can still create — Create re-checks on the
          server and will refuse loudly if it still can't proceed.
        </p>
      )}

      <div className="flex items-center gap-3">
        <Button onClick={() => void create()}>Create {kindTitle}</Button>
        <span className="text-micro text-muted-foreground">
          {submittedName === kindTitle
            ? "Give it a name, then create it."
            : `Creates “${submittedName}” and runs its setup.`}
        </span>
      </div>
    </div>
  );
}

function isCheckField(parameter: ExploredParameter, fields: CheckField[]): boolean {
  return fields.some((field) => field.path === parameter.path);
}

function hasValue(value: unknown): boolean {
  return typeof value === "string" && value.trim() !== "";
}

/** One field = the shared explore-derived control + (when the parameter
 * carries a check) its live-inspection strip. */
function ParameterField({
  parameter,
  value,
  onPin,
  outcome,
  typing,
}: {
  parameter: ExploredParameter;
  value: unknown;
  onPin: (path: string, value: unknown) => void;
  outcome: CheckOutcome | undefined;
  typing: boolean;
}) {
  const hasCheck = typeof parameter.metadata?.check === "string";
  return (
    <div className="border-b py-1 last:border-b-0">
      <ParameterControl parameter={parameter} value={value} onPin={onPin} />
      {hasCheck && <CheckStrip outcome={outcome} showChecking={typing} />}
    </div>
  );
}

/* --------------------------------------------------------------- run view */

function CreationRunView({
  run,
  steps,
  submittedName,
  onEdit,
}: {
  run: Exclude<RunPhase, { phase: "idle" }>;
  steps: Step[];
  submittedName: string;
  onEdit: () => void;
}) {
  const bornName =
    run.phase === "born" || run.phase === "needs_attention"
      ? instanceName(run.identity.address)
      : submittedName;

  return (
    <div className="flex max-w-2xl flex-col gap-3">
      {run.phase === "streaming" && (
        <div className="text-label font-medium">Creating {submittedName}…</div>
      )}
      {run.phase === "born" && (
        <div className="flex flex-col gap-1">
          <div className="flex items-center gap-2 text-label font-medium">
            <Badge color="green">Created</Badge> {bornName} is ready.
          </div>
        </div>
      )}
      {run.phase === "needs_attention" && (
        <div className="flex flex-col gap-1">
          <div className="flex items-center gap-2 text-label font-medium">
            <Badge color="orange">Needs attention</Badge> {bornName} — setup needs
            attention.
          </div>
          <p className="text-caption text-muted-foreground">
            {bornName} exists and is queryable — one setup step didn't finish.
            Nothing was lost; open it to see what needs attention and pick it up
            there.
          </p>
        </div>
      )}
      {run.phase === "failed" && (
        <div role="alert" className="flex flex-col gap-1">
          <div className="flex items-center gap-2 text-label font-medium">
            <Badge color="red">Couldn't create</Badge> {submittedName} was not
            created.
          </div>
          <p className="text-caption text-(--badge-red-text-strong)">{run.message}</p>
        </div>
      )}

      {steps.length > 0 && <Card className="py-1">{steps.map((step) => <StepRow key={step.node} step={step} />)}</Card>}

      <div className="flex items-center gap-3">
        {(run.phase === "born" || run.phase === "needs_attention") && (
          <Button asChild>
            <Link to={instancePath(run.identity.address)}>Open {bornName} ▸</Link>
          </Button>
        )}
        {run.phase === "failed" && (
          <Button variant="outline" onClick={onEdit}>
            ← Edit and try again
          </Button>
        )}
      </div>
    </div>
  );
}

/* ------------------------------------------------------------------ loader */

/** The creation runnable's parameters are instance-independent, but the gate's
 * /explore requires an existing instance to project against. Prefer one of the
 * same kind, else any instance. */
async function loadExploration(
  kind: string,
  creationOperation: string,
): Promise<Exploration> {
  const instances = await gate.query({ record: "instance" });
  const sameKind = instances.records.filter((row) => row.kind === kind);
  const representative = sameKind[0] ?? instances.records[0];
  if (!representative) {
    throw new Error(
      "the creation form needs at least one existing instance to explore the " +
        "config space against — none exist yet in this world",
    );
  }
  return gate.explore(
    creationOperation,
    `${representative.kind}/${representative.subject}`,
  );
}

export function CreationForm({
  kind,
  creationOperation,
}: {
  kind: string;
  creationOperation: string;
}) {
  const { data, error, loading } = useGate<Exploration>(
    () => loadExploration(kind, creationOperation),
    [kind, creationOperation],
  );
  const kindTitle = kindLabelSingular(kind);

  if (loading) return <div className="text-caption text-muted-foreground">Loading…</div>;
  if (error) {
    return (
      <div className="rounded-(--radius-card) border border-dashed p-[26px] text-center text-muted-foreground">
        <b className="block text-foreground">This {kindTitle.toLowerCase()} can't be set up here</b>
        <span className="mx-auto block max-w-prose text-caption">{error.message}</span>
      </div>
    );
  }
  if (!data) return null;
  return (
    <CreationEditor
      exploration={data}
      creationOperation={creationOperation}
      kindTitle={kindTitle}
    />
  );
}
