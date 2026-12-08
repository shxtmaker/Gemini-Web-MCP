import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from "@modelcontextprotocol/ext-apps/app-with-deps";
import type {
  AgentModelTier,
  DashboardState,
  HandoffGranularity,
  HandoffRecord,
  SplitRatio,
} from "../src/types.js";

const app = new App({ name: "Gemini Chat", version: "0.1.1" }, {});

let state: DashboardState | null = null;
let toastTimer: number | null = null;
let pollTimer: number | null = null;
let busy = false;
let pollInFlight = false;
let connected = false;
let connectPromise: Promise<boolean> | null = null;
let settingsDirty = false;
let settingsInitialized = false;
const expandedHandoffIds = new Set<string>();
let lastQuickProfileSig = "";
let lastSettingProfileSig = "";
let lastTemplatesSig = "";
let lastAliasesSig = "";
let lastHandoffsSig = "";

const $ = <T extends HTMLElement>(id: string): T => {
  const el = document.getElementById(id);
  if (!el) throw new Error(`Missing element #${id}`);
  return el as T;
};

const pillGemini = $<HTMLSpanElement>("pill-gemini");
const pillExt = $<HTMLSpanElement>("pill-ext");
const pillBridge = $<HTMLSpanElement>("pill-bridge");
const pillMode = $<HTMLSpanElement>("pill-mode");
const quickProfileSelect = $<HTMLSelectElement>("quick-profile-select");
const btnLaunchNew = $<HTMLButtonElement>("btn-launch-new");
const btnFocusGemini = $<HTMLButtonElement>("btn-focus-gemini");
const btnSnapSplit = $<HTMLButtonElement>("btn-snap-split");
const btnToggleRatio = $<HTMLButtonElement>("btn-toggle-ratio");
const btnRestoreLayout = $<HTMLButtonElement>("btn-restore-layout");
const btnRefresh = $<HTMLButtonElement>("btn-refresh");
const btnToggleSettings = $<HTMLButtonElement>("btn-toggle-settings");
const btnCloseSettings = $<HTMLButtonElement>("btn-close-settings");
const toastBanner = $<HTMLDivElement>("toast-banner");

const templateBar = $<HTMLDivElement>("template-bar");
const draftInput = $<HTMLTextAreaElement>("draft-input");
const inboxPendingHint = $<HTMLSpanElement>("inbox-pending-hint");
const btnSendGemini = $<HTMLButtonElement>("btn-send-gemini");
const btnDraftToAgent = $<HTMLButtonElement>("btn-draft-to-agent");

const fallbackCallout = $<HTMLDivElement>("fallback-callout");
const handoffList = $<HTMLDivElement>("handoff-list");
const btnClearHandoffs = $<HTMLButtonElement>("btn-clear-handoffs");

const settingsDrawer = $<HTMLElement>("settings-drawer");
const pairingCodeInput = $<HTMLInputElement>("pairing-code-input");
const btnCopyPairing = $<HTMLButtonElement>("btn-copy-pairing");
const bridgeEndpointText = $<HTMLSpanElement>("bridge-endpoint-text");
const btnResetToken = $<HTMLButtonElement>("btn-reset-token");

const settingProfile = $<HTMLSelectElement>("setting-profile");
const settingGeminiUrl = $<HTMLInputElement>("setting-gemini-url");
const settingRatio = $<HTMLSelectElement>("setting-ratio");
const settingModel = $<HTMLSelectElement>("setting-model");
const settingChromePath = $<HTMLInputElement>("setting-chrome-path");
const settingAutofocus = $<HTMLInputElement>("setting-autofocus");
const settingAutocopy = $<HTMLInputElement>("setting-autocopy");
const btnSaveGeneral = $<HTMLButtonElement>("btn-save-general");

const aliasList = $<HTMLDivElement>("alias-list");
const aliasIdInput = $<HTMLInputElement>("alias-id-input");
const aliasNameInput = $<HTMLInputElement>("alias-name-input");
const btnAddAlias = $<HTMLButtonElement>("btn-add-alias");

const templateManageList = $<HTMLDivElement>("template-manage-list");
const tplLabelInput = $<HTMLInputElement>("tpl-label-input");
const tplPromptInput = $<HTMLTextAreaElement>("tpl-prompt-input");
const btnAddTemplate = $<HTMLButtonElement>("btn-add-template");

