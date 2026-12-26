/*
 * Pending / Decisions — the inbox of unresolved decisions: the page IS the
 * DecisionCard at L, mapped over the typed pending projection (a count
 * pill in the header, cards, an honest inbox-zero gate, the closing caption).
 */

import { useState } from "react";

import { Badge } from "@/components/ui/badge";
import { ScreenHeader } from "@/components/screen-header";
import { DecisionCard } from "@/kit/decision-card";
import { gate } from "@/lib/gate";
import type { PendingWorkItem } from "@/lib/records";
import { useGate } from "@/lib/use-gate";

export function PendingScreen() {
  const { data, error, loading, reload } = useGate<PendingWorkItem[]>(
    () => gate.pending(),
    [],
  );
  /* A decided card does NOT evaporate —
     it stays mounted (same key, so its receipt state survives the list
     refetch) until the person leaves the screen. The decision's last
     visible act is its receipt, not a vanishing row. */
  const [decided, setDecided] = useState<PendingWorkItem[]>([]);
  const pending = data ?? [];
  const items = [
    ...pending,
    ...decided.filter((d) => !pending.some((i) => i.ref === d.ref)),
  ];

  return (
    <div className="screen flex flex-col gap-4 pb-(--screen-pad-bottom)">
      <ScreenHeader crumb="Decide ▸ Pending" title="Pending decisions">
        {pending.length > 0 ? (
          <Badge color="red">{pending.length} open</Badge>
        ) : (
          <Badge color="green">0 open</Badge>
        )}
      </ScreenHeader>

      {loading && <div className="text-caption text-muted-foreground">Loading…</div>}
      {error && <div className="text-caption text-destructive">{error.message}</div>}

      {!loading && pending.length === 0 && decided.length === 0 && (
        /* "Inbox zero ✓" */
        <div className="rounded-(--radius-card) border border-dashed p-[30px] text-center text-muted-foreground">
          <b className="block text-foreground">Inbox zero ✓</b>
          <span className="text-caption">
            Every decision resolved. An unresolved decision IS the waiting state —
            new ones appear here the moment they park.
          </span>
        </div>
      )}

      {items.map((item, index) => (
        <DecisionCard
          key={item.ref}
          item={item}
          size="L"
          onApplied={() => {
            setDecided((prior) =>
              prior.some((d) => d.ref === item.ref) ? prior : [...prior, item],
            );
            reload();
          }}
          emphasis={index === 0 ? "primary" : "outline"}
        />
      ))}

      <p className="max-w-prose text-micro text-pretty text-muted-foreground">
        Each card is pinned to the exact version it started from — if the
        subject has changed since, applying refuses instead of guessing. Your
        decision is recorded under your name.
      </p>
    </div>
  );
}
