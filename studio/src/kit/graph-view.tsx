/*
 * GraphView — THE one implementation of the graph surface (U14, G14-4): a
 * frame hosting the hypergraph's OWN visualize() output, served by the
 * gate. The UI never learns what a node is.
 *
 * The iframe is SANDBOXED with allow-scripts only (the same-origin grant is
 * withheld), so the embedded document runs at an opaque origin: a script
 * probe inside it cannot read the session cookie or reach the parent DOM
 * (the U14 falsifier, asserted in the rendered test).
 */

import { gate } from "@/lib/gate";
import { useGate } from "@/lib/use-gate";
import type { WidgetSize } from "@/kit/widget";

export function GraphView({ runnable, size }: { runnable: string; size: WidgetSize }) {
  const { data: graphs, error, loading } = useGate<string[]>(() => gate.graphs(), []);

  if (loading) return <div className="text-caption text-muted-foreground">Loading…</div>;
  if (error) {
    return (
      <div className="rounded-(--radius-card) border border-dashed p-[26px] text-center text-muted-foreground">
        <b className="block text-foreground">No graph door on this gate</b>
        <span className="mx-auto block max-w-prose text-caption">{error.message}</span>
      </div>
    );
  }
  if (!graphs?.includes(runnable)) {
    /* the mock's Kind column honesty: not everything is a graph */
    return (
      <div className="rounded-(--radius-card) border border-dashed p-[26px] text-center text-muted-foreground">
        <b className="block text-foreground">This operation builds no graph</b>
        <span className="text-caption">
          Its space constructs a non-graph runtime (an SDK agent, a judge, a
          retrieval config) — structure lives in code, not in a diagram.
        </span>
      </div>
    );
  }
  return (
    <iframe
      title={`${runnable} graph`}
      src={`/gate/graphs/${runnable}`}
      sandbox="allow-scripts"
      data-graph-view={runnable}
      className={`w-full rounded-(--radius-card) border bg-card ${
        size === "L" ? "h-[460px]" : "h-[280px]"
      }`}
    />
  );
}