function showToast(msg: string, tone: "ok" | "warn" | "error" | "info" = "info"): void {
  toastBanner.textContent = msg;
  toastBanner.setAttribute("role", tone === "error" ? "alert" : "status");
  toastBanner.setAttribute("aria-live", tone === "error" ? "assertive" : "polite");
  toastBanner.className = `toast ${tone === "info" ? "" : tone}`;
  if (toastTimer) window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => {
    toastBanner.classList.add("hidden");
  }, 5500);
}

function setPill(el: HTMLElement, text: string, status: "ok" | "warn" | "info" | "off"): void {
  el.className = `status-pill ${status === "off" ? "" : status}`;
  const label = el.querySelector(".label");
  if (label) label.textContent = text;
}

function formatTime(iso: string): string {
  try {
    const d = new Date(iso);
    return d.toLocaleString("zh-CN", {
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
    });
  } catch {
    return iso;
  }
}

function granularityText(g: HandoffGranularity): string {
  switch (g) {
    case "conversation":
      return "整段对话";
    case "message":
      return "单条回复";
    case "selection":
      return "划词摘录";
    case "draft":
      return "左侧栏草稿";
  }
}

function statusText(s: HandoffRecord["status"]): string {
  switch (s) {
    case "dispatched":
      return "已创建会话";
    case "queued":
      return "待拉取队列";
    case "consumed":
      return "已消费";
    case "failed":
      return "派发失败";
  }
}

function populateProfileSelect(
  select: HTMLSelectElement,
  currentValue: string,
  prevSig: string,
  force = false,
): string {
  if (!state) return prevSig;
  if (!force && document.activeElement === select) return prevSig;

  const sig = JSON.stringify({
    currentValue,
    profiles: state.windows.chromeProfiles.map((p) => [p.dir, p.name, Boolean(p.isLastUsed)]),
  });
  if (!force && sig === prevSig) return prevSig;

  select.replaceChildren();
  const autoOpt = document.createElement("option");
  autoOpt.value = "";
  autoOpt.textContent = "自动（Chrome 最近活跃配置）";
  select.appendChild(autoOpt);

  for (const prof of state.windows.chromeProfiles) {
    const opt = document.createElement("option");
    opt.value = prof.dir;
    const tag = prof.isLastUsed ? " · 最近活跃" : "";
    opt.textContent = `${prof.name} (${prof.dir})${tag}`;
    select.appendChild(opt);
  }

  if (
    currentValue &&
    !Array.from(select.options).some((o) => o.value === currentValue)
  ) {
    const customOpt = document.createElement("option");
    customOpt.value = currentValue;
    customOpt.textContent = `自定义 (${currentValue})`;
    select.appendChild(customOpt);
  }
  select.value = currentValue;
  return sig;
}

function renderTemplates(): void {
  if (!state) return;
  const sig = JSON.stringify(state.settings.templates);
  if (sig === lastTemplatesSig) return;
  lastTemplatesSig = sig;
  templateBar.replaceChildren();
  for (const tpl of state.settings.templates) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "tpl-chip";
    btn.textContent = tpl.label;
    btn.title = tpl.prompt;
    btn.addEventListener("click", () => {
      const current = draftInput.value;
      draftInput.value = current.trim() ? `${tpl.prompt}${current}` : tpl.prompt;
      draftInput.focus();
      draftInput.setSelectionRange(draftInput.value.length, draftInput.value.length);
    });
    templateBar.appendChild(btn);
  }

  templateManageList.replaceChildren();
  for (const tpl of state.settings.templates) {
    const row = document.createElement("div");
    row.className = "mini-item";
    const span = document.createElement("span");
    span.className = "mini-item-text";
    span.textContent = `${tpl.label} — ${tpl.prompt.replace(/\s+/g, " ").slice(0, 40)}`;
    const del = document.createElement("button");
    del.type = "button";
    del.className = "btn btn-ghost btn-sm";
    del.textContent = "删除";
    del.addEventListener("click", async () => {
      if (!state) return;
      const next = state.settings.templates.filter((t) => t.id !== tpl.id);
      if (next.length === 0) {
        showToast("至少保留 1 个模板", "warn");
        return;
      }
      await callTool("save_settings", { templates: next });
    });
    row.append(span, del);
    templateManageList.appendChild(row);
  }
}

