---
name: genui-apps
description: "MCP Apps and generative-UI design patterns — the widget↔host primitives (model-context sync, follow-up messages, streaming-into-widgets, privacy split, display modes, capability detection), store distribution/submission mechanics, and the catalog-vs-codegen landscape. Use when designing, reviewing, or building anything that renders UI inside an agent host (MCP Apps doors, ChatGPT/Claude/Cursor widgets, sp door pack, A2UI catalogs, published-tool forms) — even if the user only says 'widget', 'door', 'panel in Claude', or 'app in ChatGPT'."
---

# Generative UI & MCP Apps — pattern reference

Why this exists: when designing UX for MCP Apps or generative UI, the failure mode is unknown unknowns — shipping a static JSON-dump panel because you didn't know the host offers state sync, streaming, or full-screen modes. This file is the checklist of what the medium can do, with sources. Primary grounding: Pietro Zullo's talk (Manufact/mcp-use, 2026-07), video https://www.youtube.com/watch?v=sAOBXCDiDOs, plus the official spec.


## How MCP Apps work (one paragraph)

The server predeclares UI resources under `ui://` at initialization; a tool references one via `_meta.ui.resourceUri`; when the model calls the tool, the host renders the resource in a **sandboxed iframe** below the streaming text and populates it with the tool arguments; widget↔host traffic is MCP JSON-RPC over postMessage, same consent path as any tool call. Spec (SEP-1865, Final since 2026-01-26): https://modelcontextprotocol.io/seps/1865-mcp-apps-interactive-user-interfaces-for-mcp · launch post: https://blog.modelcontextprotocol.io/posts/2026-01-26-mcp-apps/ · SDK: https://github.com/modelcontextprotocol/ext-apps

## The primitives checklist — ask "am I using enough of these?" per design

1. **Model-context sync (`setState` / `ui/update-model-context`)** — the model cannot see inside the iframe; when the user selects/edits in the widget, push the state change so the *next* message already knows ("user selected article 2"). Design rule: any widget with selection or edits MUST sync, or the conversation goes stale against the UI.
2. **Follow-up messages (`sendFollowUpMessage` / `ui/message`)** — a widget button injects a chat message ("Learn more about X"). Host behavior differs: **Claude stages it in the input box for the user to send; ChatGPT sends it immediately and streams.** Design for both: the message text must read as something the user would say.
3. **Streaming into the widget** — tool arguments stream token-by-token; the widget can render incrementally (Excalidraw's canvas drawing itself from streaming Mermaid; Manufact's Remotion MCP app rendering video live). Design rule: for anything generative/progressive, render the partial state — don't spinner until done.
4. **Widget-initiated tool calls (`tools/call`)** — buttons in the widget can call other tools on the same server to fetch more data or act. This is how sp doors write: click → `tools/call` → gated verb, with host consent.
5. **The privacy split** — a tool returns multiple outputs: rich/private data routed to the widget, a redacted text summary to the model ("the user is seeing their account details in the widget above"). Load-bearing for sp: full record evidence renders panel-side; provider logs see only the redaction.
6. **Display modes** — inline (default), **full-screen with the chat input overlaid** (think video editor you converse with), picture-in-picture. Choose per door: ApproveGate inline; CompareGrid full-screen.
7. **Host-capability detection + graceful degradation** — client metadata says whether the host renders apps. If not, you MUST return the information as text instead — the widget-only payload silently disappears on non-Apps hosts. Every sp door needs a text fallback path.
8. **Smaller affordances** — open external links from the widget; **theme sync** (listen to host/OS theme so the widget matches); both easy to forget, both expected.

## Distribution & discovery (why it's product strategy, not packaging)

- **Stores are open self-serve** (2026): ChatGPT Apps (chatgpt.com/apps), Claude Connectors Directory (self-serve for Team/Enterprise), Cursor Directory. One-click install via URL replaces pasted JSON config. Servers WITHOUT UI are also eligible.
- **Submission pipeline**: link remote server → automated tool-annotation scan (names, descriptions, argument schemas checked) → auth declaration check → provide test prompts/cases → partly-manual review → publish. Budget for it like an app-store review. Manufact Cloud pre-vets and generates submission artifacts (screenshots, test cases).
- **Dynamic discovery**: Claude (only, today; ChatGPT expected) searches the public MCP registry when a user intent has no matching installed tool — being listed means being *findable by intent*, not just by name. Tool descriptions are your SEO.
- **Host support** (mid-2026): Claude (Desktop/Cowork/web), ChatGPT + Codex, Cursor (agent + side chat), VS Code, Goose, Postman; LibreChat not yet.

## Authoring stack quick-reference

- **mcp-use** (the door toolchain used here): React widgets in `resources/`, Vite-compiled self-contained bundles, `useWidget()` abstracts MCP Apps + ChatGPT Apps SDK, `npx create-mcp-app`, Inspector with dual-protocol widget debugging. Docs: https://docs.mcp-use.com
- **Official**: `@modelcontextprotocol/ext-apps` (Apache-2.0). ChatGPT-specific extensions (`window.openai`: checkout, file upload, host modals): https://developers.openai.com/apps-sdk — incl. their **design guidelines** for in-chat apps: https://developers.openai.com/apps-sdk/concepts/design-guidelines
- **Catalog-model generative UI** (the other camp — declarative JSON over a client-owned trusted catalog, no iframes): Google A2UI https://a2ui.org (sp's catalog wire-format bet); Vercel json-render; Thesys OpenUI Lang (streaming DSL, anti-JSON argument).
- **Figma's PropsKit** (fixed control palette making generated tools feel native — the strongest validation of the catalog bet): https://help.figma.com/hc/en-us/articles/41306719221143 · playground: https://propskit.figma.site

## Design review checklist for any sp door / genui surface

- Does every selection/edit in the widget sync model context (primitive 1)? 
- Do widget writes go through `tools/call` into **gated verbs** with identity stamps — never a direct API call from the iframe?
- Is the privacy split used — full records widget-side, redacted summary model-side?
- Is there a text fallback for non-Apps hosts?
- Is the display mode chosen deliberately (inline vs full-screen vs PiP)?
- Does long/generative content stream into the widget rather than block?
- Theme sync wired? External links use the host primitive?
- Are tool names/descriptions written for dynamic discovery (intent-matching), not just for the installed case?
