#!/usr/bin/env node
/**
 * Firefox 扩展校验与 AMO Unlisted 签名脚本。
 *
 * 用法：
 *   node scripts/sign-firefox.mjs --lint-only   # 仅执行 manifest 前置校验与 web-ext lint（零错误）
 *   node scripts/sign-firefox.mjs               # 使用环境变量凭据向 AMO 申请 unlisted 签名并输出至 release/
 *
 * 安全规范：
 * - 凭据严格仅从环境变量 `WEB_EXT_API_KEY`（JWT issuer）与 `WEB_EXT_API_SECRET`（JWT secret）读取；
 * - 绝不硬编码、落盘或在终端输出任何凭据值；
 * - 签名凭据通过子进程环境变量传递而非命令行参数，避免进程列表泄露。
 */

import crypto from "node:crypto";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const FRONTEND_DIR = path.resolve(__dirname, "..");
const REPO_ROOT = path.resolve(FRONTEND_DIR, "..");

const FIREFOX_EXT_DIR = path.join(REPO_ROOT, "extension", "firefox");
const FIREFOX_MANIFEST_PATH = path.join(FIREFOX_EXT_DIR, "manifest.json");
const TMP_ARTIFACTS_DIR = path.join(REPO_ROOT, ".web-ext-artifacts");
const RELEASE_DIR = path.join(REPO_ROOT, "release");
const WEB_EXT_BIN = path.join(FRONTEND_DIR, "node_modules", "web-ext", "bin", "web-ext.js");

const PNG_SIGNATURE = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);

/** 校验 PNG 文件头与 IHDR 宽高是否与声明尺寸一致。 */
function validatePngIcon(filePath, expectedSize) {
  if (!fs.existsSync(filePath)) {
    throw new Error(`图标文件不存在：${path.relative(REPO_ROOT, filePath)}`);
  }
  const buf = fs.readFileSync(filePath);
  if (buf.length < 24 || !buf.subarray(0, 8).equals(PNG_SIGNATURE)) {
    throw new Error(`图标文件不是有效 PNG：${path.relative(REPO_ROOT, filePath)}`);
  }
  const width = buf.readUInt32BE(16);
  const height = buf.readUInt32BE(20);
  if (width !== expectedSize || height !== expectedSize) {
    throw new Error(
      `图标尺寸不匹配：${path.relative(REPO_ROOT, filePath)} 实际为 ${width}x${height}，声明为 ${expectedSize}x${expectedSize}`,
    );
  }
}