function renderAliases(): void {
  if (!state) return;
  const sig = JSON.stringify(state.settings.projectAliases);
  if (sig === lastAliasesSig) return;
  lastAliasesSig = sig;
  aliasList.replaceChildren();
  const entries = Object.entries(state.settings.projectAliases);
  if (entries.length === 0) {
    const empty = document.createElement("div");
    empty.className = "muted-text";
    empty.textContent = "暂未配置项目别名";
    aliasList.appendChild(empty);
    return;
  }
  for (const [id, alias] of entries) {
    const row = document.createElement("div");
    row.className = "mini-item";
    const span = document.createElement("span");
    span.className = "mini-item-text mono";
    span.textContent = `${alias} ← ${id}`;
    const del = document.createElement("button");
    del.type = "button";
    del.className = "btn btn-ghost btn-sm";
    del.textContent = "移除";
    del.addEventListener("click", async () => {
      if (!state) return;
      const next = { ...state.settings.projectAliases };
      delete next[id];
      await callTool("save_settings", { projectAliases: next });
    });
    row.append(span, del);
    aliasList.appendChild(row);
  }
}

function renderHandoffs(): void {
  if (!state) return;
  fallbackCallout.classList.toggle("hidden", state.conversationMode === "direct_ls");
  const sig = JSON.stringify(state.handoffs);
  if (sig === lastHandoffsSig) return;
  lastHandoffsSig = sig;
  handoffList.replaceChildren();

  if (state.handoffs.length === 0) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.textContent =
      "暂无转交记录。打开 Gemini 独立窗对话后，点击网页内「整段转 Agent」「此条转 Agent」或划词右键即可同步到此。";
    handoffList.appendChild(empty);
    return;
  }

  for (const item of state.handoffs) {
    const card = document.createElement("article");
    card.className = "handoff-item";

    const head = document.createElement("div");
    head.className = "handoff-item-head";

    const title = document.createElement("div");
    title.className = "handoff-title";
    title.textContent = item.title;

    const badges = document.createElement("div");
    badges.className = "handoff-badges";

    const granBadge = document.createElement("span");
    granBadge.className = "badge";
    granBadge.style.background = "var(--gc-bg-tertiary)";
    granBadge.style.color = "var(--gc-text-secondary)";
    granBadge.textContent = granularityText(item.granularity);

    const statusBadge = document.createElement("span");
    statusBadge.className = `pill-status ${item.status}`;
    statusBadge.textContent = statusText(item.status);

    badges.append(granBadge, statusBadge);
    head.append(title, badges);

    const meta = document.createElement("div");
    meta.className = "handoff-meta";
    const metaText = document.createElement("span");
    metaText.textContent = `${formatTime(item.createdAt)} · 项目：${item.projectLabel} · 模型：${item.model}`;
    meta.appendChild(metaText);

    if (item.sourceUrl && /^https?:\/\//i.test(item.sourceUrl)) {
      const linkBtn = document.createElement("button");
      linkBtn.type = "button";
      linkBtn.className = "link-btn";
      linkBtn.textContent = "打开原对话";
      linkBtn.addEventListener("click", () => {
        const caps = app.getHostCapabilities();
        if (caps?.openLinks) {
          void app.openLink({ url: item.sourceUrl });
        } else {
          showToast(`来源链接：${item.sourceUrl}`, "info");
        }
      });
      meta.appendChild(linkBtn);
    }

    const isExpanded = expandedHandoffIds.has(item.id);
    const preview = document.createElement("pre");
    preview.className = isExpanded ? "handoff-preview expanded" : "handoff-preview";
    preview.textContent = isExpanded
      ? item.content
      : item.content.slice(0, 1200) + (item.content.length > 1200 ? "\n..." : "");

    const actions = document.createElement("div");
    actions.className = "handoff-actions";

    const leftActions = document.createElement("div");
    leftActions.className = "handoff-actions-left";

    const toggleExpand = document.createElement("button");
    toggleExpand.type = "button";
    toggleExpand.className = "btn btn-ghost btn-sm";
    toggleExpand.textContent = isExpanded ? "收起预览" : "展开预览";
    toggleExpand.addEventListener("click", () => {
      const expanded = preview.classList.toggle("expanded");
      if (expanded) {
        expandedHandoffIds.add(item.id);
      } else {
        expandedHandoffIds.delete(item.id);
      }
      toggleExpand.textContent = expanded ? "收起预览" : "展开预览";
      if (expanded) {
        preview.textContent = item.content;
      } else {
        preview.textContent = item.content.slice(0, 1200) + (item.content.length > 1200 ? "\n..." : "");
      }
    });

    const copyBtn = document.createElement("button");
    copyBtn.type = "button";
    copyBtn.className = "btn btn-secondary btn-sm";
    copyBtn.textContent = "复制 Prompt";
    copyBtn.addEventListener("click", async () => {
      await callTool("dispatch_draft_to_agent", { handoffId: item.id, copyOnly: true });
    });

    const redispatchBtn = document.createElement("button");
    redispatchBtn.type = "button";
    redispatchBtn.className = "btn btn-secondary btn-sm";
    redispatchBtn.textContent = "再次派发";
    redispatchBtn.addEventListener("click", async () => {
      await callTool("dispatch_draft_to_agent", { handoffId: item.id });
    });

    leftActions.append(toggleExpand, copyBtn, redispatchBtn);

    const rightActions = document.createElement("div");
    rightActions.className = "handoff-actions-right";
    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "btn btn-ghost btn-sm";
    delBtn.textContent = "删除";
    delBtn.addEventListener("click", async () => {
      await callTool("save_settings", { deleteHandoffId: item.id });
    });
    rightActions.appendChild(delBtn);

    actions.append(leftActions, rightActions);
    card.append(head, meta, preview, actions);
    handoffList.appendChild(card);
  }
}

