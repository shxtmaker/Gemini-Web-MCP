import {
  deriveConversationTitle,
  extractConversationTurns,
  extractElementMarkdown,
  findGeminiInputBox,
  formatConversationMarkdown,
  GEMINI_SELECTORS,
  queryFirstMatchingList,
} from "./selectors.js";

interface ProjectOption {
  id: string;
  label: string;
}

interface HandoffDraft {
  granularity: "conversation" | "message" | "selection";
  title: string;
  content: string;
  sourceUrl: string;
}

const SHADOW_HOST_ID = "agy-gemini-bridge-root";
const BUTTON_ATTR = "data-agy-reply-btn";

let shadowRoot: ShadowRoot | null = null;
let statusDotEl: HTMLSpanElement | null = null;
let statusLabelEl: HTMLSpanElement | null = null;
let toastEl: HTMLDivElement | null = null;
let drawerOverlayEl: HTMLDivElement | null = null;
let injectEnabled = true;
let bridgeConnected = false;
let toastTimer: number | null = null;
let mountQueued = false;
let pollTimer: number | null = null;
let replyObserver: MutationObserver | null = null;
let currentDraft: HandoffDraft | null = null;
let lastFocusedBeforeDrawer: HTMLElement | null = null;
const processedInboxIds = new Set<string>();

const SHADOW_STYLES = `
  :host {
    all: initial;
    font-family: "Segoe UI", system-ui, -apple-system, sans-serif;
    color-scheme: light dark;
  }
  .capsule {
    position: fixed;
    top: 12px;
    right: 76px;
    z-index: 2147483640;
    display: inline-flex;
    align-items: center;
    gap: 8px;
    padding: 5px 10px 5px 11px;
    border-radius: 999px;
    background: rgba(24, 24, 27, 0.88);
    color: #f4f4f5;
    border: 1px solid rgba(255, 255, 255, 0.14);
    backdrop-filter: blur(12px);
    box-shadow: 0 8px 24px rgba(0, 0, 0, 0.28);
    font-size: 12px;
    line-height: 1;
  }
  @media (prefers-color-scheme: light) {
    .capsule {
      background: rgba(255, 255, 255, 0.92);
      color: #18181b;
      border-color: rgba(15, 23, 42, 0.14);
      box-shadow: 0 8px 24px rgba(15, 23, 42, 0.12);
    }
  }
  .dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: #f59e0b;
    flex-shrink: 0;
  }
  .dot.ok {
    background: #10b981;
  }
  .cap-status {
    font-size: 11.5px;
    opacity: 0.8;
    user-select: none;
  }
  .cap-btn {
    border: none;
    border-radius: 999px;
    padding: 5px 11px;
    background: #0ea5e9;
    color: #ffffff;
    font-size: 12px;
    font-weight: 600;
    cursor: pointer;
    transition: background-color 140ms ease, transform 100ms ease;
  }
  .cap-btn:hover {
    background: #0284c7;
  }
  .cap-btn:active {
    transform: scale(0.97);
  }
  .cap-btn-ghost {
    background: transparent;
    color: inherit;
    border: 1px solid rgba(148, 163, 184, 0.35);
    padding: 4px 8px;
    font-weight: 500;
  }
  .cap-btn-ghost:hover {
    background: rgba(14, 165, 233, 0.16);
    border-color: #0ea5e9;
  }
  .toast {
    position: fixed;
    bottom: 24px;
    right: 24px;
    z-index: 2147483645;
    max-width: 390px;
    padding: 10px 14px;
    border-radius: 10px;
    background: rgba(24, 24, 27, 0.95);
    color: #f4f4f5;
    border: 1px solid rgba(14, 165, 233, 0.45);
    box-shadow: 0 12px 32px rgba(0, 0, 0, 0.35);
    font-size: 12.5px;
    line-height: 1.45;
    display: none;
  }
  .toast.show {
    display: block;
  }
  .toast.error {
    border-color: rgba(239, 68, 68, 0.65);
  }
  .toast.ok {
    border-color: rgba(16, 185, 129, 0.6);
  }
  .overlay {
    position: fixed;
    inset: 0;
    z-index: 2147483644;
    background: rgba(0, 0, 0, 0.45);
    backdrop-filter: blur(4px);
    display: none;
    justify-content: flex-end;
  }
  .overlay.open {
    display: flex;
  }
  .drawer {
    width: min(470px, 94vw);
    height: 100%;
    background: #18181b;
    color: #ececef;
    border-left: 1px solid rgba(255, 255, 255, 0.12);
    box-shadow: -12px 0 36px rgba(0, 0, 0, 0.42);
    display: flex;
    flex-direction: column;
    padding: 16px 18px;
    gap: 12px;
    box-sizing: border-box;
  }
  @media (prefers-color-scheme: light) {
    .drawer {
      background: #ffffff;
      color: #18181b;
      border-left-color: rgba(15, 23, 42, 0.12);
    }
  }
  .drawer-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
  }
  .drawer-head h2 {
    margin: 0;
    font-size: 15px;
    font-weight: 600;
  }
  .drawer-sub {
    font-size: 12px;
    opacity: 0.72;
  }
  .field {
    display: flex;
    flex-direction: column;
    gap: 5px;
  }
  .field label {
    font-size: 12px;
    opacity: 0.78;
  }
  .field-row {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 10px;
  }
  .input,
  .select,
  .textarea {
    width: 100%;
    box-sizing: border-box;
    padding: 7px 10px;
    border-radius: 8px;
    border: 1px solid rgba(148, 163, 184, 0.3);
    background: rgba(127, 127, 127, 0.1);
    color: inherit;
    font-family: inherit;
    font-size: 12.5px;
  }
  .textarea {
    flex: 1;
    min-height: 200px;
    resize: none;
    font-family: "Cascadia Code", Consolas, monospace;
    font-size: 12px;
    line-height: 1.5;
  }
  .preview-wrap {
    flex: 1;
    min-height: 0;
    display: flex;
    flex-direction: column;
    gap: 5px;
  }
  .check-row {
    display: flex;
    align-items: center;
    gap: 8px;
    font-size: 12.5px;
    cursor: pointer;
  }
  .drawer-foot {
    display: flex;
    justify-content: flex-end;
    gap: 8px;
    padding-top: 8px;
    border-top: 1px solid rgba(148, 163, 184, 0.2);
  }
  .btn {
    height: 34px;
    padding: 0 14px;
    border-radius: 8px;
    border: 1px solid rgba(148, 163, 184, 0.35);
    background: transparent;
    color: inherit;
    font-size: 12.5px;
    font-weight: 500;
    cursor: pointer;
  }
  .btn-primary {
    background: #0ea5e9;
    border-color: #0ea5e9;
    color: #fff;
    font-weight: 600;
  }
  .btn-primary:hover {
    background: #0284c7;
  }
  .btn-primary:disabled {
    opacity: 0.55;
    cursor: not-allowed;
  }
`;

