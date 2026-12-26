/* A themed native <select>: appearance-none + the app's own chevron glyph,
 * so the one remaining OS-default control joins the custom vocabulary
 * (design review P2; emil-design-eng "cohesion matters"). Chrome only —
 * it binds no records. */
import * as React from "react";

import { cn } from "@/lib/utils";

function NativeSelect({
  className,
  ...props
}: React.ComponentProps<"select">) {
  return (
    <span className="relative inline-flex max-w-full">
      <select
        className={cn(
          /* the input idiom at chrome density (aui select trigger): xs-shadowed
             face, wash hover, brand focus — border steps to primary + the
             alpha ring. Own chevron so no OS-default glyph leaks in. */
          "h-8 max-w-full appearance-none rounded-lg border border-input bg-card py-0 pl-2.5 pr-7 text-caption shadow-(--shadow-xs) outline-none transition-[border-color,box-shadow,background-color] duration-150 ease-(--ease) hover:bg-secondary/40 focus-visible:border-primary focus-visible:ring-2 focus-visible:ring-(--primary-ring) disabled:cursor-not-allowed disabled:opacity-50",
          className,
        )}
        {...props}
      />
      <span
        aria-hidden
        className="pointer-events-none absolute right-2 top-1/2 -translate-y-1/2 text-micro text-soft-foreground"
      >
        ▾
      </span>
    </span>
  );
}

export { NativeSelect };
