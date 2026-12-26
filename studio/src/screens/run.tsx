/*
 * Playground ▸ Run — a browsable LIST (the door's agents + the registered
 * operations), then the run surface: config panel derived
 * from explore() · inputs · result. The surface IS the
 * RunForm widget at L (U12).
 */

import { useState } from "react";
import { Link, useParams } from "react-router-dom";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { NativeSelect } from "@/components/ui/native-select";
import { ScreenHeader } from "@/components/screen-header";
import { RunForm } from "@/kit/run-form";
import { gate } from "@/lib/gate";
import { initial, kindLabel } from "@/lib/format";
import type { ChatPosture, QueryResult, RunnableRecord } from "@/lib/records";
import { useGate } from "@/lib/use-gate";

function AgentCards({ posture }: { posture: ChatPosture | null }) {
  if (!posture || posture.targets.length === 0) {
    return (
      <p className="max-w-prose text-caption text-muted-foreground">
        No chat-servable instances on this gate — operations below still expose
        their config spaces.
      </p>
    );
  }
  return (
    <div className="grid gap-(--grid-gap) [grid-template-columns:repeat(auto-fill,minmax(var(--card-min-w),1fr))]">
      {posture.targets.map((target) => {
        const name = target.includes("/") ? target.split("/")[1] : target;
        return (
          <Link key={target} to={`/run/${target}`}>
            <Card className="transition-[transform,box-shadow] duration-150 ease-(--ease) [@media(hover:hover)_and_(pointer:fine)]:hover:-translate-y-px [@media(hover:hover)_and_(pointer:fine)]:hover:shadow-(--shadow-hover)">
              <div className="flex min-w-0 items-center gap-2.5">
                <span className="flex size-[30px] shrink-0 items-center justify-center rounded-[9px] bg-(--badge-blue-surface) text-label font-extrabold text-(--badge-blue-text-strong)">
                  {initial(name)}
                </span>
                <b className="min-w-0 truncate text-label font-semibold">{name}</b>
              </div>
              <p className="mt-2 text-micro text-muted-foreground">
                runs <span className="font-mono">{posture.runnable}</span> with this
                instance's saved config
              </p>
            </Card>
          </Link>
        );
      })}
    </div>
  );
}

function OperationCards({ runnables }: { runnables: RunnableRecord[] }) {
  if (runnables.length === 0) {
    return (
      <p className="max-w-prose text-caption text-muted-foreground">
        No registered operations — definitions live in code and register through
        the SDK.
      </p>
    );
  }
  return (
    <div className="grid gap-(--grid-gap) [grid-template-columns:repeat(auto-fill,minmax(var(--card-min-w),1fr))]">
      {runnables.map((runnable) => (
        <Link key={runnable.name} to={`/run/${runnable.name}`}>
          <Card className="transition-[transform,box-shadow] duration-150 ease-(--ease) [@media(hover:hover)_and_(pointer:fine)]:hover:-translate-y-px [@media(hover:hover)_and_(pointer:fine)]:hover:shadow-(--shadow-hover)">
            <div className="flex min-w-0 items-center gap-2">
              <b className="min-w-0 truncate font-mono text-label">{runnable.name}</b>
              <Badge color="gray">{runnable.registered_by_kind}</Badge>
            </div>
            <div className="mt-1 truncate font-mono text-micro text-muted-foreground" title={runnable.space_ref}>
              {runnable.space_ref}
            </div>
            <div className="mt-2 text-micro text-muted-foreground">
              ports:{" "}
              {Object.entries(runnable.input_signature).map(([port, type]) => (
                <span key={port} className="mr-2 font-mono">
                  {port}: {type}
                </span>
              ))}
            </div>
          </Card>
        </Link>
      ))}
    </div>
  );
}

