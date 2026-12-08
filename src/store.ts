import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import type {
  HandoffRecord,
  InboxItem,
  PairingPayload,
  PersistedState,
  PluginSettings,
  PromptTemplate,
  SavedWindowRect,
} from "./types.js";

export const DEFAULT_TEMPLATES: PromptTemplate[] = [
  {
    id: "tpl-brainstorm",
    label: "架构头脑风暴",
    prompt:
      "请帮我围绕以下需求做方案头脑风暴，对比 2-3 种主流架构的优缺点、边界风险与最小落地路径：\n\n",
  },
  {
    id: "tpl-spec",
    label: "整理需求为技术方案",
    prompt:
      "请将下面零散的想法整理为清晰的技术方案（目标、非目标、核心模块、接口设计、里程碑与风险）：\n\n",
  },
  {
    id: "tpl-review",
    label: "代码思路评审",
    prompt:
      "请以资深工程师视角评审下面这段设计或代码思路，指出潜在并发/边界问题与更简洁的实现方式：\n\n",
  },
  {
    id: "tpl-debug",
    label: "问题排查拆解",
    prompt:
      "我遇到以下异常现象，请按可能性从高到低给出排查清单和最小验证实验：\n\n",
  },
];

export const DEFAULT_SETTINGS: PluginSettings = {
  splitRatio: "58/42",
  defaultModel: "flash",
  chromePath: "",
  chromeProfileDir: "",
  geminiUrl: "https://gemini.google.com/app",
  autoFocusOnSend: true,
  copyToClipboardOnQueue: true,
  projectAliases: {},
  templates: DEFAULT_TEMPLATES,
};

export function generateBridgeToken(): string {
  return crypto.randomBytes(32).toString("hex");
}

export function encodePairingCode(host: string, port: number, token: string): string {
  const payload: PairingPayload = { v: 1, host, port, token };
  const b64 = Buffer.from(JSON.stringify(payload), "utf8").toString("base64url");
  return `agy-gc:v1:${b64}`;
}

export function decodePairingCode(raw: string): PairingPayload | null {
  const trimmed = raw.trim();
  if (!trimmed) return null;
  try {
    if (trimmed.startsWith("agy-gc:v1:")) {
      const json = Buffer.from(trimmed.slice("agy-gc:v1:".length), "base64url").toString("utf8");
      const parsed = JSON.parse(json) as Partial<PairingPayload>;
      if (
        parsed.v === 1 &&
        parsed.host === "127.0.0.1" &&
        typeof parsed.port === "number" &&
        parsed.port > 0 &&
        parsed.port < 65536 &&
        typeof parsed.token === "string" &&
        parsed.token.length >= 16
      ) {
        return { v: 1, host: parsed.host, port: parsed.port, token: parsed.token };
      }
      return null;
    }
    const parsed = JSON.parse(trimmed) as Partial<PairingPayload>;
    if (
      (parsed.host === "127.0.0.1" || parsed.host === "localhost") &&
      typeof parsed.port === "number" &&
      typeof parsed.token === "string" &&
      parsed.token.length >= 16
    ) {
      return { v: 1, host: "127.0.0.1", port: parsed.port, token: parsed.token };
    }
  } catch {
    return null;
  }
  return null;
}

function createInitialState(): PersistedState {
  return {
    version: 1,
    token: generateBridgeToken(),
    settings: {
      ...DEFAULT_SETTINGS,
      projectAliases: {},
      templates: DEFAULT_TEMPLATES.map((t) => ({ ...t })),
    },
    handoffs: [],
    inbox: [],
    discoveredProjects: [],
    savedLayout: [],
  };
}

