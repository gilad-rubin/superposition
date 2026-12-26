/*
 * IntakeQueue — the intake surface: runnable discovery + the parked
 * `instances.upload` decisions (collisions waiting on a person), each
 * decidable in place through DecisionCard (the one write here).
 *
 * Discovery structure: the mock's drop zone.
 * Posture: ingestion runs host-side in the SDK — the
 * gate's upload endpoint requires client-minted resolutions and prepared
 * index rows a browser cannot honestly produce — so the surface names the
 * ordinary caller-side loop instead of faking a write. The queue half is fully live.
 */

import { DecisionCard } from "@/kit/decision-card";
import { gate } from "@/lib/gate";
import type { PendingWorkItem } from "@/lib/records";
import { useGate } from "@/lib/use-gate";
import type { WidgetSize } from "@/kit/widget";

export function IntakeQueue({ size }: { size: WidgetSize }) {
  const { data, error, loading, reload } = useGate<PendingWorkItem[]>(
    () => gate.pending(),
    [],
  );
  const parked = (data ?? []).filter((item) => item.kind === "instances.upload");

  if (loading) return <div className="text-caption text-muted-foreground">Loading…</div>;
  if (error) return <div className="text-caption text-destructive">{error.message}</div>;

  if (size === "S") {
    return (
      <div className="flex items-baseline gap-2">
        <span className="text-label">Intake</span>
        <span className="text-caption text-muted-foreground">
          {parked.length} parked decision{parked.length === 1 ? "" : "s"}
        </span>
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-3.5">
      {/* Runnable discovery — honest about its T1 wiring. */}
      <div className="rounded-(--radius-card) border-2 border-dashed p-[26px] text-center text-muted-foreground">
        <div className="text-title">⬆</div>
        <b className="text-label text-foreground">Documents enter through a registered runnable</b>
        <p className="mx-auto mt-1 max-w-prose text-caption">
          Each file runs ingestion (convert → enrich → split → index) as a recorded
          run. Read the runnable pointer from the Kind Manifest, configure it, then run
          its runtime with any runner. The project records the prepared result; a
          same-title collision parks a decision below, where you resolve it.
        </p>
      </div>

      {parked.length === 0 ? (
        /* The mock's empty gate: honest zero, not a hidden section. */
        <div className="rounded-(--radius-card) border border-dashed p-[30px] text-center text-muted-foreground">
          <b className="block text-foreground">Nothing parked</b>
          <span className="text-caption">
            Collisions wait here as unresolved decisions — the waiting state IS the
            record.
          </span>
        </div>
      ) : (
        parked.map((item, index) => (
          <DecisionCard
            key={item.ref}
            item={item}
            size={size === "L" ? "L" : "M"}
            onApplied={reload}
            emphasis={index === 0 ? "primary" : "outline"}
          />
        ))
      )}
    </div>
  );
}