function syncSettingsForm(force = false): void {
  if (!state) return;
  if (!force && settingsDirty && settingsInitialized) return;

  lastSettingProfileSig = populateProfileSelect(
    settingProfile,
    state.settings.chromeProfileDir,
    lastSettingProfileSig,
    force,
  );
  if (force || document.activeElement !== settingGeminiUrl) {
    settingGeminiUrl.value = state.settings.geminiUrl;
  }
  settingRatio.value = state.settings.splitRatio;
  settingModel.value = state.settings.defaultModel;
  if (force || document.activeElement !== settingChromePath) {
    settingChromePath.value = state.settings.chromePath;
  }
  settingAutofocus.checked = state.settings.autoFocusOnSend;
  settingAutocopy.checked = state.settings.copyToClipboardOnQueue;
  settingsInitialized = true;
}

function render(): void {
  if (!state) return;

  if (state.windows.geminiFound) {
    setPill(
      pillGemini,
      `Gemini 窗已运行${state.windows.geminiTitle ? ` · ${state.windows.geminiTitle.slice(0, 18)}` : ""}`,
      "ok",
    );
  } else {
    setPill(pillGemini, "Gemini 窗未启动", "off");
  }

  if (state.extension.connected) {
    setPill(pillExt, "Chrome 扩展已连接", "ok");
  } else {
    setPill(pillExt, "Chrome 扩展未配对/未在线", "warn");
  }

  setPill(pillBridge, `Bridge 127.0.0.1:${state.bridge.port}`, "info");
  setPill(
    pillMode,
    state.conversationMode === "direct_ls" ? "会话直发模式" : "合规队列模式 (/gemini-handoff)",
    state.conversationMode === "direct_ls" ? "ok" : "info",
  );

  btnToggleRatio.textContent = state.settings.splitRatio;
  btnRestoreLayout.setAttribute("aria-disabled", String(!state.windows.hasSavedLayout));
  btnRestoreLayout.title = state.windows.hasSavedLayout
    ? "无损恢复分屏前双方窗口的位置、尺寸及最大化状态"
    : "请先点击「左右分屏」，之后即可还原分屏前布局";
  inboxPendingHint.textContent = `待预填队列：${state.pendingInboxCount}`;

  lastQuickProfileSig = populateProfileSelect(
    quickProfileSelect,
    state.settings.chromeProfileDir,
    lastQuickProfileSig,
  );

  pairingCodeInput.value = state.bridge.pairingCode;
  bridgeEndpointText.textContent = `端点：http://${state.bridge.host}:${state.bridge.port} · Token 前缀：${state.bridge.token.slice(0, 8)}...`;

  syncSettingsForm(false);

  renderTemplates();
  renderAliases();
  renderHandoffs();
}

function applyDashboardPayload(payload: unknown): void {
  if (!payload || typeof payload !== "object") return;
  const obj = payload as Record<string, unknown>;
  if ("dashboard" in obj && obj.dashboard && typeof obj.dashboard === "object") {
    state = obj.dashboard as DashboardState;
  } else if ("bridge" in obj && "settings" in obj) {
    state = obj as unknown as DashboardState;
  }
  render();
}

async function ensureConnected(silent = false): Promise<boolean> {
  if (connected) return true;
  if (connectPromise) return connectPromise;
  connectPromise = (async () => {
    try {
      await app.connect();
      connected = true;
      const ctx = app.getHostContext();
      if (ctx?.theme) applyDocumentTheme(ctx.theme);
      if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
      return true;
    } catch (err) {
      connected = false;
      connectPromise = null;
      if (!silent) {
        showToast(`MCP App 连接失败：${String(err)}`, "error");
      }
      return false;
    }
  })();
  return connectPromise;
}

