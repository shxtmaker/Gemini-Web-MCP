import crypto from "node:crypto";
import { spawn } from "node:child_process";
import type { StateStore } from "./store.js";
import type {
  AgentModelTier,
  ConversationBridgeMode,
  HandoffGranularity,
  HandoffRecord,
  ProjectInfo,
} from "./types.js";

export interface DispatchHandoffInput {
  title: string;
  content: string;
  sourceUrl?: string;
  granularity?: HandoffGranularity;
  projectId?: string;
  model?: AgentModelTier;
  copyToClipboard?: boolean;
}

export function formatAgentPrompt(input: {
  title: string;
  content: string;
  sourceUrl?: string;
  granularity?: HandoffGranularity;
}): string {
  const headerLines = [`# 来自网页版 Gemini 的讨论上下文：${input.title || "未命名对话"}`];
  if (input.sourceUrl) {
    headerLines.push(`- 来源链接：${input.sourceUrl}`);
  }
  if (input.granularity) {
    const map: Record<HandoffGranularity, string> = {
      conversation: "整段对话",
      message: "单条回复",
      selection: "划词摘录",
      draft: "左侧栏草稿",
    };
    headerLines.push(`- 抓取粒度：${map[input.granularity]}`);
  }
  headerLines.push("", "---", "", input.content.trim());
  return headerLines.join("\n");
}