/** 前置校验 extension/firefox/manifest.json 与关键资源完整性。 */
function validateFirefoxManifest() {
  if (!fs.existsSync(FIREFOX_EXT_DIR)) {
    throw new Error(
      "未找到构建产物目录 extension/firefox/，请先在 frontend/ 目录执行 npm run build。",
    );
  }
  if (!fs.existsSync(FIREFOX_MANIFEST_PATH)) {
    throw new Error("缺少 extension/firefox/manifest.json，请先执行 npm run build。");
  }

  let manifest;
  try {
    manifest = JSON.parse(fs.readFileSync(FIREFOX_MANIFEST_PATH, "utf8"));
  } catch (err) {
    throw new Error(
      `extension/firefox/manifest.json 不是合法 JSON：${err instanceof Error ? err.message : String(err)}`,
    );
  }

  if (manifest.manifest_version !== 3) {
    throw new Error(`manifest_version 必须为 3，当前为：${String(manifest.manifest_version)}`);
  }

  const version = typeof manifest.version === "string" ? manifest.version.trim() : "";
  if (!/^\d+(\.\d+){1,3}$/.test(version)) {
    throw new Error(`扩展版本号格式无效：${String(manifest.version)}`);
  }

  if (manifest.content_scripts !== undefined) {
    throw new Error("安全红线冲突：扩展严禁声明 content_scripts。");
  }

  const gecko = manifest?.browser_specific_settings?.gecko;
  const geckoId = typeof gecko?.id === "string" ? gecko.id.trim() : "";
  if (!geckoId) {
    throw new Error("Firefox manifest 缺少 browser_specific_settings.gecko.id。");
  }
  if (typeof gecko?.strict_min_version !== "string" || gecko.strict_min_version.trim().length === 0) {
    throw new Error("Firefox manifest 缺少 browser_specific_settings.gecko.strict_min_version。");
  }

  const bgScripts = manifest?.background?.scripts;
  if (!Array.isArray(bgScripts) || bgScripts.length === 0) {
    throw new Error("Firefox MV3 manifest 必须声明 background.scripts。");
  }
  for (const scriptRel of bgScripts) {
    const absScript = path.join(FIREFOX_EXT_DIR, String(scriptRel));
    if (!fs.existsSync(absScript)) {
      throw new Error(`缺少后台脚本文件：${scriptRel}`);
    }
  }

  // 校验 icons 与 action.default_icon 指向真实且尺寸一致的 PNG
  for (const iconMap of [manifest.icons, manifest?.action?.default_icon]) {
    if (!iconMap || typeof iconMap !== "object") {
      throw new Error("manifest 必须同时声明 icons 与 action.default_icon。");
    }
    for (const [sizeKey, relPath] of Object.entries(iconMap)) {
      const sizeNum = Number(sizeKey);
      if (!Number.isInteger(sizeNum) || sizeNum <= 0) {
        throw new Error(`无效图标尺寸键：${sizeKey}`);
      }
      validatePngIcon(path.join(FIREFOX_EXT_DIR, String(relPath)), sizeNum);
    }
  }

  return { version, geckoId, minVersion: gecko.strict_min_version.trim() };
}

/** 调用本地 node_modules 安装的 web-ext CLI。 */
function runWebExt(args, extraEnv = {}) {
  if (!fs.existsSync(WEB_EXT_BIN)) {
    throw new Error(
      "未找到本地 web-ext（frontend/node_modules/web-ext/bin/web-ext.js），请先在 frontend/ 执行 npm install。",
    );
  }

  const child = spawnSync(process.execPath, [WEB_EXT_BIN, ...args], {
    cwd: FRONTEND_DIR,
    stdio: "inherit",
    env: {
      ...process.env,
      ...extraEnv,
    },
  });

  if (child.error) {
    throw child.error;
  }
  return child.status ?? 1;
}

/** 计算文件 SHA-256 十六进制摘要。 */
function computeSha256(filePath) {
  const hash = crypto.createHash("sha256");
  hash.update(fs.readFileSync(filePath));
  return hash.digest("hex");
}

