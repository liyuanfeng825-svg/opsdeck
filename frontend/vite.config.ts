import { defineConfig, loadEnv } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, ".", "OPSDECK_");
  const backendTarget =
    env.OPSDECK_BACKEND_URL || "http://127.0.0.1:8000";

  return {
    plugins: [react()],
    server: {
      port: 5173,
      proxy: {
        "/api": backendTarget,
        "/ws": {
          target: backendTarget.replace(/^http/, "ws"),
          ws: true,
        },
      },
    },
  };
});
