/*
 * The Instance workspace shell — /k/:kind/:name. Opening any instance ENTERS
 * ITS OWN shell: the workspace sidebar is
 * replaced by "← Back to workspace", the instance's identity header, and a
 * nested left nav whose panes are derived from MANIFEST DATA — never from the
 * kind's name (lib/instance-nav). A docked, always-on playground sits on the
 * far right of every pane for chat-servable instances, exactly as their agent
 * shell docks the Playground on every configure page.
 *
 * The panes (Overview / the content collection / Indexes / Configure /
 * Versions / Conversations) live here too, so the ONE version surface (Versions
 * widget) and the ONE chat surface (ChatWidget) are imported once and reused —
 * the import-path laws the contract test enforces.
 */

import { useEffect, useMemo, useState } from "react";
import {
  Link,
  Navigate,
  NavLink,
  Outlet,
  useOutletContext,
  useParams,
} from "react-router-dom";
import { ArrowLeft, ChevronDown } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { TestSetCases } from "@/kit/cases";
import { ChatWidget } from "@/kit/chat";
import { TraceStory } from "@/kit/trace-story";
import { Versions } from "@/kit/versions";
import { gate, isConfirmedAbsent } from "@/lib/gate";
import { fmtWhen, initial, kindLabelSingular, shortId } from "@/lib/format";
import {
  contentCollections,
  defaultPaneSegment,
  instancePanes,
  type ContentCollection,
} from "@/lib/instance-nav";
import { kindIcon } from "@/lib/kind-icon";
import type { ChatPosture, Json, KindManifest, Manifest } from "@/lib/records";
import { useGate } from "@/lib/use-gate";
import { cn } from "@/lib/utils";

/* ---------------------------------------------------------------- context */

interface InstanceCtx {
  kind: string;
  name: string;
  address: string;
  manifest: KindManifest | undefined;
  version: Manifest;
  chatServable: boolean;
  reload: () => void;
}

function useInstance(): InstanceCtx {
  return useOutletContext<InstanceCtx>();
}

/** A door/read outcome (review R5): a CONFIRMED-ABSENT read (404/501) hides
 * quietly; any OTHER failure stays VISIBLE as an error, never a plausibly-bare
 * page. */
type Probe<T> =
  | { state: "yes"; value: T }
  | { state: "no" }
  | { state: "unavailable"; reason: string };

async function probe<T>(read: () => Promise<T>): Promise<Probe<T>> {
  try {
    return { state: "yes", value: await read() };
  } catch (caught) {
    if (isConfirmedAbsent(caught)) return { state: "no" };
    return {
      state: "unavailable",
      reason: caught instanceof Error ? caught.message : String(caught),
    };
  }
}

/* ------------------------------------------------------------------ shell */

export function InstanceShell() {
  const { kind = "", name = "" } = useParams();
  const address = `${kind}/${name}`;
  const { data, error, loading, reload } = useGate<{
    version: Manifest;
    manifest: KindManifest;
    chat: Probe<ChatPosture>;
    cases: Probe<unknown>;
  }>(async () => {
    const [version, manifest] = await Promise.all([
      gate.resolve(address),
      gate.kind(kind),
    ]);
    // Discovered from the door's posture and the case-set read — never a kind
    // name. A non-absent failure of either stays VISIBLE (review R5).
    const [chat, cases] = await Promise.all([
      probe<ChatPosture>(() => gate.chatPosture()),
      probe(() => gate.testSet(version.id)),
    ]);
    return { version, manifest, chat, cases };
  }, [address]);

  if (loading) {
    return (
      <div className="flex min-h-svh items-center justify-center text-caption text-muted-foreground">
        Loading…
      </div>
    );
  }
  if (error || !data) {
    return (
      <div className="flex min-h-svh flex-col items-center justify-center gap-3">
        <p className="text-caption text-destructive">
          {error?.message ?? "This instance could not be loaded."}
        </p>
        <Button variant="outline" size="sm" asChild>
          <Link to="/">← Back to workspace</Link>
        </Button>
      </div>
    );
  }

  const { version, manifest, chat, cases } = data;
  const chatServable =
    chat.state === "yes" && chat.value.targets.includes(address);
  const hasCases = cases.state === "yes";
  const panes = instancePanes(manifest, version.state, hasCases);
  const versionNumber = version.state["version"];
  const status =
    typeof version.state["status"] === "string" ? String(version.state["status"]) : null;
  const ctx: InstanceCtx = { kind, name, address, manifest, version, chatServable, reload };

  return (
    <div className="min-h-svh bg-background">
      <div data-shot="frame" className="flex min-h-svh">
        <InstanceSidebar
          kind={kind}
          name={name}
          panes={panes}
          version={versionNumber}
          status={status}
        />
        <main className="flex min-w-0 flex-1">
          <div className="min-w-0 flex-1">
            <div className="mx-auto max-w-(--app-max-w) px-6 lg:px-8">
              {/* review R5: a non-absent read failure stays VISIBLE — never a
                  plausibly-bare page. */}
              {chat.state === "unavailable" && (
                <div
                  role="alert"
                  className="mt-(--screen-pad-top) rounded-(--radius-field) bg-(--badge-red-surface) px-3.5 py-2 text-caption text-(--badge-red-text-strong) ring-1 ring-inset ring-(--badge-red-border)"
                >
                  The chat door could not be read — the playground is unavailable:{" "}
                  <span className="font-mono text-micro">{chat.reason}</span>
                </div>
              )}
              {cases.state === "unavailable" && (
                <div
                  role="alert"
                  className="mt-(--screen-pad-top) rounded-(--radius-field) bg-(--badge-red-surface) px-3.5 py-2 text-caption text-(--badge-red-text-strong) ring-1 ring-inset ring-(--badge-red-border)"
                >
                  The case-set read failed — a Cases pane may be missing:{" "}
                  <span className="font-mono text-micro">{cases.reason}</span>
                </div>
              )}
              <Outlet context={ctx} />
            </div>
          </div>
          {chatServable && (
            <aside className="sticky top-0 hidden h-svh w-[360px] shrink-0 flex-col border-l bg-card xl:flex">
              <div className="flex items-center justify-between border-b px-4 py-3">
                <span className="text-micro font-bold uppercase tracking-[0.05em] text-muted-foreground">
                  Playground
                </span>
                <span className="text-micro text-soft-foreground">recorded, stamped as you</span>
              </div>
              <div className="min-h-0 flex-1 overflow-auto px-3 py-3">
                <ChatWidget size="M" target={address} />
              </div>
            </aside>
          )}
        </main>
      </div>
    </div>
  );
}

