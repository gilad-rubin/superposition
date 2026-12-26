/*
 * Hub — the landing (G14-1, amended: mock-like today). A dashboard
 * composing the kit at S/M: one card-grid section per REGISTERED kind
 * (agent cards + KB cards in the handbook world), the pending-decisions
 * tile, recent runs, and a chat door. Sections are discovered from kind
 * manifests — a newly registered kind grows a section with zero edits here.
 */

import { Link } from "react-router-dom";

import type { LucideIcon } from "lucide-react";

import { ScreenHeader } from "@/components/screen-header";
import { Instances } from "@/kit/instances";
import { KpiTile } from "@/kit/kpi-tile";
import { TraceStory } from "@/kit/trace-story";
import { gate } from "@/lib/gate";
import { kindIcon } from "@/lib/kind-icon";
import { kindLabel } from "@/lib/format";
import type { KindManifest } from "@/lib/records";
import { useGate } from "@/lib/use-gate";

function SectionHead({ label, to, icon: Icon }: { label: string; to: string; icon?: LucideIcon }) {
  return (
    <div className="flex items-center gap-1.5">
      {/* the mock's fieldlbl vocabulary, led by the kind's glyph */}
      {Icon && <Icon strokeWidth={1.8} className="size-3.5 shrink-0 text-soft-foreground" aria-hidden />}
      <div className="text-micro font-bold uppercase tracking-[0.05em] text-muted-foreground">
        {label}
      </div>
      <Link
        to={to}
        className="ml-auto text-caption text-muted-foreground underline decoration-dotted hover:text-foreground"
      >
        open ▸
      </Link>
    </div>
  );
}

export function HubScreen() {
  const { data: kinds } = useGate<KindManifest[]>(() => gate.kinds(), []);
  // The Hub summarizes the PRIMARY collections only — parked kinds (variants,
  // layers) live in the Scope chooser, never as a Hub section (ratified IA).
  const primaryKinds = (kinds ?? []).filter((m) => m.nav !== "parked");

  return (
    <div className="screen flex flex-col gap-5 pb-(--screen-pad-bottom)">
      <ScreenHeader crumb="Superposition" title="Home" />

      {/* the tiles row: 3 equal KPI tiles */}
      <div className="grid gap-(--grid-gap) [grid-template-columns:repeat(auto-fit,minmax(var(--kpi-min-w),1fr))]">
        <KpiTile
          label="Pending decisions"
          filter={{
            record: "decision",
            status: "pending",
            actionable_by_viewer: true,
          }}
          size="M"
          to="/pending"
          hot
        />
        <KpiTile
          label="Recorded runs"
          filter={{ record: "manifest", role: "resolution" }}
          size="M"
          to="/runs"
        />
        <KpiTile label="Registered instances" filter={{ record: "instance" }} size="M" />
      </div>

      {primaryKinds.map((manifest) => (
        <section key={manifest.kind} className="flex flex-col gap-2">
          <SectionHead
            label={kindLabel(manifest.kind, manifest.label)}
            to={`/k/${manifest.kind}`}
            icon={kindIcon(manifest.icon)}
          />
          <Instances kind={manifest.kind} size="M" limit={4} />
        </section>
      ))}

      <section className="flex flex-col gap-2">
        <SectionHead label="Recent runs" to="/runs" />
        <div className="rounded-(--radius-card) border bg-card px-4 py-1">
          <TraceStory
            filter={{ record: "manifest", role: "resolution" }}
            size="S"
            limit={6}
          />
        </div>
      </section>

      {/* the chat door (G14-1) — open since T2: it walks into the live
          ChatWidget page. */}
      <section className="flex flex-col gap-2">
        <div className="text-micro font-bold uppercase tracking-[0.05em] text-muted-foreground">
          Chat
        </div>
        <Link
          to="/chat"
          className="rounded-(--radius-card) border bg-card px-4 py-3.5 transition-[transform,box-shadow] duration-150 ease-(--ease) [@media(hover:hover)_and_(pointer:fine)]:hover:-translate-y-px [@media(hover:hover)_and_(pointer:fine)]:hover:shadow-(--shadow-hover)"
        >
          <div className="flex items-center gap-2.5">
            <span aria-hidden>💬</span>
            <span className="text-paragraph">
              Ask the serving agent — every reply is a recorded run, stamped as you.
            </span>
            <span className="ml-auto text-caption text-muted-foreground">open ▸</span>
          </div>
        </Link>
      </section>
    </div>
  );
}
