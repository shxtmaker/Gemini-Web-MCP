import path from "node:path";
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { AntigravityApiClient } from "./antigravity-api.js";
import { BridgeHttpServer } from "./bridge-http.js";
import { registerGeminiChatMcp, resolveUiHtmlPath } from "./mcp-tools.js";
import { StateStore } from "./store.js";
import { WindowManager } from "./window-manager.js";

const APP_VERSION = "0.1.1";
const CURRENT_DIR = typeof __dirname !== "undefined" ? __dirname : process.cwd();

function parseDataDir(): string {
  const arg = process.argv.find((a) => a.startsWith("--data-dir="));
  if (arg) {
    const val = arg.slice("--data-dir=".length).trim();
    if (val) return val;
  }
  if (process.env.PLUGIN_DATA?.trim()) {
    return process.env.PLUGIN_DATA.trim();
  }
  return path.join(CURRENT_DIR, "data");
}

async function main(): Promise<void> {
  const dataDir = parseDataDir();
  const store = new StateStore(dataDir);
  const windowManager = new WindowManager(store);
  const apiClient = new AntigravityApiClient(store);
  const bridge = new BridgeHttpServer(store, apiClient, windowManager, APP_VERSION);

  await bridge.start();

  const server = new McpServer({
    name: "antigravity-gemini-chat",
    version: APP_VERSION,
  });

  registerGeminiChatMcp(server, {
    version: APP_VERSION,
    uiHtmlPath: resolveUiHtmlPath(CURRENT_DIR),
    store,
    bridge,
    apiClient,
    windowManager,
  });

  let shuttingDown = false;
  const shutdown = async () => {
    if (shuttingDown) return;
    shuttingDown = true;
    windowManager.dispose();
    await bridge.stop().catch(() => {});
    await server.close().catch(() => {});
    process.exit(0);
  };

  process.on("SIGINT", () => void shutdown());
  process.on("SIGTERM", () => void shutdown());
  process.stdin.on("end", () => void shutdown());

  const transport = new StdioServerTransport();
  await server.connect(transport);
}

main().catch((err) => {
  process.stderr.write(`[antigravity-gemini-chat] Fatal startup error: ${String(err)}\n`);
  process.exit(1);
});
