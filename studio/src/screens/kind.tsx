/*
 * The generic kind screen — /k/:kind IS the Instances widget at L. Fully
 * manifest-driven: this one route is why registering a new kind renders a
 * working page with zero studio edits (the U4 falsifier).
 * The kind's icon hint leads the header, instances list as a TABLE, and a state-backed kind (manifest.creation_operation set)
 * grows a "New {kind}" primary action — the runnable comes from manifest data.
 */

import { Link, useParams } from "react-router-dom";

import { Button } from "@/components/ui/button";
import { ScreenHeader } from "@/components/screen-header";
import { Instances } from "@/kit/instances";
import { gate } from "@/lib/gate";
import { kindIcon } from "@/lib/kind-icon";
import { kindLabel, kindLabelSingular } from "@/lib/format";
import type { KindManifest } from "@/lib/records";
import { useGate } from "@/lib/use-gate";

export function KindScreen() {
  const { kind = "" } = useParams();
  const { data: manifest } = useGate<KindManifest>(() => gate.kind(kind), [kind]);
  const label = kindLabel(kind, manifest?.label);
  const Icon = kindIcon(manifest?.icon);
  const canCreate = Boolean(manifest?.creation_operation);

  return (
    <div className="screen flex flex-col gap-4 pb-(--screen-pad-bottom)">
      <ScreenHeader
        crumb={label}
        title={
          <span className="flex items-center gap-2.5">
            <Icon strokeWidth={1.8} className="size-5 shrink-0 text-primary" aria-hidden />
            {label}
          </span>
        }
        right={
          canCreate && (
            <Button asChild size="sm">
              <Link to={`/k/${kind}/new`}>+ New {kindLabelSingular(kind, manifest?.label_singular)}</Link>
            </Button>
          )
        }
      />
      <Instances kind={kind} size="L" as="table" />
    </div>
  );
}
