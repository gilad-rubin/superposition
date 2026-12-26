/*
 * Intake — the upload door + parked collisions. The page IS the IntakeQueue
 * widget at L (a drop zone + pending rows).
 */

import { ScreenHeader } from "@/components/screen-header";
import { IntakeQueue } from "@/kit/intake-queue";

export function IntakeScreen() {
  return (
    <div className="screen flex flex-col gap-4 pb-(--screen-pad-bottom)">
      <ScreenHeader crumb="Ingest ▸ Intake" title="Intake" />
      <IntakeQueue size="L" />
    </div>
  );
}
