/*
 * Kind icon hints → lucide glyphs (Slice D). The Kind Manifest carries an
 * icon HINT (icon names are UI vocabulary; kind names are NOT — the studio
 * may never select behavior by a registered kind's name). This ONE generic
 * map turns a hint into a glyph; an unknown or absent hint falls back to the
 * neutral Box. Keys are icon words, never kind names — the falsifier is
 * tests/test_studio_contract.py::test_no_kind_knowledge_in_studio_source.
 */

import {
  Activity,
  Beaker,
  Book,
  Box,
  Compass,
  GitBranch,
  Layers,
  type LucideIcon,
  MessageSquare,
  SlidersHorizontal,
} from "lucide-react";

const HINT_GLYPHS: Record<string, LucideIcon> = {
  book: Book,
  layers: Layers,
  box: Box,
  beaker: Beaker,
  // Instance-workspace nav hints (UI vocabulary, never kind names).
  compass: Compass,
  sliders: SlidersHorizontal,
  "git-branch": GitBranch,
  message: MessageSquare,
  activity: Activity,
};

/** The glyph for a manifest icon hint, or the neutral Box fallback. */
export function kindIcon(hint: string | null | undefined): LucideIcon {
  return (hint && HINT_GLYPHS[hint]) || Box;
}
