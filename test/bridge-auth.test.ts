import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, before, describe, it } from "node:test";
import { AntigravityApiClient } from "../src/antigravity-api.ts";
import {
  BridgeHttpServer,
  isAllowedOrigin,
  validateBridgeRequest,
} from "../src/bridge-http.ts";
import { decodePairingCode, encodePairingCode, StateStore } from "../src/store.ts";
import { WindowManager } from "../src/window-manager.ts";

describe("Bridge 鉴权、Origin 白名单与队列状态机", () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "agy-gc-bridge-test-"));
  const store = new StateStore(tmpDir);
  const windowManager = new WindowManager(store);
  const apiClient = new AntigravityApiClient(store);
  const bridge = new BridgeHttpServer(store, apiClient, windowManager, "0.1.0-test");
  let baseUrl = "";
  let token = "";

  before(async () => {
    // 禁用测试中的系统剪贴板写入
    store.updateSettings({ copyToClipboardOnQueue: false });
    const info = await bridge.start(27632, 27650);
    baseUrl = `http://${info.host}:${info.port}`;
    token = info.token;
  });

  after(async () => {
    await bridge.stop();
    fs.rmSync(tmpDir, { recursive: true, force: true });
  });

  it("配对码编解码 round-trip 正常并拒绝畸形输入", () => {
    const code = encodePairingCode("127.0.0.1", 17632, token);
    assert.ok(code.startsWith("agy-gc:v1:"));
    const decoded = decodePairingCode(code);
    assert.deepEqual(decoded, { v: 1, host: "127.0.0.1", port: 17632, token });

    assert.equal(decodePairingCode(""), null);
    assert.equal(decodePairingCode("agy-gc:v1:invalid"), null);
    assert.equal(
      decodePairingCode(JSON.stringify({ host: "192.168.1.5", port: 17632, token })),
      null,
    );
  });

  it("Origin 白名单仅放行无 Origin 与 chrome-extension://", () => {
    assert.equal(isAllowedOrigin(undefined), true);
    assert.equal(isAllowedOrigin("chrome-extension://abcdefghijklmnopabcdefghijklmnop"), true);
    assert.equal(isAllowedOrigin("https://evil.example.com"), false);
    assert.equal(isAllowedOrigin("https://gemini.google.com"), false);
    assert.equal(isAllowedOrigin("http://127.0.0.1:8080"), false);
  });

  it("validateBridgeRequest 拒绝缺失/错误 Token 或非法 Origin", () => {
    assert.equal(validateBridgeRequest({}, token).statusCode, 401);
    assert.equal(
      validateBridgeRequest({ authorization: "Bearer wrong-token" }, token).statusCode,
      401,
    );
    assert.equal(
      validateBridgeRequest(
        { authorization: `Bearer ${token}`, origin: "https://attacker.test" },
        token,
      ).statusCode,
      403,
    );
    assert.equal(
      validateBridgeRequest(
        {
          authorization: `Bearer ${token}`,
          origin: "chrome-extension://abcdefghijklmnopabcdefghijklmnop",
        },
        token,
      ).ok,
      true,
    );
  });

  it("HTTP 端点拦截未鉴权与跨站请求", async () => {
    const r401 = await fetch(`${baseUrl}/api/health`);
    assert.equal(r401.status, 401);

    const r403 = await fetch(`${baseUrl}/api/health`, {
      headers: {
        Authorization: `Bearer ${token}`,
        Origin: "https://malicious.example",
      },
    });
    assert.equal(r403.status, 403);
  });

  it("合法 Bearer Token 可完成心跳、项目列表、转交入队与收件箱预填消费状态机", async () => {
    const extOrigin = "chrome-extension://abcdefghijklmnopabcdefghijklmnop";
    const headers = {
      Authorization: `Bearer ${token}`,
      Origin: extOrigin,
      "Content-Type": "application/json",
    };

    const healthResp = await fetch(`${baseUrl}/api/health`, { headers });
    assert.equal(healthResp.status, 200);
    const health = (await healthResp.json()) as { ok: boolean; version: string };
    assert.equal(health.ok, true);
    assert.equal(health.version, "0.1.0-test");

    // 1. 左侧栏入队待预填草稿
    const inboxItem = store.enqueueInbox("帮我对比方案 A 与方案 B");
    const pendingResp = await fetch(`${baseUrl}/api/inbox/pending`, { headers });
    assert.equal(pendingResp.status, 200);
    const pendingData = (await pendingResp.json()) as { items: Array<{ id: string; text: string }> };
    assert.equal(pendingData.items.length, 1);
    assert.equal(pendingData.items[0].id, inboxItem.id);

    // 2. 扩展确认预填后 ack 消费
    const ackResp = await fetch(`${baseUrl}/api/inbox/${encodeURIComponent(inboxItem.id)}/ack`, {
      method: "POST",
      headers,
    });
    assert.equal(ackResp.status, 200);

    const pendingAfter = (await (await fetch(`${baseUrl}/api/inbox/pending`, { headers })).json()) as {
      items: unknown[];
    };
    assert.equal(pendingAfter.items.length, 0);

    // 3. 网页端转交上下文至 Agent（在无 LS 环境变量时走合规队列）
    const origLs = process.env.ANTIGRAVITY_LS_ADDRESS;
    const origCsrf = process.env.ANTIGRAVITY_CSRF_TOKEN;
    delete process.env.ANTIGRAVITY_LS_ADDRESS;
    delete process.env.ANTIGRAVITY_CSRF_TOKEN;
    try {
      const handoffResp = await fetch(`${baseUrl}/api/handoff/to-agent`, {
        method: "POST",
        headers,
        body: JSON.stringify({
          title: "架构讨论结论",
          content: "### 结论\n采用双队列 + MCP App 架构。",
          sourceUrl: "https://gemini.google.com/app/test",
          granularity: "conversation",
          model: "pro",
        }),
      });
      assert.equal(handoffResp.status, 200);
      const handoffData = (await handoffResp.json()) as {
        ok: boolean;
        record: { id: string; status: string; mode: string; model: string };
      };
      assert.equal(handoffData.ok, true);
      assert.equal(handoffData.record.mode, "fallback_queue");
      assert.equal(handoffData.record.status, "queued");
      assert.equal(handoffData.record.model, "pro");
      assert.equal(store.listHandoffs().length, 1);
    } finally {
      if (origLs !== undefined) process.env.ANTIGRAVITY_LS_ADDRESS = origLs;
      if (origCsrf !== undefined) process.env.ANTIGRAVITY_CSRF_TOKEN = origCsrf;
    }
  });
});
