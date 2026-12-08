import fs from "node:fs";
import path from "node:path";
import { execFile, spawn, type ChildProcessWithoutNullStreams } from "node:child_process";
import { promisify } from "node:util";
import type { StateStore } from "./store.js";
import type {
  ChromeProfileInfo,
  Rect,
  SavedWindowRect,
  SplitRatio,
  WindowInfo,
} from "./types.js";

const execFileAsync = promisify(execFile);

export interface ComputedWindowPlacement {
  x: number;
  y: number;
  width: number;
  height: number;
}

export interface ComputedSplitLayout {
  antigravity: ComputedWindowPlacement;
  gemini: ComputedWindowPlacement;
  ratio: SplitRatio;
}

export interface WindowActionResult {
  ok: boolean;
  action: string;
  message: string;
  antigravity?: WindowInfo;
  gemini?: WindowInfo;
  hasSavedLayout: boolean;
}

function getDwmFramePadding(rect: Rect, extRect: Rect): {
  left: number;
  top: number;
  right: number;
  bottom: number;
} {
  const left = Math.max(0, Math.min(32, extRect.left - rect.left));
  const top = Math.max(0, Math.min(32, extRect.top - rect.top));
  const right = Math.max(0, Math.min(32, rect.right - extRect.right));
  const bottom = Math.max(0, Math.min(32, rect.bottom - extRect.bottom));
  return { left, top, right, bottom };
}

/**
 * 计算左右分屏在物理像素坐标系下的目标窗口矩形（自动补偿 Windows DWM 隐形阴影边框）。
 * 支持多显示器负坐标与不同 DPI 缩放工作区。
 */
export function computeSplitRects(
  workArea: Rect,
  antigravityBounds: { rect: Rect; extRect: Rect },
  geminiBounds: { rect: Rect; extRect: Rect },
  ratio: SplitRatio = "58/42",
): ComputedSplitLayout {
  const totalWidth = Math.max(640, workArea.right - workArea.left);
  const totalHeight = Math.max(480, workArea.bottom - workArea.top);
  const leftShare = ratio === "50/50" ? 0.5 : 0.58;
  const agyVisibleW = Math.round(totalWidth * leftShare);
  const gemVisibleW = totalWidth - agyVisibleW;

  const agyPad = getDwmFramePadding(antigravityBounds.rect, antigravityBounds.extRect);
  const gemPad = getDwmFramePadding(geminiBounds.rect, geminiBounds.extRect);

  return {
    ratio,
    antigravity: {
      x: workArea.left - agyPad.left,
      y: workArea.top - agyPad.top,
      width: agyVisibleW + agyPad.left + agyPad.right,
      height: totalHeight + agyPad.top + agyPad.bottom,
    },
    gemini: {
      x: workArea.left + agyVisibleW - gemPad.left,
      y: workArea.top - gemPad.top,
      width: gemVisibleW + gemPad.left + gemPad.right,
      height: totalHeight + gemPad.top + gemPad.bottom,
    },
  };
}

export function selectGeminiWindow(
  entries: WindowInfo[],
  opts: { preferredHwnd?: string | null; extensionHintTitle?: string },
): WindowInfo | undefined {
  const chromeWindows = entries.filter(
    (w) => w.processName.toLowerCase() === "chrome" && w.className === "Chrome_WidgetWin_1",
  );
  if (chromeWindows.length === 0) return undefined;

  if (opts.preferredHwnd) {
    const byHwnd = chromeWindows.find((w) => w.hwnd === opts.preferredHwnd);
    if (byHwnd) return byHwnd;
  }

  const hint = (opts.extensionHintTitle || "").trim().toLowerCase();
  if (hint.length >= 4) {
    const byHintApp = chromeWindows.find(
      (w) => w.isAppStyle && w.title.toLowerCase().includes(hint),
    );
    if (byHintApp) return byHintApp;
    const byHintAny = chromeWindows.find((w) => w.title.toLowerCase().includes(hint));
    if (byHintAny) return byHintAny;
  }

  const appGemini = chromeWindows.find((w) => w.isAppStyle && /gemini/i.test(w.title));
  if (appGemini) return appGemini;

  const anyGemini = chromeWindows.find((w) => /gemini/i.test(w.title));
  if (anyGemini) return anyGemini;

  return undefined;
}