function InstanceSidebar({
  kind,
  name,
  panes,
  version,
  status,
}: {
  kind: string;
  name: string;
  panes: ReturnType<typeof instancePanes>;
  version: unknown;
  status: string | null;
}) {
  const base = `/k/${kind}/${encodeURIComponent(name)}`;
  const groups: { label: string | null; items: typeof panes }[] = [
    { label: null, items: panes.filter((p) => p.group === "top") },
    { label: "Configure", items: panes.filter((p) => p.group === "Configure") },
    { label: "Monitor", items: panes.filter((p) => p.group === "Monitor") },
  ];

  return (
    <nav className="sticky top-0 flex h-svh w-(--sidebar-w) shrink-0 flex-col border-r bg-card">
      <div className="px-2 pt-3">
        <NavLink
          to="/"
          className="mx-1 flex items-center gap-1.5 rounded-lg px-2 py-1.5 text-caption text-muted-foreground outline-none hover:bg-secondary hover:text-foreground focus-visible:ring-2 focus-visible:ring-(--primary-ring)"
        >
          <ArrowLeft strokeWidth={1.8} className="size-3.5" aria-hidden />
          Back to workspace
        </NavLink>
        <div className="mx-1 mt-1 flex items-center gap-2.5 rounded-lg border bg-card px-2.5 py-2">
          <span
            aria-hidden
            className="flex size-7 shrink-0 items-center justify-center rounded-[9px] bg-(--badge-blue-surface) text-label font-extrabold text-(--badge-blue-text-strong)"
          >
            {initial(name)}
          </span>
          <span className="min-w-0 flex-1">
            <span className="block truncate text-label font-semibold" title={name}>
              {name}
            </span>
            <span className="block text-micro text-soft-foreground">
              {kindLabelSingular(kind)}
              {typeof version === "number" ? ` · v${version}` : ""}
              {status ? ` · ${status}` : ""}
            </span>
          </span>
        </div>
        {/* Branch context (copy-only future: ADR 0006 Track/Pin territory). */}
        <div
          className="mx-1 mt-1 flex items-center gap-2 rounded-lg px-2.5 py-1.5 text-caption text-muted-foreground"
          title="Config branches / traffic-split are future (ADR 0006 Track/Pin)."
        >
          <span className="size-2 shrink-0 rounded-full ring-1 ring-inset ring-border" aria-hidden />
          <span className="min-w-0 flex-1 truncate">Main</span>
          <ChevronDown strokeWidth={1.8} className="size-3.5 text-soft-foreground" aria-hidden />
        </div>
      </div>

      <div className="mt-2 flex-1 overflow-y-auto pb-3">
        {groups.map((group, gi) => (
          <div key={gi}>
            {group.label && (
              <div className="px-[18px] pb-1.5 pt-4 text-[11px] font-semibold uppercase tracking-[0.08em] text-soft-foreground">
                {group.label}
              </div>
            )}
            {group.items.map((pane) => {
              const Icon = kindIcon(pane.icon);
              return (
                <NavLink
                  key={pane.id}
                  to={`${base}/${pane.segment}`}
                  className={({ isActive }) =>
                    cn(
                      "group mx-2 flex items-center gap-2.5 rounded-lg px-2.5 py-[7px] text-label text-foreground/70 outline-none transition-[background-color,color] duration-150 ease-(--ease) hover:bg-secondary hover:text-foreground focus-visible:bg-secondary focus-visible:ring-2 focus-visible:ring-(--primary-ring) focus-visible:ring-inset",
                      isActive && "bg-secondary font-medium text-foreground",
                    )
                  }
                >
                  {({ isActive }) => (
                    <>
                      <Icon
                        strokeWidth={1.8}
                        className={cn(
                          "size-4 shrink-0 text-soft-foreground transition-colors duration-150 ease-(--ease) group-hover:text-foreground/70",
                          isActive && "text-primary",
                        )}
                      />
                      <span className="min-w-0 flex-1 truncate">{pane.label}</span>
                    </>
                  )}
                </NavLink>
              );
            })}
          </div>
        ))}
      </div>
    </nav>
  );
}

