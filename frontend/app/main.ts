/**
 * Gemini-Web-MCP MCP App 配置面板主入口。
 *
 * 安全与协议约束：
 * - 基于 @modelcontextprotocol/ext-apps 的 App 类通信，禁止手写 postMessage。
 * - 先注册 ontoolinput / ontoolresult / onhostcontextchanged 回调，再调用 app.connect()。
 * - 不使用 localStorage / IndexedDB / navigator.clipboard / window.confirm。
 * - 严禁调用 updateModelContext 携带任何凭据或敏感信息；global 视图下自动隐藏对话相关按钮。
 */

import {
  App,
  applyDocumentTheme,
  applyHostFonts,
  applyHostStyleVariables,
  type McpUiHostCapabilities,
  type McpUiHostContext,
} from "@modelcontextprotocol/ext-apps";
import type {
  AppSnapshot,
  AvailableModel,
  BridgeMode,
  BridgeStatus,
  ClearCookiesResult,
  CookieImportResult,
  CopyPairingResult,
  OnlineStatus,
  PairingInfoResult,
  SaveSettingsResult,
  SectionId,
  SettingMeta,
  SyncHistoryItem,
  VerifyCookiesResult,
  BridgeControlResult,
} from "./types";
import {
  FALLBACK_SETTINGS_METADATA,
  extractAuditNoticeText,
  extractLocalSummary,
  extractToolPayload,
  formatBridgeModeLabel,
  formatBytes,
  formatCompactValue,
  formatCountdown,
  formatDateTime,
  formatEffectTier,
  formatLastError,
  formatTierLabel,
  h,
  mount,
  normalizeBridgeMode,
  normalizeSection,
} from "./utils";

interface ToastItem {
  id: number;
  kind: "info" | "success" | "warning" | "danger";
  text: string;
}

interface PanelState {
  connected: boolean;
  connectError: string | null;
  hostCapabilities: McpUiHostCapabilities | undefined;
  activeSection: SectionId;
  snapshot: AppSnapshot | null;
  busyAction: string | null;
  // Cookie 导入交互状态（仅存于内存，不写浏览器存储）
  importAllowPartial: boolean;
  clearClipboardAfter: boolean;
  filePathDraft: string;
  manualTextOpen: boolean;
  lastImportResult: CookieImportResult | null;
  clearCookiesConfirming: boolean;
  // 扩展桥接交互状态
  selectedBridgeMode: BridgeMode;
  bridgeModeTouched: boolean;
  rotateTokenConfirming: boolean;
  pairingFallbackOpen: boolean;
  revealedPairingText: string | null;
  bridgeDeadlineMs: number | null;
  lockoutDeadlineMs: number | null;
  clipboardClearDeadlineMs: number | null;
  countdownRefreshPending: boolean;
  // 参数表单状态
  settingsDraft: Record<string, string>;
  dirtySettingKeys: Set<string>;
  lastSaveSettingsResult: SaveSettingsResult | null;
  // 全局消息提示
  toasts: ToastItem[];
  nextToastId: number;
}

const state: PanelState = {
  connected: false,
  connectError: null,
  hostCapabilities: undefined,
  activeSection: "diagnostics",
  snapshot: null,
  busyAction: null,
  importAllowPartial: false,
  clearClipboardAfter: true,
  filePathDraft: "",
  manualTextOpen: false,
  lastImportResult: null,
  clearCookiesConfirming: false,
  selectedBridgeMode: "auto_10m",
  bridgeModeTouched: false,
  rotateTokenConfirming: false,
  pairingFallbackOpen: false,
  revealedPairingText: null,
  bridgeDeadlineMs: null,
  lockoutDeadlineMs: null,
  clipboardClearDeadlineMs: null,
  countdownRefreshPending: false,
  settingsDraft: {},
  dirtySettingKeys: new Set<string>(),
  lastSaveSettingsResult: null,
  toasts: [],
  nextToastId: 1,
};

const app = new App(
  { name: "gemini-web-settings", version: "1.2.0" },
  {},
  { autoResize: true },
);

// 顶部固定容器引用
const elHeaderVersion = document.getElementById("header-version") as HTMLElement;
const elStatusStrip = document.getElementById("status-strip") as HTMLElement;
const elToastRegion = document.getElementById("toast-region") as HTMLElement;
const elMainContent = document.getElementById("main-content") as HTMLElement;
const btnHeaderRefresh = document.getElementById("btn-header-refresh") as HTMLButtonElement;
const btnHeaderVerify = document.getElementById("btn-header-verify") as HTMLButtonElement;

// -----------------------------
// 主题与宿主上下文同步
// -----------------------------

function applyHostContext(ctx: McpUiHostContext | undefined): void {
  if (!ctx) {
    return;
  }
  if (ctx.theme) {
    applyDocumentTheme(ctx.theme);
    document.documentElement.setAttribute("data-theme", ctx.theme);
  }
  if (ctx.styles?.variables) {
    applyHostStyleVariables(ctx.styles.variables);
  }
  if (ctx.styles?.css?.fonts) {
    applyHostFonts(ctx.styles.css.fonts);
  }
}

// -----------------------------
// 消息提示（Toast）
// -----------------------------

function pushToast(kind: ToastItem["kind"], text: string, durationMs = 6500): void {
  const id = state.nextToastId++;
  state.toasts = [{ id, kind, text }, ...state.toasts].slice(0, 4);
  renderToasts();
  if (durationMs > 0) {
    window.setTimeout(() => {
      dismissToast(id);
    }, durationMs);
  }
}

function dismissToast(id: number): void {
  const next = state.toasts.filter((t) => t.id !== id);
  if (next.length !== state.toasts.length) {
    state.toasts = next;
    renderToasts();
  }
}

function renderToasts(): void {
  const nodes = state.toasts.map((item) => {
    const closeBtn = h(
      "button",
      {
        type: "button",
        className: "toast-close",
        "aria-label": "关闭提示",
      },
      "×",
    );
    closeBtn.addEventListener("click", () => dismissToast(item.id));
    return h(
      "div",
      { className: `toast toast-${item.kind}`, role: "status" },
      h("span", null, item.text),
      closeBtn,
    );
  });
  mount(elToastRegion, ...nodes);
}

// -----------------------------
// 快照合并与服务端工具调用封装
// -----------------------------

function getEffectiveSettingsMeta(): readonly SettingMeta[] {
  const meta = state.snapshot?.settings_metadata;
  if (Array.isArray(meta) && meta.length > 0) {
    return meta.filter((item) => item && item.key && item.key !== "home_dir");
  }
  return FALLBACK_SETTINGS_METADATA;
}

function syncSettingsDraftFromSnapshot(forceReset = false): void {
  const current = state.snapshot?.settings ?? {};
  const metaList = getEffectiveSettingsMeta();
  if (forceReset) {
    state.dirtySettingKeys.clear();
  }
  for (const meta of metaList) {
    if (!forceReset && state.dirtySettingKeys.has(meta.key)) {
      continue;
    }
    const val = current[meta.key];
    state.settingsDraft[meta.key] = val === null || val === undefined ? "" : String(val);
  }
}

function syncBridgeCountdowns(bridge: BridgeStatus | null | undefined): void {
  state.countdownRefreshPending = false;
  if (bridge?.running && typeof bridge.remaining_seconds === "number" && bridge.remaining_seconds > 0) {
    state.bridgeDeadlineMs = Date.now() + bridge.remaining_seconds * 1000;
  } else {
    state.bridgeDeadlineMs = null;
  }
  if (
    typeof bridge?.lockout_remaining_seconds === "number" &&
    bridge.lockout_remaining_seconds > 0
  ) {
    state.lockoutDeadlineMs = Date.now() + bridge.lockout_remaining_seconds * 1000;
  } else {
    state.lockoutDeadlineMs = null;
  }
  if (bridge?.mode && !state.bridgeModeTouched) {
    state.selectedBridgeMode = normalizeBridgeMode(bridge.mode);
  } else if (bridge?.running && bridge?.mode) {
    state.selectedBridgeMode = normalizeBridgeMode(bridge.mode);
  }
}

function applySnapshot(incoming: AppSnapshot, options?: { resetSettingsDraft?: boolean }): void {
  const merged: AppSnapshot = {
    ...(state.snapshot ?? {}),
    ...incoming,
  };
  state.snapshot = merged;
  syncBridgeCountdowns(merged.bridge);
  syncSettingsDraftFromSnapshot(Boolean(options?.resetSettingsDraft));

  const targetSection = normalizeSection(incoming.section);
  if (targetSection) {
    state.activeSection = targetSection;
  }
  renderAll();
}

async function callAppTool<T extends object>(
  toolName: string,
  args: Record<string, unknown> = {},
): Promise<T> {
  if (!state.connected) {
    return {
      ok: false,
      error: "尚未与 MCP 宿主建立连接，请稍后重试或重新打开面板。",
    } as unknown as T;
  }
  if (state.hostCapabilities && state.hostCapabilities.serverTools === undefined) {
    // 某些宿主可能省略 serverTools 对象仍允许调用，仅在显式关闭时提示
  }
  try {
    const raw = await app.callServerTool({
      name: toolName,
      arguments: args,
    });
    return extractToolPayload<T>(raw);
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    return {
      ok: false,
      error: `调用服务端工具 ${toolName} 失败：${msg}`,
    } as unknown as T;
  }
}

async function runAction<T>(
  actionName: string,
  fn: () => Promise<T>,
): Promise<T | undefined> {
  if (state.busyAction) {
    return undefined;
  }
  state.busyAction = actionName;
  renderHeaderControls();
  renderMain();
  try {
    return await fn();
  } finally {
    state.busyAction = null;
    renderHeaderControls();
    renderMain();
  }
}

async function refreshSnapshot(options?: { silent?: boolean; resetSettingsDraft?: boolean }): Promise<void> {
  const data = await callAppTool<AppSnapshot>("app_get_snapshot", {});
  if (data.ok === false && data.error) {
    if (!options?.silent) {
      pushToast("danger", `刷新快照失败：${data.error}`);
    }
    return;
  }
  applySnapshot(data, { resetSettingsDraft: options?.resetSettingsDraft });
  if (!options?.silent) {
    pushToast("info", "已刷新最新脱敏运行快照。", 3000);
  }
}

