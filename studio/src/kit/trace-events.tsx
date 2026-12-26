/*
 * TraceEvents — THE one implementation of the recorded-events surface (U10).
 * Bound to a resolution pin (every trace whose spans pin it) or to one trace
 * id. Renders EXACTLY what the gate's bridge recorded — name, kind, nesting,
 * input/output values — never a synthesized row. Structure: the mock's spans
 * list, minus the
 * timeline bars and per-call cost — those are timing/price metrics the
 * record does not own (deviations table).
 *
 * Both trace pages' Spans tab and the ChatWidget's operator events pane
 * mount THIS component (one-widget law, import-path enforced).
 *
 * Honest gaps, stated loudly (U10 failure path):
 *  - the gate has no bridge -> the seam's 503 reason renders verbatim;
 *  - the bridge is live but holds nothing for this run -> "recorded before
 *    the bridge's memory began" (the dev bridge is RAM-only).
 */

import { gate } from "@/lib/gate";
import { shortId } from "@/lib/format";
import type { Trace, TraceSpan } from "@/lib/records";
import { useGate } from "@/lib/use-gate";
import type { WidgetSize } from "@/kit/widget";

type TraceEventsProps =
  | { resolution: string; traceId?: undefined; size: WidgetSize }
  | { traceId: string; resolution?: undefined; size: WidgetSize };

export function TraceEvents(props: TraceEventsProps) {
  const key = props.traceId ?? props.resolution;
  const { data, error, loading } = useGate<Trace[]>(
    () =>
      props.traceId !== undefined
        ? gate.trace(props.traceId).then((trace) => [trace])
        : gate.traces(props.resolution),
    [key],
  );

  if (loading) return <div className="text-caption text-muted-foreground">Loading…</div>;
  if (error) {
    /* The gate refused (no bridge) or the trace is gone — state it loudly. */
    return (
      <div className="rounded-(--radius-card) border border-dashed p-[30px] text-center text-muted-foreground">
        <b className="block text-foreground">No events can be served for this run</b>
        <span className="mx-auto block max-w-prose text-caption">{error.message}</span>
      </div>
    );
  }
  const traces = data ?? [];
  if (traces.length === 0 || traces.every((trace) => trace.spans.length === 0)) {
    return (
      <div className="rounded-(--radius-card) border border-dashed p-[30px] text-center text-muted-foreground">
        <b className="block text-foreground">A run with no recorded events shows an honest gap</b>
        <span className="mx-auto block max-w-prose text-caption">
          The gate's bridge holds nothing for this run — it was recorded before the
          bridge's memory began, or its host never stamped events. Nothing here is
          synthesized.
        </span>
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-3">
      {traces.map((trace) => (
        <EventSequence key={trace.trace_id} trace={trace} size={props.size} />
      ))}
    </div>
  );
}

/* ------------------------------------------------------------------ one trace */

const KIND_STYLES: Record<string, string> = {
  /* the mock's span-kind chip palette, mapped to the lab hues */
  CHAIN: "bg-(--badge-blue-surface) text-(--badge-blue-text-strong)",
  TOOL: "bg-(--badge-purple-surface) text-(--badge-purple-text-strong)",
  LLM: "bg-(--badge-orange-surface) text-(--badge-orange-text-strong)",
  EVALUATOR: "bg-(--badge-green-surface) text-(--badge-green-text-strong)",
};

function depthOf(span: TraceSpan, byId: Map<string, TraceSpan>): number {
  let depth = 0;
  let current = span;
  while (current.parent_id) {
    const parent = byId.get(current.parent_id);
    if (!parent || depth > 8) break;
    depth += 1;
    current = parent;
  }
  return depth;
}

/** The event's recorded kind, or null when the bridge recorded none —
 * review R6: a missing kind renders as "unlabeled", never an invented
 * semantic kind. */
function kindOf(span: TraceSpan): string | null {
  const value = span.attributes["openinference.span.kind"];
  return typeof value === "string" && value.length > 0 ? value : null;
}

function valuePreview(value: unknown): string | null {
  if (typeof value !== "string" || value.length === 0) return null;
  return value.length > 200 ? `${value.slice(0, 200)}…` : value;
}

function EventSequence({ trace, size }: { trace: Trace; size: WidgetSize }) {
  const byId = new Map(trace.spans.map((span) => [span.id, span]));
  /* Review R6: render in SERVED order — the wire already carries the
   * bridge's recorded chronology; nesting is shown by indentation only,
   * never by re-sorting what the bridge said. */
  const spans = trace.spans;
  const compact = size === "S";
  return (
    <div className="rounded-(--radius-card) border bg-card">
      <div className="flex items-baseline gap-2 border-b px-3 py-1.5">
        <span className="text-micro font-bold uppercase tracking-[0.05em] text-muted-foreground">
          Recorded events
        </span>
        <span className="font-mono text-micro text-muted-foreground" title={trace.trace_id}>
          trace {shortId(trace.trace_id)}
        </span>
        <span className="ml-auto text-micro text-muted-foreground">
          {trace.spans.length} event{trace.spans.length === 1 ? "" : "s"}
        </span>
      </div>
      <div className="flex flex-col">
        {spans.map((span) => {
          const kind = kindOf(span);
          const input = valuePreview(span.attributes["input.value"]);
          const output = valuePreview(span.attributes["output.value"]);
          return (
            <div
              key={span.id}
              data-span-id={span.id}
              data-span-kind={kind ?? ""}
              className="flex min-w-0 items-start gap-2 border-b px-3 py-1.5 last:border-b-0"
              style={{ paddingLeft: 12 + depthOf(span, byId) * 16 }}
            >
              <span
                className={`mt-0.5 inline-flex shrink-0 rounded-(--radius-pill) px-[7px] text-micro font-semibold uppercase ${
                  kind === null
                    ? "bg-secondary text-muted-foreground/70"
                    : (KIND_STYLES[kind] ?? "bg-secondary text-muted-foreground")
                }`}
                title={
                  kind === null
                    ? "the bridge recorded no kind for this event"
                    : undefined
                }
              >
                {kind === null ? "unlabeled" : kind === "LLM" ? "llm" : kind.toLowerCase()}
              </span>
              <div className="min-w-0 flex-1">
                <span data-span-name className="font-mono text-caption">
                  {span.name}
                </span>
                {!compact && input && (
                  <div className="truncate font-mono text-micro text-muted-foreground" title={input}>
                    in&nbsp;&nbsp;{input}
                  </div>
                )}
                {!compact && output && (
                  <div className="truncate font-mono text-micro text-muted-foreground" title={output}>
                    out&nbsp;{output}
                  </div>
                )}
              </div>
            </div>
          );
        })}
      </div>
    </div>
  );
}
