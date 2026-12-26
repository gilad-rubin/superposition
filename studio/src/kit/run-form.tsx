/*
 * RunForm — THE one implementation of the explore-derived config surface
 * (U12). Every control derives from the gate's explore() over one
 * instance's live bindings, and the form NEVER lies (review R1):
 *
 *  - controls initialize from the instance's SAVED values (its current
 *    version's chosen config), never from bare defaults;
 *  - changing a value RE-DERIVES the form through explore-with-pins, so a
 *    branch flip renders exactly explore()'s other dependent set;
 *  - ▶ Run submits the exact pinned values through the chat door — the
 *    recorded run's resolution carries what the user entered, or the space
 *    refuses it loudly. No editable-but-ignored control exists.
 *
 * Options outside the live-reachable subset render DISABLED with the
 * reason — shown, never silently missing. For runnables
 * the chat door does not serve, the Result card names the SDK door
 * honestly (a browser cannot mint resolutions — T1 E1 physics).
 *
 * Controls are chosen by `parameter.kind` alone, against the vocabulary sp
 * names once (`sp.records.ParameterKind`) — one branch per member, and a
 * kind outside it says "unsupported parameter kind" out loud rather than
 * landing in a control that misrepresents it.
 */

import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";

import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { NativeSelect } from "@/components/ui/native-select";
import { RefusalEnvelope } from "@/kit/refusal";
import { gate, GateRefusalError, isConfirmedAbsent } from "@/lib/gate";
import { shortId } from "@/lib/format";
import type {
  AgentRun,
  ChatPosture,
  Exploration,
  ExploredParameter,
  Json,
  RefusalContext,
} from "@/lib/records";
import { useGate } from "@/lib/use-gate";
import type { WidgetSize } from "@/kit/widget";

interface RunFormProps {
  runnable: string;
  instance: string;
  size: WidgetSize;
}

/** One successful derivation: the exploration AND the pins that produced it
 * change together, so the display never mixes two generations. */
interface Derived {
  exploration: Exploration;
  pins: Json;
}

function isPrimitive(value: unknown): value is string | number | boolean {
  return ["string", "number", "boolean"].includes(typeof value);
}

function pathsOf(exploration: Exploration): Set<string> {
  return new Set(exploration.parameters.map((parameter) => parameter.path));
}

function filterTo(values: Json, paths: Set<string>): Json {
  return Object.fromEntries(
    Object.entries(values).filter(([key]) => paths.has(key)),
  );
}

/** Initial derivation: saved instance values seed the pins (review R1 —
 * the form renders the SAVED configuration, not the space's defaults). */
async function deriveInitial(runnable: string, instance: string): Promise<Derived> {
  const [version, bare] = await Promise.all([
    gate.resolve(instance),
    gate.explore(runnable, instance),
  ]);
  const saved = (version.state["chosen"] as Json | undefined) ?? {};
  const pins = filterTo(saved, pathsOf(bare));
  if (Object.keys(pins).length === 0) return { exploration: bare, pins };
  return { exploration: await gate.explore(runnable, instance, pins), pins };
}

/** Re-derivation after one control changed. A branch flip can strand pins
 * on the abandoned branch (the space refuses unreachable parameters), so on
 * refusal we re-derive from the changed pin alone, keep only still-reached
 * pins, and derive once more. */
async function deriveChanged(
  runnable: string,
  instance: string,
  pins: Json,
  changedPath: string,
): Promise<Derived> {
  try {
    return { exploration: await gate.explore(runnable, instance, pins), pins };
  } catch (caught) {
    if (!(changedPath in pins)) throw caught;
    const lever = { [changedPath]: pins[changedPath] };
    const flipped = await gate.explore(runnable, instance, lever);
    const kept = { ...filterTo(pins, pathsOf(flipped)), ...lever };
    if (Object.keys(kept).length === Object.keys(lever).length) {
      return { exploration: flipped, pins: kept };
    }
    try {
      return {
        exploration: await gate.explore(runnable, instance, kept),
        pins: kept,
      };
    } catch {
      throw caught;
    }
  }
}

/** The option vocabulary an instance's live bindings can actually reach.
 * Absent options render DISABLED with the reason — shown, never silently
 * missing. */
