export interface ExtensionBridgeConfig {
  host: string;
  port: number;
  token: string;
  injectUi: boolean;
}

const DEFAULT_CONFIG: ExtensionBridgeConfig = {
  host: "127.0.0.1",
  port: 17632,
  token: "",
  injectUi: true,
};

const MENU_ID_SEND_SELECTION = "agy-send-selection-to-agent";
const EXT_VERSION = chrome.runtime.getManifest().version;

async function getConfig(): Promise<ExtensionBridgeConfig> {
  const stored = await chrome.storage.local.get(["bridgeConfig"]);
  const raw = stored.bridgeConfig as Partial<ExtensionBridgeConfig> | undefined;
  return {
    host: raw?.host === "127.0.0.1" ? "127.0.0.1" : DEFAULT_CONFIG.host,
    port: typeof raw?.port === "number" && raw.port > 0 ? raw.port : DEFAULT_CONFIG.port,
    token: typeof raw?.token === "string" ? raw.token : "",
    injectUi: typeof raw?.injectUi === "boolean" ? raw.injectUi : true,
  };
}

async function saveConfig(patch: Partial<ExtensionBridgeConfig>): Promise<ExtensionBridgeConfig> {
  const current = await getConfig();
  const next: ExtensionBridgeConfig = { ...current, ...patch };
  await chrome.storage.local.set({ bridgeConfig: next });
  return next;
}

function parsePairingCode(raw: string): { host: string; port: number; token: string } | null {
  const trimmed = raw.trim();
  if (!trimmed) return null;
  try {
    if (trimmed.startsWith("agy-gc:v1:")) {
      const b64 = trimmed.slice("agy-gc:v1:".length).replace(/-/g, "+").replace(/_/g, "/");
      const padded = b64 + "=".repeat((4 - (b64.length % 4)) % 4);
      const parsed = JSON.parse(atob(padded)) as {
        v?: number;
        host?: string;
        port?: number;
        token?: string;
      };
      if (
        parsed.v === 1 &&
        parsed.host === "127.0.0.1" &&
        typeof parsed.port === "number" &&
        typeof parsed.token === "string" &&
        parsed.token.length >= 16
      ) {
        return { host: "127.0.0.1", port: parsed.port, token: parsed.token };
      }
      return null;
    }
    const parsed = JSON.parse(trimmed) as { host?: string; port?: number; token?: string };
    if (
      (parsed.host === "127.0.0.1" || parsed.host === "localhost") &&
      typeof parsed.port === "number" &&
      typeof parsed.token === "string" &&
      parsed.token.length >= 16
    ) {
      return { host: "127.0.0.1", port: parsed.port, token: parsed.token };
    }
  } catch {
    return null;
  }
  return null;
}

async function callBridge(
  pathname: string,
  opts: {
    method?: "GET" | "POST";
    body?: Record<string, unknown>;
    tabTitle?: string;
    tabUrl?: string;
  } = {},
): Promise<{ ok: boolean; status: number; data?: Record<string, unknown>; error?: string }> {
  const cfg = await getConfig();
  if (!cfg.token) {
    return {
      ok: false,
      status: 0,
      error: "尚未配对 Antigravity 本地桥接，请点击扩展图标粘贴配对码。",
    };
  }
  const url = `http://${cfg.host}:${cfg.port}${pathname}`;
  const headers: Record<string, string> = {
    Authorization: `Bearer ${cfg.token}`,
    "X-Ext-Version": EXT_VERSION,
  };
  if (opts.tabTitle) {
    headers["X-Gemini-Title"] = encodeURIComponent(opts.tabTitle.slice(0, 180));
  }
  if (opts.tabUrl) {
    headers["X-Gemini-Url"] = encodeURIComponent(opts.tabUrl.slice(0, 260));
  }
  if (opts.body !== undefined) {
    headers["Content-Type"] = "application/json";
  }

  try {
    const resp = await fetch(url, {
      method: opts.method || "GET",
      headers,
      body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined,
    });
    const text = await resp.text();
    let data: Record<string, unknown> = {};
    try {
      data = text ? (JSON.parse(text) as Record<string, unknown>) : {};
    } catch {
      data = { raw: text };
    }
    if (!resp.ok) {
      return {
        ok: false,
        status: resp.status,
        data,
        error:
          resp.status === 401
            ? "配对 Token 无效或已重置，请从 Antigravity 重新复制配对码。"
            : String(data.error || `HTTP ${resp.status}`),
      };
    }
    return { ok: true, status: resp.status, data };
  } catch {
    return {
      ok: false,
      status: 0,
      error: `无法连接本地桥接 http://${cfg.host}:${cfg.port}，请确认 Antigravity 已打开且插件已启用。`,
    };
  }
}

