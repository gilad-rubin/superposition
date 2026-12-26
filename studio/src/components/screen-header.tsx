/* The mock's shared screen header fragment hd(): crumb line,
 * h1 row, optional right-side cluster. Chrome, not a widget — it binds no
 * records. */

import type { ReactNode } from "react";

export function ScreenHeader({
  crumb,
  title,
  right,
  children,
}: {
  crumb: string;
  title: ReactNode;
  right?: ReactNode;
  children?: ReactNode;
}) {
  return (
    <div className="pt-(--screen-pad-top)">
      <div className="mb-1 text-caption text-soft-foreground">{crumb}</div>
      <div className="flex flex-wrap items-center gap-2.5">
        <h1 className="text-title text-balance">{title}</h1>
        {children}
        {right && <span className="ml-auto flex items-center gap-2">{right}</span>}
      </div>
    </div>
  );
}
