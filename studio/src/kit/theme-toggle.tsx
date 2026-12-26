/*
 * ThemeToggle — the one implementation of the theme control: a three-way
 * segmented choice (system / light / dark) writing through lib/theme, the
 * `.dark` class's single writer. Sits in the rail footer above the identity
 * chip; icons carry the options in the 216px rail, names ride the tooltip
 * and accessible label.
 */

import { Monitor, Moon, Sun } from "lucide-react";
import { useState } from "react";

import { cn } from "@/lib/utils";
import { setThemeSetting, themeSetting, type ThemeSetting } from "@/lib/theme";

const OPTIONS: { value: ThemeSetting; label: string; Icon: typeof Sun }[] = [
  { value: "system", label: "System theme", Icon: Monitor },
  { value: "light", label: "Light theme", Icon: Sun },
  { value: "dark", label: "Dark theme", Icon: Moon },
];

export function ThemeToggle() {
  const [setting, setSetting] = useState<ThemeSetting>(themeSetting);
  return (
    <div
      role="radiogroup"
      aria-label="Theme"
      className="flex items-center gap-0.5 rounded-[8px] border p-0.5"
    >
      {OPTIONS.map(({ value, label, Icon }) => (
        <button
          key={value}
          role="radio"
          aria-checked={setting === value}
          aria-label={label}
          title={label}
          className={cn(
            "flex h-7 flex-1 items-center justify-center rounded-[6px] text-muted-foreground",
            "transition-colors hover:text-foreground focus-visible:outline-2",
            setting === value && "bg-secondary text-foreground",
          )}
          onClick={() => {
            setThemeSetting(value);
            setSetting(value);
          }}
        >
          <Icon className="size-3.5" />
        </button>
      ))}
    </div>
  );
}
