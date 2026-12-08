export interface ExtractedTurn {
  role: "user" | "model";
  markdown: string;
}

export interface SelectorConfig {
  userTurnSelectors: string[];
  modelTurnSelectors: string[];
  actionBarSelectors: string[];
  inputBoxSelectors: string[];
}

export const GEMINI_SELECTORS: SelectorConfig = {
  userTurnSelectors: [
    "user-query",
    "[data-test-id='user-query']",
    ".user-query-container",
    "[data-message-author-role='user']",
  ],
  modelTurnSelectors: [
    "model-response",
    "[data-test-id='model-response']",
    ".model-response-container",
    "[data-message-author-role='model']",
  ],
  actionBarSelectors: [
    "message-actions .buttons-container-v2",
    "message-actions .actions-container",
    "message-actions",
    ".response-footer",
    ".action-buttons",
  ],
  inputBoxSelectors: [
    "rich-textarea .ql-editor[contenteditable='true']",
    "div.ql-editor[contenteditable='true']",
    "div[contenteditable='true'][role='textbox']",
    "div[contenteditable='true'][aria-label]",
    "textarea[aria-label*='Gemini' i]",
    "textarea",
  ],
};

const NOISE_BUTTON_PATTERNS = [
  /^copy(\s+code)?$/i,
  /^复制(代码|内容)?$/,
  /^已复制$/,
  /^copied!?$/i,
  /^转\s*agent$/i,
  /^此条转\s*agent$/i,
  /^show drafts?$/i,
  /^显示草稿$/,
  /^listen$/i,
  /^朗读$/,
  /^good response$/i,
  /^bad response$/i,
  /^share\s*&?\s*export$/i,
  /^分享和导出$/,
  /^modify response$/i,
  /^修改回复$/,
  /^more$/i,
  /^更多$/,
];

const NOISE_TAGS = new Set([
  "BUTTON",
  "SVG",
  "STYLE",
  "SCRIPT",
  "NOSCRIPT",
  "MAT-ICON",
  "MESSAGE-ACTIONS",
  "TTS-CONTROL",
  "FEEDBACK-BUTTONS",
]);

export function isNoiseLine(line: string): boolean {
  const trimmed = line.trim();
  if (!trimmed) return false;
  return NOISE_BUTTON_PATTERNS.some((re) => re.test(trimmed));
}

export function cleanMarkdownText(raw: string): string {
  const normalized = raw.replace(/\r\n/g, "\n").replace(/\u00A0/g, " ");
  const lines = normalized.split("\n");
  const out: string[] = [];
  let inFence = false;

  for (const line of lines) {
    const trimmed = line.trim();
    if (trimmed.startsWith("```")) {
      inFence = !inFence;
      out.push(line.replace(/\s+$/, ""));
      continue;
    }
    if (!inFence && isNoiseLine(line)) {
      continue;
    }
    out.push(inFence ? line.replace(/\s+$/, "") : line.replace(/[ \t]+$/g, ""));
  }

  return out
    .join("\n")
    .replace(/\n{3,}/g, "\n\n")
    .trim();
}