/** The index route: an instance opens on its default pane — Documents for a
 * content-bearing knowledge base (the ratified "opens on contents" law),
 * Overview otherwise. Derived from manifest + state, never a kind name. */
export function InstanceDefaultRedirect() {
  const { manifest, version } = useInstance();
  return <Navigate to={defaultPaneSegment(manifest, version.state)} replace />;
}

/* --------------------------------------------------------- shared helpers */

function ValueRows({ values }: { values: Json }) {
  const entries = Object.entries(values);
  if (entries.length === 0) {
    return <p className="text-caption text-muted-foreground">No configured values.</p>;
  }
  return (
    <dl className="flex flex-col">
      {entries.map(([key, value]) => (
        <div key={key} className="flex items-baseline gap-3 border-b py-1.5 last:border-b-0">
          <dt className="w-52 shrink-0 truncate font-mono text-caption" title={key}>
            {key}
          </dt>
          <dd className="min-w-0 flex-1 break-words text-caption text-foreground/80">
            {typeof value === "string" ? value : JSON.stringify(value)}
          </dd>
        </div>
      ))}
    </dl>
  );
}

function PaneHeader({ title, hint }: { title: string; hint?: string }) {
  return (
    <div className="pt-(--screen-pad-top)">
      <h2 className="text-title text-balance">{title}</h2>
      {hint && <p className="mt-0.5 text-caption text-muted-foreground">{hint}</p>}
    </div>
  );
}

/** The survey's empty-state pattern, everywhere: one-line FACT + one-line
 * INTENT + a primary CTA + a "Learn how" secondary (an inline disclosure, so
 * the pattern holds without an external docs site). Plain-register copy. */
function EmptyState({
  fact,
  intent,
  cta,
  learn,
}: {
  fact: string;
  intent: string;
  cta?: React.ReactNode;
  learn?: string;
}) {
  return (
    <div className="rounded-(--radius-card) border border-dashed p-[30px] text-center text-muted-foreground">
      <b className="block text-foreground">{fact}</b>
      <span className="mx-auto mt-1 block max-w-prose text-caption">{intent}</span>
      {(cta || learn) && (
        <div className="mt-3 flex flex-col items-center gap-2">
          {cta}
          {learn && (
            <details className="text-caption">
              <summary className="w-fit cursor-pointer select-none text-muted-foreground underline decoration-dotted hover:text-foreground">
                Learn how
              </summary>
              <p className="mx-auto mt-1 max-w-prose text-micro text-pretty">{learn}</p>
            </details>
          )}
        </div>
      )}
    </div>
  );
}

/** The attached-from-pool linguistic pattern (their load-bearing "attached"
 * word). A pool exists at the workspace level; an instance attaches a subset.
 * With no attach VERB in the sanctioned seams and no manifest link declaring
 * an instance's attachments, this surface is HONESTLY read-only and empty —
 * the empty-state copy carries the exact pattern, and the note says attach is
 * not yet a gate verb (logged). */
function AttachedPools({ kind }: { kind: string }) {
  const singular = kindLabelSingular(kind).toLowerCase();
  return (
    <div className="grid gap-(--grid-gap) sm:grid-cols-2">
      <section className="flex flex-col gap-2">
        <div className="text-micro font-bold uppercase tracking-[0.05em] text-muted-foreground">
          Attached datasets
        </div>
        <EmptyState
          fact={`This ${singular} has no attached datasets yet`}
          intent="Datasets live in the workspace pool; an instance attaches the subset it is scored against."
          cta={
            <Button variant="outline" size="sm" asChild>
              <Link to="/">Browse the Datasets pool →</Link>
            </Button>
          }
          learn="Attaching a dataset to an instance is a governed act. The attach verb is not in this build yet, so this stays read-only — browse the workspace pool to see what exists."
        />
      </section>
      <section className="flex flex-col gap-2">
        <div className="text-micro font-bold uppercase tracking-[0.05em] text-muted-foreground">
          Attached run definitions
        </div>
        <EmptyState
          fact={`This ${singular} has no attached run definitions yet`}
          intent="Run definitions are the code-defined ways this product runs; an instance attaches the ones it uses."
          cta={
            <Button variant="outline" size="sm" asChild>
              <Link to="/library">Browse Run definitions →</Link>
            </Button>
          }
          learn="Which run definitions an instance uses is derived from its birth resolution. A read-only attached view + an attach verb are future work."
        />
      </section>
    </div>
  );
}

