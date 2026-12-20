/**
 * 跨浏览器 WebExtension MV3 兼容层（Chromium + Firefox）。
 *
 * 约定：
 * - 全部异步逻辑均使用 async/await，严禁 .then() 链。
 * - permissions.request() 必须保持同步直调，确保在用户点击事件首个同步回合内触发。
 */

export const LOCAL_BRIDGE_ORIGINS: readonly string[] = [
  "http://127.0.0.1/*",
  "http://localhost/*",
];

export type BrowserFamily = "chromium" | "firefox";

export type ExtendedTab = chrome.tabs.Tab & {
  cookieStoreId?: string;
};

export interface ActiveTabContext {
  tabId: number | null;
  url: string;
  isGeminiApp: boolean;
  incognito: boolean;
  storeId: string | null;
  storeLabel: string;
}

interface FirefoxBrowserGlobal {
  browser?: typeof chrome;
}

/** 获取当前浏览器原生扩展 API 命名空间（Firefox 优先 browser，Chromium 为 chrome）。 */
export function getExtApi(): typeof chrome {
  const maybeBrowser = (globalThis as unknown as FirefoxBrowserGlobal).browser;
  if (maybeBrowser && maybeBrowser.runtime) {
    return maybeBrowser;
  }
  return chrome;
}

/** 判断当前运行的浏览器家族（通过 runtime.getURL 协议前缀同步识别）。 */
export function detectBrowser(): BrowserFamily {
  const baseUrl = getExtApi().runtime.getURL("");
  if (baseUrl.startsWith("moz-extension://")) {
    return "firefox";
  }
  return "chromium";
}

/** 构造对用户友好的 cookieStoreId 标签。 */
export function formatStoreLabel(storeId: string | null, incognito = false): string {
  if (!storeId) {
    return "未识别存储区";
  }
  if (storeId === "firefox-default") {
    return "Firefox 默认容器 (firefox-default)";
  }
  if (storeId === "firefox-private") {
    return "Firefox 隐私窗口 (firefox-private)";
  }
  if (storeId.startsWith("firefox-container-")) {
    return `Firefox 容器 (${storeId})`;
  }
  if (incognito) {
    return `无痕/隐私存储区 (${storeId})`;
  }
  if (storeId === "0") {
    return "默认 Profile 存储区 (0)";
  }
  return `浏览器存储区 (${storeId})`;
}

/**
 * 同步发起本机桥接权限申请（http://127.0.0.1/* 与 http://localhost/*）。
 *
 * 强制规范：必须在用户点击事件处理器的首个同步回合直接调用，前面严禁出现任何 await，
 * 否则 Chromium/Firefox 会判定用户手势已失效并拒绝弹窗。
 */
export function requestLocalBridgePermission(): Promise<boolean> {
  const api = getExtApi();
  return api.permissions.request({
    origins: [...LOCAL_BRIDGE_ORIGINS],
  });
}

/** 检查当前是否已授予本机桥接访问权限。 */
export async function hasLocalBridgePermission(): Promise<boolean> {
  const api = getExtApi();
  try {
    return await api.permissions.contains({
      origins: [...LOCAL_BRIDGE_ORIGINS],
    });
  } catch {
    return false;
  }
}

/** 撤销本机桥接访问权限。 */
export async function removeLocalBridgePermission(): Promise<boolean> {
  const api = getExtApi();
  try {
    return await api.permissions.remove({
      origins: [...LOCAL_BRIDGE_ORIGINS],
    });
  } catch {
    return false;
  }
}

/** 解析指定标签页所属的 cookieStoreId（兼容 Firefox 原生字段与 Chromium getAllCookieStores）。 */
export async function resolveTabStoreId(tab: ExtendedTab | undefined): Promise<string | null> {
  if (!tab) {
    return null;
  }
  if (typeof tab.cookieStoreId === "string" && tab.cookieStoreId.trim().length > 0) {
    return tab.cookieStoreId;
  }

  const api = getExtApi();
  try {
    const stores = await api.cookies.getAllCookieStores();
    if (typeof tab.id === "number") {
      const matched = stores.find((store) => store.tabIds.includes(tab.id as number));
      if (matched) {
        return matched.id;
      }
    }
    if (tab.incognito) {
      const privateStore = stores.find(
        (store) => store.id !== "0" && store.id !== "firefox-default",
      );
      if (privateStore) {
        return privateStore.id;
      }
    }
    if (stores.length > 0) {
      return stores[0].id;
    }
  } catch {
    // 忽略异常并回退为空
  }
  return null;
}

