import crypto from "node:crypto";
import http, { type IncomingMessage, type ServerResponse } from "node:http";
import type { AntigravityApiClient } from "./antigravity-api.js";
import { encodePairingCode, type StateStore } from "./store.ts";
import type {
  AgentModelTier,
  BridgeInfo,
  ExtensionHeartbeat,
  HandoffGranularity,
  InboxItem,
} from "./types.js";
import type { WindowManager } from "./window-manager.js";

export const BRIDGE_HOST = "127.0.0.1";
export const BRIDGE_PORT_START = 17632;
export const BRIDGE_PORT_END = 17642;
const MAX_BODY_BYTES = 2 * 1024 * 1024;
const HEARTBEAT_TTL_MS = 45_000;

export interface AuthValidationResult {
  ok: boolean;
  statusCode?: number;
  error?: string;
}

export function isAllowedOrigin(origin: string | undefined): boolean {
  if (!origin) return true;
  return /^chrome-extension:\/\/[a-z]{32}$/i.test(origin) || origin.startsWith("chrome-extension://");
}

export function timingSafeTokenEqual(provided: string, expected: string): boolean {
  const a = Buffer.from(provided, "utf8");
  const b = Buffer.from(expected, "utf8");
  if (a.length !== b.length) return false;
  return crypto.timingSafeEqual(a, b);
}

export function validateBridgeRequest(
  headers: http.IncomingHttpHeaders,
  expectedToken: string,
): AuthValidationResult {
  const origin = typeof headers.origin === "string" ? headers.origin : undefined;
  if (!isAllowedOrigin(origin)) {
    return { ok: false, statusCode: 403, error: "Forbidden origin" };
  }

  const auth = typeof headers.authorization === "string" ? headers.authorization : "";
  if (!auth.startsWith("Bearer ")) {
    return { ok: false, statusCode: 401, error: "Missing Bearer token" };
  }
  const token = auth.slice("Bearer ".length).trim();
  if (!token || !timingSafeTokenEqual(token, expectedToken)) {
    return { ok: false, statusCode: 401, error: "Invalid Bearer token" };
  }
  return { ok: true };
}

function sendJson(res: ServerResponse, status: number, payload: unknown, origin?: string): void {
  const headers: Record<string, string> = {
    "Content-Type": "application/json; charset=utf-8",
    "Cache-Control": "no-store",
  };
  if (origin && isAllowedOrigin(origin)) {
    headers["Access-Control-Allow-Origin"] = origin;
    headers["Vary"] = "Origin";
  }
  res.writeHead(status, headers);
  res.end(JSON.stringify(payload));
}

async function readJsonBody(req: IncomingMessage): Promise<Record<string, unknown>> {
  const chunks: Buffer[] = [];
  let total = 0;
  for await (const chunk of req) {
    const buf = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
    total += buf.length;
    if (total > MAX_BODY_BYTES) {
      throw new Error("BODY_TOO_LARGE");
    }
    chunks.push(buf);
  }
  const raw = Buffer.concat(chunks).toString("utf8").trim();
  if (!raw) return {};
  return JSON.parse(raw) as Record<string, unknown>;
}

export class BridgeHttpServer {
  private readonly store: StateStore;
  private readonly apiClient: AntigravityApiClient;
  private readonly windowManager: WindowManager;
  private readonly version: string;
  private server: http.Server | null = null;
  private port = BRIDGE_PORT_START;
  private sseClients = new Set<ServerResponse>();
  private pingTimer: NodeJS.Timeout | null = null;
  private lastHeartbeatAt: number | null = null;
  private activeTabTitle = "";
  private activeTabUrl = "";
  private extensionVersion = "";

  constructor(
    store: StateStore,
    apiClient: AntigravityApiClient,
    windowManager: WindowManager,
    version: string,
  ) {
    this.store = store;
    this.apiClient = apiClient;
    this.windowManager = windowManager;
    this.version = version;
  }

  getBridgeInfo(): BridgeInfo {
    const token = this.store.getToken();
    return {
      host: BRIDGE_HOST,
      port: this.port,
      token,
      pairingCode: encodePairingCode(BRIDGE_HOST, this.port, token),
    };
  }

  getHeartbeat(): ExtensionHeartbeat {
    const connected =
      this.sseClients.size > 0 ||
      (this.lastHeartbeatAt !== null && Date.now() - this.lastHeartbeatAt < HEARTBEAT_TTL_MS);
    return {
      connected,
      lastSeenAt: this.lastHeartbeatAt ? new Date(this.lastHeartbeatAt).toISOString() : null,
      activeTabTitle: this.activeTabTitle,
      activeTabUrl: this.activeTabUrl,
      extensionVersion: this.extensionVersion,
    };
  }

  broadcastInboxItem(item: InboxItem): void {
    const data = `event: inbox\ndata: ${JSON.stringify(item)}\n\n`;
    for (const res of this.sseClients) {
      try {
        res.write(data);
      } catch {
        this.sseClients.delete(res);
      }
    }
  }

