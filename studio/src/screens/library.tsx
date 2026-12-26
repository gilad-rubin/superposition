/*
 * Library — the engineer's plane (U14): registry rows over
 * the registered runnables, then an op detail with the GraphView frame,
 * the ports table, the binding card, and "Targeted by" derived from
 * records (an instance targets the operation its birth resolution ran).
 * Graphs stay code — no visual editor.
 */

import { Link, useNavigate, useParams } from "react-router-dom";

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
import { ScreenHeader } from "@/components/screen-header";
import { GraphView } from "@/kit/graph-view";
import { gate, isConfirmedAbsent } from "@/lib/gate";
import { fmtWhen, kindLabel, shortId } from "@/lib/format";
import type { RunnableRecord } from "@/lib/records";
import { useGate } from "@/lib/use-gate";

interface TargetedBy {
  address: string;
  kind: string;
  name: string;
}

interface TargetRelations {
  byRunnable: Map<string, TargetedBy[]>;
  /** review R5: unreadable relationships stay VISIBLE, never dropped */
  failures: string[];
}

/** instance -> the operation its birth resolution ran (records, not guesses) */
async function targetsByRunnable(): Promise<TargetRelations> {
  const instances = await gate.query({ record: "instance" });
  const byRunnable = new Map<string, TargetedBy[]>();
  const failures: string[] = [];
  await Promise.all(
    instances.records.map(async (row) => {
      try {
        const version = await gate.resolve(row.id);
        const birth = version.provenance.find(
          (edge) => edge.relation === "birth-resolution",
        );
        if (!birth) return;
        const resolution = await gate.resolve(birth.target);
        const runnable = resolution.state["runnable"];
        if (typeof runnable !== "string" || !row.kind) return;
        byRunnable.set(runnable, [
          ...(byRunnable.get(runnable) ?? []),
          { address: row.id, kind: row.kind, name: row.subject },
        ]);
      } catch (caught) {
        failures.push(
          `${row.id}: ${caught instanceof Error ? caught.message : String(caught)}`,
        );
      }
    }),
  );
  return { byRunnable, failures };
}

/** review R5: a graph-door failure is not "everything is code" — a
 * confirmed-absent door (404/503) gets its honest presentation, anything
 * else stays visible as an error. */
type GraphDoor =
  | { state: "served"; names: string[] }
  | { state: "absent"; reason: string }
  | { state: "unavailable"; reason: string };

async function readGraphDoor(): Promise<GraphDoor> {
  try {
    return { state: "served", names: await gate.graphs() };
  } catch (caught) {
    const reason = caught instanceof Error ? caught.message : String(caught);
    if (isConfirmedAbsent(caught)) return { state: "absent", reason };
    return { state: "unavailable", reason };
  }
}

export function LibraryScreen() {
  const navigate = useNavigate();
  const { data } = useGate<{
    runnables: RunnableRecord[];
    graphs: GraphDoor;
    targets: TargetRelations;
  }>(async () => {
    const [runnables, targets, graphs] = await Promise.all([
      gate.runnables(),
      targetsByRunnable(),
      readGraphDoor(),
    ]);
    return { runnables, graphs, targets };
  }, []);

  return (
    <div className="screen flex flex-col gap-4 pb-(--screen-pad-bottom)">
      <ScreenHeader
        crumb="Configure ▸ Run definitions"
        title="Run definitions"
        right={
          <span className="text-caption text-muted-foreground">
            code-defined ways this product creates, ingests, answers, and evaluates
          </span>
        }
      />
      <Card className="overflow-hidden p-0">
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>Name</TableHead>
              <TableHead>Configuration space</TableHead>
              <TableHead>Inputs</TableHead>
              <TableHead>Used by</TableHead>
              <TableHead>Implementation</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {(data?.runnables ?? []).map((runnable) => {
              const targeted = data?.targets.byRunnable.get(runnable.name) ?? [];
              return (
                /* polish (design review P1, make-interfaces-feel-better):
                   the clickable affordance is honest — the WHOLE row
                   navigates, not just the name cell */
                <TableRow
                  key={runnable.name}
                  data-clickable="true"
                  onClick={() => navigate(`/library/${runnable.name}`)}
                >
                  <TableCell>
                    <Link to={`/library/${runnable.name}`} className="block">
                      <b className="font-mono text-label">{runnable.name}</b>
                      <div className="text-micro text-muted-foreground">
                        registered {fmtWhen(runnable.created_at)}
                      </div>
                    </Link>
                  </TableCell>
                  <TableCell>
                    <span
                      className="block max-w-64 truncate font-mono text-micro text-muted-foreground"
                      title={runnable.space_ref}
                    >
                      {runnable.space_ref}
                    </span>
                  </TableCell>
                  <TableCell className="font-mono text-micro text-muted-foreground">
                    {Object.keys(runnable.input_signature).join(" · ") || "—"}
                  </TableCell>
                  <TableCell>
                    {targeted.length ? (
                      <span className="flex flex-wrap gap-1">
                        {targeted.map((target) => (
                          <Badge key={target.address} color="blue">
                            {target.name}
                          </Badge>
                        ))}
                      </span>
                    ) : (
                      <span className="text-muted-foreground">—</span>
                    )}
                  </TableCell>
                  <TableCell className="text-caption text-muted-foreground">
                    {data?.graphs.state === "served" ? (
                      data.graphs.names.includes(runnable.name) ? (
                        "graph"
                      ) : (
                        "code"
                      )
                    ) : data?.graphs.state === "absent" ? (
                      <span title={data.graphs.reason}>— no graph door</span>
                    ) : (
                      <span className="text-destructive" title={data?.graphs.reason}>
                        unavailable
                      </span>
                    )}
                  </TableCell>
                </TableRow>
              );
            })}
          </TableBody>
        </Table>
      </Card>
      {data && data.targets.failures.length > 0 && (
        <div
          role="alert"
          className="rounded-(--radius-field) bg-(--badge-red-surface) px-3.5 py-2 text-caption text-(--badge-red-text-strong) ring-1 ring-inset ring-(--badge-red-border)"
        >
          Targeted-by is INCOMPLETE — {data.targets.failures.length} instance
          read{data.targets.failures.length === 1 ? "" : "s"} failed:{" "}
          <span className="font-mono text-micro">{data.targets.failures[0]}</span>
        </div>
      )}
      {data?.graphs.state === "unavailable" && (
        <div
          role="alert"
          className="rounded-(--radius-field) bg-(--badge-red-surface) px-3.5 py-2 text-caption text-(--badge-red-text-strong) ring-1 ring-inset ring-(--badge-red-border)"
        >
          The graph door could not be read — the Kind column is unavailable:{" "}
          <span className="font-mono text-micro">{data.graphs.reason}</span>
        </div>
      )}
      <p className="max-w-prose text-micro text-pretty text-muted-foreground">
        The engineer's plane. Graphs stay code — no visual editor. Config
        exploration and runs happen through instances; Run definitions show
        each runnable's inputs, configuration space, implementation, and where
        it is used.
      </p>
    </div>
  );
}