// -----------------------------
// 业务操作处理器
// -----------------------------

async function handleVerifyCookies(): Promise<void> {
  await runAction("verify", async () => {
    const res = await callAppTool<VerifyCookiesResult>("app_verify_cookies", {});
    if (res.snapshot) {
      applySnapshot(res.snapshot);
    } else if (res.online_status && state.snapshot) {
      state.snapshot = { ...state.snapshot, online_status: res.online_status };
    }
    await refreshSnapshot({ silent: true });

    const valid = Boolean(
      res.cookie_valid ?? res.online_verified ?? res.online_status?.cookie_valid ?? res.online_status?.verified ?? res.ok,
    );
    if (res.verification_deferred) {
      pushToast("info", res.warning || "当前有进行中的请求，已暂缓强制重建并返回当前会话快照。");
    } else if (valid && res.ok !== false) {
      pushToast("success", "在线校验通过：副账号 Cookie 有效，已更新模型列表与额度信息。");
    } else {
      const reason =
        res.error ??
        res.online_error ??
        res.online_status?.error ??
        res.message ??
        "请检查本地 Cookie 是否完整或已过期。";
      pushToast("warning", `在线校验未通过：${reason}`);
    }
  });
}

async function handleImportClipboard(): Promise<void> {
  await runAction("import_clipboard", async () => {
    const res = await callAppTool<CookieImportResult>("app_import_cookies_clipboard", {
      allow_partial: state.importAllowPartial,
      clear_clipboard_after: state.clearClipboardAfter,
    });
    state.lastImportResult = res;
    await refreshSnapshot({ silent: true });

    if (res.ok && res.saved) {
      if (res.online_verified) {
        pushToast("success", "剪贴板 Cookie 已安全落盘并通过在线校验。");
      } else if (res.verification_deferred) {
        pushToast("info", "剪贴板 Cookie 已落盘，当前有请求执行中，在线校验将在空闲时自动完成。");
      } else {
        pushToast(
          "warning",
          `Cookie 已保存至本地，但在线校验未通过：${res.online_error || "请检查凭据有效性"}`,
        );
      }
    } else {
      pushToast("danger", `剪贴板导入失败：${res.error || res.message || "剪贴板为空或格式无法识别"}`);
    }
  });
}

async function handleImportFile(): Promise<void> {
  const filePath = state.filePathDraft.trim();
  if (!filePath) {
    pushToast("warning", "请先输入待导入的本地 Cookie 文件路径。");
    return;
  }
  await runAction("import_file", async () => {
    const res = await callAppTool<CookieImportResult>("app_import_cookies_file", {
      file_path: filePath,
      allow_partial: state.importAllowPartial,
    });
    state.lastImportResult = res;
    await refreshSnapshot({ silent: true });

    if (res.ok && res.saved) {
      if (res.online_verified) {
        pushToast("success", "本地文件 Cookie 已安全落盘并通过在线校验。");
      } else if (res.verification_deferred) {
        pushToast("info", "本地文件 Cookie 已落盘，在线校验已延迟至空闲时执行。");
      } else {
        pushToast(
          "warning",
          `Cookie 已保存至本地，但在线校验未通过：${res.online_error || "请检查凭据有效性"}`,
        );
      }
    } else {
      pushToast("danger", `文件导入失败：${res.error || res.message || "无法读取或解析目标文件"}`);
    }
  });
}

async function handleImportText(textarea: HTMLTextAreaElement): Promise<void> {
  const rawText = textarea.value.trim();
  if (!rawText) {
    pushToast("warning", "请先粘贴 Cookie / cURL / JSON 文本。");
    return;
  }
  await runAction("import_text", async () => {
    const res = await callAppTool<CookieImportResult>("app_import_cookies_text", {
      raw_text: rawText,
      allow_partial: state.importAllowPartial,
    });
    state.lastImportResult = res;
    // 成功写入后立即清空文本域，减少明文滞留
    if (res.ok && res.saved) {
      textarea.value = "";
    }
    await refreshSnapshot({ silent: true });

    if (res.ok && res.saved) {
      if (res.online_verified) {
        pushToast("success", "手动粘贴的 Cookie 已保存并通过在线校验（输入框已自动清空）。");
      } else if (res.verification_deferred) {
        pushToast("info", "Cookie 已保存，当前有请求执行中，在线校验将在空闲时完成。");
      } else {
        pushToast(
          "warning",
          `Cookie 已保存至本地，但在线校验未通过：${res.online_error || "请检查凭据有效性"}`,
        );
      }
    } else {
      pushToast("danger", `文本导入失败：${res.error || res.message || "格式校验未通过"}`);
    }
  });
}

async function handleClearCookies(): Promise<void> {
  await runAction("clear_cookies", async () => {
    const res = await callAppTool<ClearCookiesResult>("app_clear_cookies", {});
    state.clearCookiesConfirming = false;
    state.lastImportResult = null;
    await refreshSnapshot({ silent: true });
    if (res.ok) {
      const cacheCount = res.cache_files_removed ?? res.deleted_cache_count ?? 0;
      const detail =
        cacheCount > 0
          ? `已清除本地 cookies.json 与 ${cacheCount} 个缓存文件并重置客户端。`
          : res.message || "已清除本地 cookies.json 与缓存文件并重置客户端。";
      pushToast("success", detail);
    } else {
      pushToast("danger", `清除失败：${res.error || "未知错误"}`);
    }
  });
}

async function handleBridgeControl(action: "start" | "stop" | "set_mode", mode?: BridgeMode): Promise<void> {
  await runAction(`bridge_${action}`, async () => {
    const payload: Record<string, unknown> = { action };
    if (mode) {
      payload.mode = mode;
    }
    const res = await callAppTool<BridgeControlResult>("app_bridge_control", payload);
    if (res.bridge && state.snapshot) {
      state.snapshot = { ...state.snapshot, bridge: res.bridge };
      syncBridgeCountdowns(res.bridge);
    }
    await refreshSnapshot({ silent: true });

    if (res.ok) {
      if (action === "start") {
        pushToast("success", res.message || "扩展同步桥接通道已开启（仅监听 127.0.0.1）。");
      } else if (action === "stop") {
        pushToast("info", res.message || "扩展同步桥接通道已关闭。");
      } else {
        pushToast("info", `已更新通道关闭模式：${formatBridgeModeLabel(mode)}`);
      }
    } else {
      pushToast("danger", res.error || "操作同步通道失败。");
    }
  });
}

async function handleCopyPairingString(): Promise<void> {
  await runAction("copy_pairing", async () => {
    const res = await callAppTool<CopyPairingResult>("app_copy_pairing_string", {});
    if (res.ok) {
      const secs = typeof res.auto_clear_seconds === "number" && res.auto_clear_seconds > 0
        ? res.auto_clear_seconds
        : 60;
      state.clipboardClearDeadlineMs = Date.now() + secs * 1000;
      pushToast(
        "success",
        res.message || `配对串已由服务端写入系统剪贴板，若内容未变动将在 ${secs} 秒后自动清空。`,
      );
    } else {
      pushToast(
        "danger",
        `复制配对串失败：${res.error || "系统剪贴板不可用，请展开下方无头/远程兜底区临时查看。"}`,
      );
    }
  });
}

async function handleRevealPairingFallback(): Promise<void> {
  await runAction("reveal_pairing", async () => {
    const res = await callAppTool<PairingInfoResult>("app_get_pairing_info", {});
    if (res.ok) {
      const text =
        res.pairing_string ??
        res.pairing_json ??
        (res.payload
          ? JSON.stringify(res.payload)
          : res.url && res.token
            ? JSON.stringify({ v: 1, url: res.url, token: res.token })
            : "");
      if (text) {
        state.revealedPairingText = text;
        pushToast("warning", "已临时显示配对串（含鉴权 Token），复制到扩展后请立即点击「一键隐藏」。");
      } else {
        pushToast("danger", "服务端未返回有效配对串数据。");
      }
    } else {
      pushToast("danger", `获取配对串失败：${res.error || "未知错误"}`);
    }
  });
}

async function handleRotateBridgeToken(): Promise<void> {
  await runAction("rotate_token", async () => {
    // 轮换前立即清空已显示的旧配对串
    state.revealedPairingText = null;
    state.clipboardClearDeadlineMs = null;
    const res = await callAppTool<BridgeControlResult>("app_rotate_bridge_token", {});
    state.rotateTokenConfirming = false;
    if (res.bridge && state.snapshot) {
      state.snapshot = { ...state.snapshot, bridge: res.bridge };
      syncBridgeCountdowns(res.bridge);
    }
    await refreshSnapshot({ silent: true });

    if (res.ok) {
      pushToast("success", "已轮换桥接 Token，旧扩展配对已失效，请重新复制配对串到浏览器扩展。");
    } else {
      pushToast("danger", `轮换 Token 失败：${res.error || "未知错误"}`);
    }
  });
}

