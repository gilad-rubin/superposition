/*
 * DecisionCard — THE one implementation of the pending-decision surface.
 * Options + effects come from the frozen schemas riding the typed
 * PendingWorkItem projection; deciding is the ONE T1 write:
 * POST /decisions/{id}/apply (option, reason) as the session actor (U4).
 *
 * Structure: the mock's inbox issue card with the reconciliation ledger's
 * change #1 applied: the five bespoke modal buttons are decision OPTIONS,
 * their effect lines come from the schema's option effects.
 *
 * Sizes: S (one-line row for the hub), M (decidable card), L (M + the raw
 * proposal record — an unknown shape is surfaced raw, never dropped).
 */

import { useState } from "react";

import { Badge, type BadgeColor } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { gate, GateRefusalError } from "@/lib/gate";
import { fmtAgo, fmtWhen, shortId } from "@/lib/format";
import type { PendingWorkItem, RefusalContext } from "@/lib/records";
import { SubjectChip } from "@/kit/subject-chip";
import { RefusalEnvelope } from "@/kit/refusal";
import type { WidgetSize } from "@/kit/widget";

const BINDING_COLORS: Record<PendingWorkItem["binding_status"], BadgeColor> = {
  exact: "green",
  unbound: "orange",
  observation: "gray",
};

/* The raw act id is a records
 * noun — the chip speaks plainly, the exact act rides the tooltip. Unknown
 * acts fall back to a readable respelling, never dropped. */
const ACT_LABELS: Record<string, string> = {
  "instances.create": "new instance",
  "instances.upload": "upload",
  "test-sets.admit-golden": "admit case",
  "deployments.set-live": "go live",
  "runs.interrupt": "question from a run",
};

/** A set-live proposal whose target is null proposes taking the name OFF —
 * the act keeps its name, the null target is what says "off" (ADR 0002). */
function takesOff(item: PendingWorkItem): boolean {
  if (item.kind !== "deployments.set-live") return false;
  const record = item.record as { proposed_release?: unknown } | null;
  return (
    typeof record === "object" &&
    record !== null &&
    "proposed_release" in record &&
    record.proposed_release === null
  );
}

function actLabel(item: PendingWorkItem): string {
  if (takesOff(item)) return "take off";
  return ACT_LABELS[item.kind] ?? item.kind.replace(/[.-]/g, " ");
}

interface DecisionCardProps {
  item: PendingWorkItem;
  size: WidgetSize;
  onApplied?: () => void;
  /* polish (design review P2; the role-lab steering's "ONE filled-primary
   * per view") — screens stacking several cards keep only the first card's
   * lead option filled; the rest step down to outline. */
  emphasis?: "primary" | "outline";
}

