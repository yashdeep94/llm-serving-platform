import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";

// The SPA is served as static files by the FastAPI gateway in production, so
// there is one origin and no CORS anywhere. In development Vite serves the UI
// and proxies the API paths to the gateway, which keeps that single-origin
// assumption true locally too -- if we developed cross-origin we would not
// discover same-origin bugs until deploy day.
export default defineConfig({
  plugins: [react(), tailwindcss()],
  server: {
    port: 5173,
    proxy: {
      "/v1": { target: "http://localhost:8000", changeOrigin: true },
      "/debug": { target: "http://localhost:8000", changeOrigin: true },
      "/health": { target: "http://localhost:8000", changeOrigin: true },
    },
  },
  build: {
    // Vite content-hashes these filenames, which is what lets the gateway
    // serve them with `immutable` and a one-year max-age. Every peer who opens
    // the app during the vote downloads the bundle once.
    assetsDir: "assets",
    sourcemap: false,
  },
});
