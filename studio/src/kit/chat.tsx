/*
 * ChatWidget — THE one implementation of the chat surface (U11, G14-3 dev
 * posture). The Chat page mounts it at L and the instance detail's test
 * panel mounts it at M — the SAME import (import-path enforced by
 * tests/test_studio_contract.py).
 *
 * Structure from the mock: the bubbles-only card + input row, the "mirrors what an end user sees" sentence, and
 * the collapsible "Events — operator view" pane — which mounts
 * TraceEvents, U10's one recorded-events surface, fed by the reply's trace.
 *
 * Every reply IS a recorded run: the door runs the registered agent
 * host-side as YOUR actor and returns that run's actual output, so each
 * bubble carries its "recorded run · view trace" pin. The mock testPanel's
 * "Preview — not recorded" caption was overruled (ledger #3): previews are
 * ordinary recorded runs and this widget says so.
 */

import { useState } from "react";
import { Link } from "react-router-dom";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { NativeSelect } from "@/components/ui/native-select";
import { RefusalEnvelope } from "@/kit/refusal";
import { TraceEvents } from "@/kit/trace-events";
import { gate, GateRefusalError } from "@/lib/gate";
import { shortId } from "@/lib/format";
import type { AgentRun, ChatPosture, RefusalContext } from "@/lib/records";
import { useGate } from "@/lib/use-gate";
import type { WidgetSize } from "@/kit/widget";

interface Exchange {
  question: string;
  run?: AgentRun;
  refusal?: RefusalContext;
  failure?: string;
}

/** Real ghost questions for the empty input — sourced from a governed
 * dataset's cases (never mocked). Finds the first instance that answers the
 * case-set read (record-probed, never a kind name) and returns up to three of
 * its case questions; none when no dataset is reachable. Failures are silent —
 * suggestions never break chat. */
async function loadSuggestions(): Promise<string[]> {
  try {
    const instances = await gate.query({ record: "instance" });
    for (const row of instances.records) {
      try {
        const version = await gate.resolve(row.id);
        const dataset = await gate.testSet(version.id);
        const questions = dataset.goldens
          .map((golden) => golden.question)
          .filter((q): q is string => typeof q === "string" && q.trim().length > 0)
          .slice(0, 3);
        if (questions.length > 0) return questions;
      } catch {
        /* not a dataset (or unreadable) — keep looking */
      }
    }
  } catch {
    /* no instances / read failed — no suggestions, honestly */
  }
  return [];
}

interface ChatWidgetProps {
  size: WidgetSize;
  /** Lock the conversation to one instance (the detail page's test panel). */
  target?: string;
}

