/* Badge — the aui badge recipe (aui:ui/badge.tsx) on the studio's
 * hue tokens: a fully-round pill at the dense inline scale the app uses (aui
 * 'small' tier — these chips ride inside table cells and card title rows, so
 * they stay compact rather than the 20px medium). The lab's
 * --badge-{hue}-{surface,text,text-strong,border} tokens carry the mock's
 * pill roles. soft = the hue's lighter wash +
 * strong ink (aui 'light' tier); stroke = a ringed transparent chip. */
import * as React from "react";
import { cva, type VariantProps } from "class-variance-authority";

import { cn } from "@/lib/utils";

const badgeVariants = cva(
  "inline-flex w-fit shrink-0 items-center gap-1 whitespace-nowrap rounded-full px-2 py-0.5 text-micro font-medium",
  {
    variants: {
      color: {
        gray: "bg-(--badge-gray-surface) text-(--badge-gray-text)",
        blue: "bg-(--badge-blue-surface) text-(--badge-blue-text-strong)",
        green: "bg-(--badge-green-surface) text-(--badge-green-text-strong)",
        orange: "bg-(--badge-orange-surface) text-(--badge-orange-text-strong)",
        red: "bg-(--badge-red-surface) text-(--badge-red-text-strong)",
        purple: "bg-(--badge-purple-surface) text-(--badge-purple-text-strong)",
      },
      variant: {
        soft: "",
        stroke: "ring-1 ring-inset bg-transparent",
      },
    },
    compoundVariants: [
      { variant: "stroke", color: "gray", className: "ring-(--badge-gray-border)" },
      { variant: "stroke", color: "blue", className: "ring-(--badge-blue-border)" },
      { variant: "stroke", color: "green", className: "ring-(--badge-green-border)" },
      { variant: "stroke", color: "orange", className: "ring-(--badge-orange-border)" },
      { variant: "stroke", color: "red", className: "ring-(--badge-red-border)" },
      { variant: "stroke", color: "purple", className: "ring-(--badge-purple-border)" },
    ],
    defaultVariants: { color: "gray", variant: "soft" },
  },
);

export type BadgeColor = NonNullable<VariantProps<typeof badgeVariants>["color"]>;

function Badge({
  className,
  color,
  variant,
  ...props
}: React.ComponentProps<"span"> & VariantProps<typeof badgeVariants>) {
  return (
    <span className={cn(badgeVariants({ color, variant }), className)} {...props} />
  );
}

/** The live-dot affordance (aui badge Dot = size-1 rounded-full bg-current).
 * Nudged to 6px so it reads inline at badge scale. */
function BadgeDot({ className, ...props }: React.ComponentProps<"span">) {
  return (
    <span
      className={cn("size-1.5 rounded-full bg-current", className)}
      {...props}
    />
  );
}

export { Badge, BadgeDot, badgeVariants };
