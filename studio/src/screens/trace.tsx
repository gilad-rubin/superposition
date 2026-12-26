/*
 * One run's dual-view trace page — the TraceStory widget at L for a single
 * record id.
 */

import { useNavigate, useParams } from "react-router-dom";

import { Button } from "@/components/ui/button";
import { ScreenHeader } from "@/components/screen-header";
import { TraceStory } from "@/kit/trace-story";
import { shortId } from "@/lib/format";

export function TraceScreen() {
  const { id = "" } = useParams();
  const navigate = useNavigate();
  const decoded = decodeURIComponent(id);
  return (
    <div className="screen flex flex-col gap-4 pb-(--screen-pad-bottom)">
      <ScreenHeader
        crumb={`Observe ▸ Runs & Traces ▸ ${shortId(decoded)}`}
        title=""
        right={
          <Button variant="outline" size="sm" onClick={() => navigate(-1)}>
            ← back
          </Button>
        }
      />
      <TraceStory id={decoded} size="L" />
    </div>
  );
}
