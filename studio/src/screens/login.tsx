/*
 * Login — shown when no session answers. The auth archetype: one centered
 * card ≤480px (the role-lab composition rules — principles only).
 * A one-time link minted by `gate login` is the only way in; pasting the
 * link or its token performs a full-page navigation through the gate so the
 * HttpOnly cookie is set by the server response, never touched by JS.
 */

import { useState } from "react";

import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";

function extractToken(pasted: string): string | null {
  const trimmed = pasted.trim();
  if (!trimmed) return null;
  try {
    const url = new URL(trimmed);
    return url.searchParams.get("token");
  } catch {
    return trimmed; // a bare token
  }
}

export function LoginScreen() {
  const [pasted, setPasted] = useState("");
  const token = extractToken(pasted);

  function signIn() {
    if (!token) return;
    const next = encodeURIComponent(window.location.pathname || "/");
    window.location.href = `/gate/session/login?token=${encodeURIComponent(token)}&next=${next}`;
  }

  return (
    <main className="flex min-h-svh items-center justify-center bg-background p-6">
      <Card className="w-full max-w-[440px]">
        <h1 className="text-title">Sign in to Studio</h1>
        <p className="mt-1 text-caption text-muted-foreground text-pretty">
          Studio acts as YOU — every decision you apply is identity-stamped through
          the gate. Sessions start from a one-time link; your actor key never
          enters the browser.
        </p>
        <div className="mt-4 rounded-(--radius-control) bg-secondary p-3 font-mono text-caption leading-relaxed">
          uv run python -m sp.gate login \
          <br />
          {"  "}--data-dir &lt;world&gt; --actor &lt;you&gt; \
          <br />
          {"  "}--base-url {window.location.origin}/gate
        </div>
        <p className="mt-3 text-caption text-muted-foreground">
          Open the printed link, or paste it (or just its token) here:
        </p>
        <form
          className="mt-2 flex gap-2"
          onSubmit={(event) => {
            event.preventDefault();
            signIn();
          }}
        >
          <Input
            value={pasted}
            onChange={(event) => setPasted(event.target.value)}
            placeholder="http://…/session/login?token=…"
            autoFocus
          />
          <Button type="submit" disabled={!token}>
            Sign in
          </Button>
        </form>
        <p className="mt-3 text-micro text-muted-foreground">
          Links are single-use and expire after 15 minutes. The session slides for
          ~30 days on this machine.
        </p>
      </Card>
    </main>
  );
}
