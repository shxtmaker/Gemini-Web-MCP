export type SplitRatio = "58/42" | "50/50";
export type AgentModelTier = "flash" | "pro" | "flash_lite";
export type HandoffGranularity = "conversation" | "message" | "selection" | "draft";
export type HandoffStatus = "dispatched" | "queued" | "consumed" | "failed";
export type ConversationBridgeMode = "direct_ls" | "fallback_queue";

export interface PromptTemplate {
  id: string;
  label: string;
  prompt: string;
}

export interface ProjectInfo {
  id: string;
  label: string;
  alias?: string;
  source: "ls" | "custom" | "default";
}

export interface ChromeProfileInfo {
  dir: string;
  name: string;
  shortcutName?: string;
  isLastUsed?: boolean;
}

export interface PluginSettings {
  splitRatio: SplitRatio;
  defaultModel: AgentModelTier;
  chromePath: string;
  chromeProfileDir: string;
  geminiUrl: string;
  autoFocusOnSend: boolean;
  copyToClipboardOnQueue: boolean;
  projectAliases: Record<string, string>;
  templates: PromptTemplate[];
}

export interface HandoffRecord {
  id: string;
  title: string;
  content: string;
  sourceUrl: string;
  granularity: HandoffGranularity;
  projectId: string;
  projectLabel: string;
  model: AgentModelTier;
  status: HandoffStatus;
  mode: ConversationBridgeMode;
  conversationId?: string;
  copiedToClipboard?: boolean;
  error?: string;
  createdAt: string;
  updatedAt: string;
}

export interface InboxItem {
  id: string;
  text: string;
  source: "sidebar";
  createdAt: string;
  acknowledgedAt?: string;
}

export interface Rect {
  left: number;
  top: number;
  right: number;
  bottom: number;
}

export interface WindowInfo {
  processName: string;
  pid: number;
  hwnd: string;
  className: string;
  title: string;
  rect: Rect;
  extRect: Rect;
  workArea: Rect;
  isZoomed: boolean;
  isIconic: boolean;
  isAppStyle: boolean;
}

export interface SavedWindowRect {
  hwnd: string;
  role: "antigravity" | "gemini";
  left: number;
  top: number;
  width: number;
  height: number;
  wasZoomed: boolean;
}

export interface PersistedState {
  version: number;
  token: string;
  settings: PluginSettings;
  handoffs: HandoffRecord[];
  inbox: InboxItem[];
  discoveredProjects: Array<{ id: string; lastSeenAt: string }>;
  savedLayout: SavedWindowRect[];
}

export interface ExtensionHeartbeat {
  connected: boolean;
  lastSeenAt: string | null;
  activeTabTitle: string;
  activeTabUrl: string;
  extensionVersion: string;
}

export interface BridgeInfo {
  host: string;
  port: number;
  token: string;
  pairingCode: string;
}

export interface DashboardState {
  version: string;
  bridge: BridgeInfo;
  conversationMode: ConversationBridgeMode;
  extension: ExtensionHeartbeat;
  windows: {
    antigravityFound: boolean;
    geminiFound: boolean;
    geminiTitle: string;
    hasSavedLayout: boolean;
    chromePath: string | null;
    chromeProfiles: ChromeProfileInfo[];
  };
  projects: ProjectInfo[];
  settings: PluginSettings;
  handoffs: HandoffRecord[];
  pendingInboxCount: number;
}

export interface PairingPayload {
  v: 1;
  host: string;
  port: number;
  token: string;
}