function reachableNames(parameter: ExploredParameter): Set<string> {
  return new Set(
    (parameter.reachable ?? parameter.options ?? []).map((option) =>
      String(option),
    ),
  );
}

const UNREACHABLE = " — not reachable at this instance's live bindings";

/** The caption admitting the option list is a projection, shown only when the
 * instance's bindings actually gate this parameter. */
function GatingNote({ gated }: { gated: boolean }) {
  if (!gated) return null;
  return (
    <span className="text-micro text-muted-foreground">
      options are projected through this instance's live capabilities — absent
      ones are shown disabled, never missing
    </span>
  );
}

/** A kind whose value Studio serves READ-ONLY: the structured kinds (rules,
 * schema) and the unbounded list kinds. The value is shown in full and the
 * caption says plainly that this surface does not edit it — an honest decline,
 * never an editable-but-ignored control (U12's no-lying law). */
function ReadOnlyValue({
  parameter,
  shown,
}: {
  parameter: ExploredParameter;
  shown: unknown;
}) {
  return (
    <div className="flex flex-col gap-1">
      <pre
        data-parameter={parameter.path}
        className="max-h-32 overflow-auto rounded-(--radius-control) bg-secondary p-2 font-mono text-micro"
      >
        {JSON.stringify(shown ?? null, null, 2)}
      </pre>
      <span className="text-micro text-muted-foreground">
        Studio serves <span className="font-mono">{parameter.kind}</span>{" "}
        read-only — pin it from the SDK
      </span>
    </div>
  );
}

/** One explore()-derived control — vocabulary and bounds exactly as served,
 * displaying the derivation's pinned value (or the served default). Exported
 * so the creation surface renders the SAME control set (no parallel form
 * system); it degrades cleanly when a parameter has no reachable gating.
 *
 * The dispatch is on `parameter.kind` and on nothing else: sp names the
 * vocabulary once (`sp.records.ParameterKind`) and this switch carries one
 * branch per member, so a kind sp does not know cannot land in a control that
 * silently misrepresents it. The fallback SAYS SO out loud. */
