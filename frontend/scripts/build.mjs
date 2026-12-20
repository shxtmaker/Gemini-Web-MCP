#!/usr/bin/env node
/**
 * Gemini-Web-MCP 统一前端构建脚本（esbuild + TypeScript）
 *
 * 产物：
 * 1. MCP App 单文件 HTML：src/gemini_web_mcp/ui/app.html（零外链、内联 JS/CSS、LF 换行、< 10 MiB）
 * 2. 双浏览器扩展目录：extension/chromium/ 与 extension/firefox/（IIFE 无 eval 无内联脚本）
 * 3. 产物一致性清单：frontend/build-manifest.json（源码与产物精确字节 SHA-256）
 *
 * 用法：
 *   node scripts/build.mjs             # 全量构建（面板 + 双扩展 + 清单）
 *   node scripts/build.mjs --app-only  # 仅构建 MCP App 面板并更新清单
 */

import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import * as esbuild from "esbuild";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const FRONTEND_DIR = path.resolve(__dirname, "..");
const REPO_ROOT = path.resolve(FRONTEND_DIR, "..");

const APP_SRC_DIR = path.join(FRONTEND_DIR, "app");
const APP_OUTPUT_FILE = path.join(REPO_ROOT, "src", "gemini_web_mcp", "ui", "app.html");

const EXT_SRC_DIR = path.join(FRONTEND_DIR, "extension");
const EXT_OUT_ROOT = path.join(REPO_ROOT, "extension");
const EXT_CHROMIUM_OUT = path.join(EXT_OUT_ROOT, "chromium");
const EXT_FIREFOX_OUT = path.join(EXT_OUT_ROOT, "firefox");

const MANIFEST_OUTPUT_FILE = path.join(FRONTEND_DIR, "build-manifest.json");
const MAX_APP_HTML_BYTES = 10 * 1024 * 1024; // MCP App 规范硬上限 10 MiB

const TEXT_EXTENSIONS = new Set([
  ".html",
  ".css",
  ".js",
  ".mjs",
  ".json",
  ".svg",
  ".txt",
  ".md",
  ".ts",
]);

const IGNORED_FILENAMES = new Set([".DS_Store", "Thumbs.db", "desktop.ini"]);

/** 规范化换行符为 LF，确保跨平台构建产物字节一致。 */
function normalizeLf(text) {
  return text.replace(/\r\n/g, "\n").replace(/\r/g, "\n");
}

/** 将绝对路径转为相对仓库根目录的 POSIX 路径。 */
function toPosixRelative(absPath) {
  return path.relative(REPO_ROOT, absPath).split(path.sep).join("/");
}

/** 计算文件精确字节 SHA-256（小写十六进制）。 */
function sha256File(absPath) {
  const buf = fs.readFileSync(absPath);
  return crypto.createHash("sha256").update(buf).digest("hex");
}

/** 递归收集目录下全部文件（按 POSIX 相对路径字典序）。 */
function collectFiles(rootDir) {
  if (!fs.existsSync(rootDir)) {
    return [];
  }
  const results = [];
  const walk = (dir) => {
    const entries = fs.readdirSync(dir, { withFileTypes: true });
    for (const entry of entries) {
      if (IGNORED_FILENAMES.has(entry.name)) {
        continue;
      }
      const fullPath = path.join(dir, entry.name);
      if (entry.isDirectory()) {
        walk(fullPath);
      } else if (entry.isFile()) {
        results.push(fullPath);
      }
    }
  };
  walk(rootDir);
  return results;
}

/** 递归复制目录内容（文本文件统一 LF，二进制文件按字节直拷）。 */
function copyDirRecursive(srcDir, dstDir) {
  fs.mkdirSync(dstDir, { recursive: true });
  const entries = fs.readdirSync(srcDir, { withFileTypes: true });
  for (const entry of entries) {
    if (IGNORED_FILENAMES.has(entry.name)) {
      continue;
    }
    const srcPath = path.join(srcDir, entry.name);
    const dstPath = path.join(dstDir, entry.name);
    if (entry.isDirectory()) {
      copyDirRecursive(srcPath, dstPath);
    } else if (entry.isFile()) {
      const ext = path.extname(entry.name).toLowerCase();
      if (TEXT_EXTENSIONS.has(ext)) {
        const content = normalizeLf(fs.readFileSync(srcPath, "utf8"));
        fs.writeFileSync(dstPath, content, "utf8");
      } else {
        fs.copyFileSync(srcPath, dstPath);
      }
    }
  }
}

/** 转义内联到 <script> 的 JS 文本，避免 </script> 提前闭合标签。 */
function escapeInlineScript(jsCode) {
  return jsCode.replace(/<\/(script)/gi, "<\\/$1");
}

