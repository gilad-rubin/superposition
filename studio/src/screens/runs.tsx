/*
 * Runs & Traces — the page IS the TraceStory widget bound to the resolution
 * filter at L. The run-count sits in the header per the
 * mock; the mock's filter chips arrive when the filter grammar grows a UI
 * (deviations table).
 */

import { ScreenHeader } from "@/components/screen-header";
import { TraceStory } from "@/kit/trace-story";
import { gate } from "@/lib/gate";
import { useGate } from "@/lib/use-gate";

export function RunsScreen() {
  const { data } = useGate(
    () => gate.query({ record: "manifest", role: "resolution" }),
    [],
  );
  return (
    <div className="screen flex flex-col gap-4 pb-(--screen-pad-bottom)">
      <ScreenHeader
        crumb="Observe ▸ Runs & Traces"
        title="Runs & Traces"
        right={
          <span className="text-caption text-muted-foreground">
            {data ? `${data.count} runs` : "…"}
          </span>
        }
      />
      <TraceStory filter={{ record: "manifest", role: "resolution" }} size="L" />
      <p className="max-w-prose text-micro text-pretty text-muted-foreground">
        Every run stamps its resolution — the exact chosen values, defaults, and
        branches — and its config-space fingerprint. Click a run for its story.
      </p>
    </div>
  );
}