export function ParameterControl({
  parameter,
  value,
  onPin,
}: {
  parameter: ExploredParameter;
  value: unknown;
  onPin: (path: string, value: unknown) => void;
}) {
  const gated = parameter.reachable != null;
  const shown = value === undefined ? parameter.default : value;
  const options = parameter.options ?? [];

  let control: React.ReactNode;
  switch (parameter.kind) {
    case "select": {
      const reachable = reachableNames(parameter);
      control = (
        <div className="flex flex-col gap-1">
          <NativeSelect
            data-parameter={parameter.path}
            className="w-fit min-w-44"
            value={String(shown)}
            onChange={(event) => {
              const original = options.find(
                (option) => String(option) === event.target.value,
              );
              onPin(parameter.path, original ?? event.target.value);
            }}
          >
            {options.map((option) => {
              const name = String(option);
              const ok = reachable.has(name);
              return (
                <option key={name} value={name} disabled={!ok}>
                  {name}
                  {ok ? "" : UNREACHABLE}
                </option>
              );
            })}
          </NativeSelect>
          <GatingNote gated={gated} />
        </div>
      );
      break;
    }
    case "multi_select": {
      const reachable = reachableNames(parameter);
      const picked = new Set(
        (Array.isArray(shown) ? shown : []).map((option) => String(option)),
      );
      control = (
        <div className="flex flex-col gap-1">
          <div
            data-parameter={parameter.path}
            role="group"
            className="flex flex-col gap-1"
          >
            {options.map((option) => {
              const name = String(option);
              const ok = reachable.has(name);
              return (
                <label key={name} className="flex items-center gap-2 text-caption">
                  <input
                    type="checkbox"
                    disabled={!ok}
                    checked={picked.has(name)}
                    onChange={(event) =>
                      // Rebuilt from the SERVED option order, so the pinned
                      // list reads the way the space declares it.
                      onPin(
                        parameter.path,
                        options.filter((candidate) =>
                          String(candidate) === name
                            ? event.target.checked
                            : picked.has(String(candidate)),
                        ),
                      )
                    }
                  />
                  {name}
                  {ok ? "" : UNREACHABLE}
                </label>
              );
            })}
          </div>
          <GatingNote gated={gated} />
        </div>
      );
      break;
    }
    case "int":
    case "float": {
      control = (
        <Input
          data-parameter={parameter.path}
          type="number"
          step={parameter.kind === "float" ? "any" : 1}
          className="w-24"
          value={String(shown ?? "")}
          min={isPrimitive(parameter.minimum) ? Number(parameter.minimum) : undefined}
          max={isPrimitive(parameter.maximum) ? Number(parameter.maximum) : undefined}
          onChange={(event) =>
            onPin(
              parameter.path,
              event.target.value === "" ? undefined : Number(event.target.value),
            )
          }
        />
      );
      break;
    }
    case "bool": {
      control = (
        <label className="flex items-center gap-2 text-caption">
          <input
            data-parameter={parameter.path}
            type="checkbox"
            checked={Boolean(shown)}
            onChange={(event) => onPin(parameter.path, event.target.checked)}
          />
          enabled
        </label>
      );
      break;
    }
    case "text": {
      const long = typeof shown === "string" && shown.length > 60;
      control = long ? (
        <textarea
          data-parameter={parameter.path}
          rows={3}
          className="w-full rounded-(--radius-control) border border-input bg-card px-3 py-1.5 font-mono text-caption outline-none focus-visible:ring-2 focus-visible:ring-ring/30"
          value={String(shown ?? "")}
          onChange={(event) => onPin(parameter.path, event.target.value)}
        />
      ) : (
        <Input
          data-parameter={parameter.path}
          className="max-w-72"
          value={String(shown ?? "")}
          onChange={(event) => onPin(parameter.path, event.target.value)}
        />
      );
      break;
    }
    case "multi_int":
    case "multi_float":
    case "multi_text":
    case "multi_bool":
    case "rules":
    case "schema": {
      control = <ReadOnlyValue parameter={parameter} shown={shown} />;
      break;
    }
    default: {
      // sp refuses an unknown kind at the engine seam, so reaching here means
      // this build of Studio is older than the vocabulary it is being served.
      // Say it; never fall back to a textarea that pretends to edit.
      control = (
        <div
          role="alert"
          data-parameter={parameter.path}
          className="rounded-(--radius-field) bg-(--badge-red-surface) px-3.5 py-2 text-caption text-(--badge-red-text-strong) ring-1 ring-inset ring-(--badge-red-border)"
        >
          unsupported parameter kind: {parameter.kind} — this Studio build has
          no control for it; pin it from the SDK
        </div>
      );
    }
  }

  return (
    <div className="flex flex-col gap-1 border-b py-2.5 last:border-b-0">
      <div className="flex items-baseline gap-2">
        <span className="font-mono text-caption">{parameter.path}</span>
        <span className="text-micro text-muted-foreground">{parameter.kind}</span>
        {(parameter.minimum != null || parameter.maximum != null) && (
          <span className="text-micro text-muted-foreground">
            {parameter.minimum != null && `min ${String(parameter.minimum)}`}
            {parameter.minimum != null && parameter.maximum != null && " · "}
            {parameter.maximum != null && `max ${String(parameter.maximum)}`}
          </span>
        )}
        {value !== undefined && (
          <span
            className="text-micro text-muted-foreground"
            title="this value rides the run — the instance's saved value or your edit"
          >
            pinned
          </span>
        )}
      </div>
      {control}
    </div>
  );
}

/** The chat door's read outcome — review R8: a CONFIRMED-ABSENT door
 * (404/501) is the honest SDK-door path; any other failure (503 outage,
 * transport) stays VISIBLE as an error, never swallowed as "no door". */
type DoorProbe =
  | { state: "served"; posture: ChatPosture }
  | { state: "absent" }
  | { state: "unavailable"; reason: string };