async function flashBadge(text: string, color: string): Promise<void> {
  try {
    await chrome.action.setBadgeBackgroundColor({ color });
    await chrome.action.setBadgeText({ text });
    setTimeout(() => {
      void chrome.action.setBadgeText({ text: "" });
    }, 3000);
  } catch {
    // ignore badge errors
  }
}

async function ensureContextMenus(): Promise<void> {
  try {
    await chrome.contextMenus.removeAll();
  } catch {
    // ignore
  }
  chrome.contextMenus.create({
    id: MENU_ID_SEND_SELECTION,
    title: "发送到 Antigravity Agent",
    contexts: ["selection"],
    documentUrlPatterns: ["https://gemini.google.com/*"],
  });
}

// 顶层同步注册全部监听（严格遵守 MV3 Service Worker 生命周期规范）
chrome.runtime.onInstalled.addListener(() => {
  void ensureContextMenus();
});

chrome.runtime.onStartup.addListener(() => {
  void ensureContextMenus();
});

chrome.contextMenus.onClicked.addListener((info, tab) => {
  if (info.menuItemId !== MENU_ID_SEND_SELECTION || !tab?.id) return;
  const selected = (info.selectionText || "").trim();
  if (!selected) return;

  void (async () => {
    try {
      await chrome.tabs.sendMessage(tab.id!, {
        type: "OPEN_HANDOFF_DRAWER",
        payload: {
          granularity: "selection",
          title: (tab.title || "划词摘录").replace(/\s*[-–|]\s*Google Gemini$/i, "").trim(),
          content: selected,
          sourceUrl: tab.url || "https://gemini.google.com/app",
        },
      });
    } catch {
      // Content script 尚未挂载时直接兜底转发并反馈 Badge
      const res = await callBridge("/api/handoff/to-agent", {
        method: "POST",
        tabTitle: tab.title,
        tabUrl: tab.url,
        body: {
          title: `划词摘录：${selected.slice(0, 32)}`,
          content: selected,
          sourceUrl: tab.url || "https://gemini.google.com/app",
          granularity: "selection",
        },
      });
      await flashBadge(res.ok ? "OK" : "ERR", res.ok ? "#10b981" : "#ef4444");
    }
  })();
});

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  (async () => {
    const tabTitle = sender.tab?.title;
    const tabUrl = sender.tab?.url;

    switch (message?.type) {
      case "GET_CONFIG": {
        const config = await getConfig();
        sendResponse({ ok: true, config });
        return;
      }

      case "SAVE_PAIRING": {
        const parsed = parsePairingCode(String(message.pairingCode || ""));
        if (!parsed) {
          sendResponse({
            ok: false,
            error: "配对码格式无效，请从 Antigravity 左侧栏「配对与设置」完整复制。",
          });
          return;
        }
        const config = await saveConfig(parsed);
        const health = await callBridge("/api/health");
        sendResponse({ ok: health.ok, config, health: health.data, error: health.error });
        return;
      }

      case "SET_INJECT_UI": {
        const config = await saveConfig({ injectUi: Boolean(message.injectUi) });
        sendResponse({ ok: true, config });
        return;
      }

      case "CHECK_HEALTH": {
        const health = await callBridge("/api/health", { tabTitle, tabUrl });
        sendResponse(health);
        return;
      }

      case "HEARTBEAT_AND_POLL": {
        const res = await callBridge("/api/heartbeat", {
          method: "POST",
          tabTitle: message.title || tabTitle,
          tabUrl: message.url || tabUrl,
          body: {
            title: message.title || tabTitle || "",
            url: message.url || tabUrl || "",
            extensionVersion: EXT_VERSION,
          },
        });
        sendResponse(res);
        return;
      }

      case "ACK_INBOX": {
        const id = String(message.id || "");
        const res = await callBridge(`/api/inbox/${encodeURIComponent(id)}/ack`, {
          method: "POST",
          tabTitle,
          tabUrl,
        });
        sendResponse(res);
        return;
      }

      case "GET_PROJECTS": {
        const res = await callBridge("/api/projects", { tabTitle, tabUrl });
        sendResponse(res);
        return;
      }

      case "DISPATCH_HANDOFF": {
        const res = await callBridge("/api/handoff/to-agent", {
          method: "POST",
          tabTitle,
          tabUrl,
          body: message.payload as Record<string, unknown>,
        });
        if (res.ok) {
          await flashBadge("OK", "#10b981");
        }
        sendResponse(res);
        return;
      }

      case "FOCUS_ANTIGRAVITY": {
        const res = await callBridge("/api/window/focus-antigravity", {
          method: "POST",
          tabTitle,
          tabUrl,
        });
        sendResponse(res);
        return;
      }

      default:
        sendResponse({ ok: false, error: "Unknown message type" });
    }
  })().catch((err) => {
    sendResponse({ ok: false, error: String(err) });
  });

  return true;
});