function normalizeSettings(raw?: Partial<PluginSettings>): PluginSettings {
  const templates = Array.isArray(raw?.templates) && raw.templates.length > 0
    ? raw.templates
        .filter((t) => t && typeof t.id === "string" && typeof t.label === "string" && typeof t.prompt === "string")
        .slice(0, 30)
    : DEFAULT_TEMPLATES.map((t) => ({ ...t }));

  const aliases: Record<string, string> = {};
  if (raw?.projectAliases && typeof raw.projectAliases === "object") {
    for (const [k, v] of Object.entries(raw.projectAliases)) {
      if (typeof k === "string" && typeof v === "string" && k.trim() && v.trim()) {
        aliases[k.trim()] = v.trim();
      }
    }
  }

  return {
    splitRatio: raw?.splitRatio === "50/50" ? "50/50" : "58/42",
    defaultModel:
      raw?.defaultModel === "pro" || raw?.defaultModel === "flash_lite" ? raw.defaultModel : "flash",
    chromePath: typeof raw?.chromePath === "string" ? raw.chromePath.trim() : "",
    chromeProfileDir: typeof raw?.chromeProfileDir === "string" ? raw.chromeProfileDir.trim() : "",
    geminiUrl:
      typeof raw?.geminiUrl === "string" && /^https:\/\/gemini\.google\.com(\/|$)/i.test(raw.geminiUrl.trim())
        ? raw.geminiUrl.trim()
        : DEFAULT_SETTINGS.geminiUrl,
    autoFocusOnSend: typeof raw?.autoFocusOnSend === "boolean" ? raw.autoFocusOnSend : true,
    copyToClipboardOnQueue:
      typeof raw?.copyToClipboardOnQueue === "boolean" ? raw.copyToClipboardOnQueue : true,
    projectAliases: aliases,
    templates,
  };
}

export class StateStore {
  private readonly dataDir: string;
  private readonly statePath: string;
  private readonly bridgePath: string;
  private state: PersistedState;

  constructor(dataDir: string) {
    this.dataDir = dataDir;
    fs.mkdirSync(dataDir, { recursive: true });
    this.statePath = path.join(dataDir, "state.json");
    this.bridgePath = path.join(dataDir, "bridge.json");
    this.state = this.loadFromDisk();
    this.saveToDisk();
  }

  private loadFromDisk(): PersistedState {
    if (!fs.existsSync(this.statePath)) {
      return createInitialState();
    }
    try {
      const raw = JSON.parse(fs.readFileSync(this.statePath, "utf8")) as Partial<PersistedState>;
      const initial = createInitialState();
      return {
        version: 1,
        token: typeof raw.token === "string" && raw.token.length >= 32 ? raw.token : initial.token,
        settings: normalizeSettings(raw.settings),
        handoffs: Array.isArray(raw.handoffs) ? raw.handoffs.slice(0, 100) : [],
        inbox: Array.isArray(raw.inbox) ? raw.inbox.slice(0, 50) : [],
        discoveredProjects: Array.isArray(raw.discoveredProjects) ? raw.discoveredProjects.slice(0, 50) : [],
        savedLayout: Array.isArray(raw.savedLayout) ? raw.savedLayout.slice(0, 4) : [],
      };
    } catch {
      return createInitialState();
    }
  }

  private saveToDisk(): void {
    const tmp = `${this.statePath}.tmp`;
    fs.writeFileSync(tmp, JSON.stringify(this.state, null, 2), { encoding: "utf8", mode: 0o600 });
    fs.renameSync(tmp, this.statePath);
  }

  getDataDir(): string {
    return this.dataDir;
  }

  getToken(): string {
    return this.state.token;
  }

  resetToken(): string {
    this.state.token = generateBridgeToken();
    this.saveToDisk();
    return this.state.token;
  }

  writeBridgeMeta(host: string, port: number): void {
    const payload = {
      host,
      port,
      token: this.state.token,
      pairingCode: encodePairingCode(host, port, this.state.token),
      updatedAt: new Date().toISOString(),
    };
    const tmp = `${this.bridgePath}.tmp`;
    fs.writeFileSync(tmp, JSON.stringify(payload, null, 2), { encoding: "utf8", mode: 0o600 });
    fs.renameSync(tmp, this.bridgePath);
  }

