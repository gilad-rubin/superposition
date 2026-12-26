/*
 * RefusalEnvelope — the one renderer of the gate's AARP refusal
 * (decision:false + context naming actor/act/scope/missing). Reconciliation
 * ledger: "AARP envelopes become the refusal toast/panel content — richer
 * than the mock's generic errors." Structure borrows the mock's compat
 * banner: tinted panel, bold lead sentence, detail rows.
 */

import type { RefusalContext } from "@/lib/records";

const DETAIL_KEYS = ["actor", "act", "scope", "missing", "channel"] as const;

export function RefusalEnvelope({ context }: { context: RefusalContext }) {
  const details = DETAIL_KEYS.filter((key) => context[key] !== undefined);
  return (
    <div
      role="alert"
      className="rounded-(--radius-field) bg-(--badge-red-surface) px-3.5 py-3 ring-1 ring-inset ring-(--badge-red-border)"
    >
      <div className="text-label font-semibold text-(--badge-red-text-strong)">
        The gate refused
      </div>
      <p className="mt-0.5 text-caption text-foreground/80">{context.reason}</p>
      {details.length > 0 && (
        <dl className="mt-2 grid grid-cols-[auto_1fr] gap-x-3 gap-y-0.5">
          {details.map((key) => (
            <div key={key} className="contents">
              <dt className="text-micro font-bold uppercase tracking-[0.05em] text-muted-foreground">
                {key}
              </dt>
              <dd className="font-mono text-caption break-all">{String(context[key])}</dd>
            </div>
          ))}
        </dl>
      )}
    </div>
  );
}
