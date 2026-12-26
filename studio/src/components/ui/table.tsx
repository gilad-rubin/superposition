/* Table — the aui table recipe (aui:ui/table.tsx + blocks/table)
 * mapped onto the studio's semantic tokens:
 *   - header cells carry a weak-wash strip (bg-secondary) with px-3 and
 *     rounded ends, no hairline under it; an 8px gap floats the strip above
 *     the body (transparent bottom border under border-collapse);
 *   - body cells px-3, vertically centered; a single-line row lands ~48px
 *     (compact), a row with a description subline lands ~64px — the two
 *     heights the spec calls out (§6);
 *   - rows separated by a hairline divider with a hover wash;
 *   - numeric columns opt into end alignment via `text-right` on the cell
 *     (className passthrough), tabular numerals are on at the body level. */
import * as React from "react";

import { cn } from "@/lib/utils";

function Table({ className, ...props }: React.ComponentProps<"table">) {
  return (
    <div className="relative w-full overflow-x-auto">
      <table
        className={cn("w-full caption-bottom border-collapse text-[13px]", className)}
        {...props}
      />
    </div>
  );
}

function TableHeader({ className, ...props }: React.ComponentProps<"thead">) {
  return <thead className={cn(className)} {...props} />;
}

function TableBody({ className, ...props }: React.ComponentProps<"tbody">) {
  return <tbody className={cn(className)} {...props} />;
}

function TableRow({ className, ...props }: React.ComponentProps<"tr">) {
  return (
    <tr
      className={cn(
        /* every body row takes the weak hover wash (aui table rows); a
           clickable row adds the pointer + a hair more presence */
        "border-b border-(--color-border) transition-colors duration-100 ease-(--ease) hover:bg-secondary/40 last:border-b-0 data-[clickable=true]:cursor-pointer data-[clickable=true]:hover:bg-secondary/70",
        className,
      )}
      {...props}
    />
  );
}

function TableHead({ className, ...props }: React.ComponentProps<"th">) {
  return (
    <th
      className={cn(
        /* aui table header (aui:ui/table.tsx): a weak-wash strip
           with rounded ends carries the header — no hairline under it, an
           8px transparent border floats it off the body. One-line rule kept:
           a two-word header never wraps. */
        "whitespace-nowrap border-b-8 border-b-transparent bg-secondary px-3 py-2 text-left text-[11px] font-semibold uppercase tracking-[0.06em] text-muted-foreground first:rounded-l-lg last:rounded-r-lg",
        className,
      )}
      {...props}
    />
  );
}

function TableCell({ className, ...props }: React.ComponentProps<"td">) {
  return (
    <td className={cn("px-3 py-3.5 align-middle", className)} {...props} />
  );
}

export { Table, TableHeader, TableBody, TableRow, TableHead, TableCell };
