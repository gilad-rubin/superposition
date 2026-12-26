/*
 * Instances — THE one implementation of the instance-collection surface
 * (U2: "InstanceCards/Table, manifest-driven columns"). The hub's cards and
 * a kind page render this same component (import-path enforced by
 * tests/test_studio_contract.py). Sizes: S (compact rows), M (card grid), L (page surface:
 * card grid or manifest-column table + the family caption).
 *
 * Data enters ONLY as a record filter over the instance plane plus the
 * kind's registered manifest; column VALUES resolve generically through the
 * documented lookup chain — no kind knowledge lives here (U4 falsifier:
 * register a new kind and this renders it with zero edits).
 */

import { useMemo, useState } from "react";
import { Link } from "react-router-dom";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { gate } from "@/lib/gate";
import { fmtWhen, initial, kindLabel } from "@/lib/format";
import type {
  KindColumn,
  KindManifest,
  Manifest,
  RecordRow,
} from "@/lib/records";
import { useGate } from "@/lib/use-gate";
import type { WidgetSize } from "@/kit/widget";

interface InstancesProps {
  kind: string;
  size: WidgetSize;
  /** L only: cards (mock list pages) or the manifest-column table. */
  as?: "cards" | "table";
  limit?: number;
}

interface Loaded {
  manifest: KindManifest;
  rows: RecordRow[];
  versions: Map<string, Manifest>;
}

/** Column value lookup chain: version state -> config layers -> record row. */
function columnValue(
  column: KindColumn,
  row: RecordRow,
  version: Manifest | undefined,
): string | null {
  const state = version?.state ?? {};
  for (const layer of [
    state,
    state["chosen"] as Record<string, unknown> | undefined,
    state["submitted"] as Record<string, unknown> | undefined,
    state["defaulted"] as Record<string, unknown> | undefined,
  ]) {
    const value = layer?.[column.name];
    if (value !== undefined && value !== null) return String(value);
  }
  const fromRow = (row as unknown as Record<string, unknown>)[column.name];
  if (fromRow !== undefined && fromRow !== null) return String(fromRow);
  return null;
}

/** The two load-bearing family sentences, carried from the mock's captions, keyed by the DECLARED
 * family — never by kind name. */
function familyCaption(manifest: KindManifest): string {
  if (manifest.family === "config-backed") {
    return (
      "Creating one names a point in the operation's config space — " +
      "v1 exists immediately, no run needed."
    );
  }
  if (manifest.family === "document-payload") {
    return (
      "Creating one publishes its content as v1 — " +
      "every change after that publishes the next version."
    );
  }
  return (
    "Born queryable: creating one runs the kind's creation operation — " +
    "a recorded run — and every content change bumps its revision."
  );
}

function versionChip(manifest: Manifest | undefined): string {
  const version = manifest?.state["version"];
  return typeof version === "number" ? `v${version}` : "v?";
}

/** A column value, with the kind's plain-register meaning attached as a
 * tooltip when the value is a known lifecycle stage (Slice D — every shown
 * state word explains itself; stages with no meaning show nothing invented). */
function ColumnValue({
  value,
  meanings,
}: {
  value: string | null;
  meanings: Record<string, string>;
}) {
  if (value === null) return <span className="text-muted-foreground">—</span>;
  const meaning = meanings[value];
  if (!meaning) return <>{value}</>;
  return (
    <span
      className="cursor-help underline decoration-dotted underline-offset-2"
      title={meaning}
    >
      {value}
    </span>
  );
}

