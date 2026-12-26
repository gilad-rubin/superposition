/*
 * Playground ▸ Chat — the page IS the ChatWidget at L (U11: the
 * header with the target select, the centered bubbles card, the operator
 * events pane). The conversations LIST is a bridge-metrics
 * surface and arrives with its records.
 */

import { ScreenHeader } from "@/components/screen-header";
import { ChatWidget } from "@/kit/chat";

export function ChatScreen() {
  return (
    <div className="screen flex flex-col gap-4 pb-(--screen-pad-bottom)">
      <ScreenHeader crumb="Playground ▸ Chat" title="Chat" />
      <ChatWidget size="L" />
      <p className="mx-auto w-full max-w-[680px] text-micro text-pretty text-muted-foreground">
        Chatting runs the registered agent through the gate as you — every
        exchange lands in Runs &amp; Traces as a recorded, drillable run.
      </p>
    </div>
  );
}