export function OperationScreen() {
  const { name = "" } = useParams();
  const { data } = useGate<{
    runnable: RunnableRecord | null;
    targets: TargetedBy[];
    targetFailures: string[];
  }>(async () => {
    const [runnables, relations] = await Promise.all([
      gate.runnables(),
      targetsByRunnable(),
    ]);
    return {
      runnable: runnables.find((candidate) => candidate.name === name) ?? null,
      targets: relations.byRunnable.get(name) ?? [],
      targetFailures: relations.failures,
    };
  }, [name]);

  return (
    <div className="screen flex flex-col gap-4 pb-(--screen-pad-bottom)">
      <ScreenHeader
        crumb={`Run definitions ▸ ${name}`}
        title={<span className="font-mono">{name}</span>}
        right={
          <>
            <Button variant="outline" size="sm" asChild>
              <Link to={`/run/${name}`}>Open in Playground ▸</Link>
            </Button>
            <Button variant="outline" size="sm" asChild>
              <Link to="/library">← Run definitions</Link>
            </Button>
          </>
        }
      />
      <GraphView runnable={name} size="L" />
      {data?.runnable && (
        /* polish (design review P1, interfacecraft layout-and-alignment):
           cards hug their own content — items-start stops the one-row
           ports card stretching into dead space beside its taller sibling */
        <div className="grid items-start gap-(--grid-gap) [grid-template-columns:repeat(auto-fit,minmax(300px,1fr))]">
          <Card className="overflow-hidden p-0">
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Port</TableHead>
                  <TableHead>Type</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {Object.entries(data.runnable.input_signature).map(([port, type]) => (
                  <TableRow key={port}>
                    <TableCell className="font-mono">{port}</TableCell>
                    <TableCell className="font-mono text-muted-foreground">
                      {type}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </Card>
          <Card>
            <div className="text-micro font-bold uppercase tracking-[0.05em] text-muted-foreground">
              Operation binding
            </div>
            <dl className="mt-2 flex flex-col gap-1 text-caption">
              <div className="flex gap-2">
                <dt className="w-24 shrink-0 text-muted-foreground">Space</dt>
                <dd className="min-w-0 break-all font-mono">{data.runnable.space_ref}</dd>
              </div>
              <div className="flex gap-2">
                <dt className="w-24 shrink-0 text-muted-foreground">Registered</dt>
                <dd>
                  {fmtWhen(data.runnable.created_at)} · by{" "}
                  <span className="font-mono">{shortId(data.runnable.registered_by)}</span>
                </dd>
              </div>
            </dl>
            <div className="mt-3 text-micro font-bold uppercase tracking-[0.05em] text-muted-foreground">
              Targeted by
            </div>
            <div className="mt-1.5 flex flex-col gap-1">
              {data.targetFailures.length > 0 && (
                <span role="alert" className="text-caption text-destructive">
                  incomplete — {data.targetFailures.length} instance read
                  {data.targetFailures.length === 1 ? "" : "s"} failed
                </span>
              )}
              {data.targets.length ? (
                data.targets.map((target) => (
                  <Link
                    key={target.address}
                    to={`/k/${target.kind}/${encodeURIComponent(target.name)}`}
                    className="text-caption underline decoration-dotted transition-colors duration-150 ease-(--ease) hover:text-foreground"
                  >
                    {kindLabel(target.kind)} · {target.name}
                  </Link>
                ))
              ) : (
                <span className="text-caption text-muted-foreground">
                  no instances target this operation
                </span>
              )}
            </div>
          </Card>
        </div>
      )}
    </div>
  );
}
