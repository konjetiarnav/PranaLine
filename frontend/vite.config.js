import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

const IGNORED_PROXY_CODES = new Set(["ECONNABORTED", "ECONNRESET", "EPIPE"]);

function isBenignSocketError(err) {
  return Boolean(err && IGNORED_PROXY_CODES.has(err.code));
}

function attachBenignErrorFilter(emitter) {
  if (!emitter || emitter.__pranalineFiltered) return;
  emitter.__pranalineFiltered = true;
  const origEmit = emitter.emit.bind(emitter);
  emitter.emit = (event, ...args) => {
    if (event === "error" && isBenignSocketError(args[0])) {
      return true;
    }
    return origEmit(event, ...args);
  };
}

export default defineConfig({
  plugins: [react()],
  server: {
    host: "127.0.0.1",
    port: 5173,
    proxy: {
      "/api": {
        target: "http://127.0.0.1:8000",
        changeOrigin: true,
        configure: (proxy) => {
          attachBenignErrorFilter(proxy);
        },
      },
      "/ws": {
        target: "ws://127.0.0.1:8000",
        ws: true,
        changeOrigin: true,
        configure: (proxy) => {
          attachBenignErrorFilter(proxy);
          proxy.on("proxyReqWs", (_proxyReq, _req, socket) => {
            attachBenignErrorFilter(socket);
          });
        },
      },
    },
  },
});