export function DecisionCard({
  item,
  size,
  onApplied,
  emphasis = "primary",
}: DecisionCardProps) {
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState<string | null>(null);
  const [applied, setApplied] = useState<string | null>(null);
  const [refusal, setRefusal] = useState<RefusalContext | null>(null);
  const [failure, setFailure] = useState<string | null>(null);

  if (size === "S") {
    return (
      <div className="flex items-baseline gap-2 border-b py-1.5 last:border-b-0">
        <Badge color="orange">pending</Badge>
        <span className="truncate text-label">{item.sentence}</span>
        <span className="ml-auto shrink-0 text-micro text-muted-foreground">
          {item.options.length} option{item.options.length === 1 ? "" : "s"}
        </span>
      </div>
    );
  }

  async function decide(option: string) {
    const normalizedReason = reason.trim();
    if (!normalizedReason) {
      setFailure("A reason is required because the decision records it.");
      return;
    }
    setBusy(option);
    setRefusal(null);
    setFailure(null);
    try {
      // Selection-first: when the subject is a registered instance, pin its
      // CURRENT version onto the apply — a subject that has since moved
      // refuses instead of silently applying (kind read from records, never
      // assumed).
      let selection: { kind: string; name: string; version: string } | undefined;
      const subjects = await gate.query({ record: "instance", subject: item.subject });
      if (subjects.count === 1) {
        const subject = subjects.records[0];
        const version = await gate.resolve(subject.id);
        if (!subject.kind) throw new Error(`instance ${subject.id} has no kind`);
        selection = {
          kind: subject.kind,
          name: subject.subject,
          version: version.id,
        };
      }
      await gate.applyDecision(
        item.ref,
        option,
        normalizedReason,
        selection,
      );
      setApplied(option);
      /* Anything showing a pending count
         re-syncs the moment a decision lands — no stale badges. */
      window.dispatchEvent(new CustomEvent("sp:decided"));
      onApplied?.();
    } catch (caught) {
      if (caught instanceof GateRefusalError) setRefusal(caught.context);
      else setFailure(caught instanceof Error ? caught.message : String(caught));
    } finally {
      setBusy(null);
    }
  }

  return (
    <Card>
      <div className="flex flex-col gap-1">
        <b className="text-label font-semibold text-balance">
          {item.sentence}
        </b>
        <div className="flex flex-wrap items-center gap-1.5">
          <Badge color="purple" title={item.kind}>
            {actLabel(item)}
          </Badge>
          {/* The subject navigates when it
              IS an instance — the one shared rule (InstanceChip), a plain chip
              when subject_kind is null. */}
          <SubjectChip kind={item.subject_kind} subject={item.subject} />
          <Badge
            color={BINDING_COLORS[item.binding_status]}
            title="whether this proposal still matches the subject exactly as it was when proposed"
          >
            {item.binding_status}
          </Badge>
        </div>
        {/* Who raised this, and when — the
            record knows; now the face says so. Relative time reads at a glance;
            the exact instant rides the title tooltip. */}
        <div className="text-caption text-muted-foreground">
          proposed by{" "}
          <span className="font-mono" title={item.proposed_by}>
            {shortId(item.proposed_by)}
          </span>{" "}
          · <span title={fmtWhen(item.proposed_at)}>{fmtAgo(item.proposed_at)}</span>
        </div>
      </div>

      {size === "L" && (
        /* polish (emil: the sentence and the choice lead; detail one click
           away): the raw proposal payload sits behind a disclosure — still raw,
           never dropped. */
        <details className="mt-3 group">
          <summary className="cursor-pointer list-none text-micro text-muted-foreground transition-colors duration-100 ease-(--ease) hover:text-foreground">
            <span className="inline-block transition-transform duration-150 ease-(--ease) group-open:rotate-90">
              ▸
            </span>{" "}
            what's proposed
          </summary>
          <pre className="mt-2 max-h-56 overflow-auto rounded-(--radius-control) bg-secondary p-2.5 font-mono text-caption leading-normal">
            {JSON.stringify(item.record, null, 2)}
          </pre>
        </details>
      )}

      {applied ? (
        /* The receipt is the post-action
           state — the decision doesn't evaporate; it says what happened,
           under whose name. */
        <div className="mt-3 flex flex-wrap items-baseline gap-2">
          <Badge color="green">✓ {applied}</Badge>
          <span className="text-caption text-muted-foreground">
            “{reason.trim()}” — recorded under your name
          </span>
        </div>
      ) : (
        <div className="mt-3 flex flex-col gap-2.5">
          <Input
            value={reason}
            onChange={(event) => setReason(event.target.value)}
            placeholder="why? — recorded on the decision"
            className="max-w-md"
          />
          <div className="flex flex-wrap gap-2">
            {item.options.map((option, index) => (
              <span key={option.name} className="flex flex-col gap-0.5">
                {/* The button stays pressable
                    with an empty reason so the refusal below fires VISIBLY —
                    a disabled button with no explanation is a silent ignore. */}
                <Button
                  variant={
                    index === 0 && emphasis === "primary" ? "default" : "outline"
                  }
                  size="sm"
                  disabled={busy !== null}
                  onClick={() => decide(option.name)}
                >
                  {busy === option.name
                    ? "Applying…"
                    : /* polish (emil: defaults matter) — a schema-less option
                         falls back to its wire name; present it as a label,
                         submit the exact name */
                      option.label === option.name
                      ? option.label.charAt(0).toUpperCase() +
                        option.label.slice(1).replace(/-/g, " ")
                      : option.label}
                </Button>
                {option.effect && (
                  <span className="max-w-40 text-micro text-muted-foreground">
                    {option.effect}
                  </span>
                )}
              </span>
            ))}
          </div>
        </div>
      )}

      {refusal && (
        <div className="mt-3">
          <RefusalEnvelope context={refusal} />
        </div>
      )}
      {failure && <p className="mt-3 text-caption text-destructive">{failure}</p>}
    </Card>
  );
}
