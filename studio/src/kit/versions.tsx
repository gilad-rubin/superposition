/*
 * Versions — THE one implementation of the version-history + ship surface
 * (U13). Structure: the mock's agent Versions tab
 * plus the pending set-live transition rendered as a DecisionCard: flipping
 * a deployment IS the existing apply verb, done as the session actor.
 *
 * Everything renders live from records:
 *  - the version chain walks `parent` provenance edges through resolve();
 *  - deployments are `deployments.set-live` decisions; the LIVE pointer is
 *    resolve(<deployment name>) — the gate's own torn-proof fold — never a
 *    client-side reduction;
 *  - a deployment concerns this instance when its release's content pins
 *    intersect the instance's version manifests.
 *
 * Mock deviations carried here: version rows show what records own (when,
 * by, status, changed values) — publish notes/eval chips are T3 material.
 */

import { Badge, BadgeDot } from "@/components/ui/badge";
import { Card } from "@/components/ui/card";
import { DecisionCard } from "@/kit/decision-card";
import { gate } from "@/lib/gate";
import { fmtWhen, shortId } from "@/lib/format";
import type {
  DecisionRecord,
  Json,
  Manifest,
  PendingWorkItem,
} from "@/lib/records";
import { useGate } from "@/lib/use-gate";
import type { WidgetSize } from "@/kit/widget";

interface Deployment {
  subject: string;
  live: Manifest | null;
  /** a decision took the name OFF — distinct from "never shipped" */
  off: boolean;
  moves: DecisionRecord[];
  pending: PendingWorkItem[];
  /** release content pins by decision id — what each move would make live */
  targets: Map<string, Manifest>;
}

interface Loaded {
  history: Manifest[];
  deployments: Deployment[];
  liveVersionIds: Set<string>;
}

function parentOf(manifest: Manifest): string | null {
  return (
    manifest.provenance.find((edge) => edge.relation === "parent")?.target ?? null
  );
}

async function walkHistory(address: string): Promise<Manifest[]> {
  const history: Manifest[] = [];
  const seen = new Set<string>();
  let current: Manifest | null = await gate.resolve(address);
  while (current && !seen.has(current.id) && history.length < 50) {
    seen.add(current.id);
    history.push(current);
    const parent = parentOf(current);
    current = parent ? await gate.resolve(parent) : null;
  }
  return history; // newest first
}

async function load(address: string): Promise<Loaded> {
  const history = await walkHistory(address);
  const versionIds = new Set(history.map((manifest) => manifest.id));

  const rows = await gate.query({ record: "decision", act: "deployments.set-live" });
  const decisions = await Promise.all(rows.records.map((row) => gate.decision(row.id)));
  const releases = new Map<string, Manifest>();
  await Promise.all(
    decisions.map(async (decision) => {
      if (decision.to_manifest && !releases.has(decision.to_manifest)) {
        releases.set(decision.to_manifest, await gate.resolve(decision.to_manifest));
      }
    }),
  );
  const concerns = (decision: DecisionRecord): boolean => {
    const release = decision.to_manifest ? releases.get(decision.to_manifest) : null;
    const content = (release?.state["content"] as string[] | undefined) ?? [];
    return content.some((pin) => versionIds.has(pin));
  };

  const subjects = [...new Set(decisions.filter(concerns).map((d) => d.subject))];
  const pendingItems = (await gate.pending()).filter(
    (item) => item.kind === "deployments.set-live",
  );
  const deployments = await Promise.all(
    subjects.map(async (subject): Promise<Deployment> => {
      let live: Manifest | null = null;
      try {
        live = await gate.resolve(subject);
      } catch {
        live = null; // proposed but never shipped — honest state
      }
      const moves = decisions
        .filter((d) => d.subject === subject && d.status === "resolved")
        .sort((a, b) => (a.resolved_at ?? "").localeCompare(b.resolved_at ?? ""));
      const targets = new Map<string, Manifest>();
      for (const decision of decisions.filter((d) => d.subject === subject)) {
        const release = decision.to_manifest ? releases.get(decision.to_manifest) : null;
        if (release) targets.set(decision.id, release);
      }
      // The fold's own answer: the last applied move with a null target IS
      // the name going off (ADR 0002) — never-shipped keeps reading "not live".
      const last = moves[moves.length - 1];
      return {
        subject,
        live,
        off: last !== undefined && typeof last.to_manifest !== "string",
        moves,
        pending: pendingItems.filter((item) => item.subject === subject),
        targets,
      };
    }),
  );

  const liveVersionIds = new Set<string>();
  for (const deployment of deployments) {
    const content = (deployment.live?.state["content"] as string[] | undefined) ?? [];
    for (const pin of content) if (versionIds.has(pin)) liveVersionIds.add(pin);
  }
  return { history, deployments, liveVersionIds };
}

