/*
 * The instance workspace's nested navigation — derived ENTIRELY from manifest
 * DATA and the resolved version state, never from a kind's name (the contract
 * falsifier bans every registered kind's name from appearing here).
 *
 * The shell knows PLATFORM concepts only: a state-backed instance carries
 * durable content (its version state holds collection arrays), so it earns a
 * content pane and an indexes pane; every instance earns Overview / Configure
 * / Versions / Conversations. The nested nav (Configure / Monitor
 * groups) is keyed on the DECLARED family, not the kind.
 */

import type { Json, KindManifest } from "@/lib/records";

export type PaneGroup = "top" | "Configure" | "Monitor";

export interface InstancePane {
  /** stable id + the relative route segment ("" is the Overview index). */
  id: string;
  label: string;
  /** relative path under /k/:kind/:name ("" → the index/Overview route). */
  segment: string;
  group: PaneGroup;
  /** icon-vocabulary hint mapped generically by lib/kind-icon — never a kind. */
  icon: string;
}

/** One durable collection carried in a state-backed instance's version state:
 * an array of row objects under a state key. The KB's `documents` is the
 * canonical case; any state-backed kind whose state holds an array of objects
 * yields a content pane labelled from that key — no kind knowledge. */
export interface ContentCollection {
  key: string;
  /** plain-register, title-cased from the state key ("documents" → "Documents"). */
  label: string;
  rows: Record<string, unknown>[];
}

function titleCase(key: string): string {
  const words = key
    .split(/[-_\s]+/)
    .filter(Boolean)
    .map((word) => word[0].toUpperCase() + word.slice(1));
  return words.join(" ") || key;
}

function isRowObject(value: unknown): value is Record<string, unknown> {
  return (
    typeof value === "object" &&
    value !== null &&
    !Array.isArray(value)
  );
}

/** Every array-of-objects entry in a version's state, in declaration order —
 * the instance's durable content collections. Empty when the state carries no
 * such array (a config-backed instance, or a still-empty content collection). */
export function contentCollections(state: Json | undefined): ContentCollection[] {
  if (!state) return [];
  const collections: ContentCollection[] = [];
  for (const [key, value] of Object.entries(state)) {
    if (Array.isArray(value) && value.every(isRowObject) && value.length >= 0) {
      // An array whose members are row objects is a collection; a bare scalar
      // array (e.g. a release's content pins) is not shown as documents.
      if (value.length === 0 || value.every(isRowObject)) {
        if (value.every(isRowObject)) {
          collections.push({
            key,
            label: titleCase(key),
            rows: value as Record<string, unknown>[],
          });
        }
      }
    }
  }
  return collections;
}

/** The primary content collection's plain label for the nav pane, or null when
 * the instance carries none (so no content pane is shown). A state-backed kind
 * with an as-yet-empty collection still shows the pane, labelled from the
 * declared count column when present, so a freshly born KB opens on an empty
 * Documents pane rather than hiding it. */
export function contentPaneLabel(
  manifest: KindManifest | undefined,
  state: Json | undefined,
): string | null {
  if (!manifest || manifest.family !== "state-backed") return null;
  const collections = contentCollections(state);
  if (collections.length > 0) return collections[0].label;
  // Born-empty state-backed instance: fall back to a declared count column's
  // label so the pane still appears (the KB's "Docs" column → "Documents").
  // We never read the kind name — only the declared column vocabulary.
  const countColumn = manifest.columns.find((c) => c.type === "number");
  if (countColumn) return titleCase(countColumn.name);
  return "Content";
}

/** The instance workspace's nested nav, derived from the manifest + state.
 *
 * top:        Overview (the agent-shell Spotlight equivalent)
 * Configure:  Content (state-backed only) · Indexes (state-backed only) ·
 *             Configure · Versions
 * Monitor:    Conversations
 */
export function instancePanes(
  manifest: KindManifest | undefined,
  state: Json | undefined,
  hasCases = false,
): InstancePane[] {
  const panes: InstancePane[] = [
    { id: "overview", label: "Overview", segment: "overview", group: "top", icon: "compass" },
  ];

  const contentLabel = contentPaneLabel(manifest, state);
  if (contentLabel) {
    panes.push({
      id: "content",
      label: contentLabel,
      segment: "documents",
      group: "Configure",
      icon: "book",
    });
    panes.push({
      id: "indexes",
      label: "Indexes",
      segment: "indexes",
      group: "Configure",
      icon: "layers",
    });
  }

  // A Cases pane appears exactly when this instance answers the case-set read
  // (record-probed, never a kind name) — the curated-dataset surface, kept
  // reachable inside the instance workspace (never dropped).
  if (hasCases) {
    panes.push({
      id: "cases",
      label: "Cases",
      segment: "cases",
      group: "Configure",
      icon: "beaker",
    });
  }

  panes.push({
    id: "configure",
    label: "Configure",
    segment: "configure",
    group: "Configure",
    icon: "sliders",
  });
  panes.push({
    id: "versions",
    label: "Versions",
    segment: "versions",
    group: "Configure",
    icon: "git-branch",
  });
  panes.push({
    id: "conversations",
    label: "Conversations",
    segment: "conversations",
    group: "Monitor",
    icon: "message",
  });

  return panes;
}

/** The pane an instance OPENS on. A knowledge base opens on its contents (the
 * ratified law: "a selected knowledge base opens on documents") — any
 * state-backed instance with a content collection lands on that pane. Every
 * other instance opens on Overview (the agent-shell Spotlight). Derived from
 * the DECLARED family + state, never a kind name. */
export function defaultPaneSegment(
  manifest: KindManifest | undefined,
  state: Json | undefined,
): string {
  if (manifest?.family === "state-backed" && contentPaneLabel(manifest, state)) {
    return "documents";
  }
  return "overview";
}