async function handleSaveSettings(): Promise<void> {
  const metaList = getEffectiveSettingsMeta();
  const keysToSubmit =
    state.dirtySettingKeys.size > 0
      ? Array.from(state.dirtySettingKeys)
      : [];

  if (keysToSubmit.length === 0) {
    pushToast("info", "当前参数未发生变更，无需保存。");
    return;
  }

  const updates: Record<string, unknown> = {};
  for (const key of keysToSubmit) {
    if (key === "home_dir") {
      continue;
    }
    const meta = metaList.find((m) => m.key === key);
    if (!meta) {
      continue;
    }
    const raw = (state.settingsDraft[key] ?? "").trim();
    if (meta.type === "int" || meta.type === "integer") {
      if (raw === "") {
        pushToast("warning", `「${meta.label}」不能为空。`);
        return;
      }
      const parsed = Number(raw);
      if (!Number.isInteger(parsed)) {
        pushToast("warning", `「${meta.label}」必须为整数。`);
        return;
      }
      if (typeof meta.min === "number" && parsed < meta.min) {
        pushToast("warning", `「${meta.label}」不能小于 ${meta.min}。`);
        return;
      }
      if (typeof meta.max === "number" && parsed > meta.max) {
        pushToast("warning", `「${meta.label}」不能大于 ${meta.max}。`);
        return;
      }
      updates[key] = parsed;
    } else if (meta.type === "float" || meta.type === "number") {
      if (raw === "") {
        pushToast("warning", `「${meta.label}」不能为空。`);
        return;
      }
      const parsed = Number(raw);
      if (!Number.isFinite(parsed)) {
        pushToast("warning", `「${meta.label}」必须为有效数字。`);
        return;
      }
      if (typeof meta.min === "number" && parsed < meta.min) {
        pushToast("warning", `「${meta.label}」不能小于 ${meta.min}。`);
        return;
      }
      if (typeof meta.max === "number" && parsed > meta.max) {
        pushToast("warning", `「${meta.label}」不能大于 ${meta.max}。`);
        return;
      }
      updates[key] = parsed;
    } else if (meta.type === "boolean") {
      updates[key] = raw === "true" || raw === "1";
    } else {
      updates[key] = raw === "" ? null : raw;
    }
  }

  await runAction("save_settings", async () => {
    const res = await callAppTool<SaveSettingsResult>("app_save_settings", { updates });
    state.lastSaveSettingsResult = res;
    if (res.ok) {
      state.dirtySettingKeys.clear();
      await refreshSnapshot({ silent: true, resetSettingsDraft: true });
      pushToast("success", res.message || "运行参数已保存，请查看下方生效级别明细。");
    } else {
      pushToast("danger", `保存参数失败：${res.error || "参数校验未通过"}`);
    }
  });
}

async function handleSendStatusInChat(): Promise<void> {
  if (!state.hostCapabilities?.message) {
    return;
  }
  await runAction("send_chat_status", async () => {
    try {
      // 仅发送静态非敏感指令，绝不携带任何 Cookie / Token / 指纹
      await app.sendMessage({
        role: "user",
        content: [{ type: "text", text: "请调用 gemini-web 的 status 工具检查当前运行状态。" }],
      });
      pushToast("info", "已在当前对话发送状态检查请求。");
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      pushToast("warning", `发送到对话失败：${msg}`);
    }
  });
}

// -----------------------------
// 顶部状态条与 Tab 渲染
// -----------------------------

function getOnlineStateInfo(online: OnlineStatus | null | undefined): {
  kind: "success" | "warning" | "danger" | "neutral";
  label: string;
} {
  if (!online) {
    return { kind: "neutral", label: "尚未在线验证" };
  }
  const explicitState = (online.state ?? "").toLowerCase();
  if (explicitState === "failed" || online.error_code || online.error) {
    if (online.cookie_valid === true || online.verified === true) {
      return { kind: "warning", label: "有效（存在警告）" };
    }
    return { kind: "danger", label: "在线验证失败" };
  }
  if (online.cookie_valid === true || online.verified === true || explicitState === "valid") {
    if (online.pending_reload || online.client_dirty) {
      return { kind: "warning", label: "有效（待空闲重建）" };
    }
    return { kind: "success", label: "在线有效" };
  }
  return { kind: "neutral", label: "尚未在线验证" };
}

function renderHeaderControls(): void {
  const version = state.snapshot?.version || "1.2.0";
  elHeaderVersion.textContent = `v${version}`;

  const isBusy = state.busyAction !== null;
  btnHeaderRefresh.disabled = isBusy || !state.connected;
  btnHeaderVerify.disabled = isBusy || !state.connected;
  btnHeaderRefresh.textContent = state.busyAction === "refresh" ? "刷新中…" : "刷新快照";
  btnHeaderVerify.textContent = state.busyAction === "verify" ? "校验中…" : "立即在线校验";

  // Tab 激活态与状态指示点
  const tabs = document.querySelectorAll<HTMLButtonElement>(".tab-btn[data-section]");
  tabs.forEach((btn) => {
    const sec = btn.dataset.section as SectionId;
    const active = sec === state.activeSection;
    btn.classList.toggle("is-active", active);
    btn.setAttribute("aria-selected", active ? "true" : "false");
  });

  const local = state.snapshot?.cookies_local;
  const localSummary = extractLocalSummary(local);
  const onlineInfo = getOnlineStateInfo(state.snapshot?.online_status);
  const bridge = state.snapshot?.bridge;
  const envOverrideCount = Object.keys(state.snapshot?.env_overrides ?? {}).length;

  setDot("dot-diagnostics", onlineInfo.kind);
  setDot(
    "dot-cookies",
    !local?.exists
      ? "danger"
      : local.valid === false || local.error
        ? "danger"
        : localSummary.has_osid === false
          ? "warning"
          : "success",
  );
  setDot(
    "dot-bridge",
    bridge?.lockout_remaining_seconds && bridge.lockout_remaining_seconds > 0
      ? "danger"
      : bridge?.running
        ? "success"
        : "neutral",
  );
  setDot("dot-settings", envOverrideCount > 0 ? "info" : "neutral");

  // 顶部紧凑状态条
  const localBadge = !local
    ? h("span", { className: "badge badge-neutral" }, "加载中")
    : !local.exists
      ? h("span", { className: "badge badge-danger" }, "未导入")
      : local.valid === false || local.error
        ? h("span", { className: "badge badge-danger" }, "解析异常")
        : localSummary.has_osid === false
          ? h("span", { className: "badge badge-warning" }, "缺少 OSID")
          : h("span", { className: "badge badge-success" }, "本地完整");

  const onlineBadge = h("span", { className: `badge badge-${onlineInfo.kind}` }, onlineInfo.label);

  const bridgeRemainingSpan = bridge?.running && state.bridgeDeadlineMs
    ? h(
        "span",
        { className: "mono", "data-live-bridge-remaining": "true" },
        ` (${formatCountdown((state.bridgeDeadlineMs - Date.now()) / 1000)})`,
      )
    : null;

  const bridgeBadge = !bridge
    ? h("span", { className: "badge badge-neutral" }, "默认关闭")
    : bridge.lockout_remaining_seconds && bridge.lockout_remaining_seconds > 0
      ? h("span", { className: "badge badge-danger" }, "失败锁定中")
      : bridge.running
        ? h("span", { className: "badge badge-success" }, "监听中", bridgeRemainingSpan)
        : h("span", { className: "badge badge-neutral" }, "已关闭");

  const fp = localSummary.session_fingerprint || state.snapshot?.online_status?.session_fingerprint;

  mount(
    elStatusStrip,
    h("span", { className: "status-chip" }, "本地 Cookie:", localBadge),
    h("span", { className: "status-sep", "aria-hidden": "true" }, "|"),
    h("span", { className: "status-chip" }, "在线状态:", onlineBadge),
    h("span", { className: "status-sep", "aria-hidden": "true" }, "|"),
    h("span", { className: "status-chip" }, "扩展通道:", bridgeBadge),
    fp
      ? h(
          "span",
          { className: "status-chip" },
          h("span", { className: "status-sep", "aria-hidden": "true" }, "|"),
          "会话指纹:",
          h("span", { className: "code-pill" }, fp),
        )
      : null,
  );
}

function setDot(id: string, kind: "success" | "warning" | "danger" | "info" | "neutral"): void {
  const el = document.getElementById(id);
  if (!el) {
    return;
  }
  el.className = kind === "neutral" ? "tab-dot" : `tab-dot is-${kind}`;
}

// -----------------------------
// 分区 ①：认证与运行诊断
// -----------------------------

