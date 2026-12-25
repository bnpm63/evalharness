import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// In development the dashboard runs on Vite's server (port 5173) and the API on 8000.
// The proxy forwards /api/* to the API, so the browser sees ONE origin and the code can
// always fetch "/api/...", in dev and in production (where FastAPI serves the built files).
// VITE_API_TARGET lets the dev server run inside a container and reach the host's API.
export default defineConfig({
  plugins: [react()],
  server: {
    host: true,
    port: 5173,
    proxy: { "/api": process.env.VITE_API_TARGET ?? "http://localhost:8000" },
  },
});
