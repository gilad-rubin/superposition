/*
 * The Studio's two shells share ONE auth root. RootAuth loads the session,
 * gates login, and hands (session, logout) to whichever shell the route
 * mounts. The Workspace shell lives here; the Instance workspace shell —
 * entered by opening any instance — lives in screens/instance.tsx and
 * replaces this chrome entirely (its own nested nav + "← Back to workspace").
 *
 * Nav: a Scope chooser
 * at the top (the active working context, variants live here — not as a rail
 * collection), Home, then Configure (the PRIMARY kinds + Run definitions) and
 * Monitor (Conversations = Runs & Traces, Pending). Parked kinds never appear
 * in the rail — they are reached through the Scope chooser and instance
 * surfaces. Rows are discovered from the kind manifests filtered by their
 * DECLARED nav field — never by a kind name.
 */

import { useCallback, useEffect, useState } from "react";
import {
  NavLink,
  Outlet,
  useLocation,
  useOutletContext,
} from "react-router-dom";
import {
  Activity,
  Beaker,
  Box,
  ChevronDown,
  Hourglass,
  Inbox,
  LayoutGrid,
  LibraryBig,
  MessageSquare,
  Play,
} from "lucide-react";

import { IdentityChip } from "@/kit/identity-chip";
import { ThemeToggle } from "@/kit/theme-toggle";
import { gate, GateAuthError, setAuthLostListener } from "@/lib/gate";
import { kindIcon } from "@/lib/kind-icon";
import { kindLabel } from "@/lib/format";
import type { KindManifest, RecordRow, Session } from "@/lib/records";
import { useGate } from "@/lib/use-gate";
import { LoginScreen } from "@/screens/login";
import { cn } from "@/lib/utils";

/** The shell context every child shell reads — one session load, shared. */
export interface ShellContext {
  session: Session;
  logout: () => void;
}

export function useShell(): ShellContext {
  return useOutletContext<ShellContext>();
}

function NavRow({
  to,
  label,
  count,
  hot,
  icon: Icon,
  end,
}: {
  to: string;
  label: string;
  count?: number | null;
  hot?: boolean;
  icon: typeof Box;
  end?: boolean;
}) {
  return (
    <NavLink
      to={to}
      className={({ isActive }) =>
        cn(
          "group mx-2 flex items-center gap-2.5 rounded-lg px-2.5 py-[7px] text-label text-foreground/70 outline-none transition-[background-color,color] duration-150 ease-(--ease) hover:bg-secondary hover:text-foreground focus-visible:bg-secondary focus-visible:ring-2 focus-visible:ring-(--primary-ring) focus-visible:ring-inset",
          isActive && "bg-secondary font-medium text-foreground",
        )
      }
      end={end}
    >
      {({ isActive }) => (
        <>
          <Icon
            strokeWidth={1.8}
            className={cn(
              "size-4 shrink-0 text-soft-foreground transition-colors duration-150 ease-(--ease) group-hover:text-foreground/70",
              isActive && "text-primary",
            )}
          />
          <span className="min-w-0 flex-1 truncate">{label}</span>
          {count != null && count > 0 && (
            <span
              className={cn(
                "ml-auto rounded-full bg-foreground/[0.07] px-[7px] py-px text-micro font-medium text-muted-foreground",
                hot && "bg-(--badge-red-surface) text-(--badge-red-text-strong)",
              )}
            >
              {count}
            </span>
          )}
        </>
      )}
    </NavLink>
  );
}

function Verb({ children }: { children: string }) {
  return (
    <div className="px-[18px] pb-1.5 pt-5 text-[11px] font-semibold uppercase tracking-[0.08em] text-soft-foreground">
      {children}
    </div>
  );
}

/* The Scope chooser (ratified IA §1): the active working context, and the
 * VARIANTS reachable within it. Variants are the parked, non-document-payload
 * kinds' instances — a Variant is "the context the user works in," not a rail
 * collection. Both the kinds and their instances arrive as DATA; the shell
 * never spells a kind name. Single-scope worlds show Root as the active
 * context; a real scope tree picker is future (no scope-listing seam yet —
 * logged in the deviations file). */
function ScopeChooser() {
  const [open, setOpen] = useState(false);
  const { data: variants } = useGate<RecordRow[]>(async () => {
    const kinds = await gate.kinds();
    const variantKinds = kinds.filter(
      (m) => m.nav === "parked" && m.family !== "document-payload",
    );
    const rows: RecordRow[] = [];
    for (const manifest of variantKinds) {
      const result = await gate.query({ record: "instance", kind: manifest.kind });
      rows.push(...result.records);
    }
    return rows;
  }, []);

  return (
    <div className="mx-2 mt-2">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className="flex w-full items-center gap-2 rounded-lg border bg-card px-2.5 py-2 text-left outline-none transition-colors duration-150 ease-(--ease) hover:bg-secondary focus-visible:ring-2 focus-visible:ring-(--primary-ring)"
        aria-expanded={open}
      >
        <span
          aria-hidden
          className="grid size-6 shrink-0 place-items-center rounded-md bg-(--badge-blue-surface) text-micro font-bold text-(--badge-blue-text-strong)"
        >
          R
        </span>
        <span className="min-w-0 flex-1">
          <span className="block text-micro uppercase tracking-[0.06em] text-soft-foreground">
            Working in
          </span>
          <span className="block truncate text-caption font-medium text-foreground">
            Root scope
          </span>
        </span>
        <ChevronDown
          strokeWidth={1.8}
          className={cn(
            "size-4 shrink-0 text-soft-foreground transition-transform duration-150 ease-(--ease)",
            open && "rotate-180",
          )}
        />
      </button>
      {open && (
        <div className="mt-1 rounded-lg border bg-card p-1">
          <div className="px-2 py-1 text-micro text-muted-foreground">
            {variants && variants.length > 0
              ? "Variants in this scope — a variant is a named deployment you work inside."
              : "No variants yet. A variant is a named deployment of the product."}
          </div>
          {(variants ?? []).map((row) => (
            <NavLink
              key={row.id}
              to={`/k/${row.kind}/${encodeURIComponent(row.subject)}`}
              onClick={() => setOpen(false)}
              className="flex items-center gap-2 rounded-md px-2 py-1.5 text-caption outline-none hover:bg-secondary focus-visible:bg-secondary"
            >
              <Box strokeWidth={1.8} className="size-3.5 shrink-0 text-soft-foreground" aria-hidden />
              <span className="min-w-0 flex-1 truncate">{row.subject}</span>
            </NavLink>
          ))}
        </div>
      )}
    </div>
  );
}