function renderDiagnosticsSection(snap: AppSnapshot): HTMLElement[] {
  const local = snap.cookies_local;
  const localSummary = extractLocalSummary(local);
  const online = snap.online_status;
  const onlineInfo = getOnlineStateInfo(online);
  const limits = snap.local_limits ?? {};
  const lastErr = formatLastError(limits.last_error);

  // 1) 本地 cookies.json 状态卡片
  const localBadge = !local?.exists
    ? h("span", { className: "badge badge-danger" }, "文件不存在")
    : local.valid === false || local.error
      ? h("span", { className: "badge badge-danger" }, "校验失败")
      : localSummary.has_osid === false
        ? h("span", { className: "badge badge-warning" }, "完整度不足")
        : h("span", { className: "badge badge-success" }, "本地解析正常");

  const completenessPills = local?.exists
    ? h(
        "div",
        { className: "pill-group" },
        h(
          "span",
          { className: `badge ${localSummary.has_1psid ? "badge-success" : "badge-danger"}` },
          `${localSummary.has_1psid ? "✓" : "✕"} __Secure-1PSID`,
        ),
        h(
          "span",
          {
            className: `badge ${
              localSummary.has_osid || localSummary.has_secure_osid
                ? "badge-success"
                : "badge-warning"
            }`,
          },
          `${localSummary.has_osid || localSummary.has_secure_osid ? "✓" : "!"} OSID / __Secure-OSID`,
        ),
        h(
          "span",
          { className: `badge ${localSummary.has_1psidts ? "badge-success" : "badge-neutral"}` },
          `${localSummary.has_1psidts ? "✓" : "·"} __Secure-1PSIDTS`,
        ),
      )
    : h("p", { className: "muted" }, "尚未导入副账号 cookies.json，请前往「Cookie 管理」或开启「扩展同步通道」。");

  const localWarnings = local?.warnings ?? [];
  const localCard = h(
    "section",
    { className: "card" },
    h(
      "div",
      { className: "card-header" },
      h(
        "div",
        null,
        h("h2", { className: "card-title" }, "本地 cookies.json 状态"),
        h("p", { className: "card-desc" }, "纯本地脱敏解析结果，不消耗网络请求"),
      ),
      localBadge,
    ),
    completenessPills,
    h(
      "dl",
      { className: "kv-list" },
      h("dt", null, "文件路径"),
      h("dd", { className: "mono" }, local?.path || local?.cookies_file || snap.cookies_file || "—"),
      h("dt", null, "16 位会话指纹"),
      h(
        "dd",
        null,
        localSummary.session_fingerprint
          ? h("span", { className: "code-pill" }, localSummary.session_fingerprint)
          : h("span", { className: "muted" }, "—（缺 __Secure-1PSID 或未导入）"),
      ),
      h("dt", null, "白名单 Cookie 数"),
      h(
        "dd",
        null,
        typeof localSummary.cookie_count === "number" ? `${localSummary.cookie_count} 项` : "—",
      ),
      h("dt", null, "文件大小 / 更新"),
      h(
        "dd",
        null,
        local?.exists
          ? `${formatBytes(local.size ?? local.size_bytes)} · ${formatDateTime(local.mtime ?? local.updated_at)}`
          : "—",
      ),
    ),
    local?.error
      ? h(
          "div",
          { className: "callout callout-danger" },
          h("p", { className: "callout-title" }, "本地解析错误"),
          h("span", null, local.error),
        )
      : null,
    localWarnings.length > 0
      ? h(
          "div",
          { className: "callout callout-warning" },
          h("p", { className: "callout-title" }, "本地完整度警告"),
          h(
            "ul",
            { className: "warning-list" },
            ...localWarnings.map((w) => h("li", null, w)),
          ),
        )
      : null,
  );

  // 2) 在线验证状态卡片
  const btnVerifyNow = h(
    "button",
    {
      type: "button",
      className: "btn btn-primary btn-sm",
      disabled: state.busyAction !== null || !state.connected,
    },
    state.busyAction === "verify" ? "正在在线校验…" : "立即在线校验",
  );
  btnVerifyNow.addEventListener("click", () => void handleVerifyCookies());

  const btnRefreshNow = h(
    "button",
    {
      type: "button",
      className: "btn btn-secondary btn-sm",
      disabled: state.busyAction !== null || !state.connected,
    },
    state.busyAction === "refresh" ? "刷新中…" : "刷新快照",
  );
  btnRefreshNow.addEventListener("click", () => {
    void runAction("refresh", () => refreshSnapshot());
  });

  // 仅在宿主支持对话 message 能力时显示（global 视图自动隐藏）
  let btnSendStatusChat: HTMLButtonElement | null = null;
  if (state.hostCapabilities?.message) {
    btnSendStatusChat = h(
      "button",
      {
        type: "button",
        className: "btn btn-secondary btn-sm",
        disabled: state.busyAction !== null || !state.connected,
      },
      "在对话中执行 status",
    );
    btnSendStatusChat.addEventListener("click", () => void handleSendStatusInChat());
  }

  const onlineCard = h(
    "section",
    { className: "card" },
    h(
      "div",
      { className: "card-header" },
      h(
        "div",
        null,
        h("h2", { className: "card-title" }, "在线验证状态"),
        h("p", { className: "card-desc" }, "向 gemini.google.com 握手校验账号与可用模型"),
      ),
      h("span", { className: `badge badge-${onlineInfo.kind}` }, onlineInfo.label),
    ),
    h(
      "dl",
      { className: "kv-list" },
      h("dt", null, "账号状态"),
      h("dd", null, online?.account_status || "尚未校验"),
      h("dt", null, "套餐等级 (Tier)"),
      h("dd", null, formatTierLabel(online?.tier) || "—"),
      h("dt", null, "凭据来源"),
      h("dd", { className: "mono" }, online?.cookie_source || "—"),
      h("dt", null, "在线校验时间"),
      h("dd", null, formatDateTime(online?.verified_at ?? online?.checked_at)),
    ),
    online?.pending_reload || online?.client_dirty
      ? h(
          "div",
          { className: "callout callout-info" },
          "检测到配置或 Cookie 已变更，客户端将在下次空闲请求或点击「立即在线校验」时自动重建。",
        )
      : null,
    online?.error
      ? h(
          "div",
          { className: "callout callout-danger" },
          h(
            "p",
            { className: "callout-title" },
            online.error_code ? `在线验证失败 (${online.error_code})` : "在线验证失败",
          ),
          h("span", null, online.error),
        )
      : null,
    h("div", { className: "btn-row" }, btnVerifyNow, btnRefreshNow, btnSendStatusChat),
  );

  // 3) 可用模型列表卡片
  const models: AvailableModel[] = Array.isArray(online?.available_models)
    ? online.available_models
    : [];

  const modelsContent =
    models.length === 0
      ? h(
          "div",
          { className: "empty-state" },
          "暂无已发现模型记录。请导入有效 Cookie 并点击「立即在线校验」获取当前副账号可用模型列表。",
        )
      : h(
          "div",
          { className: "table-wrap" },
          h(
            "table",
            { className: "data-table" },
            h(
              "thead",
              null,
              h(
                "tr",
                null,
                h("th", null, "语义档位"),
                h("th", null, "模型名称"),
                h("th", null, "Model ID"),
                h("th", null, "状态"),
              ),
            ),
            h(
              "tbody",
              null,
              ...models.map((m) =>
                h(
                  "tr",
                  null,
                  h(
                    "td",
                    null,
                    h(
                      "span",
                      { className: "badge badge-info" },
                      m.semantic_tier || "default",
                    ),
                  ),
                  h(
                    "td",
                    null,
                    h("div", null, m.display_name || m.model_name || "—"),
                    m.model_name && m.display_name && m.model_name !== m.display_name
                      ? h("div", { className: "muted mono" }, m.model_name)
                      : null,
                  ),
                  h("td", { className: "mono" }, m.model_id || "—"),
                  h(
                    "td",
                    null,
                    h(
                      "div",
                      { className: "pill-group" },
                      h(
                        "span",
                        {
                          className: `badge ${m.is_available !== false ? "badge-success" : "badge-danger"}`,
                        },
                        m.is_available !== false ? "可用" : "不可用",
                      ),
                      m.advanced_only
                        ? h("span", { className: "badge badge-warning" }, "高级版")
                        : null,
                    ),
                  ),
                ),
              ),
            ),
          ),
        );

  const modelsCard = h(
    "section",
    { className: "card" },
    h(
      "div",
      { className: "card-header" },
      h(
        "div",
        null,
        h("h2", { className: "card-title" }, "可用模型列表"),
        h("p", { className: "card-desc" }, "支持通过语义档位（flash / pro / thinking / auto）或精确模型名路由，绝不静默降级"),
      ),
      h("span", { className: "badge badge-neutral" }, `${models.length} 个模型`),
    ),
    modelsContent,
  );

  // 4) 本地限流余量、上游额度与任务计数卡片
  const askUsed = Number(limits.ask_chat_used ?? 0);
  const askLimit = Number(limits.ask_chat_limit ?? 0);
  const drUsed = Number(limits.deep_research_used ?? 0);
  const drLimit = Number(limits.deep_research_limit ?? 0);

  const upstreamEntries: Array<[string, string]> = [];
  if (online?.quotas && typeof online.quotas === "object") {
    for (const [k, v] of Object.entries(online.quotas)) {
      upstreamEntries.push([`quotas.${k}`, formatCompactValue(v)]);
    }
  }
  if (online?.usage_info && typeof online.usage_info === "object") {
    for (const [k, v] of Object.entries(online.usage_info)) {
      upstreamEntries.push([`usage.${k}`, formatCompactValue(v)]);
    }
  }
  if (online?.abuse_status !== undefined && online?.abuse_status !== null) {
    upstreamEntries.push(["abuse_status", formatCompactValue(online.abuse_status)]);
  }

  const runtimeCard = h(
    "section",
    { className: "card" },
    h(
      "div",
      { className: "card-header" },
      h(
        "div",
        null,
        h("h2", { className: "card-title" }, "限流余量、会话与任务状态"),
        h(
          "p",
          { className: "card-desc" },
          `统计日期：${limits.date || "今日"} · 最小请求间隔 ${limits.min_interval_seconds ?? "—"} 秒`,
        ),
      ),
    ),
    h(
      "div",
      { className: "metric-grid" },
      h(
        "div",
        { className: "metric-box" },
        h("span", { className: "metric-label" }, "活跃持久化会话"),
        h("span", { className: "metric-value" }, String(snap.active_sessions_count ?? 0)),
      ),
      h(
        "div",
        { className: "metric-box" },
        h("span", { className: "metric-label" }, "进行中 Deep Research"),
        h("span", { className: "metric-value" }, String(snap.pending_tasks_count ?? 0)),
      ),
      h(
        "div",
        { className: "metric-box" },
        h("span", { className: "metric-label" }, "已完成 Deep Research"),
        h("span", { className: "metric-value" }, String(snap.completed_tasks_count ?? 0)),
      ),
    ),
    renderQuotaBar("今日问答 / 会话软上限（ask + chat）", askUsed, askLimit),
    renderQuotaBar("今日 Deep Research 软上限", drUsed, drLimit),
    upstreamEntries.length > 0
      ? h(
          "div",
          { className: "callout" },
          h("p", { className: "callout-title" }, "上游额度与账号指标"),
          h(
            "dl",
            { className: "kv-list" },
            ...upstreamEntries.flatMap(([k, v]) => [
              h("dt", { className: "mono" }, k),
              h("dd", { className: "mono" }, v),
            ]),
          ),
        )
      : null,
    lastErr
      ? h(
          "div",
          { className: "callout callout-danger" },
          h(
            "p",
            { className: "callout-title" },
            `最近错误 [${lastErr.code}]${lastErr.time ? ` · ${lastErr.time}` : ""}`,
          ),
          h("span", null, lastErr.message),
        )
      : h("p", { className: "muted" }, "最近无运行错误记录。"),
  );

  return [h("div", { className: "grid-2" }, localCard, onlineCard), modelsCard, runtimeCard];
}

function renderQuotaBar(label: string, used: number, limit: number): HTMLElement {
  const safeLimit = Math.max(0, limit);
  const remaining = Math.max(0, safeLimit - used);
  const pct = safeLimit === 0 ? 100 : Math.min(100, Math.round((used / safeLimit) * 100));
  const fillClass =
    pct >= 95 ? "progress-fill is-danger" : pct >= 75 ? "progress-fill is-warn" : "progress-fill";

  return h(
    "div",
    { className: "quota-row" },
    h(
      "div",
      { className: "quota-header" },
      h("span", null, label),
      h("span", { className: "mono" }, `${used} / ${safeLimit}（剩余 ${remaining}）`),
    ),
    h("div", { className: "progress-track" }, h("div", { className: fillClass, style: `width: ${pct}%` })),
  );
}

