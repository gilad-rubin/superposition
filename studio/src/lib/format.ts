/** Small presentation helpers shared by the kit. */

/** "sp://manifest/ab12cd34…" -> "ab12cd34" (short id for chips). */
export function shortId(identifier: string): string {
  const tail = identifier.split("/").pop() ?? identifier;
  return tail.slice(0, 8);
}

/** ISO timestamp -> "Jul 11, 14:32" in the viewer's locale. */
export function fmtWhen(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

/** ISO timestamp -> a coarse relative time for the card face ("3h ago",
 * "just now"). Provenance reads at a glance; the exact instant rides a title
 * tooltip (fmtWhen). Anything older than a week, or a future/invalid instant,
 * falls back to the absolute date rather than inventing a relative phrasing. */
export function fmtAgo(iso: string): string {
  const then = new Date(iso).getTime();
  if (Number.isNaN(then)) return iso;
  const seconds = Math.round((Date.now() - then) / 1000);
  if (seconds < 0) return fmtWhen(iso); // clock skew / future — don't guess
  if (seconds < 45) return "just now";
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.round(hours / 24);
  if (days < 7) return `${days}d ago`;
  return fmtWhen(iso);
}

/** "record-book" -> "Record Books" (sidebar/heading label for a kind).
 *
 * The two-register law: when the Kind Manifest declares an explicit plural
 * label (a curated-case kind whose UI word is "Datasets"), the UI says THAT —
 * the record noun stays in records. An absent declaration derives a
 * title-cased plural from the kind name (never selecting behavior by it —
 * just formatting a string). */
export function kindLabel(kind: string, label?: string | null): string {
  if (label && label.trim()) return label;
  const words = kind
    .split(/[-_]+/)
    .filter(Boolean)
    .map((word) => word[0].toUpperCase() + word.slice(1));
  const derived = words.join(" ");
  if (!derived) return kind;
  return derived.endsWith("s") ? derived : `${derived}s`;
}

/** "record-book" -> "Record Book" — the singular title for one instance of a
 * kind (the "New {kind}" action, drill-in crumbs). Prefers the manifest's
 * declared singular label, else title-cases the kind name (no pluralizing s). */
export function kindLabelSingular(kind: string, labelSingular?: string | null): string {
  if (labelSingular && labelSingular.trim()) return labelSingular;
  const words = kind
    .split(/[-_]+/)
    .filter(Boolean)
    .map((word) => word[0].toUpperCase() + word.slice(1));
  return words.join(" ") || kind;
}

/** First grapheme, uppercased — the mock's avatar initial. */
export function initial(name: string): string {
  return (name[0] ?? "?").toUpperCase();
}

/** A config-space fingerprint chip value: first 6 hex chars. */
export function fingerprint(state: Record<string, unknown>): string | null {
  const value = state["effective_fingerprint"];
  return typeof value === "string" ? value.slice(0, 6) : null;
}
