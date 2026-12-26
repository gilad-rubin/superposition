/*
 * The creation Host's SSE line reader (Slice D). POST streams cannot use
 * EventSource, so we parse the fetch body ourselves: split on the `\n\n`
 * event boundary, read each `data: {json}` line, and surface it as a typed
 * CreationMessage. Lifecycle lines carry a `t`; the final identity line
 * ({"kb": …}) does not — it is normalized to a `t: "identity"` message so
 * consumers see one union. No network call lives here (that is gate.ts).
 */

import type { CreatedInstanceIdentity, CreationMessage } from "@/lib/records";

function toMessage(raw: unknown): CreationMessage | null {
  if (raw === null || typeof raw !== "object") return null;
  const record = raw as Record<string, unknown>;
  if (typeof record.t === "string") return record as CreationMessage;
  // The final line has no `t` — it carries the born instance's identity
  // (or null when birth itself was refused).
  if ("kb" in record) {
    const identity = record.kb;
    return {
      t: "identity",
      instance: (identity ?? null) as CreatedInstanceIdentity | null,
    };
  }
  return null;
}

/** Yield each parsed message from the Host run stream, in order. */
export async function* readCreationStream(
  response: Response,
): AsyncGenerator<CreationMessage> {
  const body = response.body;
  if (body === null) return;
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  const drain = function* (final: boolean): Generator<CreationMessage> {
    // SSE events are separated by a blank line; a trailing partial event is
    // kept in the buffer until its terminator arrives (or the stream ends).
    let boundary = buffer.indexOf("\n\n");
    while (boundary !== -1) {
      const event = buffer.slice(0, boundary);
      buffer = buffer.slice(boundary + 2);
      const message = parseEvent(event);
      if (message) yield message;
      boundary = buffer.indexOf("\n\n");
    }
    if (final && buffer.trim().length > 0) {
      const message = parseEvent(buffer);
      if (message) yield message;
      buffer = "";
    }
  };

  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    yield* drain(false);
  }
  buffer += decoder.decode();
  yield* drain(true);
}

function parseEvent(event: string): CreationMessage | null {
  // One event may hold several `data:` lines; the server emits one per event.
  for (const line of event.split("\n")) {
    const trimmed = line.startsWith("data:") ? line.slice(5).trim() : "";
    if (!trimmed) continue;
    try {
      const message = toMessage(JSON.parse(trimmed));
      if (message) return message;
    } catch {
      /* a partial or non-JSON data line — ignore, honestly */
    }
  }
  return null;
}