// -----------------------------
// 分区 ②：Cookie 导入与管理
// -----------------------------

function renderCookiesSection(snap: AppSnapshot): HTMLElement[] {
  const isBusy = state.busyAction !== null || !state.connected;
  const auditNoticeText = extractAuditNoticeText(snap.audit_notice);

  // 顶部安全隔离提示
  const isolationBanner = h(
    "div",
    { className: "callout callout-info" },
    h("p", { className: "callout-title" }, "专用副账号隔离与零明文原则"),
    h(
      "span",
      null,
      "请仅导入专用副账号在独立浏览器 Profile 或 Firefox 容器中登录 gemini.google.com 获得的 Cookie。服务端落盘后自动在线校验，界面与日志绝不回显任何 Cookie 明文。",
    ),
  );

  // 主推荐：服务端直读剪贴板
  const cbClearAfter = h("input", {
    type: "checkbox",
    checked: state.clearClipboardAfter,
  }) as HTMLInputElement;
  cbClearAfter.addEventListener("change", () => {
    state.clearClipboardAfter = cbClearAfter.checked;
  });

  const btnImportClip = h(
    "button",
    {
      type: "button",
      className: "btn btn-primary",
      disabled: isBusy,
    },
    state.busyAction === "import_clipboard" ? "正在读取剪贴板并导入…" : "从本机剪贴板安全导入",
  );
  btnImportClip.addEventListener("click", () => void handleImportClipboard());

  const clipboardCard = h(
    "section",
    { className: "card card-primary" },
    h(
      "div",
      { className: "card-header" },
      h(
        "div",
        null,
        h("h2", { className: "card-title" }, "方式一：从本机剪贴板安全导入"),
        h(
          "p",
          { className: "card-desc" },
          "Cookie 明文由本机 Python 服务端直接读取，完全不经过面板 iframe 与 MCP 工具参数。",
        ),
      ),
      h("span", { className: "badge badge-success" }, "推荐 · 零明文经面板"),
    ),
    h(
      "p",
      { className: "muted" },
      "支持：配套扩展「复制标准 JSON」、浏览器 DevTools「Copy as cURL (bash/cmd)」、Raw Request Headers、Cookie-Editor JSON 与裸 Cookie 串。",
    ),
    h(
      "label",
      { className: "checkbox-row" },
      cbClearAfter,
      h("span", null, "导入成功后自动清空本机系统剪贴板（默认推荐开启）"),
    ),
    h("div", { className: "btn-row" }, btnImportClip),
  );

  // 次选方式 A：本地文件路径直读
  const inputFilePath = h("input", {
    type: "text",
    className: "input mono",
    value: state.filePathDraft,
    placeholder: "输入本机 Cookie 文件路径，如 C:\\Users\\...\\gemini-web-cookies-export.json",
    autocomplete: "off",
    spellcheck: "false",
  }) as HTMLInputElement;
  inputFilePath.addEventListener("input", () => {
    state.filePathDraft = inputFilePath.value;
  });

  const btnImportFile = h(
    "button",
    {
      type: "button",
      className: "btn btn-secondary",
      disabled: isBusy,
    },
    state.busyAction === "import_file" ? "正在读取文件…" : "从文件安全导入",
  );
  btnImportFile.addEventListener("click", () => void handleImportFile());

  const fileCard = h(
    "section",
    { className: "card" },
    h(
      "div",
      { className: "card-header" },
      h(
        "div",
        null,
        h("h2", { className: "card-title" }, "方式二：本地文件路径直读导入"),
        h("p", { className: "card-desc" }, "仅向服务端传递文件路径，Cookie 明文直接在服务端本地读取解析。"),
      ),
      h("span", { className: "badge badge-info" }, "次选 · 零明文经面板"),
    ),
    h("div", { className: "input-row" }, inputFilePath, btnImportFile),
  );

  // 次选方式 B：折叠区手动粘贴文本（强制显著风险提示）
  const textareaRaw = h("textarea", {
    className: "textarea",
    placeholder: "在此粘贴 cURL / Raw Headers / Cookie-Editor JSON / 裸 Cookie 串…",
    autocomplete: "off",
    spellcheck: "false",
  }) as HTMLTextAreaElement;

  const btnImportText = h(
    "button",
    {
      type: "button",
      className: "btn btn-secondary",
      disabled: isBusy,
    },
    state.busyAction === "import_text" ? "正在解析导入…" : "解析并导入文本",
  );
  btnImportText.addEventListener("click", () => void handleImportText(textareaRaw));

  const btnClearTextarea = h(
    "button",
    { type: "button", className: "btn btn-secondary btn-sm" },
    "清空输入框",
  );
  btnClearTextarea.addEventListener("click", () => {
    textareaRaw.value = "";
  });

  const manualDetails = h(
    "details",
    { className: "collapsible", open: state.manualTextOpen },
    h(
      "summary",
      null,
      h(
        "span",
        { className: "pill-group" },
        "方式三：手动粘贴 Cookie / cURL / JSON 文本",
        h("span", { className: "badge badge-warning" }, "仅应急使用 · 含审计风险"),
      ),
    ),
    h(
      "div",
      { className: "collapsible-body" },
      h(
        "div",
        { className: "callout callout-danger" },
        h("p", { className: "callout-title" }, "安全风险警告：工具参数可能被宿主审计或留存"),
        h("span", null, auditNoticeText),
      ),
      textareaRaw,
      h("div", { className: "btn-row" }, btnImportText, btnClearTextarea),
    ),
  ) as HTMLDetailsElement;
  manualDetails.addEventListener("toggle", () => {
    state.manualTextOpen = manualDetails.open;
  });

  // 高级选项：允许缺少 OSID 时仍写入
  const cbAllowPartial = h("input", {
    type: "checkbox",
    checked: state.importAllowPartial,
  }) as HTMLInputElement;
  cbAllowPartial.addEventListener("change", () => {
    state.importAllowPartial = cbAllowPartial.checked;
  });

  const advancedCard = h(
    "section",
    { className: "card" },
    h(
      "label",
      { className: "checkbox-row" },
      cbAllowPartial,
      h(
        "span",
        null,
        "允许缺少 OSID / __Secure-OSID 时仍写入本地 cookies.json（不推荐：可能导致访问 gemini.google.com/app 跳转登录页）",
      ),
    ),
  );

  // 最近一次导入结果卡片（清晰区分「已本地保存」与「在线校验结果」，零明文）
  const resultNode = state.lastImportResult ? renderImportResultCard(state.lastImportResult) : null;

  // 危险操作：清除本地 Cookie 与缓存（页内二次确认，禁止 window.confirm）
  const clearNodes: HTMLElement[] = [];
  if (!state.clearCookiesConfirming) {
    const btnAskClear = h(
      "button",
      { type: "button", className: "btn btn-danger", disabled: isBusy },
      "清除本地 Cookie 与缓存",
    );
    btnAskClear.addEventListener("click", () => {
      state.clearCookiesConfirming = true;
      renderMain();
    });
    clearNodes.push(h("div", { className: "btn-row" }, btnAskClear));
  } else {
    const btnConfirmClear = h(
      "button",
      { type: "button", className: "btn btn-danger-solid btn-sm", disabled: isBusy },
      state.busyAction === "clear_cookies" ? "正在清除…" : "确认永久清除",
    );
    btnConfirmClear.addEventListener("click", () => void handleClearCookies());

    const btnCancelClear = h(
      "button",
      { type: "button", className: "btn btn-secondary btn-sm", disabled: isBusy },
      "取消",
    );
    btnCancelClear.addEventListener("click", () => {
      state.clearCookiesConfirming = false;
      renderMain();
    });

    clearNodes.push(
      h(
        "div",
        { className: "confirm-bar" },
        h(
          "strong",
          null,
          "二次确认：将删除本地 cookies.json 与全部 .cached_cookies_*.json 缓存，并关闭当前 Gemini 客户端会话。此操作不可撤销。",
        ),
        h("div", { className: "btn-row" }, btnConfirmClear, btnCancelClear),
      ),
    );
  }

  const dangerCard = h(
    "section",
    { className: "card card-danger" },
    h(
      "div",
      { className: "card-header" },
      h(
        "div",
        null,
        h("h2", { className: "card-title" }, "危险操作：清除凭据与缓存"),
        h("p", { className: "card-desc" }, "切换副账号或停用服务时，可一键清除本地存储的 Cookie 文件与轮换缓存。"),
      ),
      h("span", { className: "badge badge-danger" }, "需二次确认"),
    ),
    ...clearNodes,
  );

  return [
    isolationBanner,
    clipboardCard,
    fileCard,
    manualDetails,
    advancedCard,
    ...(resultNode ? [resultNode] : []),
    dangerCard,
  ];
}

