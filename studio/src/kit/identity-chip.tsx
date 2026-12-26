/*
 * IdentityChip — the U5 chrome: who the session acts as, on which channel.
 * The only authority surface T1 is allowed (fidelity contract clause 7).
 * Structure: avatar initial + name.
 */

import { LogOut } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { initial } from "@/lib/format";
import type { Session } from "@/lib/records";

export function IdentityChip({
  session,
  onLogout,
}: {
  session: Session;
  onLogout: () => void;
}) {
  return (
    <div className="flex items-center gap-2 border-t px-4 py-3">
      <span className="flex size-[26px] shrink-0 items-center justify-center rounded-[8px] bg-(--badge-blue-surface) text-caption font-extrabold text-(--badge-blue-text-strong)">
        {initial(session.actor.name)}
      </span>
      <div className="min-w-0 flex-1 leading-tight">
        <div className="truncate text-label font-semibold">{session.actor.name}</div>
        <div className="flex items-center gap-1 text-micro text-muted-foreground">
          {session.actor.role}
          <Badge color={session.channel === "session" ? "blue" : "gray"}>
            {session.channel}
          </Badge>
        </div>
      </div>
      {/* polish (interfacecraft layout-and-alignment): a labeled text button
          fought the 216px rail for space; an icon button keeps the row on
          one optical line — accessible name + title carry the meaning, and
          the hit area stays 36px. */}
      <Button
        variant="ghost"
        size="icon"
        className="size-9 shrink-0 text-muted-foreground hover:text-foreground"
        onClick={onLogout}
        title="Log out — end this session"
        aria-label="Log out"
      >
        <LogOut />
      </Button>
    </div>
  );
}