export function Instances({ kind, size, as = "cards", limit }: InstancesProps) {
  const { data, error, loading } = useGate<Loaded>(async () => {
    const [manifest, result] = await Promise.all([
      gate.kind(kind),
      gate.query({ record: "instance", kind }),
    ]);
    const rows = limit ? result.records.slice(-limit).reverse() : result.records;
    const versions = new Map<string, Manifest>();
    await Promise.all(
      rows.map(async (row) => {
        versions.set(row.id, await gate.resolve(row.id));
      }),
    );
    return { manifest, rows, versions };
  }, [kind, limit]);

  if (loading) return <div className="text-caption text-muted-foreground">Loading…</div>;
  if (error) return <div className="text-caption text-destructive">{error.message}</div>;
  if (!data) return null;
  const { manifest, rows, versions } = data;

  if (rows.length === 0) {
    /* The mock's empty-state gate: honest zero + the door. */
    return (
      <div className="rounded-(--radius-card) border border-dashed p-[30px] text-center text-muted-foreground">
        <b className="block text-foreground">No {kindLabel(kind).toLowerCase()} yet</b>
        <span className="text-caption">
          Instances are created through the gate (SDK) — this page lists them the
          moment they exist.
        </span>
      </div>
    );
  }

  if (size === "S") {
    return (
      <ul className="flex flex-col">
        {rows.map((row) => (
          <li
            key={row.id}
            className="flex items-baseline gap-2 border-b py-1.5 last:border-b-0"
          >
            <span className="text-label">{row.subject}</span>
            <Badge color="gray">{versionChip(versions.get(row.id))}</Badge>
            <span className="ml-auto text-micro text-muted-foreground">
              {fmtWhen(row.created_at)}
            </span>
          </li>
        ))}
      </ul>
    );
  }

  const cards = (
    /* Card grid structure: mock .grid.g2, card anatomy from the
     * mock's agent/KB cards. */
    <div className="grid gap-(--grid-gap) [grid-template-columns:repeat(auto-fill,minmax(var(--card-min-w),1fr))]">
      {rows.map((row) => {
        const version = versions.get(row.id);
        const shown = manifest.columns
          .map((column) => ({ column, value: columnValue(column, row, version) }))
          .filter((entry) => entry.value !== null);
        return (
          <Card key={row.id} data-instance-address={row.id}>
            {/* polish (interfacecraft layout-and-alignment): the title row
                never wraps — the name truncates, the chips stay pinned to
                one optical line. */}
            <div className="flex min-w-0 items-center gap-2.5">
              <span className="flex size-[30px] shrink-0 items-center justify-center rounded-[9px] bg-(--badge-blue-surface) text-label font-extrabold text-(--badge-blue-text-strong)">
                {initial(row.subject)}
              </span>
              <b className="min-w-0 truncate text-label font-semibold" title={row.subject}>
                <Link
                  to={`/k/${kind}/${encodeURIComponent(row.subject)}`}
                  className="hover:underline"
                >
                  {row.subject}
                </Link>
              </b>
              <Badge color="gray">{versionChip(version)}</Badge>
              {manifest.family === "state-backed" && (
                <Badge color="green">registered</Badge>
              )}
            </div>
            {shown.length > 0 && (
              <dl className="mt-2 flex flex-col gap-0.5">
                {shown.map(({ column, value }) => (
                  <div key={column.name} className="flex items-baseline gap-2">
                    <dt className="text-micro font-bold uppercase tracking-[0.05em] text-muted-foreground">
                      {column.label}
                    </dt>
                    <dd className="text-caption">
                      <ColumnValue value={value} meanings={manifest.lifecycle_meanings} />
                    </dd>
                  </div>
                ))}
              </dl>
            )}
            {/* polish: one non-wrapping meta line — truncation over reflow
                (make-interfaces-feel-better §10; full id rides the title) */}
            <div className="mt-2 flex min-w-0 items-baseline gap-2 text-micro text-muted-foreground">
              <span className="whitespace-nowrap">
                created {fmtWhen(row.created_at)}
              </span>
              <span className="ml-auto truncate font-mono" title={row.id}>
                {row.id}
              </span>
            </div>
          </Card>
        );
      })}
    </div>
  );

  if (size === "M") return cards;

  /* L — the page surface: presentation toggle + family caption. */
  const table = (
    <Card className="overflow-hidden p-0">
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>Name</TableHead>
            {manifest.columns.map((column) => (
              <TableHead key={column.name}>{column.label}</TableHead>
            ))}
            <TableHead>Version</TableHead>
            <TableHead>Created</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {rows.map((row) => {
            const version = versions.get(row.id);
            return (
              <TableRow key={row.id}>
                <TableCell>
                  <Link
                    to={`/k/${kind}/${encodeURIComponent(row.subject)}`}
                    className="text-label hover:underline"
                  >
                    {row.subject}
                  </Link>
                  <div className="font-mono text-micro text-muted-foreground">{row.id}</div>
                </TableCell>
                {manifest.columns.map((column) => (
                  <TableCell key={column.name}>
                    <ColumnValue
                      value={columnValue(column, row, version)}
                      meanings={manifest.lifecycle_meanings}
                    />
                  </TableCell>
                ))}
                <TableCell>
                  <Badge color="gray">{versionChip(version)}</Badge>
                </TableCell>
                <TableCell className="text-muted-foreground">
                  {fmtWhen(row.created_at)}
                </TableCell>
              </TableRow>
            );
          })}
        </TableBody>
      </Table>
    </Card>
  );

  return (
    <InstancesSurface
      caption={familyCaption(manifest)}
      count={rows.length}
      initial={as}
      cards={cards}
      table={table}
    />
  );
}

function InstancesSurface({
  caption,
  count,
  initial: initialAs,
  cards,
  table,
}: {
  caption: string;
  count: number;
  initial: "cards" | "table";
  cards: React.ReactNode;
  table: React.ReactNode;
}) {
  const [presentation, setPresentation] = useState<"cards" | "table">(initialAs);
  const toggle = useMemo(
    () =>
      (["cards", "table"] as const).map((option) => (
        <Button
          key={option}
          variant={presentation === option ? "secondary" : "ghost"}
          size="sm"
          onClick={() => setPresentation(option)}
        >
          {option === "cards" ? "Cards" : "Table"}
        </Button>
      )),
    [presentation],
  );
  return (
    <div className="flex flex-col gap-3">
      <div className="flex items-center gap-1.5">
        <span className="text-caption text-muted-foreground">{count} registered</span>
        <span className="ml-auto flex gap-1">{toggle}</span>
      </div>
      {presentation === "cards" ? cards : table}
      <p className="max-w-prose text-micro text-pretty text-muted-foreground">
        {caption}
      </p>
    </div>
  );
}