/** Shallow changed-value chips vs the parent version (the mock's diffchip). */
function changedValues(version: Manifest, parent: Manifest | undefined): string[] {
  const pick = (manifest: Manifest): Json => {
    const chosen = manifest.state["chosen"];
    if (chosen && typeof chosen === "object" && Object.keys(chosen as Json).length) {
      return chosen as Json;
    }
    const summary: Json = {};
    for (const key of ["documents", "cases", "status"]) {
      if (manifest.state[key] !== undefined) summary[key] = manifest.state[key];
    }
    return summary;
  };
  const now = pick(version);
  const before = parent ? pick(parent) : {};
  return Object.keys(now)
    .filter((key) => JSON.stringify(now[key]) !== JSON.stringify(before[key]))
    .map((key) => {
      const value = JSON.stringify(now[key]);
      return `${key}: ${value.length > 24 ? `${value.slice(0, 24)}…` : value}`;
    });
}

export function Versions({
  kind,
  name,
  size,
  onShipped,
  meanings = {},
}: {
  kind: string;
  name: string;
  size: WidgetSize;
  onShipped?: () => void;
  /** Plain-register lifecycle stage meanings (Slice D): the status word on
   * each version row explains itself on hover. */
  meanings?: Record<string, string>;
}) {
  const address = `${kind}/${name}`;
  const { data, error, loading, reload } = useGate<Loaded>(() => load(address), [address]);

  if (loading) return <div className="text-caption text-muted-foreground">Loading…</div>;
  if (error) return <div className="text-caption text-destructive">{error.message}</div>;
  if (!data) return null;
  const { history, deployments, liveVersionIds } = data;

  if (size === "S") {
    return (
      <div className="flex items-baseline gap-2">
        <span className="text-label">Versions</span>
        <b className="font-extrabold">{history.length}</b>
        {liveVersionIds.size > 0 && (
          <Badge color="green">
            <BadgeDot /> live
          </Badge>
        )}
      </div>
    );
  }

  const rows = (
    <div className="flex flex-col">
      {history.map((version, index) => {
        const live = liveVersionIds.has(version.id);
        const chips = changedValues(version, history[index + 1]);
        const versionNumber = version.state["version"];
        return (
          <div
            key={version.id}
            id={`version-${shortId(version.id)}`}
            className="flex scroll-mt-20 items-start gap-3 border-b py-2.5 last:border-b-0"
          >
            {/* the mock's vdot */}
            <span
              className={`mt-1.5 size-[9px] shrink-0 rounded-full ${
                live ? "bg-(--badge-green-text)" : "bg-secondary ring-1 ring-inset ring-border"
              }`}
              aria-hidden
            />
            <div className="min-w-0 flex-1">
              <div className="flex min-w-0 flex-wrap items-center gap-2">
                <b className="text-label font-semibold">
                  {typeof versionNumber === "number" ? `v${versionNumber}` : shortId(version.id)}
                </b>
                {live && (
                  <Badge color="green" title="the live pointer's release pins this version">
                    <BadgeDot /> Live
                  </Badge>
                )}
                {typeof version.state["status"] === "string" && (
                  <Badge color="gray" title={meanings[String(version.state["status"])]}>
                    {String(version.state["status"])}
                  </Badge>
                )}
                <span className="text-caption text-muted-foreground">
                  · {fmtWhen(version.created_at)} · by{" "}
                  <span className="font-mono">{shortId(version.principal)}</span>
                </span>
              </div>
              {chips.length > 0 && (
                <div className="mt-1 flex flex-wrap gap-1">
                  {chips.map((chip) => (
                    <span
                      key={chip}
                      className="rounded-(--radius-control) bg-secondary px-1.5 py-px font-mono text-micro text-muted-foreground"
                    >
                      {chip}
                    </span>
                  ))}
                </div>
              )}
            </div>
            <span
              className="ml-auto shrink-0 truncate font-mono text-micro text-muted-foreground"
              title={version.id}
            >
              {shortId(version.id)}
            </span>
          </div>
        );
      })}
    </div>
  );

  if (size === "M") return <Card className="py-1">{rows}</Card>;

  return (
    <div className="flex flex-col gap-4">
      <Card className="py-1">{rows}</Card>

      {deployments.map((deployment) => {
        /* Draw the tie between this deployment and the versions above. The
           relation is ALREADY on the wire: the live release's
           content pins ∩ this instance's history are exactly the versions this
           deployment serves. Nothing invented — an empty intersection draws no
           false relation. */
        const servedPins =
          (deployment.live?.state["content"] as string[] | undefined) ?? [];
        const served = history.filter((version) => servedPins.includes(version.id));
        const servedLabel = (version: Manifest): string => {
          const number = version.state["version"];
          return typeof number === "number" ? `v${number}` : shortId(version.id);
        };
        return (
          <section key={deployment.subject} className="flex flex-col gap-2">
            <div className="flex flex-wrap items-baseline gap-2">
              <div className="text-micro font-bold uppercase tracking-[0.05em] text-muted-foreground">
                Deployment
              </div>
              <span className="font-mono text-caption">{deployment.subject}</span>
              {deployment.live ? (
                <Badge color="green" title={deployment.live.id}>
                  <BadgeDot /> live · release {shortId(deployment.live.id)}
                </Badge>
              ) : deployment.off ? (
                <Badge color="gray" title="a decision took this deployment off">
                  off — nothing live
                </Badge>
              ) : (
                <Badge color="gray">not live</Badge>
              )}
              {served.map((version) => (
                <a key={version.id} href={`#version-${shortId(version.id)}`}>
                  <Badge
                    color="blue"
                    className="cursor-pointer hover:underline"
                    title="jump to the version this deployment serves"
                  >
                    serves {servedLabel(version)}
                  </Badge>
                </a>
              ))}
            </div>

            {/* the plain-register sentence that answers the question directly:
                what this deployment is, and its tie to the table above */}
            {deployment.live && (
              <p className="text-micro text-muted-foreground">
                <b>{deployment.subject}</b> is the live pointer for <b>{name}</b>
                {served.length > 0 ? (
                  <>
                    {" "}
                    — it currently serves{" "}
                    {served.map(servedLabel).join(", ")} from the versions above.
                  </>
                ) : (
                  "."
                )}
              </p>
            )}

          {/* the tag-moves ledger: who / when / why */}
          {deployment.moves.length > 0 && (
            <Card className="py-1">
              {deployment.moves.map((move) => (
                <div
                  key={move.id}
                  className="flex min-w-0 items-baseline gap-2 border-b py-1.5 text-caption last:border-b-0"
                >
                  <span aria-hidden>🏷</span>
                  {/* polish (make-interfaces-feel-better §10): the ledger
                      timestamp never reflows — truncation lives on the
                      reason, not the facts */}
                  <span className="whitespace-nowrap text-muted-foreground">
                    {move.resolved_at ? fmtWhen(move.resolved_at) : "—"}
                  </span>
                  <span className="font-mono">{shortId(move.resolved_by ?? "")}</span>
                  <span className="min-w-0 truncate">
                    {typeof move.to_manifest === "string" ? (
                      <>
                        moved <b>{deployment.subject}</b> →{" "}
                        <span className="font-mono">{shortId(move.to_manifest)}</span>
                      </>
                    ) : (
                      <>
                        took <b>{deployment.subject}</b> off
                      </>
                    )}
                  </span>
                  <span className="ml-auto min-w-0 truncate text-muted-foreground" title={move.resolved_reason ?? ""}>
                    “{move.resolved_reason}”
                  </span>
                </div>
              ))}
            </Card>
          )}

          {/* the flip: a pending set-live decision IS the existing write */}
          {deployment.pending.map((item, index) => (
            <div key={item.ref} className="flex flex-col gap-1">
              <DecisionCard
                item={item}
                size="L"
                emphasis={index === 0 ? "primary" : "outline"}
                onApplied={() => {
                  reload();
                  onShipped?.();
                }}
              />
              {(() => {
                const proposal = item.record as { proposed_release?: unknown };
                if (proposal?.proposed_release === null) {
                  return (
                    <p className="text-micro text-muted-foreground">
                      would take <b>{deployment.subject}</b> off — nothing live
                    </p>
                  );
                }
                const target = deployment.targets.get(item.ref);
                const evidence = target?.state["reason"];
                return target ? (
                  <p className="text-micro text-muted-foreground">
                    would make <span className="font-mono">{shortId(target.id)}</span>{" "}
                    live{typeof evidence === "string" ? ` — sealed as “${evidence}”` : ""}
                  </p>
                ) : null;
              })()}
            </div>
          ))}
          </section>
        );
      })}

      <p className="max-w-prose text-micro text-pretty text-muted-foreground">
        Every version is immutable; <b>live</b> is a pointer — moving it never
        rewrites values. Applying a move is identity-stamped as you; a move whose
        subject has since moved refuses instead of tearing.
      </p>
    </div>
  );
}