function showToast(text: string, tone: "info" | "ok" | "error" = "info"): void {
  ensureShadowUi();
  if (!toastEl) return;
  toastEl.textContent = text;
  toastEl.className = `toast show ${tone === "info" ? "" : tone}`;
  if (toastTimer) window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => {
    toastEl?.classList.remove("show");
  }, 4600);
}

function updateConnectionIndicator(connected: boolean): void {
  bridgeConnected = connected;
  if (statusDotEl) {
    statusDotEl.className = connected ? "dot ok" : "dot";
  }
  if (statusLabelEl) {
    statusLabelEl.textContent = connected ? "Antigravity 已连接" : "未连接";
  }
}

function ensureShadowUi(): void {
  if (shadowRoot) return;
  const staleHost = document.getElementById(SHADOW_HOST_ID);
  if (staleHost) {
    staleHost.remove();
  }
  const host = document.createElement("div");
  host.id = SHADOW_HOST_ID;
  host.setAttribute("data-agy-injected", "1");
  document.documentElement.appendChild(host);
  shadowRoot = host.attachShadow({ mode: "open" });

  const style = document.createElement("style");
  style.textContent = SHADOW_STYLES;

  // 顶栏悬浮胶囊
  const capsule = document.createElement("div");
  capsule.className = "capsule";

  statusDotEl = document.createElement("span");
  statusDotEl.className = "dot";

  statusLabelEl = document.createElement("span");
  statusLabelEl.className = "cap-status";
  statusLabelEl.textContent = "连接中";

  const btnWhole = document.createElement("button");
  btnWhole.type = "button";
  btnWhole.className = "cap-btn";
  btnWhole.textContent = "整段转 Agent";
  btnWhole.addEventListener("click", () => {
    void openWholeConversationDrawer();
  });

  const btnBackAgy = document.createElement("button");
  btnBackAgy.type = "button";
  btnBackAgy.className = "cap-btn cap-btn-ghost";
  btnBackAgy.textContent = "回 AGY";
  btnBackAgy.title = "切回 Antigravity 窗口";
  btnBackAgy.addEventListener("click", async () => {
    try {
      const res = (await chrome.runtime.sendMessage({ type: "FOCUS_ANTIGRAVITY" })) as {
        ok?: boolean;
        error?: string;
        data?: { message?: string };
      };
      if (!res?.ok) {
        showToast(res?.error || res?.data?.message || "切回 Antigravity 失败，请确认扩展已配对", "error");
      }
    } catch {
      showToast("扩展连接已重置，请刷新当前 Gemini 页面后重试", "error");
    }
  });

  capsule.append(statusDotEl, statusLabelEl, btnWhole, btnBackAgy);

  // Toast 轻提示
  toastEl = document.createElement("div");
  toastEl.className = "toast";

  // 确认派发抽屉
  drawerOverlayEl = document.createElement("div");
  drawerOverlayEl.className = "overlay";
  drawerOverlayEl.addEventListener("click", (e) => {
    if (e.target === drawerOverlayEl) {
      closeDrawer();
    }
  });

  const drawer = document.createElement("div");
  drawer.className = "drawer";
  drawer.setAttribute("role", "dialog");
  drawer.setAttribute("aria-modal", "true");
  drawer.setAttribute("aria-labelledby", "agy-drawer-title");
  drawer.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      e.preventDefault();
      closeDrawer();
    }
  });

  const head = document.createElement("div");
  head.className = "drawer-head";
  const h2 = document.createElement("h2");
  h2.id = "agy-drawer-title";
  h2.textContent = "转交到 Antigravity Agent";
  const closeBtn = document.createElement("button");
  closeBtn.type = "button";
  closeBtn.className = "btn";
  closeBtn.textContent = "关闭";
  closeBtn.addEventListener("click", closeDrawer);
  head.append(h2, closeBtn);

  const sub = document.createElement("div");
  sub.className = "drawer-sub";
  sub.id = "agy-drawer-sub";
  sub.textContent = "确认下方上下文、目标项目与模型后再派发。";

  const titleField = document.createElement("div");
  titleField.className = "field";
  const titleLbl = document.createElement("label");
  titleLbl.textContent = "任务标题";
  const titleInput = document.createElement("input");
  titleInput.id = "agy-title";
  titleInput.className = "input";
  titleInput.type = "text";
  titleField.append(titleLbl, titleInput);

  const row = document.createElement("div");
  row.className = "field-row";

  const projField = document.createElement("div");
  projField.className = "field";
  const projLbl = document.createElement("label");
  projLbl.textContent = "目标 Antigravity 项目";
  const projSelect = document.createElement("select");
  projSelect.id = "agy-project";
  projSelect.className = "select";
  projField.append(projLbl, projSelect);

  const modelField = document.createElement("div");
  modelField.className = "field";
  const modelLbl = document.createElement("label");
  modelLbl.textContent = "执行模型";
  const modelSelect = document.createElement("select");
  modelSelect.id = "agy-model";
  modelSelect.className = "select";
  for (const [val, lbl] of [
    ["flash", "flash（均衡快速）"],
    ["pro", "pro（深度推理）"],
    ["flash_lite", "flash_lite（极速轻量）"],
  ]) {
    const opt = document.createElement("option");
    opt.value = val;
    opt.textContent = lbl;
    modelSelect.appendChild(opt);
  }
  modelField.append(modelLbl, modelSelect);
  row.append(projField, modelField);

  const previewWrap = document.createElement("div");
  previewWrap.className = "preview-wrap";
  const previewLbl = document.createElement("label");
  previewLbl.textContent = "提取的 Markdown 内容（可编辑裁剪）";
  const previewTextarea = document.createElement("textarea");
  previewTextarea.id = "agy-content";
  previewTextarea.className = "textarea";
  previewWrap.append(previewLbl, previewTextarea);

  const focusLabel = document.createElement("label");
  focusLabel.className = "check-row";
  const focusCheck = document.createElement("input");
  focusCheck.id = "agy-focus-after";
  focusCheck.type = "checkbox";
  focusCheck.checked = true;
  const focusSpan = document.createElement("span");
  focusSpan.textContent = "派发完成后自动切回 Antigravity 窗口";
  focusLabel.append(focusCheck, focusSpan);

  const foot = document.createElement("div");
  foot.className = "drawer-foot";
  const cancelBtn = document.createElement("button");
  cancelBtn.type = "button";
  cancelBtn.className = "btn";
  cancelBtn.textContent = "取消";
  cancelBtn.addEventListener("click", closeDrawer);

  const confirmBtn = document.createElement("button");
  confirmBtn.id = "agy-confirm";
  confirmBtn.type = "button";
  confirmBtn.className = "btn btn-primary";
  confirmBtn.textContent = "确认转交 Agent";
  confirmBtn.addEventListener("click", () => {
    void submitDrawer();
  });
  foot.append(cancelBtn, confirmBtn);

  drawer.append(head, sub, titleField, row, previewWrap, focusLabel, foot);
  drawerOverlayEl.appendChild(drawer);
  shadowRoot.append(style, capsule, toastEl, drawerOverlayEl);
}

