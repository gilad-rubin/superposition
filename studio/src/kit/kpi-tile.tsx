/*
 * KpiTile — a saved record filter wearing a number (U2: query counts ONLY —
 * rates/trends/charts are bridge metrics and arrive with their wave).
 * Structure: the mock's KPI card, reduced honestly.
 * "Every number is a filter in disguise" — the tile links to its slice.
 */

import { Link } from "react-router-dom";

import { Card } from "@/components/ui/card";
import { gate } from "@/lib/gate";
import type { RecordFilter } from "@/lib/records";
import { useGate } from "@/lib/use-gate";
import type { WidgetSize } from "@/kit/widget";

interface KpiTileProps {
  label: string;
  filter: RecordFilter;
  size: WidgetSize;
  /** Where the number drills to (a screen presenting the same slice). */
  to?: string;
  hot?: boolean;
}

function describe(filter: RecordFilter): string {
  const parts = Object.entries(filter)
    .filter(([, value]) => value !== undefined)
    .map(([key, value]) => `${key} = ${String(value)}`);
  return parts.join(" ∧ ") || "all records";
}

export function KpiTile({ label, filter, size, to, hot }: KpiTileProps) {
  const { data, error, loading } = useGate(
    () => gate.query(filter),
    [JSON.stringify(filter)],
  );
  const value = loading ? "…" : error ? "!" : String(data?.count ?? 0);

  const body = (
    <>
      <div className="text-label font-bold">{label}</div>
      <details className="mt-0.5" onClick={(event) => event.stopPropagation()}>
        <summary className="cursor-pointer list-none text-micro text-muted-foreground">
          ⓘ definition
        </summary>
        <div className="mt-0.5 truncate font-mono text-micro text-muted-foreground">
          {describe(filter)}
        </div>
      </details>
      <div className="mt-2.5 flex items-baseline gap-2">
        <b
          className={`text-[24px] font-extrabold leading-none ${
            hot && value !== "0" && !loading ? "text-(--badge-red-text-strong)" : ""
          }`}
        >
          {value}
        </b>
        <span className="text-micro text-muted-foreground">live query</span>
      </div>
    </>
  );

  if (size === "S") {
    return (
      <div className="flex items-baseline gap-2">
        <span className="text-label">{label}</span>
        <b className="font-extrabold">{value}</b>
      </div>
    );
  }

  /* polish: the mock's clickable-card physics — lift 1px + soft shadow on
     hover, hover-capable pointers only, exact transition properties, never
     `all` */
  const card = (
    <Card
      className={
        to
          ? "transition-[transform,box-shadow] duration-150 ease-(--ease) " +
            "[@media(hover:hover)_and_(pointer:fine)]:hover:-translate-y-px " +
            "[@media(hover:hover)_and_(pointer:fine)]:hover:shadow-(--shadow-hover)"
          : ""
      }
    >
      {body}
    </Card>
  );
  return to ? <Link to={to}>{card}</Link> : card;
}
