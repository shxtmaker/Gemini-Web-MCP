import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { describe, it } from "node:test";
import type { WindowInfo } from "../src/types.ts";
import {
  computeSplitRects,
  selectAntigravityWindow,
  selectGeminiWindow,
} from "../src/window-manager.ts";

describe("Windows 窗口分屏矩形计算与匹配策略", () => {
  it("5K 200% DPI 工作区按 58/42 分屏并精准补偿 11px DWM 隐形边框", () => {
    const workArea = { left: 0, top: 0, right: 5120, bottom: 2784 };
    const agyBounds = {
      rect: { left: 2079, top: 462, right: 4973, bottom: 2364 },
      extRect: { left: 2090, top: 462, right: 4962, bottom: 2353 },
    };
    const gemBounds = {
      rect: { left: 1634, top: 327, right: 4212, bottom: 2465 },
      extRect: { left: 1645, top: 327, right: 4201, bottom: 2454 },
    };

    const layout = computeSplitRects(workArea, agyBounds, gemBounds, "58/42");
    const expectedAgyVisibleW = Math.round(5120 * 0.58); // 2970
    const expectedGemVisibleW = 5120 - expectedAgyVisibleW; // 2150

    assert.equal(layout.antigravity.x, -11);
    assert.equal(layout.antigravity.y, 0);
    assert.equal(layout.antigravity.width, expectedAgyVisibleW + 22);
    assert.equal(layout.antigravity.height, 2784 + 11);

    assert.equal(layout.gemini.x, expectedAgyVisibleW - 11);
    assert.equal(layout.gemini.y, 0);
    assert.equal(layout.gemini.width, expectedGemVisibleW + 22);
    assert.equal(layout.gemini.height, 2784 + 11);
  });

  it("多显示器负坐标副屏 50/50 均分计算正确", () => {
    const workArea = { left: -1920, top: 0, right: 0, bottom: 1040 };
    const zeroPad = {
      rect: { left: -1800, top: 100, right: -200, bottom: 900 },
      extRect: { left: -1800, top: 100, right: -200, bottom: 900 },
    };
    const layout = computeSplitRects(workArea, zeroPad, zeroPad, "50/50");
    assert.deepEqual(layout.antigravity, { x: -1920, y: 0, width: 960, height: 1040 });
    assert.deepEqual(layout.gemini, { x: -960, y: 0, width: 960, height: 1040 });
  });

  it("selectGeminiWindow 优先命中独立 App 窗与已追踪 HWND，避免误中普通 Gmail 窗", () => {
    const baseRect = { left: 0, top: 0, right: 1000, bottom: 800 };
    const windows: WindowInfo[] = [
      {
        processName: "Antigravity",
        pid: 100,
        hwnd: "1001",
        className: "Chrome_WidgetWin_1",
        title: "Gemini Chat - Antigravity",
        rect: baseRect,
        extRect: baseRect,
        workArea: baseRect,
        isZoomed: false,
        isIconic: false,
        isAppStyle: false,
      },
      {
        processName: "chrome",
        pid: 200,
        hwnd: "2001",
        className: "Chrome_WidgetWin_1",
        title: "Inbox - Gmail - Google Chrome",
        rect: baseRect,
        extRect: baseRect,
        workArea: baseRect,
        isZoomed: false,
        isIconic: false,
        isAppStyle: false,
      },
      {
        processName: "chrome",
        pid: 200,
        hwnd: "2002",
        className: "Chrome_WidgetWin_1",
        title: "Google Gemini - Google Chrome",
        rect: baseRect,
        extRect: baseRect,
        workArea: baseRect,
        isZoomed: false,
        isIconic: false,
        isAppStyle: false,
      },
      {
        processName: "chrome",
        pid: 200,
        hwnd: "2003",
        className: "Chrome_WidgetWin_1",
        title: "Google Gemini",
        rect: baseRect,
        extRect: baseRect,
        workArea: baseRect,
        isZoomed: false,
        isIconic: false,
        isAppStyle: true,
      },
    ];

    assert.equal(selectAntigravityWindow(windows)?.hwnd, "1001");
    assert.equal(selectGeminiWindow(windows, {})?.hwnd, "2003");
    assert.equal(selectGeminiWindow(windows, { preferredHwnd: "2002" })?.hwnd, "2002");
  });

  it("构建产物包含合法 PNG 图标文件且尺寸与 manifest 声明严格一致", () => {
    const iconsDir = path.resolve(import.meta.dirname, "..", "extension", "dist", "icons");
    for (const size of [16, 48, 128]) {
      const file = path.join(iconsDir, `icon-${size}.png`);
      assert.ok(fs.existsSync(file), `Missing ${file}`);
      const buf = fs.readFileSync(file);
      // 校验 PNG 文件头与 IHDR 宽高
      assert.equal(buf.subarray(0, 8).toString("hex"), "89504e470d0a1a0a");
      assert.equal(buf.readUInt32BE(16), size);
      assert.equal(buf.readUInt32BE(20), size);
    }
  });
});