/** 转义内联到 <style> 的 CSS 文本，避免 </style> 提前闭合标签。 */
function escapeInlineStyle(cssCode) {
  return cssCode.replace(/<\/(style)/gi, "<\\/$1");
}

/** 构建单文件 MCP App 配置面板 HTML。 */
async function buildMcpApp() {
  const entryTs = path.join(APP_SRC_DIR, "main.ts");
  const stylesCss = path.join(APP_SRC_DIR, "styles.css");
  const templateHtml = path.join(APP_SRC_DIR, "index.template.html");

  for (const required of [entryTs, stylesCss, templateHtml]) {
    if (!fs.existsSync(required)) {
      throw new Error(`缺少 MCP App 必需源码文件：${toPosixRelative(required)}`);
    }
  }

  // 1. 打包 TypeScript + @modelcontextprotocol/ext-apps 为单束 IIFE
  const jsResult = await esbuild.build({
    entryPoints: [entryTs],
    bundle: true,
    write: false,
    format: "iife",
    platform: "browser",
    target: ["es2022"],
    charset: "utf8",
    minify: true,
    legalComments: "none",
    define: {
      "process.env.NODE_ENV": '"production"',
    },
  });

  if (!jsResult.outputFiles || jsResult.outputFiles.length === 0) {
    throw new Error("esbuild 未产出 MCP App JS 束");
  }
  const bundledJs = normalizeLf(jsResult.outputFiles[0].text).trim();

  // 2. 压缩 CSS
  const rawCss = fs.readFileSync(stylesCss, "utf8");
  const cssResult = await esbuild.transform(rawCss, {
    loader: "css",
    minify: true,
    charset: "utf8",
  });
  const bundledCss = normalizeLf(cssResult.code).trim();

  // 3. 拼装零外链单文件 HTML（使用函数替换避免 $& 等正则替换符误替换）
  const rawTemplate = normalizeLf(fs.readFileSync(templateHtml, "utf8"));
  if (
    !rawTemplate.includes("/*__INLINE_CSS__*/") ||
    !rawTemplate.includes("/*__INLINE_JS__*/")
  ) {
    throw new Error("index.template.html 必须包含 /*__INLINE_CSS__*/ 与 /*__INLINE_JS__*/ 占位符");
  }

  const finalHtml = normalizeLf(
    rawTemplate
      .replace("/*__INLINE_CSS__*/", () => escapeInlineStyle(bundledCss))
      .replace("/*__INLINE_JS__*/", () => escapeInlineScript(bundledJs)),
  );

  // 安全与体积断言
  const htmlBytes = Buffer.byteLength(finalHtml, "utf8");
  if (htmlBytes === 0 || htmlBytes >= MAX_APP_HTML_BYTES) {
    throw new Error(`生成的 app.html 体积异常：${htmlBytes} 字节（上限 ${MAX_APP_HTML_BYTES}）`);
  }
  if (/<script[^>]+src=/i.test(finalHtml) || /<link[^>]+rel=["']stylesheet["']/i.test(finalHtml)) {
    throw new Error("生成的 app.html 检测到外链 script/stylesheet，违反默认 CSP 规范");
  }

  fs.mkdirSync(path.dirname(APP_OUTPUT_FILE), { recursive: true });
  fs.writeFileSync(APP_OUTPUT_FILE, finalHtml.endsWith("\n") ? finalHtml : `${finalHtml}\n`, "utf8");

  console.log(
    `[build] MCP App 构建完成：${toPosixRelative(APP_OUTPUT_FILE)} (${(htmlBytes / 1024).toFixed(1)} KiB)`,
  );
}

/** 构建 Chromium MV3 与 Firefox MV3 双浏览器扩展。 */
async function buildExtensions() {
  if (!fs.existsSync(EXT_SRC_DIR)) {
    console.log("[build] 跳过扩展构建：frontend/extension/ 尚未创建");
    return false;
  }

  const extSrcTsDir = path.join(EXT_SRC_DIR, "src");
  const extPublicDir = path.join(EXT_SRC_DIR, "public");
  const chromiumManifest = path.join(EXT_SRC_DIR, "manifest.chromium.json");
  const firefoxManifest = path.join(EXT_SRC_DIR, "manifest.firefox.json");

  const entries = [
    { name: "background", src: path.join(extSrcTsDir, "background.ts"), out: "background.js" },
    { name: "popup", src: path.join(extSrcTsDir, "popup.ts"), out: "popup.js" },
    { name: "options", src: path.join(extSrcTsDir, "options.ts"), out: "options.js" },
  ];

  // 若目录已存在但入口尚未就绪，提示跳过或报错
  const missingEntries = entries.filter((e) => !fs.existsSync(e.src));
  if (missingEntries.length > 0 || !fs.existsSync(chromiumManifest) || !fs.existsSync(firefoxManifest)) {
    throw new Error(
      `frontend/extension/ 结构不完整，缺少必需入口或 manifest：${[
        ...missingEntries.map((e) => toPosixRelative(e.src)),
        ...(!fs.existsSync(chromiumManifest) ? [toPosixRelative(chromiumManifest)] : []),
        ...(!fs.existsSync(firefoxManifest) ? [toPosixRelative(firefoxManifest)] : []),
      ].join(", ")}`,
    );
  }

  // 使用 esbuild 分别打包三个 IIFE 入口（保持未混淆，便于 Firefox AMO 静态审核与调试）
  const builtScripts = new Map();
  for (const entry of entries) {
    const result = await esbuild.build({
      entryPoints: [entry.src],
      bundle: true,
      write: false,
      format: "iife",
      platform: "browser",
      target: ["es2022"],
      charset: "utf8",
      minify: false,
      legalComments: "none",
      define: {
        "process.env.NODE_ENV": '"production"',
      },
    });
    if (!result.outputFiles || result.outputFiles.length === 0) {
      throw new Error(`esbuild 未产出扩展脚本：${entry.out}`);
    }
    const code = normalizeLf(result.outputFiles[0].text);
    builtScripts.set(entry.out, code.endsWith("\n") ? code : `${code}\n`);
  }

  const targets = [
    { label: "chromium", outDir: EXT_CHROMIUM_OUT, manifestPath: chromiumManifest },
    { label: "firefox", outDir: EXT_FIREFOX_OUT, manifestPath: firefoxManifest },
  ];

  for (const target of targets) {
    fs.rmSync(target.outDir, { recursive: true, force: true });
    fs.mkdirSync(target.outDir, { recursive: true });

    // 1. 复制 public 静态资源（HTML/CSS/icons）
    if (fs.existsSync(extPublicDir)) {
      copyDirRecursive(extPublicDir, target.outDir);
    }

    // 2. 写入打包后的 JS 入口
    for (const [filename, code] of builtScripts.entries()) {
      fs.writeFileSync(path.join(target.outDir, filename), code, "utf8");
    }

    // 3. 写入对应浏览器的 manifest.json（规范化 LF）
    const manifestText = normalizeLf(fs.readFileSync(target.manifestPath, "utf8"));
    // 校验 JSON 合法性
    JSON.parse(manifestText);
    fs.writeFileSync(
      path.join(target.outDir, "manifest.json"),
      manifestText.endsWith("\n") ? manifestText : `${manifestText}\n`,
      "utf8",
    );

    console.log(`[build] 扩展构建完成（${target.label}）：${toPosixRelative(target.outDir)}/`);
  }

  return true;
}

/** 按 POSIX 相对路径字典序构建路径 -> SHA-256 映射对象。 */
function buildHashMap(absPaths) {
  const pairs = absPaths
    .filter((p) => fs.existsSync(p) && fs.statSync(p).isFile())
    .map((p) => [toPosixRelative(p), sha256File(p)]);

  pairs.sort((a, b) => (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0));

  const map = {};
  for (const [rel, hash] of pairs) {
    map[rel] = hash;
  }
  return map;
}

/** 生成产物一致性清单 frontend/build-manifest.json。 */
function writeBuildManifest() {
  const pkg = JSON.parse(fs.readFileSync(path.join(FRONTEND_DIR, "package.json"), "utf8"));
  const version = typeof pkg.version === "string" ? pkg.version : "1.2.0";

  const sourceFiles = [
    path.join(FRONTEND_DIR, "package.json"),
    path.join(FRONTEND_DIR, "scripts", "build.mjs"),
    ...collectFiles(APP_SRC_DIR),
    ...collectFiles(EXT_SRC_DIR),
  ];

  const outputFiles = [
    APP_OUTPUT_FILE,
    ...collectFiles(EXT_CHROMIUM_OUT),
    ...collectFiles(EXT_FIREFOX_OUT),
  ];

  const manifest = {
    version,
    sources: buildHashMap(sourceFiles),
    outputs: buildHashMap(outputFiles),
  };

  const serialized = `${JSON.stringify(manifest, null, 2)}\n`;
  fs.writeFileSync(MANIFEST_OUTPUT_FILE, serialized, "utf8");

  console.log(
    `[build] 产物清单已更新：${toPosixRelative(MANIFEST_OUTPUT_FILE)} ` +
      `(sources=${Object.keys(manifest.sources).length}, outputs=${Object.keys(manifest.outputs).length})`,
  );
}

async function main() {
  const args = new Set(process.argv.slice(2));
  const appOnly = args.has("--app-only");

  await buildMcpApp();
  if (!appOnly) {
    await buildExtensions();
  }
  writeBuildManifest();
}

main().catch((err) => {
  console.error("[build] 构建失败：", err instanceof Error ? err.message : err);
  process.exit(1);
});