export function ChatWidget({ size, target }: ChatWidgetProps) {
  const { data: posture, error, loading } = useGate<ChatPosture>(
    () => gate.chatPosture(),
    [],
  );
  const [selected, setSelected] = useState<string | null>(null);
  const [question, setQuestion] = useState("");
  const [busy, setBusy] = useState(false);
  const [exchanges, setExchanges] = useState<Exchange[]>([]);
  const { data: suggestions } = useGate<string[]>(() => loadSuggestions(), []);

  if (loading) return <div className="text-caption text-muted-foreground">Loading…</div>;
  if (error || !posture) {
    /* The door is not configured — the honest gap, stated loudly (U11). */
    return (
      <div className="rounded-(--radius-card) border border-dashed p-[30px] text-center text-muted-foreground">
        <b className="block text-foreground">Chat isn't connected yet</b>
        <span className="mx-auto block max-w-prose text-caption">
          No agent is set up to answer here — a host connects one through the
          SDK. {error?.message ?? ""}
        </span>
      </div>
    );
  }

  const lockedTarget = target ?? null;
  const activeTarget =
    lockedTarget ?? selected ?? posture.targets[0] ?? null;
  const servable = activeTarget !== null && posture.targets.includes(activeTarget);
  const lastRun = [...exchanges].reverse().find((entry) => entry.run)?.run;

  async function send() {
    const asked = question.trim();
    if (!asked || !activeTarget || busy) return;
    setBusy(true);
    setQuestion("");
    try {
      const run = await gate.chatAsk(activeTarget, asked);
      setExchanges((prior) => [...prior, { question: asked, run }]);
    } catch (caught) {
      if (caught instanceof GateRefusalError) {
        setExchanges((prior) => [...prior, { question: asked, refusal: caught.context }]);
      } else {
        setExchanges((prior) => [
          ...prior,
          {
            question: asked,
            failure: caught instanceof Error ? caught.message : String(caught),
          },
        ]);
      }
    } finally {
      setBusy(false);
    }
  }

  const log =
    exchanges.length === 0 ? (
      <div className="px-5 py-5 text-center text-micro text-muted-foreground">
        This surface mirrors what an end user sees — answers only. Every reply is
        a recorded run stamped as you.
      </div>
    ) : (
      <div className="flex flex-col gap-2 py-1">
        {exchanges.map((entry, index) => (
          <div key={index} className="flex flex-col gap-2">
            {/* the mock's bubbles (mock .bub/.bub.me) */}
            <div className="ml-auto max-w-[85%] rounded-[14px] rounded-br-[4px] bg-primary px-3 py-1.5 text-paragraph text-primary-foreground">
              {entry.question}
            </div>
            {entry.run && (
              <div className="mr-auto flex max-w-[85%] flex-col gap-1">
                <div className="rounded-[14px] rounded-bl-[4px] bg-secondary px-3 py-1.5 text-paragraph">
                  {entry.run.answer}
                </div>
                <Link
                  to={`/runs/${encodeURIComponent(entry.run.resolution)}`}
                  className="font-mono text-micro text-muted-foreground underline decoration-dotted transition-colors duration-150 ease-(--ease) hover:text-foreground"
                  title={entry.run.resolution}
                >
                  recorded run {shortId(entry.run.resolution)} · view trace ▸
                </Link>
              </div>
            )}
            {entry.refusal && <RefusalEnvelope context={entry.refusal} />}
            {entry.failure && (
              <p className="text-caption text-destructive">{entry.failure}</p>
            )}
          </div>
        ))}
        {busy && (
          <div className="mr-auto rounded-[14px] rounded-bl-[4px] bg-secondary px-3 py-1.5 text-paragraph text-muted-foreground">
            …
          </div>
        )}
      </div>
    );

  const surface = (
    <div className="flex min-h-0 flex-col gap-2.5">
      {!lockedTarget && (
        <div className="flex items-center gap-2">
          <label className="text-micro font-bold uppercase tracking-[0.05em] text-muted-foreground">
            chatting with
          </label>
          <NativeSelect
            className="max-w-60"
            value={activeTarget ?? ""}
            onChange={(event) => setSelected(event.target.value)}
          >
            {posture.targets.map((candidate) => (
              <option key={candidate} value={candidate}>
                {candidate}
              </option>
            ))}
          </NativeSelect>
          <span className="font-mono text-micro text-muted-foreground">
            via {posture.runnable}
          </span>
        </div>
      )}
      <div
        className={`flex flex-col rounded-(--radius-card) border bg-card px-3 ${
          size === "L" ? "min-h-[280px]" : "min-h-[180px]"
        }`}
      >
        <div className="flex-1 overflow-auto py-2">{log}</div>
        {/* Suggested questions (real, from a governed dataset's cases) — click
            or press Tab on the empty input to promote one to a run. Shown only
            with a clean slate, so they never crowd an ongoing conversation. */}
        {servable &&
          exchanges.length === 0 &&
          question.trim() === "" &&
          suggestions &&
          suggestions.length > 0 && (
            <div className="flex flex-wrap gap-1.5 border-t py-2">
              <span className="w-full text-micro text-soft-foreground">
                Try one — Tab or click to fill:
              </span>
              {suggestions.map((suggestion) => (
                <button
                  key={suggestion}
                  type="button"
                  onClick={() => setQuestion(suggestion)}
                  className="max-w-full truncate rounded-(--radius-pill) border bg-secondary px-2.5 py-1 text-left text-caption text-muted-foreground outline-none transition-colors duration-150 ease-(--ease) hover:bg-accent hover:text-foreground focus-visible:ring-2 focus-visible:ring-(--primary-ring)"
                  title={suggestion}
                >
                  {suggestion}
                </button>
              ))}
            </div>
          )}
        <div className="flex items-center gap-2 border-t py-2.5">
          <Input
            value={question}
            onChange={(event) => setQuestion(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter") void send();
              // Tab on the empty input promotes the first ghost question
              // (their Tab-to-run affordance) instead of leaving the field.
              if (
                event.key === "Tab" &&
                !event.shiftKey &&
                question.trim() === "" &&
                suggestions &&
                suggestions.length > 0
              ) {
                event.preventDefault();
                setQuestion(suggestions[0]);
              }
            }}
            placeholder={
              servable ? "Ask a handbook question…" : "this instance is not chat-servable"
            }
            disabled={!servable || busy}
          />
          {/* polish (design review P1, make-interfaces-feel-better §16):
              Send shares the input's 36px spine — no 8px height mismatch,
              and the hit target grows on the screen's most-repeated action */}
          <Button onClick={() => void send()} disabled={!servable || busy}>
            {busy ? "Running…" : "Send"}
          </Button>
        </div>
      </div>

      {/* Events — operator view: U10's ONE events surface. */}
      <details className="group">
        <summary className="cursor-pointer list-none text-micro text-muted-foreground transition-colors duration-100 ease-(--ease) hover:text-foreground">
          <span className="inline-block transition-transform duration-150 ease-(--ease) group-open:rotate-90">
            ▸
          </span>{" "}
          Events — operator view (not shown to end users)
        </summary>
        <div className="mt-2">
          {lastRun ? (
            <TraceEvents traceId={lastRun.trace_id} size={size === "L" ? "M" : "S"} />
          ) : (
            <p className="text-micro text-muted-foreground">
              tool calls and recorded runs land here after the first reply.
            </p>
          )}
        </div>
      </details>
    </div>
  );

  if (size === "L") {
    /* the mock's centered 680px chat column */
    return <div className="mx-auto w-full max-w-[680px]">{surface}</div>;
  }
  return surface;
}