export function selectAntigravityWindow(entries: WindowInfo[]): WindowInfo | undefined {
  const candidates = entries.filter(
    (w) => w.processName.toLowerCase() === "antigravity" && w.className === "Chrome_WidgetWin_1",
  );
  if (candidates.length === 0) return undefined;
  const withChat = candidates.find((w) => /gemini chat/i.test(w.title));
  if (withChat) return withChat;
  return candidates.sort((a, b) => {
    const areaA = (a.rect.right - a.rect.left) * (a.rect.bottom - a.rect.top);
    const areaB = (b.rect.right - b.rect.left) * (b.rect.bottom - b.rect.top);
    return areaB - areaA;
  })[0];
}

const WIN32_PS_PREAMBLE = `
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type @"
using System;
using System.Text;
using System.Threading;
using System.Diagnostics;
using System.Collections.Generic;
using System.Runtime.InteropServices;

public class AgyWin32 {
  public delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);
  [DllImport("user32.dll")] public static extern bool EnumWindows(EnumWindowsProc lpEnumFunc, IntPtr lParam);
  [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hWnd);
  [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr hWnd);
  [DllImport("user32.dll")] public static extern bool IsZoomed(IntPtr hWnd);
  [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
  [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
  [DllImport("user32.dll")] public static extern bool BringWindowToTop(IntPtr hWnd);
  [DllImport("user32.dll")] public static extern bool SetWindowPos(IntPtr hWnd, IntPtr hWndInsertAfter, int X, int Y, int cx, int cy, uint uFlags);
  [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern int GetWindowText(IntPtr hWnd, StringBuilder lpString, int nMaxCount);
  [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern int GetWindowTextLength(IntPtr hWnd);
  [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern int GetClassName(IntPtr hWnd, StringBuilder lpClassName, int nMaxCount);
  [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);
  [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr hWnd, out RECT lpRect);
  [DllImport("user32.dll")] public static extern IntPtr MonitorFromWindow(IntPtr hwnd, uint dwFlags);
  [DllImport("user32.dll", CharSet = CharSet.Auto)] public static extern bool GetMonitorInfo(IntPtr hMonitor, ref MONITORINFO lpmi);
  [DllImport("dwmapi.dll")] public static extern int DwmGetWindowAttribute(IntPtr hwnd, int dwAttribute, out RECT pvAttribute, int cbAttribute);
  [DllImport("user32.dll")] public static extern bool SetProcessDpiAwarenessContext(IntPtr value);

  [StructLayout(LayoutKind.Sequential)] public struct RECT { public int Left, Top, Right, Bottom; }
  [StructLayout(LayoutKind.Sequential)] public struct MONITORINFO { public int cbSize; public RECT rcMonitor; public RECT rcWork; public uint dwFlags; }

  public static void EnsureDpiAware() {
    try { SetProcessDpiAwarenessContext(new IntPtr(-4)); } catch {}
  }

  public static string ListWindows() {
    EnsureDpiAware();
    var list = new List<string>();
    EnumWindows((hWnd, lParam) => {
      if (!IsWindowVisible(hWnd)) return true;
      int len = GetWindowTextLength(hWnd);
      if (len <= 0) return true;
      var sb = new StringBuilder(len + 1);
      GetWindowText(hWnd, sb, sb.Capacity);
      var cls = new StringBuilder(128);
      GetClassName(hWnd, cls, cls.Capacity);
      uint pid;
      GetWindowThreadProcessId(hWnd, out pid);
      string pname = "";
      try { pname = Process.GetProcessById((int)pid).ProcessName; } catch {}
      if (pname.Equals("Antigravity", StringComparison.OrdinalIgnoreCase) || pname.Equals("chrome", StringComparison.OrdinalIgnoreCase)) {
        RECT r; GetWindowRect(hWnd, out r);
        RECT ext;
        int hr = DwmGetWindowAttribute(hWnd, 9, out ext, Marshal.SizeOf(typeof(RECT)));
        if (hr != 0) ext = r;
        var mi = new MONITORINFO(); mi.cbSize = Marshal.SizeOf(typeof(MONITORINFO));
        GetMonitorInfo(MonitorFromWindow(hWnd, 2), ref mi);
        string title = sb.ToString().Replace("|", " ").Replace("\\r", " ").Replace("\\n", " ");
        list.Add(string.Format("{0}|{1}|{2}|{3}|{4}|{5},{6},{7},{8}|{9},{10},{11},{12}|{13},{14},{15},{16}|{17}|{18}",
          pname, pid, hWnd.ToInt64(), cls.ToString(), title,
          r.Left, r.Top, r.Right, r.Bottom,
          ext.Left, ext.Top, ext.Right, ext.Bottom,
          mi.rcWork.Left, mi.rcWork.Top, mi.rcWork.Right, mi.rcWork.Bottom,
          IsZoomed(hWnd) ? 1 : 0, IsIconic(hWnd) ? 1 : 0));
      }
      return true;
    }, IntPtr.Zero);
    return string.Join("\\n", list);
  }

  public static void FocusHandle(long hwndVal) {
    EnsureDpiAware();
    IntPtr hw = new IntPtr(hwndVal);
    if (IsIconic(hw)) ShowWindow(hw, 9);
    SetWindowPos(hw, new IntPtr(-1), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0040);
    SetWindowPos(hw, new IntPtr(-2), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0040);
    BringWindowToTop(hw);
    SetForegroundWindow(hw);
  }

  public static void PlaceHandle(long hwndVal, int x, int y, int w, int h, bool restoreFirst) {
    EnsureDpiAware();
    IntPtr hw = new IntPtr(hwndVal);
    if (restoreFirst || IsZoomed(hw) || IsIconic(hw)) {
      ShowWindow(hw, 9);
      Thread.Sleep(50);
    }
    SetWindowPos(hw, IntPtr.Zero, x, y, w, h, 0x0004 | 0x0010);
  }

  public static void MaximizeHandle(long hwndVal) {
    EnsureDpiAware();
    ShowWindow(new IntPtr(hwndVal), 3);
  }
}
"@
`;

