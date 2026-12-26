/* Button — the aui recipe (aui:ui/button.tsx) at studio density:
 * filled primary = brand blue with a darker hover step and the two-ring
 * focus (offset surface ring + alpha hue ring); stroke = white face, inset
 * hairline ring, xs shadow, wash hover. Press feedback: active:scale-[0.98],
 * 70ms (emil: buttons must feel responsive). */
import * as React from "react";
import { Slot } from "@radix-ui/react-slot";
import { cva, type VariantProps } from "class-variance-authority";

import { cn } from "@/lib/utils";

const buttonVariants = cva(
  "inline-flex items-center justify-center gap-2 whitespace-nowrap rounded-lg text-label font-medium outline-none transition-[background-color,color,box-shadow,transform] duration-150 ease-(--ease) active:scale-[0.98] disabled:pointer-events-none disabled:opacity-50 disabled:shadow-none focus-visible:ring-2 focus-visible:ring-(--primary-ring) focus-visible:ring-offset-2 focus-visible:ring-offset-background [&_svg]:pointer-events-none [&_svg]:size-4 [&_svg]:shrink-0",
  {
    variants: {
      variant: {
        default:
          "bg-primary text-primary-foreground shadow-(--shadow-xs) hover:bg-(--primary-hover)",
        outline:
          "bg-card text-foreground/80 shadow-(--shadow-xs) ring-1 ring-inset ring-border hover:bg-secondary hover:text-foreground",
        secondary: "bg-secondary text-secondary-foreground hover:bg-foreground/[0.07]",
        ghost: "text-foreground/70 hover:bg-secondary hover:text-foreground",
        destructive:
          "bg-destructive text-destructive-foreground shadow-(--shadow-xs) hover:bg-destructive/90 focus-visible:ring-(--badge-red-border)",
        link: "text-primary underline-offset-4 hover:underline",
      },
      size: {
        default: "h-9 px-3.5 py-2",
        sm: "h-7 rounded-md px-2.5 text-caption font-medium",
        lg: "h-10 rounded-lg px-5",
        icon: "size-9",
      },
    },
    defaultVariants: { variant: "default", size: "default" },
  },
);

function Button({
  className,
  variant,
  size,
  asChild = false,
  ...props
}: React.ComponentProps<"button"> &
  VariantProps<typeof buttonVariants> & { asChild?: boolean }) {
  const Comp = asChild ? Slot : "button";
  return (
    <Comp className={cn(buttonVariants({ variant, size, className }))} {...props} />
  );
}

export { Button, buttonVariants };