function renderImportResultCard(res: CookieImportResult): HTMLElement {
  const summary = res.summary ?? {};
  const savedOk = Boolean(res.saved);
  const onlineOk = Boolean(res.online_verified);
  const deferred = Boolean(res.verification_deferred);

  const localBox = h(
    "div",
    { className: `callout ${savedOk ? "callout-success" : "callout-danger"}` },
    h(
      "p",
      { className: "callout-title" },
      savedOk ? "1. 本地保存：已安全写入 cookies.json" : "1. 本地保存：未写入",
    ),
    savedOk
      ? h(
          "dl",
          { className: "kv-list" },
          h("dt", null, "识别格式"),
          h("dd", { className: "mono" }, res.detected_format || "—"),
          h("dt", null, "会话指纹"),
          h("dd", { className: "mono" }, summary.session_fingerprint || summary.fingerprint || "—"),
          h("dt", null, "白名单项数"),
          h("dd", null, typeof summary.cookie_count === "number" ? `${summary.cookie_count} 项` : "—"),
          h("dt", null, "OSID 完整度"),
          h("dd", null, summary.has_osid || summary.has_secure_osid ? "已包含" : "缺失"),
          ...(res.clipboard_cleared !== undefined && res.clipboard_cleared !== null
            ? [
                h("dt", null, "剪贴板清理"),
                h("dd", null, res.clipboard_cleared ? "已自动清空" : "未清空"),
              ]
            : []),
        )
      : h("span", null, res.error || res.message || "解析或校验未通过，原文件未被覆盖。"),
  );

  const onlineBoxClass = !savedOk
    ? "callout"
    : onlineOk
      ? "callout callout-success"
      : deferred
        ? "callout callout-info"
        : "callout callout-warning";

  const onlineBoxTitle = !savedOk
    ? "2. 在线校验：未执行"
    : onlineOk
      ? "2. 在线校验：通过（立即可用）"
      : deferred
        ? "2. 在线校验：已延迟至空闲执行"
        : "2. 在线校验：未通过（本地已保存）";

  const tierText = formatTierLabel(res.online_status?.tier);
  const onlineBoxDetail = !savedOk
    ? "本地校验失败，未发起上游握手。"
    : onlineOk
      ? `账号状态：${res.online_status?.account_status || "AVAILABLE"}${
          tierText ? ` · Tier: ${tierText}` : ""
        }`
      : deferred
        ? "当前存在进行中的问答或 Deep Research 请求，系统将在空闲时自动重载并校验，不会打断当前任务。"
        : res.online_error || res.online_status?.error || "本地文件已落盘，但上游鉴权失败，请检查副账号会话是否仍在线。";

  const onlineBox = h(
    "div",
    { className: onlineBoxClass },
    h("p", { className: "callout-title" }, onlineBoxTitle),
    h("span", null, onlineBoxDetail),
  );

  const warnings = res.warnings ?? [];
  return h(
    "section",
    { className: "card" },
    h(
      "div",
      { className: "card-header" },
      h("h2", { className: "card-title" }, "最近一次导入结果（脱敏）"),
      h("span", { className: "badge badge-neutral" }, "零明文回显"),
    ),
    h("div", { className: "result-split" }, localBox, onlineBox),
    warnings.length > 0
      ? h(
          "div",
          { className: "callout callout-warning" },
          h("p", { className: "callout-title" }, "校验警告"),
          h(
            "ul",
            { className: "warning-list" },
            ...warnings.map((w) => h("li", null, w)),
          ),
        )
      : null,
  );
}

// -----------------------------
// 分区 ③：扩展同步通道与配对
// -----------------------------

function renderBridgeSection(snap: AppSnapshot): HTMLElement[] {
  const isBusy = state.busyAction !== null || !state.connected;
  const bridge = snap.bridge;
  const running = Boolean(bridge?.running);
  const host = bridge?.host || "127.0.0.1";
  const port = bridge?.bound_port ?? bridge?.port ?? Number(snap.settings?.bridge_port ?? 18971);
  const listenUrl = bridge?.url || `http://${host}:${port}`;
  const currentMode = normalizeBridgeMode(bridge?.mode ?? state.selectedBridgeMode);
  const lockoutRem = state.lockoutDeadlineMs
    ? Math.max(0, (state.lockoutDeadlineMs - Date.now()) / 1000)
    : Number(bridge?.lockout_remaining_seconds ?? 0);
  const isLocked = lockoutRem > 0;

  // 1) 通道状态卡片
  const statusBadge = isLocked
    ? h("span", { className: "badge badge-danger" }, "鉴权失败锁定中")
    : running
      ? h("span", { className: "badge badge-success" }, "正在监听 127.0.0.1")
      : h("span", { className: "badge badge-neutral" }, "已关闭（默认安全态）");

  const remainingNode =
    running && state.bridgeDeadlineMs
      ? h(
          "span",
          { className: "code-pill", "data-live-bridge-remaining": "true" },
          formatCountdown((state.bridgeDeadlineMs - Date.now()) / 1000),
        )
      : running && currentMode === "manual"
        ? h("span", null, "手动常驻（不自动超时）")
        : running && currentMode === "once"
          ? h("span", null, "首次同步成功后立即关闭")
          : h("span", { className: "muted" }, "—");

  const statusCard = h(
    "section",
    { className: "card" },
    h(
      "div",
      { className: "card-header" },
      h(
        "div",
        null,
        h("h2", { className: "card-title" }, "本机扩展同步通道状态"),
        h(
          "p",
          { className: "card-desc" },
          "默认关闭、按需开启，仅监听本机 127.0.0.1，严格校验 Host / 扩展 Origin 与 Bearer Token，且只写不读。",
        ),
      ),
      statusBadge,
    ),
    h(
      "dl",
      { className: "kv-list" },
      h("dt", null, "监听地址"),
      h("dd", { className: "mono" }, listenUrl),
      h("dt", null, "当前关闭模式"),
      h("dd", null, formatBridgeModeLabel(currentMode)),
      h("dt", null, "自动关闭倒计时"),
      h("dd", null, remainingNode),
      h("dt", null, "Token 指纹"),
      h(
        "dd",
        null,
        bridge?.token_fingerprint
          ? h(
              "span",
              { className: "pill-group" },
              h("span", { className: "code-pill" }, bridge.token_fingerprint),
              bridge.token_rotated_at
                ? h("span", { className: "muted" }, `更新于 ${formatDateTime(bridge.token_rotated_at)}`)
                : null,
            )
          : h("span", { className: "muted" }, bridge?.has_token ? "已生成" : "尚未初始化"),
      ),
      h("dt", null, "鉴权失败计数"),
      h("dd", null, `${bridge?.failed_attempts ?? 0} / 5`),
    ),
    bridge?.port_restart_pending
      ? h(
          "div",
          { className: "callout callout-info" },
          `已保存新桥接端口 ${bridge.configured_port ?? ""}，当前仍监听端口 ${port}，关闭并重新开启同步通道后生效。`,
        )
      : null,
    isLocked
      ? h(
          "div",
          { className: "callout callout-danger" },
          h("p", { className: "callout-title" }, "通道已触发暴力尝试锁定（连续 5 次 Token 错误）"),
          h(
            "span",
            null,
            "剩余解锁倒计时：",
            h(
              "span",
              { className: "mono", "data-live-lockout-remaining": "true" },
              formatCountdown(lockoutRem),
            ),
            "（锁定期内所有同步请求返回 HTTP 429）。",
          ),
        )
      : null,
    bridge?.last_error
      ? h(
          "div",
          { className: "callout callout-warning" },
          h("p", { className: "callout-title" }, "最近通道告警"),
          h("span", null, bridge.last_error),
        )
      : null,
  );

  // 2) 通道开关与模式控制卡片
  const modeOptions: Array<{ value: BridgeMode; title: string; desc: string }> = [
    {
      value: "auto_10m",
      title: "10 分钟后自动关闭（默认）",
      desc: "适合日常临时配对与补推，超时自动释放端口。",
    },
    {
      value: "once",
      title: "同步成功后立即关闭",
      desc: "收到首个校验并落盘成功的同步请求后立刻关闭监听。",
    },
    {
      value: "manual",
      title: "手动常驻",
      desc: "配合扩展「仅指纹变化时自动同步」，直至手动关闭或退出。",
    },
  ];

  const modeGrid = h(
    "div",
    { className: "mode-grid", role: "radiogroup", "aria-label": "桥接通道关闭模式" },
    ...modeOptions.map((opt) => {
      const selected = state.selectedBridgeMode === opt.value;
      const btn = h(
        "button",
        {
          type: "button",
          className: `mode-option${selected ? " is-selected" : ""}`,
          role: "radio",
          "aria-checked": selected ? "true" : "false",
          disabled: isBusy,
        },
        h("span", { className: "mode-option-title" }, opt.title),
        h("span", { className: "mode-option-desc" }, opt.desc),
      );
      btn.addEventListener("click", () => {
        state.selectedBridgeMode = opt.value;
        state.bridgeModeTouched = true;
        if (running) {
          void handleBridgeControl("set_mode", opt.value);
        } else {
          renderMain();
        }
      });
      return btn;
    }),
  );

  const btnStart = h(
    "button",
    {
      type: "button",
      className: "btn btn-primary",
      disabled: isBusy || running,
    },
    state.busyAction === "bridge_start" ? "正在开启通道…" : "开启同步通道",
  );
  btnStart.addEventListener("click", () => {
    void handleBridgeControl("start", state.selectedBridgeMode);
  });

  const btnStop = h(
    "button",
    {
      type: "button",
      className: "btn btn-danger",
      disabled: isBusy || !running,
    },
    state.busyAction === "bridge_stop" ? "正在关闭…" : "关闭同步通道",
  );
  btnStop.addEventListener("click", () => {
    void handleBridgeControl("stop");
  });

  const controlCard = h(
    "section",
    { className: "card" },
    h(
      "div",
      { className: "card-header" },
      h(
        "div",
        null,
        h("h2", { className: "card-title" }, "通道开关与关闭策略"),
        h("p", { className: "card-desc" }, "选择自动关闭模式并按需启停；通道运行中切换模式会立即生效。"),
      ),
    ),
    modeGrid,
    h("div", { className: "btn-row" }, btnStart, btnStop),
  );

  // 3) 配对与 Token 管理卡片
  const btnCopyPairing = h(
    "button",
    {
      type: "button",
      className: "btn btn-primary",
      disabled: isBusy,
    },
    state.busyAction === "copy_pairing"
      ? "正在写入剪贴板…"
      : "复制配对串（60 秒自动清空剪贴板）",
  );
  btnCopyPairing.addEventListener("click", () => void handleCopyPairingString());

  const clipboardRemainingSec = state.clipboardClearDeadlineMs
    ? Math.max(0, (state.clipboardClearDeadlineMs - Date.now()) / 1000)
    : 0;

  const clipboardHintNode =
    clipboardRemainingSec > 0
      ? h(
          "div",
          { className: "callout callout-success" },
          h(
            "span",
            null,
            "配对串已写入本机剪贴板（请前往浏览器扩展设置页粘贴），若剪贴板内容未变，将在 ",
            h(
              "span",
              { className: "mono", "data-live-clipboard-remaining": "true" },
              formatCountdown(clipboardRemainingSec),
            ),
            " 后自动清空。",
          ),
        )
      : null;

  // Token 轮换（页内二次确认）
  let rotateBlock: HTMLElement;
  if (!state.rotateTokenConfirming) {
    const btnAskRotate = h(
      "button",
      { type: "button", className: "btn btn-danger", disabled: isBusy },
      "轮换 Token",
    );
    btnAskRotate.addEventListener("click", () => {
      state.rotateTokenConfirming = true;
      renderMain();
    });
    rotateBlock = h("div", { className: "btn-row" }, btnCopyPairing, btnAskRotate);
  } else {
    const btnConfirmRotate = h(
      "button",
      { type: "button", className: "btn btn-danger-solid btn-sm", disabled: isBusy },
      state.busyAction === "rotate_token" ? "正在轮换…" : "确认轮换 Token",
    );
    btnConfirmRotate.addEventListener("click", () => void handleRotateBridgeToken());

    const btnCancelRotate = h(
      "button",
      { type: "button", className: "btn btn-secondary btn-sm", disabled: isBusy },
      "取消",
    );
    btnCancelRotate.addEventListener("click", () => {
      state.rotateTokenConfirming = false;
      renderMain();
    });

    rotateBlock = h(
      "div",
      { className: "field-group" },
      h("div", { className: "btn-row" }, btnCopyPairing),
      h(
        "div",
        { className: "confirm-bar" },
        h("strong", null, "二次确认：轮换后将立即生成新 256-bit Token，已配对的浏览器扩展需重新粘贴配对串。"),
        h("div", { className: "btn-row" }, btnConfirmRotate, btnCancelRotate),
      ),
    );
  }

  // 折叠区：无头 / 远程兜底临时查看配对串
  const btnReveal = h(
    "button",
    { type: "button", className: "btn btn-secondary btn-sm", disabled: isBusy },
    state.busyAction === "reveal_pairing" ? "正在获取…" : "临时显示配对串",
  );
  btnReveal.addEventListener("click", () => void handleRevealPairingFallback());

  const btnHidePairing = h(
    "button",
    { type: "button", className: "btn btn-danger btn-sm" },
    "一键隐藏并清除显示",
  );
  btnHidePairing.addEventListener("click", () => {
    state.revealedPairingText = null;
    renderMain();
  });

  const fallbackDetails = h(
    "details",
    { className: "collapsible", open: state.pairingFallbackOpen || Boolean(state.revealedPairingText) },
    h(
      "summary",
      null,
      h(
        "span",
        { className: "pill-group" },
        "无头 / 远程兜底：临时查看配对串",
        h("span", { className: "badge badge-warning" }, "仅剪贴板不可用时使用"),
      ),
    ),
    h(
      "div",
      { className: "collapsible-body" },
      h(
        "p",
        { className: "muted" },
        "默认推荐点击上方「复制配对串」由服务端直写系统剪贴板（明文不经面板）。仅在无头环境或剪贴板不可用时显式点击下方按钮临时查看。",
      ),
      state.revealedPairingText
        ? h(
            "div",
            { className: "pairing-box" },
            h("strong", null, "以下配对串包含桥接鉴权 Token，请用完立即隐藏："),
            h("pre", { className: "pairing-pre" }, state.revealedPairingText),
            h("div", { className: "btn-row" }, btnHidePairing),
          )
        : h("div", { className: "btn-row" }, btnReveal),
    ),
  ) as HTMLDetailsElement;
  fallbackDetails.addEventListener("toggle", () => {
    state.pairingFallbackOpen = fallbackDetails.open;
    if (!fallbackDetails.open && state.revealedPairingText) {
      state.revealedPairingText = null;
      renderMain();
    }
  });

  const pairingCard = h(
    "section",
    { className: "card card-primary" },
    h(
      "div",
      { className: "card-header" },
      h(
        "div",
        null,
        h("h2", { className: "card-title" }, "浏览器扩展配对与 Token 管理"),
        h(
          "p",
          { className: "card-desc" },
          "在 Chromium / Firefox 配套扩展设置页粘贴配对串，即可自动回填地址与 Token 并动态申请 127.0.0.1 权限。",
        ),
      ),
      h("span", { className: "badge badge-success" }, "服务端直写剪贴板"),
    ),
    rotateBlock,
    clipboardHintNode,
    fallbackDetails,
  );

  // 4) 最近同步历史列表
  const rawHistory: SyncHistoryItem[] = Array.isArray(bridge?.sync_history)
    ? bridge.sync_history
    : bridge?.last_sync
      ? [bridge.last_sync]
      : [];

  const historyContent =
    rawHistory.length === 0
      ? h("div", { className: "empty-state" }, "暂无扩展同步历史记录。")
      : h(
          "div",
          { className: "table-wrap" },
          h(
            "table",
            { className: "data-table" },
            h(
              "thead",
              null,
              h(
                "tr",
                null,
                h("th", null, "时间"),
                h("th", null, "触发方式"),
                h("th", null, "会话指纹变化"),
                h("th", null, "浏览器来源"),
                h("th", null, "结果"),
              ),
            ),
            h(
              "tbody",
              null,
              ...rawHistory.map((item) => {
                const trigger = (item.trigger || "manual").toLowerCase();
                const oldFp = item.old_fingerprint || item.previous_fingerprint || "无";
                const newFp = item.new_fingerprint || item.session_fingerprint || "—";
                const ok = item.ok !== false && item.saved !== false;
                const resultText =
                  item.result ||
                  item.status ||
                  (ok
                    ? item.online_verified === false
                      ? "已保存（待校验）"
                      : "同步成功"
                    : item.error || "同步失败");
                return h(
                  "tr",
                  null,
                  h("td", { className: "mono" }, formatDateTime(item.timestamp || item.time || item.at || item.synced_at)),
                  h(
                    "td",
                    null,
                    h(
                      "span",
                      { className: `badge ${trigger === "auto" ? "badge-info" : "badge-neutral"}` },
                      trigger === "auto" ? "自动 (auto)" : "手动 (manual)",
                    ),
                  ),
                  h("td", { className: "mono" }, `${oldFp} → ${newFp}`),
                  h("td", null, item.browser || item.source || "浏览器扩展"),
                  h(
                    "td",
                    null,
                    h(
                      "span",
                      { className: `badge ${ok ? "badge-success" : "badge-danger"}` },
                      resultText,
                    ),
                  ),
                );
              }),
            ),
          ),
        );

  const historyCard = h(
    "section",
    { className: "card" },
    h(
      "div",
      { className: "card-header" },
      h(
        "div",
        null,
        h("h2", { className: "card-title" }, "最近同步历史"),
        h("p", { className: "card-desc" }, "仅在会话指纹变化（排除 1PSIDTS/SIDCC 轮换项）或手动触发时推送。"),
      ),
      h("span", { className: "badge badge-neutral" }, `${rawHistory.length} 条记录`),
    ),
    historyContent,
  );

  return [statusCard, controlCard, pairingCard, historyCard];
}

