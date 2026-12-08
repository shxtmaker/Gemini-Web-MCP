import fs from "node:fs";
import path from "node:path";
import type { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import {
  registerAppTool,
  RESOURCE_MIME_TYPE,
} from "@modelcontextprotocol/ext-apps/server";
import { z } from "zod";
import {
  copyTextToWindowsClipboard,
  formatAgentPrompt,
  type AntigravityApiClient,
} from "./antigravity-api.js";
import type { BridgeHttpServer } from "./bridge-http.js";
import type { StateStore } from "./store.js";
import type { AgentModelTier, DashboardState, SplitRatio } from "./types.js";
import type { WindowManager } from "./window-manager.js";

export const APP_URI = "ui://gemini-chat/app.html";

export interface McpToolDependencies {
  version: string;
  uiHtmlPath: string;
  store: StateStore;
  bridge: BridgeHttpServer;
  apiClient: AntigravityApiClient;
  windowManager: WindowManager;
}

export async function buildDashboardState(deps: McpToolDependencies): Promise<DashboardState> {
  const [windows, projects] = await Promise.all([
    deps.windowManager.getStatusSnapshot(),
    deps.apiClient.listProjects(),
  ]);
  return {
    version: deps.version,
    bridge: deps.bridge.getBridgeInfo(),
    conversationMode: deps.apiClient.getMode(),
    extension: deps.bridge.getHeartbeat(),
    windows,
    projects,
    settings: deps.store.getSettings(),
    handoffs: deps.store.listHandoffs(),
    pendingInboxCount: deps.store.getPendingInbox().length,
  };
}

export function registerGeminiChatMcp(server: McpServer, deps: McpToolDependencies): void {
  // 1. UI Resource (single-file HTML with strict default CSP)
  server.registerResource(
    "Gemini Chat App",
    APP_URI,
    {
      mimeType: RESOURCE_MIME_TYPE,
      description: "Antigravity 左侧栏 Gemini Chat 双向联动控制中枢界面",
      _meta: {
        ui: {
          prefersBorder: false,
        },
      },
    },
    async () => {
      const overridePath = process.env.GEMINI_CHAT_APP_HTML;
      const htmlPath = overridePath && fs.existsSync(overridePath) ? overridePath : deps.uiHtmlPath;
      const html = fs.readFileSync(htmlPath, "utf8");
      return {
        contents: [
          {
            uri: APP_URI,
            mimeType: RESOURCE_MIME_TYPE,
            text: html,
            _meta: {
              ui: {
                prefersBorder: false,
              },
            },
          },
        ],
      };
    },
  );

  // 2. Global Sidebar Entrypoint Tool
  registerAppTool(
    server,
    "open_gemini_chat",
    {
      title: "Gemini Chat",
      description: "打开 Antigravity 左侧栏 Gemini Chat 双向联动中枢（网页版 gemini.google.com 伴生窗控制、分屏与上下文回流）。",
      inputSchema: z.object({}).optional(),
      _meta: {
        ui: {
          resourceUri: APP_URI,
        },
        "com.google.antigravity/ui": {
          entrypoints: [{ type: "global", title: "Gemini Chat" }],
        },
      },
    },
    async () => {
      const dashboard = await buildDashboardState(deps);
      return {
        content: [
          {
            type: "text",
            text: `Gemini Chat 中枢已就绪（Bridge 127.0.0.1:${dashboard.bridge.port}，待处理转交 ${dashboard.handoffs.filter((h) => h.status === "queued").length} 条）。`,
          },
        ],
        structuredContent: dashboard as unknown as Record<string, unknown>,
      };
    },
  );

  // 3. App-only tools (hidden from model to keep Agent tool list clean)
  registerAppTool(
    server,
    "get_dashboard_state",
    {
      title: "Get Dashboard State",
      description: "获取 Gemini Chat 仪表盘实时状态",
      inputSchema: z.object({}).optional(),
      _meta: {
        ui: {
          resourceUri: APP_URI,
          visibility: ["app"],
        },
      },
    },
    async () => {
      const dashboard = await buildDashboardState(deps);
      return {
        content: [{ type: "text", text: "ok" }],
        structuredContent: dashboard as unknown as Record<string, unknown>,
      };
    },
  );

  const windowActionSchema = z.object({
    action: z.enum([
      "focus_or_launch",
      "launch_new",
      "snap_split",
      "restore_layout",
      "focus_antigravity",
    ]),
    ratio: z.enum(["58/42", "50/50"]).optional(),
    profileDir: z.string().optional(),
  });

  registerAppTool(
    server,
    "window_action",
    {
      title: "Window Action",
      description: "执行 Gemini PWA 伴生窗唤起/聚焦、左右分屏或还原布局",
      inputSchema: windowActionSchema,
      _meta: {
        ui: {
          resourceUri: APP_URI,
          visibility: ["app"],
        },
      },
    },
    async (args: z.infer<typeof windowActionSchema>) => {
      if (args.profileDir !== undefined) {
        deps.store.updateSettings({ chromeProfileDir: args.profileDir });
      }
      let actionResult;
      switch (args.action) {
        case "focus_or_launch":
          actionResult = await deps.windowManager.focusOrLaunchGemini({
            forceNew: false,
            profileDir: args.profileDir,
          });
          break;
        case "launch_new":
          actionResult = await deps.windowManager.focusOrLaunchGemini({
            forceNew: true,
            profileDir: args.profileDir,
          });
          break;
        case "snap_split":
          if (args.ratio) {
            deps.store.updateSettings({ splitRatio: args.ratio as SplitRatio });
          }
          actionResult = await deps.windowManager.snapSplit(args.ratio as SplitRatio | undefined);
          break;
        case "restore_layout":
          actionResult = await deps.windowManager.restoreLayout();
          break;
        case "focus_antigravity":
          actionResult = await deps.windowManager.focusAntigravity();
          break;
      }
      const dashboard = await buildDashboardState(deps);
      return {
        content: [{ type: "text", text: actionResult.message }],
        structuredContent: {
          actionResult,
          dashboard,
        } as unknown as Record<string, unknown>,
      };
    },
  );

  const sendToGeminiSchema = z.object({
    text: z.string().min(1),
    focusWindow: z.boolean().optional(),
  });

  registerAppTool(
    server,
    "send_to_gemini",
    {
      title: "Send To Gemini",
      description: "将草稿加入 Gemini 网页端待预填队列（默认仅预填，不自动点击发送），并按配置置顶 Gemini 窗口",
      inputSchema: sendToGeminiSchema,
      _meta: {
        ui: {
          resourceUri: APP_URI,
          visibility: ["app"],
        },
      },
    },
    async (args: z.infer<typeof sendToGeminiSchema>) => {
      const text = args.text.trim();
      if (!text) {
        return {
          isError: true,
          content: [{ type: "text", text: "草稿内容不能为空" }],
        };
      }
      const item = deps.store.enqueueInbox(text);
      deps.bridge.broadcastInboxItem(item);

      const shouldFocus = args.focusWindow ?? deps.store.getSettings().autoFocusOnSend;
      let windowResult = null;
      if (shouldFocus) {
        windowResult = await deps.windowManager.focusOrLaunchGemini();
      }
      const dashboard = await buildDashboardState(deps);
      const extConnected = dashboard.extension.connected;
      return {
        content: [
          {
            type: "text",
            text: extConnected
              ? "已推送至 Gemini 输入框预填队列（仅预填，请确认后手动回车发送）"
              : "已写入预填队列；检测到 Chrome 扩展尚未连接，请先在 Chrome 加载并配对扩展。",
          },
        ],
        structuredContent: {
          item,
          extConnected,
          windowResult,
          dashboard,
        } as unknown as Record<string, unknown>,
      };
    },
  );

  const dispatchDraftSchema = z.object({
    handoffId: z.string().optional(),
    title: z.string().optional(),
    content: z.string().optional(),
    projectId: z.string().optional(),
    model: z.enum(["flash", "pro", "flash_lite"]).optional(),
    copyOnly: z.boolean().optional(),
  });

  registerAppTool(
    server,
    "dispatch_draft_to_agent",
    {
      title: "Dispatch Draft To Agent",
      description: "从左侧栏将草稿或历史记录重新派发为 Antigravity Agent 任务，或复制到剪贴板",
      inputSchema: dispatchDraftSchema,
      _meta: {
        ui: {
          resourceUri: APP_URI,
          visibility: ["app"],
        },
      },
    },
    async (args: z.infer<typeof dispatchDraftSchema>) => {
      const existing = args.handoffId ? deps.store.getHandoff(args.handoffId) : undefined;
      const title = (args.title || existing?.title || "来自 Gemini Chat 的任务").trim();
      const content = (args.content || existing?.content || "").trim();
      if (!content) {
        return {
          isError: true,
          content: [{ type: "text", text: "未找到可派发的内容" }],
        };
      }

      if (args.copyOnly) {
        const formatted = formatAgentPrompt({
          title,
          content,
          sourceUrl: existing?.sourceUrl,
          granularity: existing?.granularity || "draft",
        });
        const copied = await copyTextToWindowsClipboard(formatted);
        const dashboard = await buildDashboardState(deps);
        return {
          content: [{ type: "text", text: copied ? "已复制格式化 Prompt 到系统剪贴板" : "复制失败" }],
          structuredContent: { copied, formatted, dashboard } as unknown as Record<string, unknown>,
        };
      }

      const record = await deps.apiClient.dispatchHandoff({
        title,
        content,
        sourceUrl: existing?.sourceUrl || "https://gemini.google.com/app",
        granularity: existing?.granularity || "draft",
        projectId: args.projectId ?? existing?.projectId ?? "",
        model: (args.model ?? existing?.model ?? deps.store.getSettings().defaultModel) as AgentModelTier,
      });
      const dashboard = await buildDashboardState(deps);
      return {
        content: [
          {
            type: "text",
            text:
              record.status === "dispatched"
                ? `已创建新 Agent 会话：${record.conversationId || record.title}`
                : record.copiedToClipboard
                  ? "已加入待派发队列并复制到剪贴板（在任意 Agent 对话执行 /gemini-handoff 即可一键拉取）"
                  : "已加入待派发队列（在任意 Agent 对话执行 /gemini-handoff 即可一键拉取）",
          },
        ],
        structuredContent: { record, dashboard } as unknown as Record<string, unknown>,
      };
    },
  );

  const saveSettingsSchema = z.object({
    splitRatio: z.enum(["58/42", "50/50"]).optional(),
    defaultModel: z.enum(["flash", "pro", "flash_lite"]).optional(),
    chromePath: z.string().optional(),
    chromeProfileDir: z.string().optional(),
    geminiUrl: z.string().optional(),
    autoFocusOnSend: z.boolean().optional(),
    copyToClipboardOnQueue: z.boolean().optional(),
    projectAliases: z.record(z.string(), z.string()).optional(),
    templates: z
      .array(
        z.object({
          id: z.string(),
          label: z.string(),
          prompt: z.string(),
        }),
      )
      .optional(),
    resetToken: z.boolean().optional(),
    copyPairingCode: z.boolean().optional(),
    deleteHandoffId: z.string().optional(),
    clearHandoffs: z.boolean().optional(),
  });

  registerAppTool(
    server,
    "save_settings",
    {
      title: "Save Settings",
      description: "保存插件配置、Chrome Profile、分屏比例、项目别名、Prompt 模板或重置配对 Token",
      inputSchema: saveSettingsSchema,
      _meta: {
        ui: {
          resourceUri: APP_URI,
          visibility: ["app"],
        },
      },
    },
    async (args: z.infer<typeof saveSettingsSchema>) => {
      const notes: string[] = [];
      if (args.resetToken) {
        deps.store.resetToken();
        const info = deps.bridge.getBridgeInfo();
        deps.store.writeBridgeMeta(info.host, info.port);
        notes.push("已重置本地 Bearer Token，请重新在 Chrome 扩展粘贴新配对码");
      }
      if (args.deleteHandoffId) {
        deps.store.deleteHandoff(args.deleteHandoffId);
        notes.push("已删除该条转交记录");
      }
      if (args.clearHandoffs) {
        deps.store.clearHandoffs();
        notes.push("已清空历史转交记录");
      }

      const patch: Record<string, unknown> = {};
      for (const key of [
        "splitRatio",
        "defaultModel",
        "chromePath",
        "chromeProfileDir",
        "geminiUrl",
        "autoFocusOnSend",
        "copyToClipboardOnQueue",
        "projectAliases",
        "templates",
      ] as const) {
        if (args[key] !== undefined) {
          patch[key] = args[key];
        }
      }
      if (Object.keys(patch).length > 0) {
        deps.store.updateSettings(patch);
        notes.push("配置已保存");
      }

      let copiedPairing = false;
      if (args.copyPairingCode) {
        copiedPairing = await copyTextToWindowsClipboard(deps.bridge.getBridgeInfo().pairingCode);
        notes.push(copiedPairing ? "配对码已复制到剪贴板" : "复制配对码失败，请手动选中复制");
      }

      const dashboard = await buildDashboardState(deps);
      return {
        content: [{ type: "text", text: notes.join("；") || "已完成" }],
        structuredContent: {
          message: notes.join("；") || "已完成",
          copiedPairing,
          dashboard,
        } as unknown as Record<string, unknown>,
      };
    },
  );

  // 4. Model-visible lightweight tools for M0-verified compliant fallback path (/gemini-handoff)
  server.registerTool(
    "get_pending_gemini_handoffs",
    {
      title: "Get Pending Gemini Handoffs",
      description:
        "读取从网页版 gemini.google.com 转交到 Antigravity 的待处理讨论上下文队列（供 /gemini-handoff 技能拉取执行）。",
      inputSchema: z.object({
        limit: z.number().optional(),
        includeConsumed: z.boolean().optional(),
      }),
    },
    async (args) => {
      const limit = Math.max(1, Math.min(20, Math.floor(args.limit ?? 5)));
      const all = deps.store.listHandoffs();
      const filtered = args.includeConsumed
        ? all.slice(0, limit)
        : all.filter((h) => h.status === "queued").slice(0, limit);
      return {
        content: [
          {
            type: "text",
            text:
              filtered.length === 0
                ? "当前没有待处理的网页版 Gemini 转交任务。"
                : JSON.stringify(filtered, null, 2),
          },
        ],
        structuredContent: {
          count: filtered.length,
          handoffs: filtered,
        },
      };
    },
  );

  server.registerTool(
    "mark_gemini_handoff_done",
    {
      title: "Mark Gemini Handoff Done",
      description:
        "将指定网页版 Gemini 转交任务标记为已消费或已派发，并可选同步发现的 Antigravity projectId 列表。",
      inputSchema: z.object({
        id: z.string().min(1),
        status: z.enum(["consumed", "dispatched"]).optional(),
        conversationId: z.string().optional(),
        discoveredProjectIds: z.array(z.string()).optional(),
      }),
    },
    async (args) => {
      if (args.discoveredProjectIds?.length) {
        deps.store.recordDiscoveredProjects(args.discoveredProjectIds);
      }
      const updated = deps.store.updateHandoff(args.id, {
        status: args.status ?? "consumed",
        conversationId: args.conversationId,
      });
      if (!updated) {
        return {
          isError: true,
          content: [{ type: "text", text: `未找到 ID 为 ${args.id} 的转交记录` }],
        };
      }
      return {
        content: [{ type: "text", text: `已将转交任务 ${updated.title} 更新为 ${updated.status}` }],
        structuredContent: { record: updated },
      };
    },
  );
}

export function resolveUiHtmlPath(baseDir: string): string {
  const candidates = [
    path.join(baseDir, "app.html"),
    path.join(baseDir, "dist", "app.html"),
    path.join(baseDir, "..", "dist", "app.html"),
  ];
  for (const c of candidates) {
    if (fs.existsSync(c)) return c;
  }
  return candidates[0];
}