export function RunForm({ runnable, instance, size }: RunFormProps) {
  const { data, error, loading } = useGate<{
    initial: Derived;
    door: DoorProbe;
  }>(async () => {
    const initial = await deriveInitial(runnable, instance);
    let door: DoorProbe;
    try {
      door = { state: "served", posture: await gate.chatPosture() };
    } catch (caught) {
      if (isConfirmedAbsent(caught)) door = { state: "absent" };
      else {
        door = {
          state: "unavailable",
          reason: caught instanceof Error ? caught.message : String(caught),
        };
      }
    }
    return { initial, door };
  }, [runnable, instance]);

  const [derived, setDerived] = useState<Derived | null>(null);
  const [deriving, setDeriving] = useState(false);
  const [deriveError, setDeriveError] = useState<string | null>(null);
  const [question, setQuestion] = useState("");
  const [busy, setBusy] = useState(false);
  const [run, setRun] = useState<AgentRun | null>(null);
  const [refusal, setRefusal] = useState<RefusalContext | null>(null);
  const [failure, setFailure] = useState<string | null>(null);

  // Race-safe derivation (review R7): pinsRef is the SYNCHRONOUS authority —
  // every edit builds on the previous edit's intent (not the last render
  // snapshot), and genRef lets a stale explore response be dropped so it can
  // never overwrite pins derived from a newer edit.
  const pinsRef = useRef<Json | null>(null);
  const genRef = useRef(0);

  useEffect(() => {
    // A new (runnable, instance) invalidates any in-flight derivation and
    // resets the pin authority to be re-seeded from the fresh initial load.
    pinsRef.current = null;
    setDerived(null);
    genRef.current += 1;
  }, [runnable, instance]);

  useEffect(() => {
    if (data && pinsRef.current === null) pinsRef.current = data.initial.pins;
  }, [data]);

  if (loading) return <div className="text-caption text-muted-foreground">Loading…</div>;
  if (error) {
    return (
      <div className="rounded-(--radius-card) border border-dashed p-[26px] text-center text-muted-foreground">
        <b className="block text-foreground">This pair cannot be explored</b>
        <span className="mx-auto block max-w-prose text-caption">{error.message}</span>
      </div>
    );
  }
  if (!data) return null;
  const current = derived ?? data.initial;
  const { exploration, pins } = current;
  const door = data.door;
  const doorServes =
    door.state === "served" &&
    door.posture.runnable === runnable &&
    door.posture.targets.includes(instance);

  async function pin(path: string, value: unknown) {
    // Build on the LATEST intended pins (pinsRef), not the render snapshot,
    // so two rapid edits accumulate instead of racing off the same stale set.
    const base = pinsRef.current ?? current.pins;
    const next: Json = { ...base };
    if (value === undefined) delete next[path];
    else next[path] = value;
    pinsRef.current = next;
    const gen = (genRef.current += 1);
    setDeriving(true);
    setDeriveError(null);
    try {
      const result = await deriveChanged(runnable, instance, next, path);
      // A newer edit superseded this derivation — its stale result must
      // NEVER overwrite the latest pins (the R7 race).
      if (gen !== genRef.current) return;
      pinsRef.current = result.pins;
      setDerived(result);
    } catch (caught) {
      if (gen !== genRef.current) return;
      // The space refused the pin — the form keeps its last honest state
      // and says WHY, loudly (never a silently-reverted control).
      setDeriveError(caught instanceof Error ? caught.message : String(caught));
    } finally {
      if (gen === genRef.current) setDeriving(false);
    }
  }

  async function ask() {
    const asked = question.trim();
    if (!asked || busy) return;
    setBusy(true);
    setRefusal(null);
    setFailure(null);
    try {
      // The EXACT latest pinned values ride the run: the recorded
      // resolution's chosen values are what this form displays (R1/R7).
      setRun(await gate.chatAsk(instance, asked, pinsRef.current ?? pins));
    } catch (caught) {
      if (caught instanceof GateRefusalError) setRefusal(caught.context);
      else setFailure(caught instanceof Error ? caught.message : String(caught));
    } finally {
      setBusy(false);
    }
  }

  const config = (
    <Card>
      {/* polish (interfacecraft layout-and-alignment): the header row stays
          one optical line — the label truncates before the version pin
          wraps, and the pin itself never breaks. */}
      <div className="flex min-w-0 items-baseline gap-2">
        <div className="min-w-0 truncate text-micro font-bold uppercase tracking-[0.05em] text-muted-foreground">
          Config — derived from explore()
        </div>
        <span
          className="ml-auto shrink-0 cursor-help whitespace-nowrap font-mono text-micro text-muted-foreground underline decoration-dotted"
          title={exploration.version}
        >
          @ {shortId(exploration.version)}
        </span>
      </div>
      <div className={`mt-1 flex flex-col ${deriving ? "opacity-60" : ""}`}>
        {exploration.parameters.map((parameter) => (
          <ParameterControl
            key={parameter.path}
            parameter={parameter}
            value={pins[parameter.path]}
            onPin={pin}
          />
        ))}
      </div>
      {deriveError && (
        <p className="mt-2 text-caption text-destructive">
          the space refused that value: {deriveError}
        </p>
      )}
      <p className="mt-2 text-micro text-pretty text-muted-foreground">
        the reached parameter set of <span className="font-mono">{runnable}</span>,
        explored against <span className="font-mono">{exploration.instance}</span>'s
        saved values and your edits — changing a branch value re-derives the
        dependent set through explore-with-pins
      </p>
    </Card>
  );

  if (size === "S" || size === "M") return config;

  return (
    <div className="grid gap-(--grid-gap) [grid-template-columns:minmax(300px,330px)_1fr]">
      {config}
      <div className="flex min-w-0 flex-col gap-(--grid-gap)">
        <Card>
          <div className="text-micro font-bold uppercase tracking-[0.05em] text-muted-foreground">
            Inputs
          </div>
          {doorServes ? (
            <div className="mt-2 flex flex-col gap-2">
              <label className="text-caption">
                question{" "}
                <span className="rounded-(--radius-pill) bg-(--badge-red-surface) px-[7px] text-micro font-semibold text-(--badge-red-text-strong)">
                  required
                </span>
              </label>
              <textarea
                rows={3}
                className="w-full rounded-(--radius-control) border border-input bg-card px-3 py-1.5 text-paragraph outline-none focus-visible:ring-2 focus-visible:ring-ring/30"
                value={question}
                onChange={(event) => setQuestion(event.target.value)}
                placeholder="e.g. What service credit does the SLA runbook specify?"
              />
              <Button
                className="self-start"
                size="sm"
                disabled={busy || deriving || question.trim().length === 0}
                onClick={() => void ask()}
              >
                {busy ? "Running…" : "▶ Run"}
              </Button>
              <p className="text-micro text-muted-foreground">
                runs with the config panel's exact values — the recorded run
                carries them
              </p>
            </div>
          ) : door.state === "unavailable" ? (
            /* review R8: an outage on the chat door stays VISIBLE — never a
               plausible "runs through the SDK door" that hides a failure. */
            <div
              role="alert"
              className="mt-2 rounded-(--radius-field) bg-(--badge-red-surface) px-3.5 py-2 text-caption text-(--badge-red-text-strong) ring-1 ring-inset ring-(--badge-red-border)"
            >
              The chat door could not be read — running is unavailable:{" "}
              <span className="font-mono text-micro">{door.reason}</span>
            </div>
          ) : (
            <p className="mt-2 max-w-prose text-caption text-muted-foreground">
              This runnable runs from code (the SDK) — the browser can't record
              its configuration honestly. The config panel still shows the live
              space; recorded runs appear in Runs &amp; Traces the moment a host
              records them.
            </p>
          )}
        </Card>
        <Card className="min-h-[140px]">
          <div className="text-micro font-bold uppercase tracking-[0.05em] text-muted-foreground">
            Result
          </div>
          {run ? (
            <div className="mt-2 flex flex-col gap-1.5">
              <p className="text-paragraph">{run.answer}</p>
              <Link
                to={`/runs/${encodeURIComponent(run.resolution)}`}
                className="font-mono text-micro text-muted-foreground underline decoration-dotted transition-colors duration-150 ease-(--ease) hover:text-foreground"
              >
                recorded run {shortId(run.resolution)} · view trace ▸
              </Link>
            </div>
          ) : refusal ? (
            <div className="mt-2">
              <RefusalEnvelope context={refusal} />
            </div>
          ) : failure ? (
            <p className="mt-2 text-caption text-destructive">{failure}</p>
          ) : (
            <p className="mt-2 text-micro text-muted-foreground">
              {doorServes
                ? "Run to see the recorded run's actual output, then its trace."
                : "Nothing to show — runs enter through the SDK door."}
            </p>
          )}
        </Card>
      </div>
    </div>
  );
}