async function callTool(
  name: string,
  args: Record<string, unknown> = {},
  silent = false,
): Promise<Record<string, unknown> | null> {
  if (silent) {
    if (pollInFlight) return null;
  } else if (busy) {
    showToast("上一项操作仍在执行中，请稍候...", "info");
    return null;
  }

  const ready = await ensureConnected(silent);
  if (!ready) return null;

  if (silent) {
    pollInFlight = true;
  } else {
    busy = true;
    document.body.setAttribute("aria-busy", "true");
  }
  try {
    const res = await app.callServerTool({ name, arguments: args });
    const structured = (res.structuredContent ?? null) as Record<string, unknown> | null;
    if (structured) {
      applyDashboardPayload(structured);
    }
    if (!silent) {
      const textBlock = res.content?.find((c) => c.type === "text");
      const msg =
        (structured?.actionResult as { message?: string } | undefined)?.message ||
        (structured?.message as string | undefined) ||
        (textBlock && "text" in textBlock ? textBlock.text : "");
      if (msg && msg !== "ok") {
        const actionOk = (structured?.actionResult as { ok?: boolean } | undefined)?.ok;
        showToast(msg, res.isError || actionOk === false ? "warn" : "ok");
      }
    }
    return structured;
  } catch (err) {
    if (!silent) {
      showToast(`操作失败：${String(err)}`, "error");
    }
    return null;
  } finally {
    if (silent) {
      pollInFlight = false;
    } else {
      busy = false;
      document.body.removeAttribute("aria-busy");
    }
  }
}

// 绑定事件
quickProfileSelect.addEventListener("change", async () => {
  const res = await callTool("save_settings", { chromeProfileDir: quickProfileSelect.value });
  if (res) {
    settingsDirty = false;
    syncSettingsForm(true);
  }
});

btnLaunchNew.addEventListener("click", async () => {
  await callTool("window_action", {
    action: "launch_new",
    profileDir: quickProfileSelect.value,
  });
});

btnFocusGemini.addEventListener("click", async () => {
  await callTool("window_action", {
    action: "focus_or_launch",
    profileDir: quickProfileSelect.value,
  });
});

btnSnapSplit.addEventListener("click", async () => {
  const ratio: SplitRatio = state?.settings.splitRatio || "58/42";
  await callTool("window_action", { action: "snap_split", ratio });
});

btnToggleRatio.addEventListener("click", async () => {
  const next: SplitRatio = state?.settings.splitRatio === "58/42" ? "50/50" : "58/42";
  const res = await callTool("save_settings", { splitRatio: next });
  if (res) {
    settingsDirty = false;
    syncSettingsForm(true);
  }
});

btnRestoreLayout.addEventListener("click", async () => {
  if (!state?.windows.hasSavedLayout || btnRestoreLayout.getAttribute("aria-disabled") === "true") {
    showToast("暂无可还原的分屏前布局，请先点击「左右分屏」", "warn");
    return;
  }
  await callTool("window_action", { action: "restore_layout" });
});

btnRefresh.addEventListener("click", async () => {
  const res = await callTool("get_dashboard_state", {});
  if (res) {
    showToast("已刷新窗口与桥接状态", "ok");
  }
});

const toggleSettingsDrawer = (open?: boolean) => {
  const isHidden = settingsDrawer.classList.contains("hidden");
  const nextOpen = open !== undefined ? open : isHidden;
  settingsDrawer.classList.toggle("hidden", !nextOpen);
  btnToggleSettings.setAttribute("aria-expanded", String(nextOpen));
  if (nextOpen) {
    if (!settingsDirty) {
      syncSettingsForm(true);
    }
    settingsDrawer.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }
};

btnToggleSettings.addEventListener("click", () => toggleSettingsDrawer());
btnCloseSettings.addEventListener("click", () => toggleSettingsDrawer(false));

for (const el of [
  settingProfile,
  settingGeminiUrl,
  settingRatio,
  settingModel,
  settingChromePath,
  settingAutofocus,
  settingAutocopy,
]) {
  el.addEventListener("input", () => {
    settingsDirty = true;
  });
  el.addEventListener("change", () => {
    settingsDirty = true;
  });
}

