/*
 * TraceStory — THE one implementation of the runs-and-traces surface. Bound
 * either to a record FILTER (the runs table) or to one record ID (the dual-view
 * trace page: Overview story + Spans).
 *
 * What a run IS on this gate: the resolution-role manifest its execution
 * minted (chosen values, defaults filled, branches taken, fingerprint,
 * provenance). The Spans view mounts TraceEvents (U10) — recorded event
 * sequences served from the bridge the GATE holds; a run the bridge never
 * saw keeps an honest gap: "a run with no spans shows an honest
 * gap".
 *
 * There is no git SHA chip; duration/token/cost columns are bridge metrics
 * and are absent, not faked.
 */

import { Link } from "react-router-dom";

import { Badge } from "@/components/ui/badge";
import { Card } from "@/components/ui/card";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { gate } from "@/lib/gate";
import { fingerprint, fmtWhen, shortId } from "@/lib/format";
import type { Json, Manifest, RecordFilter } from "@/lib/records";
import { useGate } from "@/lib/use-gate";
import { TraceEvents } from "@/kit/trace-events";
import type { WidgetSize } from "@/kit/widget";

type TraceStoryProps =
  | { filter: RecordFilter; id?: undefined; size: WidgetSize; limit?: number }
  | { id: string; filter?: undefined; size: WidgetSize; limit?: undefined };

export function TraceStory(props: TraceStoryProps) {
  if (props.id !== undefined) return <StoryView id={props.id} />;
  return <RunsTable filter={props.filter} size={props.size} limit={props.limit} />;
}

/* ------------------------------------------------------------- the table */

function RunsTable({
  filter,
  size,
  limit,
}: {
  filter: RecordFilter;
  size: WidgetSize;
  limit?: number;
}) {
  const { data, error, loading } = useGate<Manifest[]>(async () => {
    const result = await gate.query(filter);
    const rows = result.records.slice(limit ? -limit : 0).reverse();
    return Promise.all(rows.map((row) => gate.resolve(row.id)));
  }, [JSON.stringify(filter), limit]);

  if (loading) return <div className="text-caption text-muted-foreground">Loading…</div>;
  if (error) return <div className="text-caption text-destructive">{error.message}</div>;
  const runs = data ?? [];

  if (runs.length === 0) {
    return (
      /* the empty gate states the record truth */
      <div className="rounded-(--radius-card) border border-dashed p-[30px] text-center text-muted-foreground">
        <b className="block text-foreground">No recorded runs match this slice</b>
        <span className="text-caption">
          Every run lands here the moment a host records it — its resolution is the
          pin.
        </span>
      </div>
    );
  }

  if (size === "S") {
    return (
      <ul className="flex flex-col">
        {runs.map((run) => (
          <li key={run.id} className="border-b py-1.5 last:border-b-0">
            <Link to={`/runs/${encodeURIComponent(run.id)}`} className="flex items-baseline gap-2">
              <span className="font-mono text-caption">{shortId(run.id)}</span>
              <span className="truncate text-label">{run.subject}</span>
              <span className="ml-auto shrink-0 text-micro text-muted-foreground">
                {fmtWhen(run.created_at)}
              </span>
            </Link>
          </li>
        ))}
      </ul>
    );
  }

  return (
    <Card className="overflow-hidden p-0">
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>Runnable · run</TableHead>
            <TableHead>When</TableHead>
            <TableHead>By</TableHead>
            <TableHead>Chosen</TableHead>
            <TableHead>Config space</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {runs.map((run) => {
            const chosen = Object.keys((run.state["chosen"] as Json) ?? {}).length;
            const defaulted = Object.keys((run.state["defaulted"] as Json) ?? {}).length;
            return (
              <TableRow key={run.id} data-clickable="true">
                <TableCell>
                  <Link
                    to={`/runs/${encodeURIComponent(run.id)}`}
                    className="block"
                  >
                    <span className="text-label">{run.subject}</span>
                    <div className="font-mono text-micro text-muted-foreground">
                      {shortId(run.id)}
                    </div>
                  </Link>
                </TableCell>
                <TableCell className="text-muted-foreground">
                  {fmtWhen(run.created_at)}
                </TableCell>
                <TableCell className="font-mono text-caption">
                  {shortId(run.principal)}
                </TableCell>
                <TableCell className="text-muted-foreground">
                  {chosen} chosen · {defaulted} defaulted
                </TableCell>
                <TableCell>
                  <FpChip manifest={run} />
                </TableCell>
              </TableRow>
            );
          })}
        </TableBody>
      </Table>
    </Card>
  );
}

function FpChip({ manifest }: { manifest: Manifest }) {
  const fp = fingerprint(manifest.state);
  if (!fp) return <span className="text-muted-foreground">—</span>;
  return (
    <span
      className="cursor-help font-mono text-caption underline decoration-dotted"
      title="config-space fingerprint — the exact space shape this run resolved against"
    >
      fp {fp}
    </span>
  );
}

