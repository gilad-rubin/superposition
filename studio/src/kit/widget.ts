/*
 * The widget law (CONTEXT.md → Surfaces): a widget is a record-bound surface
 * component with DECLARED size variants; one implementation per
 * surface-concept — a page is the same widget mounted at L, never a sibling.
 * A widget may decline a size rather than fake it.
 */

export type WidgetSize = "S" | "M" | "L";
