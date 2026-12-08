const dotEl = document.getElementById("status-dot") as HTMLSpanElement;
const textEl = document.getElementById("status-text") as HTMLSpanElement;
const msgEl = document.getElementById("status-msg") as HTMLDivElement;
const pairingInput = document.getElementById("pairing-input") as HTMLTextAreaElement;
const btnSavePair = document.getElementById("btn-save-pair") as HTMLButtonElement;
const btnTest = document.getElementById("btn-test") as HTMLButtonElement;
const toggleInject = document.getElementById("toggle-inject") as HTMLInputElement;
const btnOpenGemini = document.getElementById("btn-open-gemini") as HTMLButtonElement;

function setStatus(state: "ok" | "err" | "idle", label: string, detail: string): void {
  dotEl.className = state === "idle" ? "dot" : `dot ${state}`;
  textEl.textContent = label;
  msgEl.className = state === "idle" ? "status-box" : `status-box ${state}`;
  msgEl.textContent = detail;
}

async function testConnection(): Promise<void> {
  setStatus("idle", "连接中", "正在向本机 Bridge 发送心跳校验...");
  try {
    const res = (await chrome.runtime.sendMessage({ type: "CHECK_HEALTH" })) as {
      ok: boolean;
      data?: { port?: number; mode?: string; version?: string };
      error?: string;
    };
    if (res?.ok && res.data) {
      const modeLabel = res.data.mode === "direct_ls" ? "会话直发模式" : "合规队列模式";
      setStatus(
        "ok",
        "已连接",
        `已连接到 127.0.0.1:${res.data.port}（v${res.data.version || "0.1.1"} · ${modeLabel}）`,
      );
    } else {
      setStatus("err", "未连接", res?.error || "连接失败，请确认 Antigravity 插件已启用并粘贴最新配对码。");
    }
  } catch (err) {
    setStatus("err", "通信异常", `无法联系扩展后台服务：${String(err)}`);
  }
}

btnSavePair.addEventListener("click", async () => {
  const code = pairingInput.value.trim();
  if (!code) {
    setStatus("err", "配对码为空", "请先从 Antigravity 左侧栏「配对与设置」复制一键配对码。");
    return;
  }
  btnSavePair.disabled = true;
  try {
    const res = (await chrome.runtime.sendMessage({
      type: "SAVE_PAIRING",
      pairingCode: code,
    })) as {
      ok: boolean;
      health?: { port?: number; mode?: string };
      error?: string;
    };
    if (res?.ok) {
      pairingInput.value = "";
      setStatus(
        "ok",
        "配对成功",
        `已成功连接本机 127.0.0.1:${res.health?.port ?? 17632}，刷新或打开 gemini.google.com 即可使用。`,
      );
    } else {
      setStatus("err", "配对失败", res?.error || "无法验证配对码，请重新复制再试。");
    }
  } catch (err) {
    setStatus("err", "配对失败", `扩展后台通信异常：${String(err)}`);
  } finally {
    btnSavePair.disabled = false;
  }
});

btnTest.addEventListener("click", () => {
  void testConnection();
});

toggleInject.addEventListener("change", async () => {
  const enabled = toggleInject.checked;
  await chrome.runtime.sendMessage({ type: "SET_INJECT_UI", injectUi: enabled });
  const tabs = await chrome.tabs.query({ url: "https://gemini.google.com/*" });
  for (const tab of tabs) {
    if (tab.id !== undefined) {
      try {
        await chrome.tabs.sendMessage(tab.id, { type: "TOGGLE_INJECT_UI", injectUi: enabled });
      } catch {
        // Tab may not have content script loaded yet
      }
    }
  }
});

btnOpenGemini.addEventListener("click", async () => {
  await chrome.tabs.create({ url: "https://gemini.google.com/app" });
});

async function initPopup(): Promise<void> {
  try {
    const res = (await chrome.runtime.sendMessage({ type: "GET_CONFIG" })) as {
      ok: boolean;
      config?: { token?: string; port?: number; injectUi?: boolean };
    };
    if (res?.ok && res.config) {
      toggleInject.checked = res.config.injectUi !== false;
      if (res.config.token) {
        await testConnection();
      } else {
        setStatus("idle", "待配对", "请粘贴来自 Antigravity 左侧栏「配对与设置」的配对码。");
      }
    }
  } catch (err) {
    setStatus("err", "初始化失败", `读取扩展配置失败：${String(err)}`);
  }
}

void initPopup();