/* --------------------------------------------------------------- Overview */

export function InstanceOverview() {
  const { kind, name, manifest, version, chatServable } = useInstance();
  const chosen = (version.state["chosen"] as Json | undefined) ?? {};
  const status =
    typeof version.state["status"] === "string" ? String(version.state["status"]) : null;
  const statusMeaning = status ? manifest?.lifecycle_meanings[status] : undefined;
  const base = `/k/${kind}/${encodeURIComponent(name)}`;

  return (
    <div className="screen flex flex-col gap-4 pb-(--screen-pad-bottom)">
      <PaneHeader title="Overview" />

      {/* Born-first outcome, never hidden: the lifecycle stage explains itself
          on sight. */}
      {status && (
        <Card className="flex items-start gap-3">
          <Badge color="blue">{status}</Badge>
          <p className="text-caption text-foreground/80">
            {statusMeaning ?? "This instance is registered and queryable."}
          </p>
        </Card>
      )}

      {/* Spotlight-style quick actions. */}
      <Card className="flex flex-col gap-1 p-0">
        {chatServable && (
          <Link
            to={`${base}/configure`}
            className="flex items-center gap-2.5 border-b px-4 py-3 text-label outline-none hover:bg-secondary focus-visible:bg-secondary"
          >
            <span aria-hidden>💬</span>
            <span className="min-w-0 flex-1">Try it in the docked playground</span>
            <span className="text-caption text-muted-foreground">→</span>
          </Link>
        )}
        <Link
          to={`${base}/configure`}
          className="flex items-center gap-2.5 border-b px-4 py-3 text-label outline-none hover:bg-secondary focus-visible:bg-secondary"
        >
          <span aria-hidden>⚙️</span>
          <span className="min-w-0 flex-1">Configure {kindLabelSingular(kind).toLowerCase()}</span>
          <span className="text-caption text-muted-foreground">→</span>
        </Link>
        <Link
          to={`${base}/versions`}
          className="flex items-center gap-2.5 px-4 py-3 text-label outline-none hover:bg-secondary focus-visible:bg-secondary"
        >
          <span aria-hidden>🏷</span>
          <span className="min-w-0 flex-1">Review versions &amp; who moved the live pointer</span>
          <span className="text-caption text-muted-foreground">→</span>
        </Link>
      </Card>

      <Card>
        <div className="text-micro font-bold uppercase tracking-[0.05em] text-muted-foreground">
          Current configuration — read-only
        </div>
        <div className="mt-1.5">
          <ValueRows values={chosen} />
        </div>
        <p className="mt-2 text-micro text-muted-foreground">
          the current version's chosen values; changing anything mints a new
          recorded version — nothing is ever edited in place (see Configure).
        </p>
      </Card>

      <AttachedPools kind={kind} />

      <div className="flex flex-wrap items-center gap-2 text-caption text-muted-foreground">
        <span className="font-mono" title={version.id}>
          {shortId(version.id)}
        </span>
        <span>· by</span>
        <span className="font-mono">{shortId(version.principal)}</span>
        <span>· created {fmtWhen(version.created_at)}</span>
      </div>
    </div>
  );
}

/* -------------------------------------------------------------- Documents */

/** A generic cell for a collection value: scalars render as text, arrays as a
 * "{n} {key}" grain count (the row's derived cells), objects as short JSON. */