const WIN32_PS_WORKER = `${WIN32_PS_PREAMBLE}
$sr = New-Object System.IO.StreamReader([Console]::OpenStandardInput(), [System.Text.Encoding]::UTF8)
while ($null -ne ($line = $sr.ReadLine())) {
  $trimmed = $line.Trim()
  if ($trimmed -eq '') { continue }
  if ($trimmed -eq 'EXIT') { break }
  $sepIdx = $trimmed.IndexOf(' ')
  if ($sepIdx -le 0) { continue }
  $reqId = $trimmed.Substring(0, $sepIdx)
  $b64 = $trimmed.Substring($sepIdx + 1)
  try {
    $cmd = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($b64))
    $res = Invoke-Expression $cmd
    if ($null -eq $res) {
      $outStr = ''
    } elseif ($res -is [string]) {
      $outStr = $res
    } else {
      $outStr = ($res | Out-String).TrimEnd("\`r", "\`n")
    }
    $outB64 = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($outStr))
    [Console]::WriteLine("OK $reqId $outB64")
  } catch {
    $errStr = $_.Exception.Message
    $errB64 = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($errStr))
    [Console]::WriteLine("ERR $reqId $errB64")
  }
  [Console]::Out.Flush()
}
`;

export class WindowManager {
  private readonly store: StateStore;
  private lastGeminiHwnd: string | null = null;
  private lastLaunchedProfile = "";
  private extensionHintTitle = "";
  private cachedChromePath: string | null | undefined = undefined;
  private psWorker: ChildProcessWithoutNullStreams | null = null;
  private psStdoutBuf = "";
  private psReqSeq = 0;
  private psPending = new Map<
    string,
    { resolve: (out: string) => void; reject: (err: Error) => void; timer: NodeJS.Timeout }
  >();
  private psQueue: Promise<void> = Promise.resolve();
  private psIdleTimer: NodeJS.Timeout | null = null;