function closeDrawer(): void {
  drawerOverlayEl?.classList.remove("open");
  currentDraft = null;
  if (lastFocusedBeforeDrawer && lastFocusedBeforeDrawer.isConnected) {
    lastFocusedBeforeDrawer.focus();
  }
  lastFocusedBeforeDrawer = null;
}

async function openDrawer(draft: HandoffDraft): Promise<void> {
  ensureShadowUi();
  if (!shadowRoot || !drawerOverlayEl) return;
  lastFocusedBeforeDrawer =
    document.activeElement instanceof HTMLElement ? document.activeElement : null;
  currentDraft = draft;

  const titleInput = shadowRoot.getElementById("agy-title") as HTMLInputElement;
  const contentArea = shadowRoot.getElementById("agy-content") as HTMLTextAreaElement;
  const projSelect = shadowRoot.getElementById("agy-project") as HTMLSelectElement;
  const modelSelect = shadowRoot.getElementById("agy-model") as HTMLSelectElement;
  const sub = shadowRoot.getElementById("agy-drawer-sub") as HTMLDivElement;

  titleInput.value = draft.title;
  contentArea.value = draft.content;

  projSelect.replaceChildren();
  const defaultOpt = document.createElement("option");
  defaultOpt.value = "";
  defaultOpt.textContent = "默认 / 当前项目";
  projSelect.appendChild(defaultOpt);

  drawerOverlayEl.classList.add("open");
  titleInput.focus();

  type GetProjectsResponse = {
    ok: boolean;
    data?: {
      mode?: string;
      defaultModel?: string;
      projects?: ProjectOption[];
    };
    error?: string;
  };
  let res: GetProjectsResponse | null = null;
  try {
    res = (await chrome.runtime.sendMessage({ type: "GET_PROJECTS" })) as GetProjectsResponse;
  } catch {
    updateConnectionIndicator(false);
    sub.textContent = "扩展上下文已更新，请刷新当前 Gemini 页面后重试。";
    return;
  }

  if (res?.ok && res.data) {
    updateConnectionIndicator(true);
    if (res.data.defaultModel) {
      modelSelect.value = res.data.defaultModel;
    }
    projSelect.replaceChildren();
    const projects = res.data.projects || [{ id: "", label: "默认 / 当前项目" }];
    for (const p of projects) {
      const opt = document.createElement("option");
      opt.value = p.id;
      opt.textContent = p.label;
      projSelect.appendChild(opt);
    }
    sub.textContent =
      res.data.mode === "direct_ls"
        ? "确认后将直接通过官方 ConversationService 创建新 Agent 会话。"
        : "确认后将写入 Antigravity 待派发队列并自动复制到剪贴板（在对话执行 /gemini-handoff 即可一键拉取）。";
  } else {
    updateConnectionIndicator(false);
    sub.textContent = res?.error || "尚未连接 Antigravity Bridge，请点击扩展图标完成配对。";
  }
}