// -----------------------------
// 分区 ④：常用运行参数
// -----------------------------

function renderSettingsSection(snap: AppSnapshot): HTMLElement[] {
  const isBusy = state.busyAction !== null || !state.connected;
  const envOverrides = snap.env_overrides ?? {};
  const metaList = getEffectiveSettingsMeta();
  const homeEnvVar = envOverrides.home_dir;

  // 1) 只读 home_dir 卡片
  const homeCard = h(
    "section",
    { className: "card" },
    h(
      "div",
      { className: "card-header" },
      h(
        "div",
        null,
        h("h2", { className: "card-title" }, "数据主目录（home_dir）"),
        h("p", { className: "card-desc" }, "用于存放 cookies.json、config.json、bridge.json 与会话/任务数据，仅支持通过环境变量 GEMINI_WEB_HOME 指定。"),
      ),
      h(
        "div",
        { className: "setting-badges" },
        h("span", { className: "badge badge-neutral" }, "只读 · 不开放编辑"),
        homeEnvVar
          ? h("span", { className: "badge badge-warning" }, `环境变量覆盖: ${homeEnvVar}`)
          : null,
      ),
    ),
    h("input", {
      type: "text",
      className: "input mono",
      value: snap.home_dir || String(snap.settings?.home_dir ?? ""),
      readonly: true,
      "aria-label": "数据主目录路径（只读）",
    }),
  );

  // 2) 9 项可编辑参数表单
  const settingItems = metaList.map((meta) => {
    const tierInfo = formatEffectTier(meta.effect_tier, meta.effect_label);
    const overrideEnv = envOverrides[meta.key];
    const draftVal = state.settingsDraft[meta.key] ?? "";
    const isModified = state.dirtySettingKeys.has(meta.key);

    const isNumeric =
      meta.type === "int" ||
      meta.type === "integer" ||
      meta.type === "float" ||
      meta.type === "number";

    const inputEl = h("input", {
      type: isNumeric ? "number" : "text",
      className: `input${!isNumeric ? " mono" : ""}`,
      value: draftVal,
      min: typeof meta.min === "number" ? meta.min : undefined,
      max: typeof meta.max === "number" ? meta.max : undefined,
      step:
        typeof meta.step === "number"
          ? meta.step
          : meta.type === "float" || meta.type === "number"
            ? "any"
            : isNumeric
              ? 1
              : undefined,
      placeholder: meta.placeholder || (meta.nullable ? "留空表示不启用 / 清除" : ""),
      autocomplete: "off",
      spellcheck: "false",
      "aria-label": meta.label,
    }) as HTMLInputElement;

    inputEl.addEventListener("input", () => {
      state.settingsDraft[meta.key] = inputEl.value;
      const serverVal = snap.settings?.[meta.key];
      const serverStr = serverVal === null || serverVal === undefined ? "" : String(serverVal);
      if (inputEl.value.trim() === serverStr.trim()) {
        state.dirtySettingKeys.delete(meta.key);
      } else {
        state.dirtySettingKeys.add(meta.key);
      }
      updateSettingsFooterSummary();
    });

    return h(
      "div",
      { className: "setting-item" },
      h(
        "div",
        { className: "setting-head" },
        h(
          "div",
          { className: "setting-title-group" },
          h("span", { className: "field-label" }, meta.label),
          h("span", { className: "code-pill" }, meta.key),
          isModified ? h("span", { className: "badge badge-info" }, "待保存") : null,
        ),
        h(
          "div",
          { className: "setting-badges" },
          h("span", { className: `badge ${tierInfo.badgeClass}` }, tierInfo.label),
          overrideEnv
            ? h("span", { className: "badge badge-warning" }, `环境变量覆盖: ${overrideEnv}`)
            : null,
        ),
      ),
      meta.description ? h("p", { className: "muted" }, meta.description) : null,
      inputEl,
      overrideEnv
        ? h(
            "p",
            { className: "muted" },
            `提示：当前进程受环境变量 ${overrideEnv} 覆盖；保存参数会写入 config.json，但移除该环境变量前仍以环境变量为准。`,
          )
        : null,
    );
  });

  const btnSave = h(
    "button",
    {
      id: "btn-save-settings",
      type: "button",
      className: "btn btn-primary",
      disabled: isBusy,
    },
    state.busyAction === "save_settings" ? "正在保存参数…" : "保存参数",
  );
  btnSave.addEventListener("click", () => void handleSaveSettings());

  const btnReset = h(
    "button",
    {
      type: "button",
      className: "btn btn-secondary",
      disabled: isBusy,
    },
    "还原未保存更改",
  );
  btnReset.addEventListener("click", () => {
    syncSettingsDraftFromSnapshot(true);
    state.lastSaveSettingsResult = null;
    renderMain();
  });

  const dirtyCounter = h(
    "span",
    { id: "settings-dirty-counter", className: "muted" },
    state.dirtySettingKeys.size > 0
      ? `已有 ${state.dirtySettingKeys.size} 项修改待保存`
      : "当前与已生效配置一致",
  );

  const formCard = h(
    "section",
    { className: "card" },
    h(
      "div",
      { className: "card-header" },
      h(
        "div",
        null,
        h("h2", { className: "card-title" }, "可编辑运行参数（共 9 项）"),
        h("p", { className: "card-desc" }, "保存后原子写入 config.json，并按各项生效级别自动热生效或排队重建。"),
      ),
      h(
        "div",
        { className: "pill-group" },
        h("span", { className: "badge badge-success" }, "即时生效"),
        h("span", { className: "badge badge-info" }, "下次重建客户端生效"),
        h("span", { className: "badge badge-warning" }, "通道重启生效"),
      ),
    ),
    h("div", { className: "setting-list" }, ...settingItems),
    h("div", { className: "btn-row" }, btnSave, btnReset, dirtyCounter),
  );

  const saveFeedbackNode = state.lastSaveSettingsResult
    ? renderSaveSettingsFeedback(state.lastSaveSettingsResult)
    : null;

  return [homeCard, formCard, ...(saveFeedbackNode ? [saveFeedbackNode] : [])];
}