export function detectCodeLanguage(codeEl: Element | null, containerEl?: Element | null): string {
  const checkClass = (el: Element | null | undefined): string => {
    if (!el) return "";
    const cls = el.getAttribute("class") || "";
    const m = cls.match(/(?:language-|lang-)([a-z0-9_+#.-]+)/i);
    return m ? m[1].toLowerCase() : "";
  };

  const fromCode = checkClass(codeEl);
  if (fromCode) return fromCode;

  const fromPre = checkClass(codeEl?.parentElement);
  if (fromPre) return fromPre;

  const langHeader = containerEl?.querySelector(
    ".code-block-decoration span, .code-block-header span, [data-test-id='code-block-language']",
  );
  const label = langHeader?.textContent?.trim().toLowerCase() || "";
  if (label && /^[a-z0-9_+#.-]{1,20}$/i.test(label) && !isNoiseLine(label)) {
    return label;
  }
  return "";
}

function serializeNodeToMarkdown(node: Node): string {
  if (node.nodeType === 3) {
    return node.textContent || "";
  }
  if (node.nodeType !== 1) return "";
  const el = node as Element;
  const tag = el.tagName.toUpperCase();

  if (NOISE_TAGS.has(tag)) return "";
  if (el.getAttribute("aria-hidden") === "true" && tag !== "CODE" && tag !== "PRE") {
    return "";
  }
  if (el.hasAttribute("data-agy-injected")) return "";

  if (tag === "CODE-BLOCK" || (tag === "DIV" && el.classList.contains("code-block"))) {
    const codeEl = el.querySelector("pre code") || el.querySelector("code") || el.querySelector("pre");
    if (codeEl) {
      const lang = detectCodeLanguage(codeEl, el);
      const codeText = (codeEl.textContent || "").replace(/^\n+|\n+$/g, "");
      return `\n\`\`\`${lang}\n${codeText}\n\`\`\`\n\n`;
    }
  }

  if (tag === "PRE") {
    const codeEl = el.querySelector("code") || el;
    const lang = detectCodeLanguage(codeEl, el.parentElement);
    const codeText = (codeEl.textContent || "").replace(/^\n+|\n+$/g, "");
    return `\n\`\`\`${lang}\n${codeText}\n\`\`\`\n\n`;
  }

  if (tag === "CODE") {
    const inline = (el.textContent || "").trim();
    return inline ? `\`${inline.replace(/`/g, "\\`")}\`` : "";
  }

  if (tag === "BR") return "\n";

  const childrenText = Array.from(el.childNodes).map(serializeNodeToMarkdown).join("");

  switch (tag) {
    case "H1":
      return `\n# ${childrenText.trim()}\n\n`;
    case "H2":
      return `\n## ${childrenText.trim()}\n\n`;
    case "H3":
      return `\n### ${childrenText.trim()}\n\n`;
    case "H4":
      return `\n#### ${childrenText.trim()}\n\n`;
    case "P":
      return childrenText.trim() ? `${childrenText.trim()}\n\n` : "";
    case "STRONG":
    case "B":
      return childrenText.trim() ? `**${childrenText.trim()}**` : "";
    case "EM":
    case "I":
      return childrenText.trim() ? `*${childrenText.trim()}*` : "";
    case "A": {
      const href = el.getAttribute("href") || "";
      const text = childrenText.trim();
      if (!text) return "";
      return /^https?:\/\//i.test(href) ? `[${text}](${href})` : text;
    }
    case "LI": {
      const parentTag = el.parentElement?.tagName.toUpperCase();
      if (parentTag === "OL") {
        const siblings = Array.from(el.parentElement?.children || []).filter(
          (c) => c.tagName.toUpperCase() === "LI",
        );
        const idx = siblings.indexOf(el) + 1;
        return `${idx}. ${childrenText.trim()}\n`;
      }
      return `- ${childrenText.trim()}\n`;
    }
    case "UL":
    case "OL":
      return `\n${childrenText}\n`;
    case "BLOCKQUOTE": {
      const quoted = childrenText
        .trim()
        .split("\n")
        .map((l) => `> ${l}`)
        .join("\n");
      return quoted ? `\n${quoted}\n\n` : "";
    }
    case "TR": {
      const cells = Array.from(el.children)
        .filter((c) => c.tagName === "TD" || c.tagName === "TH")
        .map((c) => serializeNodeToMarkdown(c).replace(/\s+/g, " ").trim());
      return cells.length ? `| ${cells.join(" | ")} |\n` : "";
    }
    case "TABLE":
      return `\n${childrenText}\n`;
    default:
      return childrenText;
  }
}

export function extractElementMarkdown(el: Element): string {
  const contentContainer =
    el.querySelector("message-content .markdown") ||
    el.querySelector(".markdown") ||
    el.querySelector(".query-text") ||
    el.querySelector("message-content") ||
    el;
  return cleanMarkdownText(serializeNodeToMarkdown(contentContainer));
}

export function queryFirstMatchingList(root: ParentNode, selectors: string[]): Element[] {
  for (const sel of selectors) {
    const found = Array.from(root.querySelectorAll(sel));
    if (found.length > 0) return found;
  }
  return [];
}

export function findGeminiInputBox(root: ParentNode = document): HTMLElement | null {
  for (const sel of GEMINI_SELECTORS.inputBoxSelectors) {
    const el = root.querySelector<HTMLElement>(sel);
    if (el && el.offsetParent !== null) {
      return el;
    }
  }
  for (const sel of GEMINI_SELECTORS.inputBoxSelectors) {
    const el = root.querySelector<HTMLElement>(sel);
    if (el) return el;
  }
  return null;
}

export function extractConversationTurns(root: ParentNode = document): ExtractedTurn[] {
  const userNodes = queryFirstMatchingList(root, GEMINI_SELECTORS.userTurnSelectors);
  const modelNodes = queryFirstMatchingList(root, GEMINI_SELECTORS.modelTurnSelectors);

  const tagged: Array<{ role: "user" | "model"; el: Element }> = [
    ...userNodes.map((el) => ({ role: "user" as const, el })),
    ...modelNodes.map((el) => ({ role: "model" as const, el })),
  ];

  // 去重并按文档顺序排序
  const unique = tagged.filter((item, idx) => tagged.findIndex((t) => t.el === item.el) === idx);
  unique.sort((a, b) => {
    const pos = a.el.compareDocumentPosition(b.el);
    if (pos & Node.DOCUMENT_POSITION_FOLLOWING) return -1;
    if (pos & Node.DOCUMENT_POSITION_PRECEDING) return 1;
    return 0;
  });

  const turns: ExtractedTurn[] = [];
  for (const item of unique) {
    const md = extractElementMarkdown(item.el);
    if (md) {
      turns.push({ role: item.role, markdown: md });
    }
  }
  return turns;
}

export function formatConversationMarkdown(turns: ExtractedTurn[]): string {
  return turns
    .map((t) => `${t.role === "user" ? "### 用户" : "### Gemini"}\n\n${t.markdown}`)
    .join("\n\n---\n\n");
}

export function deriveConversationTitle(docTitle: string, turns: ExtractedTurn[]): string {
  const cleanedTitle = docTitle
    .replace(/\s*[-–|]\s*Google Gemini\s*$/i, "")
    .replace(/^Google Gemini$/i, "")
    .replace(/^Gemini$/i, "")
    .trim();
  if (cleanedTitle && cleanedTitle.length >= 2) {
    return cleanedTitle.slice(0, 80);
  }
  const firstUser = turns.find((t) => t.role === "user");
  if (firstUser) {
    return firstUser.markdown.split("\n")[0].replace(/^#+\s*/, "").trim().slice(0, 60);
  }
  return "来自网页版 Gemini 的讨论";
}