  private recordHeartbeatFromHeaders(headers: http.IncomingHttpHeaders, body?: Record<string, unknown>): void {
    this.lastHeartbeatAt = Date.now();
    const title =
      (typeof body?.title === "string" ? body.title : undefined) ||
      (typeof headers["x-gemini-title"] === "string" ? decodeURIComponent(headers["x-gemini-title"]) : "");
    const url =
      (typeof body?.url === "string" ? body.url : undefined) ||
      (typeof headers["x-gemini-url"] === "string" ? decodeURIComponent(headers["x-gemini-url"]) : "");
    const extVer =
      (typeof body?.extensionVersion === "string" ? body.extensionVersion : undefined) ||
      (typeof headers["x-ext-version"] === "string" ? headers["x-ext-version"] : "");

    if (title) {
      this.activeTabTitle = title.slice(0, 200);
      this.windowManager.setExtensionHintTitle(this.activeTabTitle);
    }
    if (url) {
      this.activeTabUrl = url.slice(0, 300);
    }
    if (extVer) {
      this.extensionVersion = extVer.slice(0, 32);
    }
  }

  private async handleRequest(req: IncomingMessage, res: ServerResponse): Promise<void> {
    const origin = typeof req.headers.origin === "string" ? req.headers.origin : undefined;
    const method = (req.method || "GET").toUpperCase();
    const urlObj = new URL(req.url || "/", `http://${BRIDGE_HOST}:${this.port}`);
    const pathname = urlObj.pathname;

    if (method === "OPTIONS") {
      if (!isAllowedOrigin(origin)) {
        sendJson(res, 403, { error: "Forbidden origin" });
        return;
      }
      res.writeHead(204, {
        "Access-Control-Allow-Origin": origin || "*",
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Allow-Headers":
          "Authorization, Content-Type, X-Gemini-Title, X-Gemini-Url, X-Ext-Version",
        "Access-Control-Max-Age": "600",
        Vary: "Origin",
      });
      res.end();
      return;
    }

    if (!pathname.startsWith("/api/")) {
      sendJson(res, 404, { error: "Not found" }, origin);
      return;
    }

    const authResult = validateBridgeRequest(req.headers, this.store.getToken());
    if (!authResult.ok) {
      sendJson(res, authResult.statusCode || 401, { error: authResult.error }, origin);
      return;
    }

    if (method === "GET" && pathname === "/api/health") {
      this.recordHeartbeatFromHeaders(req.headers);
      sendJson(
        res,
        200,
        {
          ok: true,
          version: this.version,
          port: this.port,
          mode: this.apiClient.getMode(),
          pendingInboxCount: this.store.getPendingInbox().length,
          timestamp: new Date().toISOString(),
        },
        origin,
      );
      return;
    }

    if (method === "POST" && pathname === "/api/heartbeat") {
      let body: Record<string, unknown> = {};
      try {
        body = await readJsonBody(req);
      } catch (err) {
        const msg = err instanceof Error && err.message === "BODY_TOO_LARGE" ? "Payload too large" : "Invalid JSON";
        sendJson(res, msg === "Payload too large" ? 413 : 400, { error: msg }, origin);
        return;
      }
      this.recordHeartbeatFromHeaders(req.headers, body);
      sendJson(
        res,
        200,
        {
          ok: true,
          mode: this.apiClient.getMode(),
          pendingInbox: this.store.getPendingInbox(),
        },
        origin,
      );
      return;
    }

    if (method === "GET" && pathname === "/api/projects") {
      this.recordHeartbeatFromHeaders(req.headers);
      const projects = await this.apiClient.listProjects();
      const settings = this.store.getSettings();
      sendJson(
        res,
        200,
        {
          ok: true,
          mode: this.apiClient.getMode(),
          defaultModel: settings.defaultModel,
          projects,
        },
        origin,
      );
      return;
    }

    if (method === "POST" && pathname === "/api/handoff/to-agent") {
      let body: Record<string, unknown>;
      try {
        body = await readJsonBody(req);
      } catch (err) {
        const msg = err instanceof Error && err.message === "BODY_TOO_LARGE" ? "Payload too large" : "Invalid JSON";
        sendJson(res, msg === "Payload too large" ? 413 : 400, { error: msg }, origin);
        return;
      }
      this.recordHeartbeatFromHeaders(req.headers);
      const content = typeof body.content === "string" ? body.content.trim() : "";
      if (!content) {
        sendJson(res, 400, { error: "content is required" }, origin);
        return;
      }
      const title = typeof body.title === "string" ? body.title.trim() : "来自网页版 Gemini 的讨论";
      const sourceUrl = typeof body.sourceUrl === "string" ? body.sourceUrl.trim() : "";
      const granularity = (
        ["conversation", "message", "selection", "draft"].includes(String(body.granularity))
          ? String(body.granularity)
          : "conversation"
      ) as HandoffGranularity;
      const projectId = typeof body.projectId === "string" ? body.projectId.trim() : "";
      const model = (
        ["flash", "pro", "flash_lite"].includes(String(body.model))
          ? String(body.model)
          : this.store.getSettings().defaultModel
      ) as AgentModelTier;
      const focusAntigravity = Boolean(body.focusAntigravity);

      const record = await this.apiClient.dispatchHandoff({
        title,
        content,
        sourceUrl,
        granularity,
        projectId,
        model,
      });

      if (focusAntigravity) {
        await this.windowManager.focusAntigravity().catch(() => {});
      }

      sendJson(
        res,
        200,
        {
          ok: true,
          record,
          mode: record.mode,
          message:
            record.status === "dispatched"
              ? `已创建 Antigravity Agent 会话${record.conversationId ? ` (${record.conversationId.slice(0, 8)})` : ""}`
              : record.copiedToClipboard
                ? "已加入 Antigravity 待派发队列并复制到剪贴板，可在对话输入 /gemini-handoff 或直接粘贴执行"
                : "已加入 Antigravity 待派发队列，可在对话输入 /gemini-handoff 拉取执行",
        },
        origin,
      );
      return;
    }

    if (method === "GET" && pathname === "/api/inbox/pending") {
      this.recordHeartbeatFromHeaders(req.headers);
      sendJson(res, 200, { ok: true, items: this.store.getPendingInbox() }, origin);
      return;
    }

    if (method === "GET" && pathname === "/api/inbox/stream") {
      this.recordHeartbeatFromHeaders(req.headers);
      const sseHeaders: Record<string, string> = {
        "Content-Type": "text/event-stream; charset=utf-8",
        "Cache-Control": "no-cache, no-transform",
        Connection: "keep-alive",
      };
      if (origin && isAllowedOrigin(origin)) {
        sseHeaders["Access-Control-Allow-Origin"] = origin;
        sseHeaders["Vary"] = "Origin";
      }
      res.writeHead(200, sseHeaders);
      res.write(`event: ready\ndata: ${JSON.stringify({ ok: true, version: this.version })}\n\n`);
      for (const item of this.store.getPendingInbox()) {
        res.write(`event: inbox\ndata: ${JSON.stringify(item)}\n\n`);
      }
      this.sseClients.add(res);
      req.on("close", () => {
        this.sseClients.delete(res);
      });
      return;
    }

    const ackMatch = pathname.match(/^\/api\/inbox\/([^/]+)\/ack$/);
    if (method === "POST" && ackMatch) {
      this.recordHeartbeatFromHeaders(req.headers);
      const id = decodeURIComponent(ackMatch[1]);
      const ok = this.store.ackInbox(id);
      sendJson(res, ok ? 200 : 404, { ok, id }, origin);
      return;
    }

    if (method === "POST" && pathname === "/api/window/focus-antigravity") {
      this.recordHeartbeatFromHeaders(req.headers);
      const result = await this.windowManager.focusAntigravity();
      sendJson(res, result.ok ? 200 : 404, result, origin);
      return;
    }

    sendJson(res, 404, { error: "Endpoint not found" }, origin);
  }