export async function copyTextToWindowsClipboard(text: string): Promise<boolean> {
  if (process.platform !== "win32") return false;
  return new Promise<boolean>((resolve) => {
    try {
      const psScript =
        "$ProgressPreference='SilentlyContinue';" +
        "$sr = New-Object System.IO.StreamReader([Console]::OpenStandardInput(), [System.Text.Encoding]::UTF8);" +
        "$inputText = $sr.ReadToEnd();" +
        "Set-Clipboard -Value $inputText";
      const encoded = Buffer.from(psScript, "utf16le").toString("base64");
      const child = spawn(
        "powershell.exe",
        ["-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        { stdio: ["pipe", "ignore", "ignore"], windowsHide: true },
      );
      const timer = setTimeout(() => {
        try {
          child.kill();
        } catch {
          // ignore
        }
        resolve(false);
      }, 6000);
      child.on("error", () => {
        clearTimeout(timer);
        resolve(false);
      });
      child.on("exit", (code) => {
        clearTimeout(timer);
        resolve(code === 0);
      });
      child.stdin.write(text, "utf8");
      child.stdin.end();
    } catch {
      resolve(false);
    }
  });
}

export class AntigravityApiClient {
  private readonly store: StateStore;

  constructor(store: StateStore) {
    this.store = store;
  }

  private getLsCredentials(): { address: string; csrfToken: string } | null {
    const address = (process.env.ANTIGRAVITY_LS_ADDRESS || "").trim();
    const csrfToken = (process.env.ANTIGRAVITY_CSRF_TOKEN || "").trim();
    if (!address || !csrfToken) return null;
    return { address, csrfToken };
  }

  getMode(): ConversationBridgeMode {
    return this.getLsCredentials() ? "direct_ls" : "fallback_queue";
  }

  async listProjects(): Promise<ProjectInfo[]> {
    const settings = this.store.getSettings();
    const aliases = settings.projectAliases;
    const discovered = new Set<string>(this.store.getDiscoveredProjectIds());
    const creds = this.getLsCredentials();

    if (creds) {
      try {
        const resp = await fetch(
          `http://${creds.address}/product.v1.ConversationService/ListConversations`,
          {
            method: "POST",
            headers: {
              "Content-Type": "application/json",
              "Connect-Protocol-Version": "1",
              "x-antigravity-csrf-token": creds.csrfToken,
            },
            body: JSON.stringify({ pageSize: 50, includeArchived: false }),
          },
        );
        if (resp.ok) {
          const data = (await resp.json()) as {
            conversations?: Array<{ metadata?: { projectId?: string } }>;
          };
          const freshIds: string[] = [];
          for (const conv of data.conversations ?? []) {
            const pid = conv?.metadata?.projectId?.trim();
            if (pid) {
              discovered.add(pid);
              freshIds.push(pid);
            }
          }
          if (freshIds.length > 0) {
            this.store.recordDiscoveredProjects(freshIds);
          }
        }
      } catch {
        // Fallback gracefully to cached/aliased projects
      }
    }

    const projects: ProjectInfo[] = [
      {
        id: "",
        label: "默认 / 当前项目",
        source: "default",
      },
    ];

    const seen = new Set<string>([""]);
    for (const [id, alias] of Object.entries(aliases)) {
      if (seen.has(id)) continue;
      seen.add(id);
      projects.push({
        id,
        label: `${alias} (${id.slice(0, 8)})`,
        alias,
        source: discovered.has(id) ? "ls" : "custom",
      });
    }

    for (const id of discovered) {
      if (seen.has(id)) continue;
      seen.add(id);
      const alias = aliases[id];
      projects.push({
        id,
        label: alias ? `${alias} (${id.slice(0, 8)})` : `项目 ${id.slice(0, 8)}...`,
        alias,
        source: "ls",
      });
    }

    return projects;
  }

  async dispatchHandoff(input: DispatchHandoffInput): Promise<HandoffRecord> {
    const settings = this.store.getSettings();
    const now = new Date().toISOString();
    const id = `hnd_${Date.now().toString(36)}_${crypto.randomBytes(4).toString("hex")}`;
    const title = (input.title || "来自网页版 Gemini 的任务").trim().slice(0, 120);
    const content = input.content.trim();
    const sourceUrl = (input.sourceUrl || "https://gemini.google.com/app").trim();
    const granularity: HandoffGranularity = input.granularity ?? "conversation";
    const projectId = (input.projectId || "").trim();
    const alias = projectId ? settings.projectAliases[projectId] : undefined;
    const projectLabel = projectId
      ? alias
        ? `${alias} (${projectId.slice(0, 8)})`
        : projectId.slice(0, 12)
      : "默认 / 当前项目";
    const model: AgentModelTier =
      input.model === "pro" || input.model === "flash_lite" || input.model === "flash"
        ? input.model
        : settings.defaultModel;

    const promptText = formatAgentPrompt({ title, content, sourceUrl, granularity });
    const creds = this.getLsCredentials();

    if (creds) {
      try {
        const body: Record<string, unknown> = {
          title,
          model,
          tags: ["gemini-web", `granularity:${granularity}`],
          prompt: [{ text: promptText }],
        };
        if (projectId) {
          body.projectId = projectId;
        }
        const resp = await fetch(
          `http://${creds.address}/product.v1.ConversationService/CreateConversation`,
          {
            method: "POST",
            headers: {
              "Content-Type": "application/json",
              "Connect-Protocol-Version": "1",
              "x-antigravity-csrf-token": creds.csrfToken,
            },
            body: JSON.stringify(body),
          },
        );
        if (resp.ok) {
          const data = (await resp.json()) as { conversation?: { id?: string } };
          const record: HandoffRecord = {
            id,
            title,
            content,
            sourceUrl,
            granularity,
            projectId,
            projectLabel,
            model,
            status: "dispatched",
            mode: "direct_ls",
            conversationId: data?.conversation?.id,
            copiedToClipboard: false,
            createdAt: now,
            updatedAt: now,
          };
          return this.store.addHandoff(record);
        }
        const errText = await resp.text().catch(() => `HTTP ${resp.status}`);
        const shouldCopy = input.copyToClipboard ?? settings.copyToClipboardOnQueue;
        const copied = shouldCopy ? await copyTextToWindowsClipboard(promptText) : false;
        const record: HandoffRecord = {
          id,
          title,
          content,
          sourceUrl,
          granularity,
          projectId,
          projectLabel,
          model,
          status: "queued",
          mode: "fallback_queue",
          copiedToClipboard: copied,
          error: `CreateConversation 返回 ${resp.status}: ${errText.slice(0, 160)}；已自动降级为待派发队列`,
          createdAt: now,
          updatedAt: now,
        };
        return this.store.addHandoff(record);
      } catch (err) {
        const shouldCopy = input.copyToClipboard ?? settings.copyToClipboardOnQueue;
        const copied = shouldCopy ? await copyTextToWindowsClipboard(promptText) : false;
        const record: HandoffRecord = {
          id,
          title,
          content,
          sourceUrl,
          granularity,
          projectId,
          projectLabel,
          model,
          status: "queued",
          mode: "fallback_queue",
          copiedToClipboard: copied,
          error: `连接 ConversationService 失败 (${String(err).slice(0, 120)})；已自动降级为待派发队列`,
          createdAt: now,
          updatedAt: now,
        };
        return this.store.addHandoff(record);
      }
    }

    // Compliant fallback path (verified in M0: MCP subprocess does not inherit LS credentials)
    const shouldCopy = input.copyToClipboard ?? settings.copyToClipboardOnQueue;
    const copied = shouldCopy ? await copyTextToWindowsClipboard(promptText) : false;
    const record: HandoffRecord = {
      id,
      title,
      content,
      sourceUrl,
      granularity,
      projectId,
      projectLabel,
      model,
      status: "queued",
      mode: "fallback_queue",
      copiedToClipboard: copied,
      createdAt: now,
      updatedAt: now,
    };
    return this.store.addHandoff(record);
  }
}