function cellText(key: string, value: unknown): string {
  if (value === null || value === undefined) return "—";
  if (Array.isArray(value)) return `${value.length} ${key}`;
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

function DocumentsTable({
  collection,
  selectedIndex,
  onSelect,
}: {
  collection: ContentCollection;
  selectedIndex: number | null;
  onSelect: (index: number) => void;
}) {
  const columns = useMemo(() => {
    const seen: string[] = [];
    for (const row of collection.rows) {
      for (const key of Object.keys(row)) if (!seen.includes(key)) seen.push(key);
    }
    return seen;
  }, [collection]);

  return (
    <Card className="overflow-hidden p-0">
      <Table>
        <TableHeader>
          <TableRow>
            {columns.map((column) => (
              <TableHead key={column} className="capitalize">
                {column}
              </TableHead>
            ))}
          </TableRow>
        </TableHeader>
        <TableBody>
          {collection.rows.map((row, index) => (
            <TableRow
              key={String(row.id ?? index)}
              data-clickable="true"
              data-active={selectedIndex === index ? "true" : undefined}
              className={selectedIndex === index ? "bg-secondary" : undefined}
              onClick={() => onSelect(index)}
            >
              {columns.map((column) => (
                <TableCell key={column} className="max-w-[220px] truncate">
                  <span title={cellText(column, row[column])}>
                    {cellText(column, row[column])}
                  </span>
                </TableCell>
              ))}
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </Card>
  );
}

/** The document inspector — a kind-generic right-side panel: the row's fields
 * rendered as data (scalars inline; array grains as their count + a shallow
 * sample; nested objects as JSON), plus provenance. Content preview uses an
 * adopted-viewer approach where feasible; a graceful "preview unavailable"
 * state is honest for this slice — we never build a PDF engine. */
function DocumentInspector({
  row,
  onClose,
}: {
  row: Record<string, unknown>;
  onClose: () => void;
}) {
  const title =
    (typeof row.title === "string" && row.title) ||
    (typeof row.name === "string" && row.name) ||
    (typeof row.id === "string" && row.id) ||
    "Document";
  return (
    <aside className="w-full shrink-0 lg:w-[340px]">
      <Card className="flex flex-col gap-3">
        <div className="flex items-start justify-between gap-2">
          <b className="min-w-0 break-words text-label">{title}</b>
          <button
            type="button"
            onClick={onClose}
            className="shrink-0 text-caption text-muted-foreground hover:text-foreground"
            aria-label="Close inspector"
          >
            ✕
          </button>
        </div>
        <div>
          <div className="text-micro font-bold uppercase tracking-[0.05em] text-muted-foreground">
            Metadata &amp; derived cells
          </div>
          <dl className="mt-1 flex flex-col">
            {Object.entries(row).map(([key, value]) => (
              <div key={key} className="flex flex-col gap-0.5 border-b py-1.5 last:border-b-0">
                <dt className="font-mono text-micro text-muted-foreground">{key}</dt>
                <dd className="break-words text-caption text-foreground/80">
                  {Array.isArray(value) ? (
                    <span>
                      {value.length} {key}
                      {value.length > 0 && (
                        <span className="ml-1 text-muted-foreground">
                          (grain — {value.length} row{value.length === 1 ? "" : "s"})
                        </span>
                      )}
                    </span>
                  ) : value !== null && typeof value === "object" ? (
                    <pre className="max-h-40 overflow-auto rounded-(--radius-control) bg-secondary p-2 font-mono text-micro">
                      {JSON.stringify(value, null, 2)}
                    </pre>
                  ) : (
                    valueText(value)
                  )}
                </dd>
              </div>
            ))}
          </dl>
        </div>
        <div className="rounded-(--radius-field) border border-dashed p-4 text-center text-caption text-muted-foreground">
          Content preview unavailable — an adopted viewer (PDF/text) mounts here
          when the content bytes are served. No engine is built in this slice.
        </div>
      </Card>
    </aside>
  );
}

export function InstanceDocuments() {
  const { version, manifest, kind } = useInstance();
  const [selected, setSelected] = useState<number | null>(null);
  const collections = contentCollections(version.state);
  const primary = collections[0];
  const label = primary?.label ?? "Documents";
  // The declared count column (generic — the number-typed column, not a kind
  // name) gives the collection size even when the item rows themselves live in
  // a content blob no sanctioned seam exposes yet.
  const countColumn = manifest?.columns.find((c) => c.type === "number");
  const count =
    countColumn && typeof version.state[countColumn.name] === "number"
      ? (version.state[countColumn.name] as number)
      : primary?.rows.length ?? null;
  const contentDigest = version.materials.find((m) => m.name === "content")?.digest;
  const selectedRow =
    primary && selected !== null ? primary.rows[selected] : undefined;

  return (
    <div className="screen flex flex-col gap-4 pb-(--screen-pad-bottom)">
      <PaneHeader
        title={label}
        hint="The raw source material of this knowledge base — each row's metadata and derived cells, rendered as data. Click a row to inspect it."
      />
      {primary && primary.rows.length > 0 ? (
        /* A kind whose version state carries its collection inline renders the
           full item table (kind-generic, columns-as-data) + the row inspector
           on the right — clicking a row opens its metadata and derived cells. */
        <>
          <div className="flex items-center gap-2 text-caption text-muted-foreground">
            <span>{primary.rows.length} in the collection</span>
          </div>
          <div className="flex flex-col gap-(--grid-gap) lg:flex-row lg:items-start">
            <div className="min-w-0 flex-1">
              <DocumentsTable
                collection={primary}
                selectedIndex={selected}
                onSelect={(index) => setSelected(index === selected ? null : index)}
              />
            </div>
            {selectedRow && (
              <DocumentInspector row={selectedRow} onClose={() => setSelected(null)} />
            )}
          </div>
          <p className="max-w-prose text-micro text-pretty text-muted-foreground">
            An accepted item stays visible even if a search index failed —
            content acceptance and search readiness are separate facts.
          </p>
        </>
      ) : count && count > 0 ? (
        /* The knowledge base HAS content (the count is authoritative), but the
           per-item list lives in a content blob the current seams don't
           expose. Show the true count honestly — never invent rows, never a
           false "empty" — and name the projection that will carry the table. */
        <>
          <Card className="flex flex-col gap-2">
            <div className="flex items-baseline gap-2">
              <span className="text-title font-semibold">{count}</span>
              <span className="text-caption text-muted-foreground">
                {label.toLowerCase()} in this collection
              </span>
              {contentDigest && (
                <span
                  className="ml-auto font-mono text-micro text-muted-foreground"
                  title={contentDigest}
                >
                  content {contentDigest.slice(0, 8)}
                </span>
              )}
            </div>
            <p className="text-caption text-muted-foreground">
              The per-item table and inspector — each row's metadata and derived
              cells rendered as data — arrive with the content-collection
              projection. The count above is authoritative; nothing here is
              invented while the item rows are not yet served.
            </p>
          </Card>
          <p className="max-w-prose text-micro text-pretty text-muted-foreground">
            An accepted item stays visible even if a search index failed —
            content acceptance and search readiness are separate facts.
          </p>
        </>
      ) : (
        <EmptyState
          fact={`This ${kindLabelSingular(kind).toLowerCase()} has no ${label.toLowerCase()} yet`}
          intent="Source material arrives through ingestion. Uploads land here the moment they are accepted, even before every search index is ready."
          cta={
            <Button variant="outline" size="sm" asChild>
              <Link to="/intake">Go to Intake →</Link>
            </Button>
          }
          learn="Documents are added by running the knowledge base's ingestion operation. Each upload is an accepted, recorded item; indexing readiness is a separate fact per item."
        />
      )}
    </div>
  );
}

/* ---------------------------------------------------------------- Indexes */

export function InstanceIndexes() {
  return (
    <div className="screen flex flex-col gap-4 pb-(--screen-pad-bottom)">
      <PaneHeader
        title="Indexes"
        hint="Named, rebuildable query projections of this collection. Which one serves is a pointer, never a property."
      />
      <EmptyState
        fact="Search indexes arrive with the A-wave"
        intent="A knowledge base is never born indexless. The per-index availability table, plan preview, and the search playground land when the attach-index wave ships — nothing is invented here in the meantime."
        learn="An index is a named, rebuildable query projection of this collection. Building one never makes it live; a Retrieval Profile pointer decides which index serves (the alias law)."
      />
    </div>
  );
}

/* -------------------------------------------------------------- Configure */

/** A draft value renders as the control its type implies; a structured value
 * (rules, nested config) is shown read-only this slice. */
function DraftField({
  name,
  value,
  onChange,
  changed,
}: {
  name: string;
  value: unknown;
  onChange: (value: unknown) => void;
  changed: boolean;
}) {
  let control: React.ReactNode;
  if (typeof value === "boolean") {
    control = (
      <label className="flex items-center gap-2 text-caption">
        <input type="checkbox" checked={value} onChange={(e) => onChange(e.target.checked)} />
        enabled
      </label>
    );
  } else if (typeof value === "number") {
    control = (
      <Input
        type="number"
        className="w-32"
        value={String(value)}
        onChange={(e) => onChange(e.target.value === "" ? 0 : Number(e.target.value))}
      />
    );
  } else if (typeof value === "string") {
    control =
      value.length > 60 ? (
        <textarea
          rows={3}
          className="w-full rounded-(--radius-control) border border-input bg-card px-3 py-1.5 text-caption outline-none focus-visible:ring-2 focus-visible:ring-ring/30"
          value={value}
          onChange={(e) => onChange(e.target.value)}
        />
      ) : (
        <Input className="max-w-96" value={value} onChange={(e) => onChange(e.target.value)} />
      );
  } else {
    control = (
      <pre className="max-h-32 overflow-auto rounded-(--radius-control) bg-secondary p-2 font-mono text-micro">
        {JSON.stringify(value, null, 2)}
      </pre>
    );
  }
  return (
    <div className="flex flex-col gap-1 border-b py-2.5 last:border-b-0">
      <div className="flex items-baseline gap-2">
        <span className="font-mono text-caption">{name}</span>
        {changed && (
          <Badge color="orange" title="edited — not yet published">
            edited
          </Badge>
        )}
      </div>
      {control}
    </div>
  );
}

function valueText(value: unknown): string {
  if (value === null || value === undefined) return "—";
  return typeof value === "string" ? value : JSON.stringify(value);
}

/** Review changes — the before/after diff + the required reason (their commit
 * message is our reason), confirming through the version-minting path. The
 * gate mints versions server-side (a browser cannot mint a resolution — the
 * same physics the Run surface states); this build carries no configure-mint
 * seam, so Confirm surfaces exactly what WOULD be recorded rather than
 * inventing a version. Nothing here is faked. */
function ReviewChanges({
  changed,
  saved,
  draft,
  onClose,
}: {
  changed: string[];
  saved: Json;
  draft: Json;
  onClose: () => void;
}) {
  const [reason, setReason] = useState("");
  const [confirmed, setConfirmed] = useState(false);
  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-4"
      role="dialog"
      aria-modal="true"
    >
      <Card className="max-h-[85vh] w-full max-w-2xl overflow-auto">
        <div className="flex items-center justify-between">
          <h3 className="text-label font-semibold">Review changes</h3>
          <button
            type="button"
            onClick={onClose}
            className="text-caption text-muted-foreground hover:text-foreground"
          >
            ✕
          </button>
        </div>
        <p className="mt-1 text-caption text-muted-foreground">
          Publishing records this as a new version through the gate — every
          change is a recorded version, never an edit in place.
        </p>
        <div className="mt-3 flex flex-col rounded-(--radius-field) border">
          <div className="grid grid-cols-[1fr_1fr_1fr] gap-2 border-b bg-secondary px-3 py-1.5 text-micro font-bold uppercase tracking-[0.05em] text-muted-foreground">
            <span>Field</span>
            <span>Before</span>
            <span>After</span>
          </div>
          {changed.map((key) => (
            <div
              key={key}
              className="grid grid-cols-[1fr_1fr_1fr] gap-2 border-b px-3 py-1.5 text-caption last:border-b-0"
            >
              <span className="truncate font-mono" title={key}>
                {key}
              </span>
              <span className="truncate text-muted-foreground line-through" title={valueText(saved[key])}>
                {valueText(saved[key])}
              </span>
              <span className="truncate font-medium" title={valueText(draft[key])}>
                {valueText(draft[key])}
              </span>
            </div>
          ))}
        </div>
        <label className="mt-3 block text-caption">
          Reason for this change{" "}
          <span className="rounded-(--radius-pill) bg-(--badge-red-surface) px-[7px] text-micro font-semibold text-(--badge-red-text-strong)">
            required
          </span>
        </label>
        <textarea
          rows={2}
          className="mt-1 w-full rounded-(--radius-control) border border-input bg-card px-3 py-1.5 text-caption outline-none focus-visible:ring-2 focus-visible:ring-ring/30"
          value={reason}
          onChange={(e) => setReason(e.target.value)}
          placeholder="Why is this changing? (recorded with the new version)"
        />
        {confirmed ? (
          <div className="mt-3 rounded-(--radius-field) bg-(--badge-blue-surface) px-3.5 py-2 text-caption text-(--badge-blue-text-strong)">
            This is exactly what a publish records: the {changed.length} change
            {changed.length === 1 ? "" : "s"} above and the reason “{reason}”.
            Minting the version happens through the gate/SDK (a browser cannot
            mint a resolution); this build carries no configure-mint seam yet, so
            nothing is invented here.
          </div>
        ) : (
          <div className="mt-4 flex items-center gap-2">
            <Button disabled={reason.trim().length === 0} onClick={() => setConfirmed(true)}>
              Publish new version
            </Button>
            <Button variant="outline" onClick={onClose}>
              Cancel
            </Button>
          </div>
        )}
      </Card>
    </div>
  );
}

export function InstanceConfigure() {
  const { version } = useInstance();
  const saved = useMemo(
    () => ((version.state["chosen"] as Json | undefined) ?? {}),
    [version],
  );
  const [draft, setDraft] = useState<Json>(saved);
  const [reviewing, setReviewing] = useState(false);
  const [confirmDiscard, setConfirmDiscard] = useState(false);

  // Re-seed the draft whenever the underlying version changes (a reload after
  // a real mint) — the draft always starts from the SAVED configuration.
  useEffect(() => {
    setDraft(saved);
    setReviewing(false);
    setConfirmDiscard(false);
  }, [saved]);

  const keys = Object.keys(saved);
  const changed = keys.filter(
    (k) => JSON.stringify(draft[k]) !== JSON.stringify(saved[k]),
  );
  const dirty = changed.length > 0;

  return (
    <div className="screen flex flex-col gap-4 pb-24">
      <PaneHeader
        title="Configure"
        hint="Nothing saves as you type. A change becomes a new recorded version only when you publish it."
      />
      {keys.length === 0 ? (
        <Card>
          <p className="text-caption text-muted-foreground">
            This instance has no editable configuration values — its state is
            shaped by its content and runs, not by a config space.
          </p>
        </Card>
      ) : (
        <Card>
          <div className="text-micro font-bold uppercase tracking-[0.05em] text-muted-foreground">
            Configuration draft
          </div>
          <div className="mt-1 flex flex-col">
            {keys.map((key) => (
              <DraftField
                key={key}
                name={key}
                value={draft[key]}
                changed={changed.includes(key)}
                onChange={(value) => setDraft((d) => ({ ...d, [key]: value }))}
              />
            ))}
          </div>
        </Card>
      )}

      {/* The Publish bar appears only when the draft differs (their pending-
          changes pill made concrete). Discard is loud. */}
      {dirty && (
        <div className="fixed inset-x-0 bottom-0 z-40 border-t bg-card/95 backdrop-blur">
          <div className="mx-auto flex max-w-(--app-max-w) items-center gap-3 px-6 py-3 lg:px-8">
            <span className="text-caption text-foreground">
              {changed.length} unpublished change{changed.length === 1 ? "" : "s"}
            </span>
            <span className="ml-auto flex items-center gap-2">
              {confirmDiscard ? (
                <>
                  <span className="text-caption text-(--badge-red-text-strong)">
                    Discard all edits?
                  </span>
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => {
                      setDraft(saved);
                      setConfirmDiscard(false);
                    }}
                  >
                    Yes, discard
                  </Button>
                  <Button variant="ghost" size="sm" onClick={() => setConfirmDiscard(false)}>
                    Keep editing
                  </Button>
                </>
              ) : (
                <>
                  <Button variant="ghost" size="sm" onClick={() => setConfirmDiscard(true)}>
                    Discard
                  </Button>
                  <Button size="sm" onClick={() => setReviewing(true)}>
                    Review changes &amp; publish
                  </Button>
                </>
              )}
            </span>
          </div>
        </div>
      )}

      {reviewing && (
        <ReviewChanges
          changed={changed}
          saved={saved}
          draft={draft}
          onClose={() => setReviewing(false)}
        />
      )}
    </div>
  );
}

/* --------------------------------------------------------------- Versions */

export function InstanceVersionsPane() {
  const { kind, name, manifest, reload } = useInstance();
  return (
    <div className="screen flex flex-col gap-4 pb-(--screen-pad-bottom)">
      <PaneHeader title="Versions" />
      <Versions
        kind={kind}
        name={name}
        size="L"
        onShipped={reload}
        meanings={manifest?.lifecycle_meanings ?? {}}
      />
      <p className="max-w-prose text-micro text-pretty text-muted-foreground">
        Config branches and weighted traffic-split (their publish-to-branch /
        deploy-traffic menu) map to our Track/Pin/Seed edges and releases
        (ADR 0006). Visualizing the split on the serves-pointer is future — the
        live pointer and its who/when/why ledger above are what ship today.
      </p>
    </div>
  );
}

/* ------------------------------------------------------------------ Cases */

/** The curated-dataset surface, kept reachable inside the instance workspace
 * (the ONE cases widget). UI copy says "Case"; the record noun stays golden. */
export function InstanceCasesPane() {
  const { kind, name } = useInstance();
  return (
    <div className="screen flex flex-col gap-4 pb-(--screen-pad-bottom)">
      <PaneHeader
        title="Cases"
        hint="The curated cases of this dataset — each arrives in a published version; an agent proposes one and a person decides."
      />
      <TestSetCases kind={kind} name={name} size="L" />
    </div>
  );
}

/* ---------------------------------------------------------- Conversations */

/** The instance-scoped monitor: the SAME TraceStory the workspace Runs & Traces
 * mounts, pre-scoped by a REMOVABLE filter chip (one component,
 * two scopes). Removing the chip walks up to the
 * workspace-scope Runs & Traces. */
export function InstanceConversations() {
  const { name, address } = useInstance();
  return (
    <div className="screen flex flex-col gap-4 pb-(--screen-pad-bottom)">
      <PaneHeader title="Conversations" />
      <div className="flex items-center gap-2">
        <Link
          to="/runs"
          className="group inline-flex items-center gap-1.5 rounded-(--radius-pill) border bg-(--badge-blue-surface) px-2.5 py-1 text-caption text-(--badge-blue-text-strong) outline-none hover:bg-secondary focus-visible:ring-2 focus-visible:ring-(--primary-ring)"
          title="Remove this scope filter — see all conversations in the workspace"
        >
          Instance: {name}
          <span aria-hidden className="text-soft-foreground group-hover:text-foreground">
            ✕
          </span>
        </Link>
      </div>
      <TraceStory
        filter={{ record: "manifest", role: "resolution", subject: address }}
        size="L"
      />
      <p className="max-w-prose text-micro text-pretty text-muted-foreground">
        This is the same Runs &amp; Traces surface, scoped to this instance by a
        removable chip — no second implementation, exactly one component at two
        scopes.
      </p>
    </div>
  );
}
