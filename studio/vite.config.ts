import path from "node:path";
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// Dev posture: the studio dev server proxies /gate/* to the local gate so the
// HttpOnly session cookie stays first-party (SameSite=Lax rides a proxy fine;
// a cross-origin fetch would drop it). The gate origin comes from SP_GATE_URL.
export default defineConfig({
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: { "@": path.resolve(import.meta.dirname, "./src") },
  },
  server: {
    proxy: {
      "/gate": {
        target: process.env.SP_GATE_URL ?? "http://127.0.0.1:8787",
        changeOrigin: true,
        rewrite: (requestPath) => requestPath.replace(/^\/gate/, ""),
      },
      // The dev creation Host (Slice D) is served as-is by the dev server —
      // same origin as /gate, but WITHOUT the prefix rewrite (the gate rule
      // strips its /gate; /host paths pass straight through).
      "/host": {
        target: process.env.SP_GATE_URL ?? "http://127.0.0.1:8787",
        changeOrigin: true,
      },
    },
  },
});
