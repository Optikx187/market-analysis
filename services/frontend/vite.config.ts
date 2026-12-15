import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import path from "path";

const dataIngestionUrl = process.env.VITE_DATA_INGESTION_URL ?? "http://localhost:8000";
const quantEngineUrl = process.env.VITE_QUANT_ENGINE_URL ?? "http://localhost:8001";
const portfolioEngineUrl = process.env.VITE_PORTFOLIO_ENGINE_URL ?? "http://localhost:8002";
const notificationGatewayUrl = process.env.VITE_NOTIFICATION_GATEWAY_URL ?? "http://localhost:8003";
const edgeToken = (process.env.EDGE_INTERNAL_TOKEN ?? "")
  .split(",")
  .map((token) => token.trim())
  .find(Boolean) ?? "";
const edgeHeaders = {
  "X-Service-Identity": "edge",
  "X-Internal-Service-Token": edgeToken,
};
const internalProxy = (target: string) => ({ target, headers: edgeHeaders });

export default defineConfig({
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "./src"),
    },
  },
  server: {
    host: "0.0.0.0",
    port: 5173,
    proxy: {
      "/api/assets": internalProxy(dataIngestionUrl),
      "/api/candles": internalProxy(dataIngestionUrl),
      "/api/data": internalProxy(dataIngestionUrl),
      "/api/symbols": internalProxy(dataIngestionUrl),
      "/api/quotes": internalProxy(dataIngestionUrl),
      "/api/status": internalProxy(dataIngestionUrl),
      "/api/price-alerts": internalProxy(dataIngestionUrl),
      "/api/earnings": internalProxy(dataIngestionUrl),
      "/api/analyze": internalProxy(quantEngineUrl),
      "/api/analysis": internalProxy(quantEngineUrl),
      "/api/recommendations": internalProxy(quantEngineUrl),
      "/api/risk-profile": internalProxy(quantEngineUrl),
      "/api/regime": internalProxy(quantEngineUrl),
      "/api/scan-all": internalProxy(quantEngineUrl),
      "/api/scanner": internalProxy(quantEngineUrl),
      "/api/opportunities": internalProxy(quantEngineUrl),
      "/api/backtest": internalProxy(quantEngineUrl),
      "/api/attribution": internalProxy(portfolioEngineUrl),
      "/api/portfolio": internalProxy(portfolioEngineUrl),
      "/api/paper-orders": internalProxy(portfolioEngineUrl),
      "/api/live-orders": internalProxy(portfolioEngineUrl),
      "/api/live-trading": internalProxy(portfolioEngineUrl),
      "/api/dashboard-summary": internalProxy(portfolioEngineUrl),
      "/api/action-items": internalProxy(portfolioEngineUrl),
      "/api/dashboard-preferences": internalProxy(portfolioEngineUrl),
      "/api/auth": internalProxy(portfolioEngineUrl),
      "/api/organizations": internalProxy(portfolioEngineUrl),
      "/api/trades": internalProxy(portfolioEngineUrl),
      "/api/alerts": internalProxy(portfolioEngineUrl),
      "/api/process-signal": internalProxy(portfolioEngineUrl),
      "/api/settings": internalProxy(portfolioEngineUrl),
      "/api/notify": internalProxy(notificationGatewayUrl),
    },
  },
});