async function submitDrawer(): Promise<void> {
  if (!shadowRoot || !currentDraft) return;
  const titleInput = shadowRoot.getElementById("agy-title") as HTMLInputElement;
  const contentArea = shadowRoot.getElementById("agy-content") as HTMLTextAreaElement;
  const projSelect = shadowRoot.getElementById("agy-project") as HTMLSelectElement;
  const modelSelect = shadowRoot.getElementById("agy-model") as HTMLSelectElement;
  const focusCheck = shadowRoot.getElementById("agy-focus-after") as HTMLInputElement;
  const confirmBtn = shadowRoot.getElementById("agy-confirm") as HTMLButtonElement;

  const content = contentArea.value.trim();
  if (!content) {
    showToast("转交内容不能为空", "error");
    return;
  }

  confirmBtn.disabled = true;
  confirmBtn.textContent = "转交中...";
  try {
    const res = (await chrome.runtime.sendMessage({
      type: "DISPATCH_HANDOFF",
      payload: {
        title: titleInput.value.trim() || currentDraft.title,
        content,
        sourceUrl: currentDraft.sourceUrl,
        granularity: currentDraft.granularity,
        projectId: projSelect.value,
        model: modelSelect.value,
        focusAntigravity: focusCheck.checked,
      },
    })) as { ok: boolean; data?: { message?: string }; error?: string };

    if (res?.ok) {
      updateConnectionIndicator(true);
      closeDrawer();
      showToast(res.data?.message || "已成功转交至 Antigravity Agent", "ok");
    } else {
      showToast(res?.error || "转交失败，请检查 Antigravity 配对状态", "error");
    }
  } catch {
    showToast("扩展连接已重置，请刷新当前 Gemini 页面后重试", "error");
  } finally {
    confirmBtn.disabled = false;
    confirmBtn.textContent = "确认转交 Agent";
  }
}

