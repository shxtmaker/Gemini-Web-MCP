import assert from "node:assert/strict";
import { describe, it } from "node:test";
import {
  cleanMarkdownText,
  deriveConversationTitle,
  detectCodeLanguage,
  formatConversationMarkdown,
  isNoiseLine,
} from "../extension/src/selectors.ts";

describe("Gemini DOM 清洗、标题推导与 Markdown 格式化", () => {
  it("剥离网页 UI 杂音按钮文字，同时完整保留代码块内部内容", () => {
    const raw = [
      "下面给出建议方案：",
      "Show drafts",
      "Copy code",
      "```ts",
      "// Copy code 注释位于代码块内必须保留",
      "const msg = '复制代码';",
      "console.log(msg);",
      "```",
      "复制代码",
      "已复制",
      "此条转 Agent",
      "朗读",
      "",
      "",
      "",
      "总结完成。",
    ].join("\n");

    const cleaned = cleanMarkdownText(raw);
    assert.ok(cleaned.includes("// Copy code 注释位于代码块内必须保留"));
    assert.ok(cleaned.includes("const msg = '复制代码';"));
    assert.ok(cleaned.includes("总结完成。"));
    assert.ok(!cleaned.includes("\nShow drafts\n"));
    assert.ok(!cleaned.includes("\n此条转 Agent\n"));
    assert.ok(!cleaned.includes("\n\n\n"));
  });

  it("isNoiseLine 精准识别常见按钮文案且不误伤正文", () => {
    assert.equal(isNoiseLine("Copy code"), true);
    assert.equal(isNoiseLine("复制代码"), true);
    assert.equal(isNoiseLine("此条转 Agent"), true);
    assert.equal(isNoiseLine("Share & export"), true);
    assert.equal(isNoiseLine("请帮我分析这份 TypeScript 代码"), false);
  });

  it("formatConversationMarkdown 按用户/Gemini 角色顺序拼接", () => {
    const md = formatConversationMarkdown([
      { role: "user", markdown: "如何设计插件？" },
      { role: "model", markdown: "建议采用官方 MCP App。" },
    ]);
    assert.equal(md, "### 用户\n\n如何设计插件？\n\n---\n\n### Gemini\n\n建议采用官方 MCP App。");
  });

  it("deriveConversationTitle 剥离 Google Gemini 后缀并支持首轮提问兜底", () => {
    assert.equal(
      deriveConversationTitle("Antigravity 架构设计 - Google Gemini", []),
      "Antigravity 架构设计",
    );
    assert.equal(
      deriveConversationTitle("Google Gemini", [
        { role: "user", markdown: "# 如何优化分屏体验\n更多细节" },
      ]),
      "如何优化分屏体验",
    );
    assert.equal(deriveConversationTitle("Gemini", []), "来自网页版 Gemini 的讨论");
  });

  it("detectCodeLanguage 支持 class 与代码块头部标签回退", () => {
    const fakeCodeEl = {
      getAttribute: (name: string) => (name === "class" ? "hljs language-typescript" : null),
      parentElement: null,
    } as unknown as Element;
    assert.equal(detectCodeLanguage(fakeCodeEl, null), "typescript");

    const fakeCodeNoClass = {
      getAttribute: () => "",
      parentElement: null,
    } as unknown as Element;
    const fakeContainer = {
      querySelector: () => ({ textContent: "Python" }),
    } as unknown as Element;
    assert.equal(detectCodeLanguage(fakeCodeNoClass, fakeContainer), "python");
  });
});
