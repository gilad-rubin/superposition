import { clsx, type ClassValue } from "clsx";
import { extendTailwindMerge } from "tailwind-merge";

/* The theme's custom type scale (index.css --text-*). Without this,
 * tailwind-merge misreads `text-caption` etc. as text COLORS and silently
 * drops the real color when merging — e.g. a `size="sm"` button lost its
 * `text-primary-foreground` and rendered near-black on the primary blue. */
const twMerge = extendTailwindMerge({
  extend: {
    classGroups: {
      "font-size": [
        { text: ["title", "label", "paragraph", "caption", "micro"] },
      ],
    },
  },
});

/** shadcn's canonical class combiner. */
export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs));
}