async function openWholeConversationDrawer(): Promise<void> {
  const turns = extractConversationTurns(document);
  if (turns.length === 0) {
    showToast(
      "未能自动识别当前页面对话内容；请选中任意文本后右键点击「发送到 Antigravity Agent」。",
      "error",
    );
    return;
  }
  const markdown = formatConversationMarkdown(turns);
  const title = deriveConversationTitle(document.title, turns);
  await openDrawer({
    granularity: "conversation",
    title,
    content: markdown,
    sourceUrl: location.href,
  });
}

function createReplyButton(modelEl: Element): HTMLButtonElement {
  const btn = document.createElement("button");
  btn.type = "button";
  btn.setAttribute(BUTTON_ATTR, "1");
  btn.setAttribute("data-agy-injected", "1");
  btn.textContent = "此条转 Agent";
  btn.title = "将此条 Gemini 回复转交到 Antigravity Agent";
  Object.assign(btn.style, {
    marginLeft: "8px",
    padding: "3px 10px",
    borderRadius: "999px",
    border: "1px solid rgba(14, 165, 233, 0.45)",
    background: "rgba(14, 165, 233, 0.12)",
    color: "#0ea5e9",
    fontSize: "12px",
    fontWeight: "600",
    cursor: "pointer",
    lineHeight: "1.4",
    verticalAlign: "middle",
  });
  btn.addEventListener("click", (e) => {
    e.preventDefault();
    e.stopPropagation();
    const md = extractElementMarkdown(modelEl);
    if (!md) {
      showToast("未能提取此条回复内容，请选中文本后右键发送。", "error");
      return;
    }
    const turns = extractConversationTurns(document);
    const title = deriveConversationTitle(document.title, turns);
    void openDrawer({
      granularity: "message",
      title,
      content: md,
      sourceUrl: location.href,
    });
  });
  return btn;
}

function scheduleMountReplyButtons(): void {
  if (!injectEnabled || mountQueued) return;
  mountQueued = true;
  requestAnimationFrame(() => {
    mountQueued = false;
    if (!injectEnabled) return;
    const modelNodes = queryFirstMatchingList(document, GEMINI_SELECTORS.modelTurnSelectors);
    for (const modelEl of modelNodes) {
      if (modelEl.querySelector(`[${BUTTON_ATTR}="1"]`)) continue;
      let target: Element | null = null;
      for (const sel of GEMINI_SELECTORS.actionBarSelectors) {
        const found = modelEl.querySelector(sel);
        if (found) {
          target = found;
          break;
        }
      }
      const btn = createReplyButton(modelEl);
      if (target) {
        target.appendChild(btn);
      } else {
        const wrap = document.createElement("div");
        wrap.setAttribute("data-agy-injected", "1");
        wrap.style.marginTop = "8px";
        wrap.appendChild(btn);
        modelEl.appendChild(wrap);
      }
    }
  });
}