  async start(preferredPort = BRIDGE_PORT_START, maxPort = BRIDGE_PORT_END): Promise<BridgeInfo> {
    if (this.server) return this.getBridgeInfo();

    let lastErr: unknown = null;
    for (let candidate = preferredPort; candidate <= maxPort; candidate++) {
      try {
        const srv = http.createServer((req, res) => {
          this.handleRequest(req, res).catch((err) => {
            if (!res.headersSent) {
              sendJson(res, 500, { error: String(err) });
            } else {
              res.end();
            }
          });
        });

        await new Promise<void>((resolve, reject) => {
          srv.once("error", reject);
          srv.listen(candidate, BRIDGE_HOST, () => {
            srv.removeListener("error", reject);
            resolve();
          });
        });

        const addr = srv.address();
        this.port = typeof addr === "object" && addr ? addr.port : candidate;
        this.server = srv;
        this.store.writeBridgeMeta(BRIDGE_HOST, this.port);
        this.pingTimer = setInterval(() => {
          for (const client of this.sseClients) {
            try {
              client.write(`event: ping\ndata: ${Date.now()}\n\n`);
            } catch {
              this.sseClients.delete(client);
            }
          }
        }, 25_000);
        this.pingTimer.unref();
        return this.getBridgeInfo();
      } catch (err) {
        lastErr = err;
      }
    }
    throw new Error(`Unable to bind loopback bridge on ${BRIDGE_HOST}:${preferredPort}-${maxPort}: ${String(lastErr)}`);
  }

  async stop(): Promise<void> {
    if (this.pingTimer) {
      clearInterval(this.pingTimer);
      this.pingTimer = null;
    }
    for (const client of this.sseClients) {
      try {
        client.end();
      } catch {
        // ignore
      }
    }
    this.sseClients.clear();
    if (this.server) {
      const srv = this.server;
      this.server = null;
      await new Promise<void>((resolve) => srv.close(() => resolve()));
    }
  }
}