/** 获取当前活动标签页的 URL、是否位于 Gemini 页面及所属 cookieStoreId。 */
export async function getActiveTabContext(): Promise<ActiveTabContext> {
  const api = getExtApi();
  try {
    const tabs = (await api.tabs.query({
      active: true,
      currentWindow: true,
    })) as ExtendedTab[];
    const tab = tabs[0];
    const url = typeof tab?.url === "string" ? tab.url : "";
    const incognito = Boolean(tab?.incognito);
    const storeId = await resolveTabStoreId(tab);
    const isGeminiApp = isGeminiAppUrl(url);
    return {
      tabId: typeof tab?.id === "number" ? tab.id : null,
      url,
      isGeminiApp,
      incognito,
      storeId,
      storeLabel: formatStoreLabel(storeId, incognito),
    };
  } catch {
    return {
      tabId: null,
      url: "",
      isGeminiApp: false,
      incognito: false,
      storeId: null,
      storeLabel: formatStoreLabel(null, false),
    };
  }
}

/** 判断 URL 是否为 Gemini Web 应用页（https://gemini.google.com/app*）。 */
export function isGeminiAppUrl(rawUrl: string): boolean {
  if (!rawUrl) {
    return false;
  }
  try {
    const parsed = new URL(rawUrl);
    return (
      parsed.protocol === "https:" &&
      parsed.hostname.toLowerCase() === "gemini.google.com" &&
      (parsed.pathname === "/app" || parsed.pathname.startsWith("/app/"))
    );
  } catch {
    return false;
  }
}

/** 更新扩展工具栏图标角标（有待补推时显示红色 "!"，否则清空）。 */
export async function setPendingBadge(hasPending: boolean): Promise<void> {
  const api = getExtApi();
  if (!api.action) {
    return;
  }
  try {
    if (hasPending) {
      await api.action.setBadgeText({ text: "!" });
      await api.action.setBadgeBackgroundColor({ color: "#d93025" });
      if (typeof api.action.setBadgeTextColor === "function") {
        await api.action.setBadgeTextColor({ color: "#ffffff" });
      }
    } else {
      await api.action.setBadgeText({ text: "" });
    }
  } catch {
    // 部分受限环境忽略角标设置错误
  }
}

/** 打开扩展设置页（跨浏览器封装）。 */
export async function openOptionsPage(): Promise<void> {
  const api = getExtApi();
  await api.runtime.openOptionsPage();
}

/** 发送后台运行时消息（支持 Chromium 与 Firefox MV3）。 */
export async function sendRuntimeMessage<TReq, TRes>(message: TReq): Promise<TRes> {
  const api = getExtApi();
  return (await api.runtime.sendMessage(message)) as TRes;
}

/**
 * 注册跨浏览器 runtime.onMessage 监听器。
 * - Firefox (`browser` 命名空间) 通过返回 Promise 响应异步消息；
 * - Chromium (`chrome` 命名空间) 通过 return true + sendResponse 响应异步消息。
 */
export function registerRuntimeMessageListener<TReq, TRes>(
  handler: (message: TReq) => Promise<TRes>,
): void {
  const maybeBrowser = (globalThis as unknown as FirefoxBrowserGlobal).browser;
  if (maybeBrowser && maybeBrowser.runtime && maybeBrowser.runtime.onMessage) {
    maybeBrowser.runtime.onMessage.addListener((message: unknown) => {
      return (async () => {
        try {
          return await handler(message as TReq);
        } catch (err) {
          return {
            ok: false,
            error: err instanceof Error ? err.message : String(err),
          };
        }
      })();
    });
    return;
  }

  chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
    void (async () => {
      try {
        const result = await handler(message as TReq);
        sendResponse(result);
      } catch (err) {
        sendResponse({
          ok: false,
          error: err instanceof Error ? err.message : String(err),
        });
      }
    })();
    return true;
  });
}