export function RunListScreen() {
  const { data } = useGate<{
    posture: ChatPosture | null;
    runnables: RunnableRecord[];
  }>(async () => {
    const runnables = await gate.runnables();
    let posture: ChatPosture | null = null;
    try {
      posture = await gate.chatPosture();
    } catch {
      posture = null;
    }
    return { posture, runnables };
  }, []);

  return (
    <div className="screen flex flex-col gap-4 pb-(--screen-pad-bottom)">
      <ScreenHeader
        crumb="Playground ▸ Run"
        title="Run"
        right={
          <span className="text-caption text-muted-foreground">
            pick a target — the run surface derives from it
          </span>
        }
      />
      <section className="flex flex-col gap-2">
        <div className="text-micro font-bold uppercase tracking-[0.05em] text-muted-foreground">
          Your agents
        </div>
        <AgentCards posture={data?.posture ?? null} />
      </section>
      <section className="flex flex-col gap-2">
        <div className="text-micro font-bold uppercase tracking-[0.05em] text-muted-foreground">
          Operations
        </div>
        <OperationCards runnables={data?.runnables ?? []} />
      </section>
      <p className="max-w-prose text-micro text-pretty text-muted-foreground">
        Operations live in Run definitions; this is where you run them. Agents
        run with their saved config; operations expose the values explore()
        derives.
      </p>
    </div>
  );
}

/** /run/:a (an operation) or /run/:a/:b (an instance address). */
export function RunSurfaceScreen() {
  const { a = "", b } = useParams();
  return b !== undefined ? (
    <InstanceRunSurface kind={a} name={b} />
  ) : (
    <OperationRunSurface runnable={a} />
  );
}

function SurfaceHeader({ crumb, title }: { crumb: string; title: React.ReactNode }) {
  return (
    <ScreenHeader
      crumb={`Playground ▸ Run ▸ ${crumb}`}
      title={title}
      right={
        <Button variant="outline" size="sm" asChild>
          <Link to="/run">← all targets</Link>
        </Button>
      }
    />
  );
}

function InstanceRunSurface({ kind, name }: { kind: string; name: string }) {
  const { data: posture } = useGate<ChatPosture>(() => gate.chatPosture(), []);
  const address = `${kind}/${name}`;
  return (
    <div className="screen flex flex-col gap-4 pb-(--screen-pad-bottom)">
      <SurfaceHeader crumb={name} title={`Run — ${name}`} />
      {posture ? (
        <RunForm runnable={posture.runnable} instance={address} size="L" />
      ) : (
        <div className="text-caption text-muted-foreground">Loading…</div>
      )}
      <p className="max-w-prose text-micro text-pretty text-muted-foreground">
        read-only saved config — the run stamps this instance's current version;
        the form derives from explore(), never from a kind guess.
      </p>
    </div>
  );
}

function OperationRunSurface({ runnable }: { runnable: string }) {
  const { data: instances } = useGate<QueryResult>(
    () => gate.query({ record: "instance" }),
    [],
  );
  const [picked, setPicked] = useState<string | null>(null);
  const first = instances?.records[0];
  const chosen = picked ?? (first ? `${first.kind}/${first.subject}` : null);

  return (
    <div className="screen flex flex-col gap-4 pb-(--screen-pad-bottom)">
      <SurfaceHeader
        crumb={runnable}
        title={
          <span>
            Run — <span className="font-mono">{runnable}</span>
          </span>
        }
      />
      <div className="flex items-center gap-2">
        <label className="text-micro font-bold uppercase tracking-[0.05em] text-muted-foreground">
          explore against
        </label>
        <NativeSelect
          className="max-w-72"
          value={chosen ?? ""}
          onChange={(event) => setPicked(event.target.value)}
        >
          {(instances?.records ?? []).map((row) => (
            <option key={row.id} value={`${row.kind}/${row.subject}`}>
              {kindLabel(row.kind ?? "")} · {row.subject}
            </option>
          ))}
        </NativeSelect>
        <span className="text-micro text-muted-foreground">
          capabilities are explored from the instance's live bindings
        </span>
      </div>
      {chosen ? (
        <RunForm key={chosen} runnable={runnable} instance={chosen} size="L" />
      ) : (
        <p className="text-caption text-muted-foreground">
          No instances registered yet — explore() needs one to project
          capabilities from.
        </p>
      )}
    </div>
  );
}