function Sidebar({ session, onLogout }: { session: Session; onLogout: () => void }) {
  const location = useLocation();
  const { data: kinds } = useGate<KindManifest[]>(() => gate.kinds(), []);
  const { data: instanceCounts } = useGate(async () => {
    const result = await gate.query({ record: "instance" });
    const counts = new Map<string, number>();
    for (const row of result.records) {
      if (row.kind) counts.set(row.kind, (counts.get(row.kind) ?? 0) + 1);
    }
    return counts;
  }, [location.pathname]);
  const { data: pendingCount, reload: reloadPendingCount } = useGate(
    async () => (await gate.pending()).length,
    [location.pathname],
  );
  useEffect(() => {
    const onDecided = () => reloadPendingCount();
    window.addEventListener("sp:decided", onDecided);
    return () => window.removeEventListener("sp:decided", onDecided);
  }, [reloadPendingCount]);
  const { data: runCount } = useGate(
    async () =>
      (await gate.query({ record: "manifest", role: "resolution" })).count,
    [location.pathname],
  );

  // Primary kinds only — parked kinds (variants, layers) live in the Scope
  // chooser, never the rail (ratified IA). Filter by the DECLARED nav field.
  const primaryKinds = (kinds ?? []).filter((m) => m.nav !== "parked");

  return (
    <nav className="sticky top-0 flex h-svh w-(--sidebar-w) shrink-0 flex-col border-r bg-card">
      <div className="flex items-center gap-2.5 px-4 pb-1 pt-4">
        <span aria-hidden className="grid size-7 place-items-center rounded-lg bg-primary text-[13px] leading-none text-primary-foreground shadow-(--shadow-xs)">
          ⧉
        </span>
        <span className="text-[15px] font-semibold tracking-[-0.01em]">Superposition</span>
      </div>
      <ScopeChooser />
      <div className="mt-2 flex-1 overflow-y-auto pb-2">
        <NavRow to="/" label="Home" icon={LayoutGrid} end />
        <Verb>Configure</Verb>
        {primaryKinds.map((manifest) => (
          <NavRow
            key={manifest.kind}
            to={`/k/${manifest.kind}`}
            label={kindLabel(manifest.kind, manifest.label)}
            count={instanceCounts?.get(manifest.kind) ?? 0}
            icon={kindIcon(manifest.icon)}
          />
        ))}
        <NavRow to="/library" label="Run definitions" icon={LibraryBig} />
        <Verb>Monitor</Verb>
        <NavRow to="/runs" label="Conversations" count={runCount} icon={Activity} />
        <NavRow to="/pending" label="Pending" count={pendingCount} hot icon={Hourglass} />
        <Verb>Playground</Verb>
        <NavRow to="/chat" label="Chat" icon={MessageSquare} />
        <NavRow to="/run" label="Run" icon={Play} />
        <Verb>Evaluate</Verb>
        <NavRow to="/experiments" label="Experiments" icon={Beaker} />
        <Verb>Ingest</Verb>
        <NavRow to="/intake" label="Intake" icon={Inbox} />
      </div>
      <div>
        <div className="border-t px-3 py-2">
          <ThemeToggle />
        </div>
        <IdentityChip session={session} onLogout={onLogout} />
      </div>
    </nav>
  );
}

/** The workspace shell — the default chrome for all workspace-level pages. */
export function WorkspaceShell() {
  const { session, logout } = useShell();
  return (
    <div className="min-h-svh bg-background">
      <div data-shot="frame" className="flex min-h-svh">
        <Sidebar session={session} onLogout={logout} />
        <main className="min-w-0 flex-1">
          <div className="mx-auto max-w-(--app-max-w) px-6 lg:px-8">
            <Outlet />
          </div>
        </main>
      </div>
    </div>
  );
}

/** The auth root — loads the session once, then hands it to whichever shell
 * the matched route mounts (workspace or instance). No chrome of its own. */
export default function RootAuth() {
  const [session, setSession] = useState<Session | null | "loading">("loading");
  const [wakeError, setWakeError] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      setSession(await gate.me());
    } catch (caught) {
      if (caught instanceof GateAuthError) setSession(null);
      else setWakeError(caught instanceof Error ? caught.message : String(caught));
    }
  }, []);

  useEffect(() => {
    setAuthLostListener(() => setSession(null));
    void load();
    return () => setAuthLostListener(null);
  }, [load]);

  const logout = useCallback(async () => {
    await gate.logout();
    setSession(null);
  }, []);

  if (session === "loading") {
    return (
      <main className="flex min-h-svh items-center justify-center text-caption text-muted-foreground">
        {wakeError ? `The gate did not answer: ${wakeError}` : "Waking the gate…"}
      </main>
    );
  }
  if (session === null) return <LoginScreen />;

  return <Outlet context={{ session, logout } satisfies ShellContext} />;
}