  getSettings(): PluginSettings {
    return structuredClone(this.state.settings);
  }

  updateSettings(patch: Partial<PluginSettings>): PluginSettings {
    const merged: Partial<PluginSettings> = {
      ...this.state.settings,
      ...patch,
      projectAliases:
        patch.projectAliases !== undefined ? patch.projectAliases : this.state.settings.projectAliases,
      templates: patch.templates !== undefined ? patch.templates : this.state.settings.templates,
    };
    this.state.settings = normalizeSettings(merged);
    this.saveToDisk();
    return this.getSettings();
  }

  listHandoffs(): HandoffRecord[] {
    return structuredClone(this.state.handoffs);
  }

  getHandoff(id: string): HandoffRecord | undefined {
    const item = this.state.handoffs.find((h) => h.id === id);
    return item ? structuredClone(item) : undefined;
  }

  addHandoff(record: HandoffRecord): HandoffRecord {
    this.state.handoffs.unshift(record);
    if (this.state.handoffs.length > 100) {
      this.state.handoffs = this.state.handoffs.slice(0, 100);
    }
    this.saveToDisk();
    return structuredClone(record);
  }

  updateHandoff(id: string, patch: Partial<HandoffRecord>): HandoffRecord | undefined {
    const idx = this.state.handoffs.findIndex((h) => h.id === id);
    if (idx === -1) return undefined;
    this.state.handoffs[idx] = {
      ...this.state.handoffs[idx],
      ...patch,
      updatedAt: new Date().toISOString(),
    };
    this.saveToDisk();
    return structuredClone(this.state.handoffs[idx]);
  }

  deleteHandoff(id: string): boolean {
    const before = this.state.handoffs.length;
    this.state.handoffs = this.state.handoffs.filter((h) => h.id !== id);
    if (this.state.handoffs.length !== before) {
      this.saveToDisk();
      return true;
    }
    return false;
  }

  clearHandoffs(): void {
    this.state.handoffs = [];
    this.saveToDisk();
  }

  enqueueInbox(text: string): InboxItem {
    const item: InboxItem = {
      id: `inb_${Date.now().toString(36)}_${crypto.randomBytes(4).toString("hex")}`,
      text,
      source: "sidebar",
      createdAt: new Date().toISOString(),
    };
    this.state.inbox.push(item);
    if (this.state.inbox.length > 50) {
      this.state.inbox = this.state.inbox.slice(-50);
    }
    this.saveToDisk();
    return structuredClone(item);
  }

  getPendingInbox(): InboxItem[] {
    return structuredClone(this.state.inbox.filter((item) => !item.acknowledgedAt));
  }

  ackInbox(id: string): boolean {
    const target = this.state.inbox.find((item) => item.id === id);
    if (!target) return false;
    if (!target.acknowledgedAt) {
      target.acknowledgedAt = new Date().toISOString();
      this.saveToDisk();
    }
    return true;
  }

  recordDiscoveredProjects(projectIds: string[]): void {
    const now = new Date().toISOString();
    const map = new Map<string, string>(
      this.state.discoveredProjects.map((p) => [p.id, p.lastSeenAt]),
    );
    let changed = false;
    for (const rawId of projectIds) {
      const id = rawId.trim();
      if (!id) continue;
      map.set(id, now);
      changed = true;
    }
    if (changed) {
      this.state.discoveredProjects = Array.from(map.entries())
        .map(([id, lastSeenAt]) => ({ id, lastSeenAt }))
        .sort((a, b) => b.lastSeenAt.localeCompare(a.lastSeenAt))
        .slice(0, 50);
      this.saveToDisk();
    }
  }

  getDiscoveredProjectIds(): string[] {
    return this.state.discoveredProjects.map((p) => p.id);
  }

  getSavedLayout(): SavedWindowRect[] {
    return structuredClone(this.state.savedLayout);
  }

  setSavedLayout(rects: SavedWindowRect[]): void {
    this.state.savedLayout = rects.slice(0, 4);
    this.saveToDisk();
  }
}