function prefillGeminiInputBox(text: string): boolean {
  const box = findGeminiInputBox(document);
  if (!box) return false;

  box.focus();
  if (box instanceof HTMLTextAreaElement || box instanceof HTMLInputElement) {
    const existing = box.value.trim();
    box.value = existing ? `${existing}\n\n${text}` : text;
    box.dispatchEvent(new InputEvent("input", { bubbles: true, inputType: "insertText", data: text }));
    box.dispatchEvent(new Event("change", { bubbles: true }));
    return true;
  }

  // Quill / contenteditable 富文本输入框安全预填（绝不触发发送）
  const existing = (box.textContent || "").trim();
  const combined = existing ? `${existing}\n\n${text}` : text;
  box.replaceChildren();
  const lines = combined.split("\n");
  for (const line of lines) {
    const p = document.createElement("p");
    if (line.length === 0) {
      p.appendChild(document.createElement("br"));
    } else {
      p.textContent = line;
    }
    box.appendChild(p);
  }
  box.dispatchEvent(
    new InputEvent("input", {
      bubbles: true,
      cancelable: false,
      inputType: "insertText",
      data: text,
    }),
  );

  // 将光标移到末尾方便用户审核后直接按回车发送
  const sel = window.getSelection();
  if (sel) {
    const range = document.createRange();
    range.selectNodeContents(box);
    range.collapse(false);
    sel.removeAllRanges();
    sel.addRange(range);
  }
  return true;
}

async function pollHeartbeatAndInbox(): Promise<void> {
  if (document.visibilityState !== "visible") return;
  try {
    const res = (await chrome.runtime.sendMessage({
      type: "HEARTBEAT_AND_POLL",
      title: document.title,
      url: location.href,
    })) as {
      ok: boolean;
      data?: { pendingInbox?: Array<{ id: string; text: string }> };
    };

    updateConnectionIndicator(Boolean(res?.ok));
    const items = res?.data?.pendingInbox || [];
    for (const item of items) {
      if (processedInboxIds.has(item.id)) continue;
      const inserted = prefillGeminiInputBox(item.text);
      if (inserted) {
        processedInboxIds.add(item.id);
        await chrome.runtime.sendMessage({ type: "ACK_INBOX", id: item.id });
        showToast("已预填来自 Antigravity 的草稿，请确认后手动按回车发送。", "ok");
      } else {
        showToast("收到来自 Antigravity 的草稿，但未定位到输入框，请等待页面加载完成。", "error");
      }
    }
  } catch {
    updateConnectionIndicator(false);
  }
}

function ensureMutationObserver(): void {
  if (replyObserver || !document.body) return;
  replyObserver = new MutationObserver(() => {
    scheduleMountReplyButtons();
  });
  replyObserver.observe(document.body, { childList: true, subtree: true });
}

async function bootstrap(): Promise<void> {
  try {
    const res = (await chrome.runtime.sendMessage({ type: "GET_CONFIG" })) as {
      ok: boolean;
      config?: { injectUi?: boolean };
    };
    injectEnabled = res?.config?.injectUi !== false;
  } catch {
    injectEnabled = true;
  }

  if (injectEnabled) {
    ensureShadowUi();
    scheduleMountReplyButtons();
    ensureMutationObserver();
  }

  chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
    if (message?.type === "OPEN_HANDOFF_DRAWER" && message.payload) {
      void openDrawer(message.payload as HandoffDraft);
      sendResponse({ ok: true });
      return true;
    }
    if (message?.type === "TOGGLE_INJECT_UI") {
      injectEnabled = Boolean(message.injectUi);
      const host = document.getElementById(SHADOW_HOST_ID);
      if (host) host.style.display = injectEnabled ? "" : "none";
      if (injectEnabled) {
        ensureShadowUi();
        scheduleMountReplyButtons();
        ensureMutationObserver();
      }
      sendResponse({ ok: true });
      return true;
    }
    return undefined;
  });

  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") {
      void pollHeartbeatAndInbox();
    }
  });
  window.addEventListener("focus", () => {
    void pollHeartbeatAndInbox();
  });

  await pollHeartbeatAndInbox();
  pollTimer = window.setInterval(() => {
    if (bridgeConnected || document.visibilityState === "visible") {
      void pollHeartbeatAndInbox();
    }
  }, 2500);
}

window.addEventListener("beforeunload", () => {
  if (pollTimer) window.clearInterval(pollTimer);
});

void bootstrap();