function main() {
  const args = new Set(process.argv.slice(2));
  const lintOnly = args.has("--lint-only");

  // 1. 前置校验 Firefox manifest 与图标
  const meta = validateFirefoxManifest();
  console.log(
    `[sign-firefox] Manifest 前置校验通过：id=${meta.geckoId}, version=${meta.version}, strict_min_version=${meta.minVersion}`,
  );

  // 2. 执行 web-ext lint（AMO unlisted 自托管模式检查零错误）
  console.log("[sign-firefox] 正在运行 web-ext lint 校验 extension/firefox/ ...");
  const lintExit = runWebExt([
    "lint",
    "--source-dir",
    FIREFOX_EXT_DIR,
    "--self-hosted",
    "--no-input",
    "--no-config-discovery",
  ]);
  if (lintExit !== 0) {
    console.error(`[sign-firefox] web-ext lint 校验未通过（退出码 ${lintExit}）。`);
    process.exit(lintExit);
  }
  console.log("[sign-firefox] web-ext lint 校验通过（零错误）。");

  if (lintOnly) {
    return;
  }

  // 3. 严格仅从环境变量读取 AMO API 凭据（绝不落盘或打印值）
  const apiKey = (process.env.WEB_EXT_API_KEY ?? "").trim();
  const apiSecret = (process.env.WEB_EXT_API_SECRET ?? "").trim();

  if (!apiKey || !apiSecret) {
    console.error(
      [
        "[sign-firefox] 缺少 AMO 签名凭据环境变量，已中止签名。",
        "请在 Firefox 开发者中心（https://addons.mozilla.org/developers/addon/api/key/）生成 API 凭据，并在当前终端设置以下环境变量后重试：",
        "  - WEB_EXT_API_KEY    （JWT issuer）",
        "  - WEB_EXT_API_SECRET （JWT secret）",
        "",
        "示例（PowerShell）：",
        '  $env:WEB_EXT_API_KEY = "user:12345678:999"',
        '  $env:WEB_EXT_API_SECRET = "<your-jwt-secret>"',
        "  npm --prefix frontend run sign:firefox",
        "",
        "安全提示：凭据仅从进程环境变量读取，绝不写入仓库或磁盘文件；每次重新签名必须递增扩展版本号。",
      ].join("\n"),
    );
    process.exit(1);
  }

  // 4. 调用 web-ext sign --channel=unlisted（通过环境变量注入凭据，避免命令行参数暴露）
  fs.rmSync(TMP_ARTIFACTS_DIR, { recursive: true, force: true });
  fs.mkdirSync(TMP_ARTIFACTS_DIR, { recursive: true });

  const targetFilename = `gemini-web-mcp-firefox-${meta.version}.xpi`;
  const targetXpiPath = path.join(RELEASE_DIR, targetFilename);
  const targetTmpPath = `${targetXpiPath}.tmp`;
  const targetShaPath = `${targetXpiPath}.sha256`;

  try {
    console.log(`[sign-firefox] 正在向 AMO 提交 unlisted 签名（version=${meta.version}）...`);
    const signExit = runWebExt(
      [
        "sign",
        "--channel=unlisted",
        "--source-dir",
        FIREFOX_EXT_DIR,
        "--artifacts-dir",
        TMP_ARTIFACTS_DIR,
        "--no-input",
        "--no-config-discovery",
      ],
      {
        WEB_EXT_API_KEY: apiKey,
        WEB_EXT_API_SECRET: apiSecret,
      },
    );

    if (signExit !== 0) {
      console.error(`[sign-firefox] AMO unlisted 签名失败（退出码 ${signExit}）。`);
      process.exit(signExit);
    }

    const artifactEntries = fs.readdirSync(TMP_ARTIFACTS_DIR);
    const xpiFiles = artifactEntries.filter((name) => name.toLowerCase().endsWith(".xpi"));
    if (xpiFiles.length === 0) {
      throw new Error("签名命令已退出，但未在临时产物目录中找到生成的 .xpi 文件。");
    }

    const producedXpi = path.join(TMP_ARTIFACTS_DIR, xpiFiles[0]);
    fs.mkdirSync(RELEASE_DIR, { recursive: true });
    fs.copyFileSync(producedXpi, targetTmpPath);
    fs.renameSync(targetTmpPath, targetXpiPath);

    const sha256 = computeSha256(targetXpiPath);
    fs.writeFileSync(targetShaPath, `${sha256}  ${targetFilename}\n`, "utf8");

    console.log(`[sign-firefox] 签名完成！`);
    console.log(`  XPI 产物：${path.relative(REPO_ROOT, targetXpiPath)}`);
    console.log(`  SHA-256： ${sha256}（已写入 ${path.relative(REPO_ROOT, targetShaPath)}）`);
    console.log("  安装方式：将 .xpi 直接拖入 Firefox 浏览器窗口即可永久安装。");
  } finally {
    fs.rmSync(TMP_ARTIFACTS_DIR, { recursive: true, force: true });
    if (fs.existsSync(targetTmpPath)) {
      fs.rmSync(targetTmpPath, { force: true });
    }
  }
}

try {
  main();
} catch (err) {
  console.error("[sign-firefox] 执行失败：", err instanceof Error ? err.message : String(err));
  process.exit(1);
}