btnSendGemini.addEventListener("click", async () => {
  const text = draftInput.value.trim();
  if (!text) {
    showToast("请先输入要预填到 Gemini 的草稿内容", "warn");
    return;
  }
  const res = await callTool("send_to_gemini", { text });
  if (res) {
    draftInput.value = "";
  }
});

draftInput.addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
    e.preventDefault();
    btnSendGemini.click();
  }
});

btnDraftToAgent.addEventListener("click", async () => {
  const content = draftInput.value.trim();
  if (!content) {
    showToast("请先输入草稿内容", "warn");
    return;
  }
  const firstLine = content.split(/\r?\n/)[0].slice(0, 48);
  const res = await callTool("dispatch_draft_to_agent", {
    title: firstLine || "来自左侧栏的草稿任务",
    content,
  });
  if (res) {
    draftInput.value = "";
  }
});

btnClearHandoffs.addEventListener("click", async () => {
  await callTool("save_settings", { clearHandoffs: true });
});

btnCopyPairing.addEventListener("click", async () => {
  pairingCodeInput.select();
  let copiedBrowser = false;
  try {
    if (navigator.clipboard?.writeText && pairingCodeInput.value) {
      await navigator.clipboard.writeText(pairingCodeInput.value);
      copiedBrowser = true;
    }
  } catch {
    copiedBrowser = false;
  }
  if (copiedBrowser) {
    showToast("一键配对码已复制到剪贴板", "ok");
  } else {
    await callTool("save_settings", { copyPairingCode: true });
  }
});

btnResetToken.addEventListener("click", async () => {
  await callTool("save_settings", { resetToken: true });
});

btnSaveGeneral.addEventListener("click", async () => {
  const res = await callTool("save_settings", {
    chromeProfileDir: settingProfile.value,
    geminiUrl: settingGeminiUrl.value.trim() || "https://gemini.google.com/app",
    splitRatio: settingRatio.value as SplitRatio,
    defaultModel: settingModel.value as AgentModelTier,
    chromePath: settingChromePath.value.trim(),
    autoFocusOnSend: settingAutofocus.checked,
    copyToClipboardOnQueue: settingAutocopy.checked,
  });
  if (res) {
    settingsDirty = false;
    syncSettingsForm(true);
  }
});

btnAddAlias.addEventListener("click", async () => {
  if (!state) {
    await callTool("get_dashboard_state", {}, true);
  }
  if (!state) {
    showToast("尚未连接到插件服务，请点击「刷新」后重试", "warn");
    return;
  }
  const id = aliasIdInput.value.trim();
  const alias = aliasNameInput.value.trim();
  if (!id || !alias) {
    showToast("请填写完整的 Project ID 与显示别名", "warn");
    return;
  }
  const next = { ...state.settings.projectAliases, [id]: alias };
  const res = await callTool("save_settings", { projectAliases: next });
  if (res) {
    aliasIdInput.value = "";
    aliasNameInput.value = "";
  }
});

btnAddTemplate.addEventListener("click", async () => {
  if (!state) {
    await callTool("get_dashboard_state", {}, true);
  }
  if (!state) {
    showToast("尚未连接到插件服务，请点击「刷新」后重试", "warn");
    return;
  }
  const label = tplLabelInput.value.trim();
  const prompt = tplPromptInput.value.trim();
  if (!label || !prompt) {
    showToast("请填写模板名称和正文", "warn");
    return;
  }
  const next = [
    ...state.settings.templates,
    { id: `tpl-${Date.now().toString(36)}`, label, prompt: `${prompt}\n\n` },
  ];
  const res = await callTool("save_settings", { templates: next });
  if (res) {
    tplLabelInput.value = "";
    tplPromptInput.value = "";
  }
});

// MCP App 生命周期（遵循 mcp-app-development：先注册回调再 connect）
app.ontoolresult = (result) => {
  if (result.structuredContent) {
    applyDashboardPayload(result.structuredContent);
  }
};

app.onhostcontextchanged = (ctx) => {
  if (ctx.theme) applyDocumentTheme(ctx.theme);
  if (ctx.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
};

async function init(): Promise<void> {
  const ready = await ensureConnected(false);
  if (ready && !state) {
    await callTool("get_dashboard_state", {}, true);
  }

  pollTimer = window.setInterval(() => {
    if (document.visibilityState === "visible" && !busy && !pollInFlight) {
      void callTool("get_dashboard_state", {}, true);
    }
  }, 6000);
}

window.addEventListener("beforeunload", () => {
  if (pollTimer) window.clearInterval(pollTimer);
});

void init();
