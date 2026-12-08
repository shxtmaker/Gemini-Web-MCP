import assert from "node:assert/strict";
import { spawn, type ChildProcessWithoutNullStreams } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, before, describe, it } from "node:test";
import vm from "node:vm";
import { StateStore } from "../src/store.ts";
import { WindowManager } from "../src/window-manager.ts";

const ROOT = path.resolve(import.meta.dirname, "..");
const APP_HTML_PATH = path.join(ROOT, "dist", "app.html");
const SERVER_CJS_PATH = path.join(ROOT, "dist", "server.cjs");

class StdioMcpClient {
  private child: ChildProcessWithoutNullStreams;
  private buf = "";
  private nextId = 1;
  private pending = new Map<
    number,
    { resolve: (msg: Record<string, unknown>) => void; reject: (err: Error) => void }
  >();

  constructor(dataDir: string) {
    this.child = spawn(process.execPath, [SERVER_CJS_PATH, `--data-dir=${dataDir}`], {
      stdio: ["pipe", "pipe", "pipe"],
      env: { ...process.env, ANTIGRAVITY_LS_ADDRESS: "", ANTIGRAVITY_CSRF_TOKEN: "" },
    });
    this.child.stdout.setEncoding("utf8");
    this.child.stdout.on("data", (chunk: string) => {
      this.buf += chunk;
      let idx: number;
      while ((idx = this.buf.indexOf("\n")) >= 0) {
        const line = this.buf.slice(0, idx).trim();
        this.buf = this.buf.slice(idx + 1);
        if (!line) continue;
        const msg = JSON.parse(line) as Record<string, unknown>;
        const id = typeof msg.id === "number" ? msg.id : null;
        if (id !== null && this.pending.has(id)) {
          const entry = this.pending.get(id)!;
          this.pending.delete(id);
          entry.resolve(msg);
        }
      }
    });
  }

  request(method: string, params: Record<string, unknown> = {}): Promise<Record<string, unknown>> {
    const id = this.nextId++;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`MCP request ${method} timed out`));
      }, 15_000);
      this.pending.set(id, {
        resolve: (msg) => {
          clearTimeout(timer);
          resolve(msg);
        },
        reject: (err) => {
          clearTimeout(timer);
          reject(err);
        },
      });
      this.child.stdin.write(
        `${JSON.stringify({ jsonrpc: "2.0", id, method, params })}\n`,
        "utf8",
      );
    });
  }

  notify(method: string, params?: Record<string, unknown>): void {
    this.child.stdin.write(
      `${JSON.stringify(params ? { jsonrpc: "2.0", method, params } : { jsonrpc: "2.0", method })}\n`,
      "utf8",
    );
  }

  async close(): Promise<void> {
    try {
      this.child.stdin.end();
    } catch {
      // ignore
    }
    await new Promise<void>((resolve) => {
      const timer = setTimeout(() => {
        try {
          this.child.kill();
        } catch {
          // ignore
        }
        resolve();
      }, 1500);
      this.child.once("exit", () => {
        clearTimeout(timer);
        resolve();
      });
    });
  }
}

