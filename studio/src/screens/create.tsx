/*
 * Create — /k/:kind/new. The generic creation screen: it reads the kind's
 * manifest, and if the kind declares a creation_operation (ADR 0013's
 * state-backed kinds) it renders the born-first CreationForm. A config-backed
 * kind (no creation_operation) is created through the SDK — the screen says so
 * honestly rather than pretending a form exists. Fully kind-generic: the
 * runnable name comes from manifest data, never a literal.
 */

import { Link, useParams } from "react-router-dom";

import { Button } from "@/components/ui/button";
import { ScreenHeader } from "@/components/screen-header";
import { CreationForm } from "@/kit/creation";
import { gate } from "@/lib/gate";
import { kindLabel, kindLabelSingular } from "@/lib/format";
import type { KindManifest } from "@/lib/records";
import { useGate } from "@/lib/use-gate";

export function CreateInstanceScreen() {
  const { kind = "" } = useParams();
  const { data: manifest, error, loading } = useGate<KindManifest>(
    () => gate.kind(kind),
    [kind],
  );
  const label = kindLabel(kind, manifest?.label);
  const singular = kindLabelSingular(kind, manifest?.label_singular);

  return (
    <div className="screen flex flex-col gap-4 pb-(--screen-pad-bottom)">
      <ScreenHeader
        crumb={`${label} ▸ New`}
        title={`New ${singular}`}
        right={
          <Button variant="outline" size="sm" asChild>
            <Link to={`/k/${kind}`}>← {label}</Link>
          </Button>
        }
      />
      {loading && <div className="text-caption text-muted-foreground">Loading…</div>}
      {error && <div className="text-caption text-destructive">{error.message}</div>}
      {manifest &&
        (manifest.creation_operation ? (
          <CreationForm kind={kind} creationOperation={manifest.creation_operation} />
        ) : (
          <div className="rounded-(--radius-card) border border-dashed p-[26px] text-center text-muted-foreground">
            <b className="block text-foreground">
              {singular} is created from code
            </b>
            <span className="mx-auto block max-w-prose text-caption">
              This kind has no in-app setup flow — its instances are created
              through the SDK and appear here the moment they exist.
            </span>
          </div>
        ))}
    </div>
  );
}