  constructor(store: StateStore) {
    this.store = store;
  }

  setExtensionHintTitle(title: string): void {
    if (title && title.trim()) {
      this.extensionHintTitle = title.trim();
    }
  }

  dispose(): void {
    if (this.psIdleTimer) {
      clearTimeout(this.psIdleTimer);
      this.psIdleTimer = null;
    }
    this.teardownWorker(new Error("WindowManager disposed"));
  }

  private teardownWorker(reason?: Error): void {
    const worker = this.psWorker;
    this.psWorker = null;
    this.psStdoutBuf = "";
    for (const [id, entry] of this.psPending) {
      clearTimeout(entry.timer);
      entry.reject(reason || new Error(`PowerShell worker exited before completing ${id}`));
    }
    this.psPending.clear();
    if (worker) {
      try {
        worker.stdin.end();
      } catch {
        // ignore
      }
      try {
        worker.kill();
      } catch {
        // ignore
      }
    }
  }

  private bumpIdleTimer(): void {
    if (this.psIdleTimer) clearTimeout(this.psIdleTimer);
    this.psIdleTimer = setTimeout(() => {
      if (this.psPending.size === 0) {
        this.teardownWorker();
      }
    }, 60_000);
    this.psIdleTimer.unref();
  }

  private ensureWorker(): ChildProcessWithoutNullStreams {
    if (this.psWorker && !this.psWorker.killed && this.psWorker.exitCode === null) {
      return this.psWorker;
    }
    const encoded = Buffer.from(WIN32_PS_WORKER, "utf16le").toString("base64");
    const child = spawn(
      "powershell.exe",
      ["-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
      { stdio: ["pipe", "pipe", "pipe"], windowsHide: true },
    );
    this.psWorker = child;
    this.psStdoutBuf = "";

    child.stdout.setEncoding("utf8");
    child.stdout.on("data", (chunk: string) => {
      this.psStdoutBuf += chunk;
      let idx: number;
      while ((idx = this.psStdoutBuf.indexOf("\n")) >= 0) {
        const line = this.psStdoutBuf.slice(0, idx).replace(/\r$/, "");
        this.psStdoutBuf = this.psStdoutBuf.slice(idx + 1);
        const m = line.match(/^(OK|ERR)\s+(\S+)\s*(.*)$/);
        if (!m) continue;
        const [, kind, reqId, payloadB64] = m;
        const pending = this.psPending.get(reqId);
        if (!pending) continue;
        this.psPending.delete(reqId);
        clearTimeout(pending.timer);
        const text = payloadB64 ? Buffer.from(payloadB64, "base64").toString("utf8") : "";
        if (kind === "OK") {
          pending.resolve(text.trim());
        } else {
          pending.reject(new Error(text || "PowerShell command failed"));
        }
      }
    });

    child.stderr.on("data", () => {
      // 忽略 PowerShell CLIXML 进度流，错误信息通过协议 ERR 行回传
    });

    child.on("exit", () => {
      if (this.psWorker === child) {
        this.teardownWorker(new Error("PowerShell Win32 worker exited unexpectedly"));
      }
    });

    child.on("error", (err) => {
      if (this.psWorker === child) {
        this.teardownWorker(err instanceof Error ? err : new Error(String(err)));
      }
    });

    return child;
  }

  private runPowerShell(body: string): Promise<string> {
    if (process.platform !== "win32") return Promise.resolve("");

    const run = async (): Promise<string> => {
      const worker = this.ensureWorker();
      const reqId = `r${++this.psReqSeq}`;
      const b64 = Buffer.from(body, "utf8").toString("base64");

      const result = await new Promise<string>((resolve, reject) => {
        const timer = setTimeout(() => {
          this.psPending.delete(reqId);
          this.teardownWorker(new Error("PowerShell Win32 command timed out"));
          reject(new Error("PowerShell Win32 command timed out"));
        }, 15_000);
        this.psPending.set(reqId, { resolve, reject, timer });
        try {
          worker.stdin.write(`${reqId} ${b64}\n`, "utf8");
        } catch (err) {
          clearTimeout(timer);
          this.psPending.delete(reqId);
          this.teardownWorker(err instanceof Error ? err : new Error(String(err)));
          reject(err instanceof Error ? err : new Error(String(err)));
        }
      });

      this.bumpIdleTimer();
      return result;
    };

    const next = this.psQueue.then(run, run);
    this.psQueue = next.then(
      () => undefined,
      () => undefined,
    );
    return next;
  }

  async resolveChromePath(): Promise<string | null> {
    const custom = this.store.getSettings().chromePath;
    if (custom && fs.existsSync(custom)) {
      return custom;
    }
    if (this.cachedChromePath !== undefined && this.cachedChromePath && fs.existsSync(this.cachedChromePath)) {
      return this.cachedChromePath;
    }

    if (process.platform === "win32") {
      try {
        const regCmd =
          "$ErrorActionPreference='SilentlyContinue';" +
          "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;" +
          "$p=(Get-ItemProperty 'HKLM:\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\App Paths\\chrome.exe').'(default)';" +
          "if(-not $p){$p=(Get-ItemProperty 'HKCU:\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\App Paths\\chrome.exe').'(default)'};" +
          "if($p){Write-Output $p}";
        const { stdout } = await execFileAsync(
          "powershell.exe",
          ["-NoLogo", "-NoProfile", "-NonInteractive", "-Command", regCmd],
          { timeout: 5000, windowsHide: true },
        );
        const regPath = stdout.trim();
        if (regPath && fs.existsSync(regPath)) {
          this.cachedChromePath = regPath;
          return regPath;
        }
      } catch {
        // Fallback to well-known locations
      }

      const candidates = [
        "C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe",
        "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe",
        path.join(process.env.LOCALAPPDATA || "", "Google", "Chrome", "Application", "chrome.exe"),
      ];
      for (const candidate of candidates) {
        if (candidate && fs.existsSync(candidate)) {
          this.cachedChromePath = candidate;
          return candidate;
        }
      }
    }

    this.cachedChromePath = null;
    return null;
  }

  /**
   * 仅读取本机 Chrome Local State 中的非敏感 Profile 目录名与显示标签，供用户切换与 Antigravity 同账号的 Profile。
   * 绝不读取任何 Cookie、Token 或登录凭据。
   */
  listChromeProfiles(): ChromeProfileInfo[] {
    if (process.platform !== "win32") return [];
    const localStatePath = path.join(
      process.env.LOCALAPPDATA || "",
      "Google",
      "Chrome",
      "User Data",
      "Local State",
    );
    if (!fs.existsSync(localStatePath)) return [];
    try {
      const parsed = JSON.parse(fs.readFileSync(localStatePath, "utf8")) as {
        profile?: {
          last_used?: string;
          info_cache?: Record<string, { name?: string; shortcut_name?: string }>;
        };
      };
      const lastUsed = parsed.profile?.last_used || "";
      const cache = parsed.profile?.info_cache || {};
      return Object.entries(cache)
        .filter(([dir]) => dir !== "Guest Profile" && dir !== "System Profile")
        .map(([dir, info]) => ({
          dir,
          name: (info?.name || dir).trim(),
          shortcutName: info?.shortcut_name?.trim() || undefined,
          isLastUsed: dir === lastUsed,
        }))
        .sort((a, b) => {
          if (a.dir === "Default") return -1;
          if (b.dir === "Default") return 1;
          return a.name.localeCompare(b.name, "zh-CN");
        });
    } catch {
      return [];
    }
  }

  async listWindows(): Promise<WindowInfo[]> {
    const out = await this.runPowerShell("[AgyWin32]::ListWindows()");
    if (!out) return [];
    const parseRect = (raw: string): Rect => {
      const [left, top, right, bottom] = raw.split(",").map(Number);
      return { left, top, right, bottom };
    };
    const entries: WindowInfo[] = [];
    for (const line of out.split(/\r?\n/)) {
      if (!line.trim()) continue;
      const parts = line.split("|");
      if (parts.length < 10) continue;
      const [processName, pidStr, hwnd, className, title, rectStr, extStr, workStr, zoomStr, iconicStr] = parts;
      const isAppStyle =
        processName.toLowerCase() === "chrome" && !/\s-\sGoogle Chrome$/i.test(title.trim());
      entries.push({
        processName,
        pid: Number(pidStr),
        hwnd,
        className,
        title,
        rect: parseRect(rectStr),
        extRect: parseRect(extStr),
        workArea: parseRect(workStr),
        isZoomed: zoomStr === "1",
        isIconic: iconicStr === "1",
        isAppStyle,
      });
    }
    return entries;
  }

  async getStatusSnapshot(): Promise<{
    antigravityFound: boolean;
    geminiFound: boolean;
    geminiTitle: string;
    hasSavedLayout: boolean;
    chromePath: string | null;
    chromeProfiles: ChromeProfileInfo[];
  }> {
    const [chromePath, entries] = await Promise.all([
      this.resolveChromePath(),
      this.listWindows().catch(() => [] as WindowInfo[]),
    ]);
    const agy = selectAntigravityWindow(entries);
    const gem = selectGeminiWindow(entries, {
      preferredHwnd: this.lastGeminiHwnd,
      extensionHintTitle: this.extensionHintTitle,
    });
    if (gem) {
      this.lastGeminiHwnd = gem.hwnd;
    }
    return {
      antigravityFound: Boolean(agy),
      geminiFound: Boolean(gem),
      geminiTitle: gem?.title || "",
      hasSavedLayout: this.store.getSavedLayout().length > 0,
      chromePath,
      chromeProfiles: this.listChromeProfiles(),
    };
  }

  async focusOrLaunchGemini(opts?: {
    forceNew?: boolean;
    profileDir?: string;
  }): Promise<WindowActionResult> {
    const settings = this.store.getSettings();
    const targetProfile =
      opts?.profileDir !== undefined ? opts.profileDir.trim() : settings.chromeProfileDir;
    const profileChanged =
      Boolean(targetProfile) &&
      Boolean(this.lastLaunchedProfile) &&
      targetProfile !== this.lastLaunchedProfile;

    const beforeEntries = await this.listWindows().catch(() => [] as WindowInfo[]);
    if (opts?.forceNew || profileChanged) {
      this.lastGeminiHwnd = null;
    }
    const existing =
      opts?.forceNew || profileChanged
        ? undefined
        : selectGeminiWindow(beforeEntries, {
            preferredHwnd: this.lastGeminiHwnd,
            extensionHintTitle: this.extensionHintTitle,
          });

    if (existing) {
      this.lastGeminiHwnd = existing.hwnd;
      await this.runPowerShell(`[AgyWin32]::FocusHandle(${existing.hwnd})`);
      return {
        ok: true,
        action: "focused",
        message: `已置顶现有 Gemini 窗口：${existing.title}`,
        gemini: existing,
        hasSavedLayout: this.store.getSavedLayout().length > 0,
      };
    }

    const chromePath = await this.resolveChromePath();
    if (!chromePath) {
      return {
        ok: false,
        action: "launch_failed",
        message: "未检测到本机 Google Chrome，请在设置中手动填写 chrome.exe 路径。",
        hasSavedLayout: this.store.getSavedLayout().length > 0,
      };
    }

    const beforeChromeHwnds = new Set(
      beforeEntries
        .filter((w) => w.processName.toLowerCase() === "chrome")
        .map((w) => w.hwnd),
    );

    const args: string[] = [];
    if (targetProfile) {
      args.push(`--profile-directory=${targetProfile}`);
    }
    // 仅传 --app=...（不叠加 --new-window），确保 Chrome 严格以无地址栏独立 PWA 窗口打开
    args.push(`--app=${settings.geminiUrl}`);

    try {
      const child = spawn(chromePath, args, {
        detached: true,
        stdio: "ignore",
      });
      child.unref();
      this.lastLaunchedProfile = targetProfile;
    } catch (err) {
      return {
        ok: false,
        action: "launch_failed",
        message: `启动 Chrome 失败：${String(err)}`,
        hasSavedLayout: this.store.getSavedLayout().length > 0,
      };
    }

    // 轮询等待新窗口出现（最多 6 秒）
    let detected: WindowInfo | undefined;
    for (let i = 0; i < 12; i++) {
      await new Promise((r) => setTimeout(r, 500));
      const nowEntries = await this.listWindows().catch(() => [] as WindowInfo[]);
      const newlyCreated = nowEntries.find(
        (w) =>
          w.processName.toLowerCase() === "chrome" &&
          w.className === "Chrome_WidgetWin_1" &&
          !beforeChromeHwnds.has(w.hwnd),
      );
      if (newlyCreated) {
        detected = newlyCreated;
        break;
      }
      const matched = selectGeminiWindow(nowEntries, {
        preferredHwnd: null,
        extensionHintTitle: this.extensionHintTitle,
      });
      if (matched && !beforeChromeHwnds.has(matched.hwnd)) {
        detected = matched;
        break;
      }
    }

    if (detected) {
      this.lastGeminiHwnd = detected.hwnd;
      await this.runPowerShell(`[AgyWin32]::FocusHandle(${detected.hwnd})`).catch(() => {});
      const profileHint = targetProfile ? `（Profile: ${targetProfile}）` : "";
      return {
        ok: true,
        action: "launched",
        message: `已启动 Gemini 独立伴生窗${profileHint}`,
        gemini: detected,
        hasSavedLayout: this.store.getSavedLayout().length > 0,
      };
    }

    return {
      ok: true,
      action: "launched_pending",
      message: "已发起 Chrome Gemini 窗口启动，若页面仍在加载请稍候 1-2 秒后再点击分屏。",
      hasSavedLayout: this.store.getSavedLayout().length > 0,
    };
  }

  async snapSplit(ratioOverride?: SplitRatio): Promise<WindowActionResult> {
    const ratio = ratioOverride || this.store.getSettings().splitRatio;
    let entries = await this.listWindows();
    let agy = selectAntigravityWindow(entries);
    let gem = selectGeminiWindow(entries, {
      preferredHwnd: this.lastGeminiHwnd,
      extensionHintTitle: this.extensionHintTitle,
    });

    if (!agy) {
      return {
        ok: false,
        action: "snap_split",
        message: "未找到可见的 Antigravity 主窗口，无法分屏。",
        hasSavedLayout: this.store.getSavedLayout().length > 0,
      };
    }

    // 若 Gemini 窗口尚未打开，自动先拉起再分屏
    if (!gem) {
      const launched = await this.focusOrLaunchGemini();
      if (!launched.ok) {
        return {
          ok: false,
          action: "snap_split",
          message: `分屏前自动启动 Gemini 窗口失败：${launched.message}`,
          antigravity: agy,
          hasSavedLayout: this.store.getSavedLayout().length > 0,
        };
      }
      entries = await this.listWindows();
      agy = selectAntigravityWindow(entries) || agy;
      gem =
        launched.gemini ||
        selectGeminiWindow(entries, {
          preferredHwnd: this.lastGeminiHwnd,
          extensionHintTitle: this.extensionHintTitle,
        });
    }

    if (!gem) {
      return {
        ok: false,
        action: "snap_split",
        message: "未定位到 Gemini Chrome 窗口，请确认窗口已加载完成后再点「左右分屏」。",
        antigravity: agy,
        hasSavedLayout: this.store.getSavedLayout().length > 0,
      };
    }

    this.lastGeminiHwnd = gem.hwnd;

    // 仅在尚未保存还原点时保存，避免连续切换 58/42 与 50/50 覆盖原始窗口坐标
    if (this.store.getSavedLayout().length === 0) {
      const toSave: SavedWindowRect[] = [
        {
          hwnd: agy.hwnd,
          role: "antigravity",
          left: agy.rect.left,
          top: agy.rect.top,
          width: agy.rect.right - agy.rect.left,
          height: agy.rect.bottom - agy.rect.top,
          wasZoomed: agy.isZoomed,
        },
        {
          hwnd: gem.hwnd,
          role: "gemini",
          left: gem.rect.left,
          top: gem.rect.top,
          width: gem.rect.right - gem.rect.left,
          height: gem.rect.bottom - gem.rect.top,
          wasZoomed: gem.isZoomed,
        },
      ];
      this.store.setSavedLayout(toSave);
    }

    const layout = computeSplitRects(agy.workArea, agy, gem, ratio);
    await this.runPowerShell(`
      [AgyWin32]::PlaceHandle(${agy.hwnd}, ${layout.antigravity.x}, ${layout.antigravity.y}, ${layout.antigravity.width}, ${layout.antigravity.height}, $true)
      [AgyWin32]::PlaceHandle(${gem.hwnd}, ${layout.gemini.x}, ${layout.gemini.y}, ${layout.gemini.width}, ${layout.gemini.height}, $true)
      [AgyWin32]::FocusHandle(${gem.hwnd})
      [AgyWin32]::FocusHandle(${agy.hwnd})
    `);

    return {
      ok: true,
      action: "snap_split",
      message: `已按 ${ratio} 贴靠当前显示器工作区（左 Antigravity / 右 Gemini）`,
      antigravity: agy,
      gemini: gem,
      hasSavedLayout: true,
    };
  }

  async restoreLayout(): Promise<WindowActionResult> {
    const saved = this.store.getSavedLayout();
    if (saved.length === 0) {
      return {
        ok: false,
        action: "restore_layout",
        message: "暂无可还原的分屏前布局记录，请先执行一次「左右分屏」。",
        hasSavedLayout: false,
      };
    }

    const cmds = saved
      .map((s) => {
        const place = `[AgyWin32]::PlaceHandle(${s.hwnd}, ${s.left}, ${s.top}, ${s.width}, ${s.height}, $true)`;
        return s.wasZoomed ? `${place}\n[AgyWin32]::MaximizeHandle(${s.hwnd})` : place;
      })
      .join("\n");

    await this.runPowerShell(cmds);
    this.store.setSavedLayout([]);

    return {
      ok: true,
      action: "restore_layout",
      message: "已恢复分屏前的窗口尺寸与位置",
      hasSavedLayout: false,
    };
  }

  async focusAntigravity(): Promise<WindowActionResult> {
    const entries = await this.listWindows().catch(() => [] as WindowInfo[]);
    const agy = selectAntigravityWindow(entries);
    if (!agy) {
      return {
        ok: false,
        action: "focus_antigravity",
        message: "未找到可见的 Antigravity 主窗口",
        hasSavedLayout: this.store.getSavedLayout().length > 0,
      };
    }
    await this.runPowerShell(`[AgyWin32]::FocusHandle(${agy.hwnd})`);
    return {
      ok: true,
      action: "focus_antigravity",
      message: "已切回 Antigravity 窗口",
      antigravity: agy,
      hasSavedLayout: this.store.getSavedLayout().length > 0,
    };
  }
}