function updateSettingsFooterSummary(): void {
  const el = document.getElementById("settings-dirty-counter");
  if (!el) {
    return;
  }
  el.textContent =
    state.dirtySettingKeys.size > 0
      ? `已有 ${state.dirtySettingKeys.size} 项修改待保存`
      : "当前与已生效配置一致";
}

function renderSaveSettingsFeedback(res: SaveSettingsResult): HTMLElement {
  if (!res.ok) {
    return h(
      "section",
      { className: "callout callout-danger" },
      h("p", { className: "callout-title" }, "参数保存失败"),
      h("span", null, res.error || res.message || "校验未通过"),
    );
  }

  const immediate = res.immediate_applied ?? [];
  const rebuild = res.rebuild_queued ?? [];
  const restart = res.restart_required ?? [];
  const envOver = Array.isArray(res.env_overridden)
    ? res.env_overridden
    : res.env_overridden && typeof res.env_overridden === "object"
      ? Object.entries(res.env_overridden).map(([k, v]) => `${k} (${v})`)
      : [];

  const rows: HTMLElement[] = [];
  if (immediate.length > 0) {
    rows.push(
      h("dt", null, "已即时生效"),
      h("dd", { className: "mono" }, immediate.join(", ")),
    );
  }
  if (rebuild.length > 0) {
    rows.push(
      h("dt", null, "下次重建客户端生效"),
      h("dd", { className: "mono" }, rebuild.join(", ")),
    );
  }
  if (restart.length > 0) {
    rows.push(
      h("dt", null, "需重启同步通道生效"),
      h("dd", { className: "mono" }, restart.join(", ")),
    );
  }
  if (envOver.length > 0) {
    rows.push(
      h("dt", null, "被环境变量覆盖"),
      h("dd", { className: "mono" }, envOver.join(", ")),
    );
  }

  return h(
    "section",
    { className: "callout callout-success" },
    h("p", { className: "callout-title" }, "参数保存成功（config.json 已更新）"),
    rows.length > 0
      ? h("dl", { className: "kv-list" }, ...rows)
      : h("span", null, "所选参数已写入配置文件。"),
  );
}

// -----------------------------
// 主渲染调度与局部倒计时刷新
// -----------------------------

function renderMain(): void {
  if (state.connectError && !state.snapshot) {
    mount(
      elMainContent,
      h(
        "div",
        { className: "callout callout-danger" },
        h("p", { className: "callout-title" }, "连接 MCP 宿主失败"),
        h("span", null, state.connectError),
      ),
    );
    return;
  }

  if (!state.snapshot) {
    mount(
      elMainContent,
      h(
        "div",
        { className: "loading-card" },
        h("div", { className: "spinner", "aria-hidden": "true" }),
        h("p", { className: "muted" }, "正在加载脱敏配置快照…"),
      ),
    );
    return;
  }

  let nodes: HTMLElement[];
  switch (state.activeSection) {
    case "diagnostics":
      nodes = renderDiagnosticsSection(state.snapshot);
      break;
    case "cookies":
      nodes = renderCookiesSection(state.snapshot);
      break;
    case "bridge":
      nodes = renderBridgeSection(state.snapshot);
      break;
    case "settings":
      nodes = renderSettingsSection(state.snapshot);
      break;
  }
  mount(elMainContent, ...nodes);
}

function renderAll(): void {
  renderHeaderControls();
  renderToasts();
  renderMain();
}

/** 轻量级每秒倒计时刷新（仅更新倒计时文本节点，绝不打断输入焦点）。 */
function tickCountdowns(): void {
  const now = Date.now();
  let needSilentRefresh = false;

  if (state.bridgeDeadlineMs !== null) {
    const remSec = (state.bridgeDeadlineMs - now) / 1000;
    const text = formatCountdown(remSec);
    document.querySelectorAll<HTMLElement>("[data-live-bridge-remaining]").forEach((el) => {
      el.textContent = el.classList.contains("code-pill") ? text : ` (${text})`;
    });
    if (remSec <= 0) {
      state.bridgeDeadlineMs = null;
      needSilentRefresh = true;
    }
  }

  if (state.lockoutDeadlineMs !== null) {
    const remSec = (state.lockoutDeadlineMs - now) / 1000;
    const text = formatCountdown(remSec);
    document.querySelectorAll<HTMLElement>("[data-live-lockout-remaining]").forEach((el) => {
      el.textContent = text;
    });
    if (remSec <= 0) {
      state.lockoutDeadlineMs = null;
      needSilentRefresh = true;
    }
  }

  if (state.clipboardClearDeadlineMs !== null) {
    const remSec = (state.clipboardClearDeadlineMs - now) / 1000;
    const text = formatCountdown(remSec);
    document.querySelectorAll<HTMLElement>("[data-live-clipboard-remaining]").forEach((el) => {
      el.textContent = text;
    });
    if (remSec <= 0) {
      state.clipboardClearDeadlineMs = null;
      if (state.activeSection === "bridge") {
        renderMain();
      }
    }
  }

  if (needSilentRefresh && !state.countdownRefreshPending && state.connected && !state.busyAction) {
    state.countdownRefreshPending = true;
    void refreshSnapshot({ silent: true });
  }
}

// -----------------------------
// 事件绑定与 MCP App 生命周期启动
// -----------------------------

function bindStaticListeners(): void {
  btnHeaderRefresh.addEventListener("click", () => {
    void runAction("refresh", () => refreshSnapshot());
  });

  btnHeaderVerify.addEventListener("click", () => {
    void handleVerifyCookies();
  });

  document.querySelectorAll<HTMLButtonElement>(".tab-btn[data-section]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const next = btn.dataset.section as SectionId;
      if (next && next !== state.activeSection) {
        // 离开扩展页时自动抹除临时展示的配对串，降低敏感内容停留时间
        if (state.activeSection === "bridge" && state.revealedPairingText) {
          state.revealedPairingText = null;
        }
        state.activeSection = next;
        renderHeaderControls();
        renderMain();
      }
    });
  });

  window.setInterval(tickCountdowns, 1000);
}

async function bootstrap(): Promise<void> {
  bindStaticListeners();

  // 严格先注册全部生命周期回调，再调用 app.connect()，确保不错过宿主初始化通知
  app.ontoolinput = (params) => {
    const args = params?.arguments as Record<string, unknown> | undefined;
    const sec = normalizeSection(args?.section);
    if (sec) {
      state.activeSection = sec;
      renderHeaderControls();
      if (state.snapshot) {
        renderMain();
      }
    }
  };

  app.ontoolresult = (result) => {
    const payload = extractToolPayload<AppSnapshot>(result);
    if (payload && typeof payload === "object") {
      applySnapshot(payload);
    }
  };

  app.ontoolcancelled = (params) => {
    const reason = params?.reason ? `（${params.reason}）` : "";
    pushToast("warning", `初始工具调用已取消${reason}，正在直接向服务端请求最新快照…`);
  };

  app.onhostcontextchanged = (ctx) => {
    applyHostContext(ctx);
  };

  try {
    await app.connect();
    state.connected = true;
    state.hostCapabilities = app.getHostCapabilities();
    applyHostContext(app.getHostContext());
    renderHeaderControls();

    // 无论宿主是否推送初始 ontoolresult，均主动调用 app_get_snapshot 确保可独立完整渲染
    await refreshSnapshot({ silent: true });
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    state.connectError = `无法连接到 MCP App 宿主：${msg}`;
    renderAll();
  }
}

void bootstrap();
