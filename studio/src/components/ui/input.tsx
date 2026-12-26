/* Vanilla shadcn input; control radius 8px via rounded-md, focus
 * ring per the mock's .in:focus treatment translated to the token ring. */
import * as React from "react";

import { cn } from "@/lib/utils";

function Input({ className, type, ...props }: React.ComponentProps<"input">) {
  return (
    <input
      type={type}
      className={cn(
        /* aui input (aui:ui/input.tsx): xs-shadowed white face,
           wash hover, brand focus — border steps to primary + alpha ring. */
        "flex h-9 w-full min-w-0 rounded-lg border border-input bg-card px-3 py-1 text-paragraph shadow-(--shadow-xs) transition-[border-color,box-shadow,background-color] duration-150 ease-(--ease) placeholder:text-soft-foreground hover:bg-secondary/40 focus-visible:border-primary focus-visible:ring-2 focus-visible:ring-(--primary-ring) focus-visible:outline-none disabled:cursor-not-allowed disabled:opacity-50",
        className,
      )}
      {...props}
    />
  );
}

export { Input };