/* ------------------------------------------------------------- the story */

function entries(value: unknown): [string, unknown][] {
  return value && typeof value === "object" ? Object.entries(value as Json) : [];
}

function StoryView({ id }: { id: string }) {
  const { data, error, loading } = useGate<Manifest>(() => gate.resolve(id), [id]);
  if (loading) return <div className="text-caption text-muted-foreground">Loading…</div>;
  if (error) return <div className="text-caption text-destructive">{error.message}</div>;
  if (!data) return null;
  const manifest = data;

  const submitted = entries(manifest.state["submitted"]);
  const chosen = entries(manifest.state["chosen"]);
  const defaulted = entries(manifest.state["defaulted"]);
  const branches = (manifest.state["branches"] as string[] | undefined) ?? [];

  const steps: { heading: string; body: React.ReactNode }[] = [
    {
      heading: `Instantiated ${String(manifest.state["runnable"] ?? manifest.subject)}`,
      body: submitted.length ? <ValueRows rows={submitted} /> : "No inputs submitted — every value flowed from the space's defaults.",
    },
    {
      heading: `Choices made (${chosen.length})`,
      body: chosen.length ? <ValueRows rows={chosen} /> : "No explicit choices — the defaults carried the run.",
    },
    {
      heading: `Defaults filled (${defaulted.length})`,
      body: defaulted.length ? <ValueRows rows={defaulted} /> : "Nothing defaulted.",
    },
    {
      heading: branches.length ? `Branches taken (${branches.length})` : "Branches taken",
      body: branches.length ? (
        <span className="font-mono text-caption">{branches.join(" · ")}</span>
      ) : (
        "No conditional branches were reached."
      ),
    },
    {
      heading: "Provenance",
      body: manifest.provenance.length ? (
        <ul className="flex flex-col gap-0.5">
          {manifest.provenance.map((edge) => (
            <li key={`${edge.relation}:${edge.target}`} className="text-caption">
              <span className="text-muted-foreground">{edge.relation} → </span>
              <Link
                to={`/runs/${encodeURIComponent(edge.target)}`}
                className="font-mono underline decoration-dotted"
              >
                {shortId(edge.target)}
              </Link>
            </li>
          ))}
        </ul>
      ) : (
        "No provenance edges — this record is a root."
      ),
    },
  ];

  return (
    <div className="flex flex-col gap-3">
      {/* header row: id + role pill + fp chip, git chip DELETED (ledger #2) */}
      <div className="flex flex-wrap items-center gap-2.5">
        <h1 className="font-mono text-title">{shortId(manifest.id)}</h1>
        <Badge color="blue">{manifest.role}</Badge>
        <span className="text-caption text-muted-foreground">
          {manifest.subject} · {fmtWhen(manifest.created_at)} · by{" "}
          <span className="font-mono">{shortId(manifest.principal)}</span>
        </span>
        <FpChip manifest={manifest} />
      </div>

      <Tabs defaultValue="overview">
        <TabsList>
          <TabsTrigger value="overview">Overview</TabsTrigger>
          <TabsTrigger value="spans">Spans</TabsTrigger>
        </TabsList>
        <TabsContent value="overview">
          <Card>
            <div className="flex flex-col">
              {steps.map((step, index) => (
                /* numbered story step */
                <div
                  key={step.heading}
                  className="flex gap-3 border-b px-1 py-2.5 last:border-b-0"
                >
                  <span className="mt-0.5 flex size-[22px] shrink-0 items-center justify-center rounded-full bg-(--badge-blue-surface) text-micro font-bold text-(--badge-blue-text-strong)">
                    {index + 1}
                  </span>
                  <div className="min-w-0 flex-1">
                    <b className="text-label font-semibold">{step.heading}</b>
                    <div className="mt-0.5 text-caption text-muted-foreground">
                      {step.body}
                    </div>
                  </div>
                </div>
              ))}
            </div>
          </Card>
        </TabsContent>
        <TabsContent value="spans">
          {/* U10: the one recorded-events surface, bound to this run's
              resolution pin — served from the bridge the gate holds; honest
              gaps stay loud. */}
          <TraceEvents resolution={manifest.id} size="L" />
        </TabsContent>
      </Tabs>
    </div>
  );
}

function ValueRows({ rows }: { rows: [string, unknown][] }) {
  return (
    <dl className="mt-0.5 grid grid-cols-[auto_1fr] gap-x-3 gap-y-0.5">
      {rows.map(([key, value]) => (
        <div key={key} className="contents">
          <dt className="font-mono text-caption">{key}</dt>
          <dd className="font-mono text-caption text-foreground/80 break-all">
            {JSON.stringify(value)}
          </dd>
        </div>
      ))}
    </dl>
  );
}
