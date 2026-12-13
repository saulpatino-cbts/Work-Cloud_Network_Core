"use client";

import { useEffect, useRef } from "react";

import { drawioEditorUrl, receiveDrawioMessage } from "@/lib/drawio-embed";

/**
 * Embedded draw.io editor, served from this appliance's own web tier.
 *
 * With proto=json the editor shows its spinner and waits for the host page to
 * answer its "init" postMessage with a "load" action carrying diagram XML.
 * Without that reply it spins forever.
 *
 * The editor's Save button (and Ctrl+S) posts a "save" event carrying the
 * current XML; when `onSave` is provided we forward the XML to it and answer
 * with a "status" action so the editor clears its modified indicator.
 *
 * The bundle behind `drawioEditorUrl()` is a pinned, pruned copy of draw.io
 * built into the image — no customer topology, and no request of any kind,
 * leaves the appliance. See `lib/drawio-embed.ts` for the evidence.
 */
export function DrawioEmbed({
  initialXml = "",
  onSave,
}: {
  initialXml?: string;
  onSave?: (xml: string) => void;
}) {
  const frameRef = useRef<HTMLIFrameElement>(null);
  // Keep the latest onSave without re-running the handshake effect. Written
  // in an effect, never during render (react-hooks/refs).
  const onSaveRef = useRef(onSave);
  useEffect(() => {
    onSaveRef.current = onSave;
  }, [onSave]);

  useEffect(() => {
    function onMessage(event: MessageEvent) {
      const action = receiveDrawioMessage({
        origin: event.origin,
        // The editor is same-origin now, so this is the page's own origin. It
        // is read here rather than captured at module scope because the module
        // is also evaluated during server rendering, where there is no window.
        expectedOrigin: window.location.origin,
        fromEditorFrame: event.source === frameRef.current?.contentWindow,
        data: event.data,
        initialXml,
      });

      if (action.kind === "ignore") return;
      if (action.kind === "saved") onSaveRef.current?.(action.xml);
      frameRef.current?.contentWindow?.postMessage(action.reply, window.location.origin);
    }

    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
  }, [initialXml]);

  return (
    <iframe
      ref={frameRef}
      title="draw.io editor"
      src={drawioEditorUrl()}
      className="h-[560px] w-full"
    />
  );
}