describe("MCP App 构建产物完整性与服务端全工具链验证", () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "agy-gc-mcp-e2e-"));
  let client: StdioMcpClient;

  before(async () => {
    client = new StdioMcpClient(tmpDir);
    const initResp = await client.request("initialize", {
      protocolVersion: "2025-03-26",
      capabilities: {},
      clientInfo: { name: "test-harness", version: "1.0.0" },
    });
    assert.ok(initResp.result, "initialize 应成功返回");
    client.notify("notifications/initialized");
  });

  after(async () => {
    await client.close();
    fs.rmSync(tmpDir, { recursive: true, force: true });
  });

  it("dist/app.html 占位符替换干净、无 $` 展开损坏且内联脚本语法完全合法", () => {
    assert.ok(fs.existsSync(APP_HTML_PATH), "dist/app.html 必须存在");
    const html = fs.readFileSync(APP_HTML_PATH, "utf8");
    assert.ok(!html.includes("INLINE_STYLE_PLACEHOLDER"), "不应残留样式占位符");
    assert.ok(!html.includes("INLINE_SCRIPT_PLACEHOLDER"), "不应残留脚本占位符");

    const doctypeMatches = html.match(/<!doctype html>/gi) || [];
    assert.equal(doctypeMatches.length, 1, "HTML 中只应包含 1 次 <!doctype html>");

    const scriptMatches = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)];
    assert.equal(scriptMatches.length, 1, "应仅包含 1 个内联 <script> 标签");
    assert.ok(scriptMatches[0][1].length > 10_000, "内联脚本内容不应为空");
    assert.doesNotThrow(() => {
      new vm.Script(scriptMatches[0][1], { filename: "dist/app.html#<script>" });
    }, "dist/app.html 内联 JS 必须通过语法解析");
  });

  it("extension/dist 脚本产物均语法合法", () => {
    for (const file of ["popup.js", "content.js"]) {
      const fullPath = path.join(ROOT, "extension", "dist", file);
      assert.ok(fs.existsSync(fullPath), `缺少 ${file}`);
      const code = fs.readFileSync(fullPath, "utf8");
      assert.doesNotThrow(() => {
        new vm.Script(code, { filename: file });
      }, `${file} 必须通过语法解析`);
    }
  });

  it("MCP Server 注册了完整工具与 ui://gemini-chat/app.html 资源", async () => {
    const toolsResp = await client.request("tools/list");
    const tools = (toolsResp.result as { tools: Array<{ name: string; _meta?: Record<string, unknown> }> }).tools;
    const names = tools.map((t) => t.name);
    for (const required of [
      "open_gemini_chat",
      "get_dashboard_state",
      "window_action",
      "send_to_gemini",
      "dispatch_draft_to_agent",
      "save_settings",
      "get_pending_gemini_handoffs",
      "mark_gemini_handoff_done",
    ]) {
      assert.ok(names.includes(required), `缺少 MCP 工具: ${required}`);
    }

    const resRead = await client.request("resources/read", { uri: "ui://gemini-chat/app.html" });
    const contents = (resRead.result as { contents: Array<{ mimeType: string; text: string }> }).contents;
    assert.equal(contents.length, 1);
    assert.equal(contents[0].mimeType, "text/html;profile=mcp-app");
    assert.ok(contents[0].text.includes("id=\"btn-focus-gemini\""));
  });

  it("所有核心按钮对应的 App-only MCP 工具可端到端读写状态", async () => {
    // 1. 禁用剪贴板写盘避免测试污染系统剪贴板
    const initSave = await client.request("tools/call", {
      name: "save_settings",
      arguments: { copyToClipboardOnQueue: false, splitRatio: "50/50", defaultModel: "pro" },
    });
    const initResult = initSave.result as {
      isError?: boolean;
      structuredContent?: { dashboard?: { settings?: { splitRatio: string; defaultModel: string } } };
    };
    assert.ok(!initResult.isError);
    assert.equal(initResult.structuredContent?.dashboard?.settings?.splitRatio, "50/50");
    assert.equal(initResult.structuredContent?.dashboard?.settings?.defaultModel, "pro");

    // 2. 添加项目别名与自定义模板
    const aliasSave = await client.request("tools/call", {
      name: "save_settings",
      arguments: { projectAliases: { "proj-001": "反重力优化" } },
    });
    const aliasDashboard = (aliasSave.result as { structuredContent?: { dashboard?: { settings?: { projectAliases: Record<string, string> } } } }).structuredContent?.dashboard;
    assert.equal(aliasDashboard?.settings?.projectAliases["proj-001"], "反重力优化");

    // 3. 发送草稿到 Gemini 预填队列（focusWindow: false 避免测试拉起浏览器）
    const sendRes = await client.request("tools/call", {
      name: "send_to_gemini",
      arguments: { text: "测试预填草稿：中文 UTF-8 内容", focusWindow: false },
    });
    const sendStructured = (sendRes.result as { structuredContent?: { dashboard?: { pendingInboxCount: number } } }).structuredContent;
    assert.equal(sendStructured?.dashboard?.pendingInboxCount, 1);

    // 4. 直存为 Agent 待办 -> 读取待处理队列 -> 标记已消费 -> 删除
    const dispatchRes = await client.request("tools/call", {
      name: "dispatch_draft_to_agent",
      arguments: { title: "测试待办任务", content: "验证所有按钮端到端链路" },
    });
    const recordId = (dispatchRes.result as { structuredContent?: { record?: { id: string } } }).structuredContent?.record?.id;
    assert.ok(recordId, "应生成转交记录 ID");

    const pendingRes = await client.request("tools/call", {
      name: "get_pending_gemini_handoffs",
      arguments: { limit: 5 },
    });
    const pendingCount = (pendingRes.result as { structuredContent?: { count: number } }).structuredContent?.count;
    assert.equal(pendingCount, 1);

    const markRes = await client.request("tools/call", {
      name: "mark_gemini_handoff_done",
      arguments: { id: recordId, status: "consumed" },
    });
    assert.ok(!(markRes.result as { isError?: boolean }).isError);

    const clearRes = await client.request("tools/call", {
      name: "save_settings",
      arguments: { clearHandoffs: true },
    });
    const handoffsAfter = (clearRes.result as { structuredContent?: { dashboard?: { handoffs: unknown[] } } }).structuredContent?.dashboard?.handoffs;
    assert.equal(handoffsAfter?.length, 0);

    // 5. 重置配对 Token
    const beforeDash = await client.request("tools/call", {
      name: "get_dashboard_state",
      arguments: {},
    });
    const tokenBefore = (beforeDash.result as { structuredContent?: { bridge?: { token: string } } }).structuredContent?.bridge?.token;
    const resetRes = await client.request("tools/call", {
      name: "save_settings",
      arguments: { resetToken: true },
    });
    const tokenAfter = (resetRes.result as { structuredContent?: { dashboard?: { bridge?: { token: string } } } }).structuredContent?.dashboard?.bridge?.token;
    assert.ok(tokenBefore && tokenAfter && tokenBefore !== tokenAfter, "重置 Token 后应生成新密钥");
  });

  it("WindowManager 常驻 PowerShell Worker 可连续高速执行且能干净释放", async () => {
    const wmDir = fs.mkdtempSync(path.join(os.tmpdir(), "agy-gc-wm-"));
    const store = new StateStore(wmDir);
    const wm = new WindowManager(store);
    try {
      const first = await wm.listWindows();
      assert.ok(Array.isArray(first));
      const t0 = Date.now();
      const second = await wm.listWindows();
      const warmMs = Date.now() - t0;
      assert.ok(Array.isArray(second));
      assert.ok(warmMs < 3000, `常驻 Worker 二次查询应显著提速，实际耗时 ${warmMs}ms`);
    } finally {
      wm.dispose();
      fs.rmSync(wmDir, { recursive: true, force: true });
    }
  });
});
