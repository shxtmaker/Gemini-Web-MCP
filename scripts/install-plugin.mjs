import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(__dirname, "..");
const PLUGIN_NAME = "antigravity-gemini-chat";
const TARGET_DIR = path.join(os.homedir(), ".gemini", "config", "plugins", PLUGIN_NAME);

function copyRecursive(src, dst) {
  const stat = fs.statSync(src);
  if (stat.isDirectory()) {
    fs.mkdirSync(dst, { recursive: true });
    for (const entry of fs.readdirSync(src)) {
      copyRecursive(path.join(src, entry), path.join(dst, entry));
    }
  } else {
    fs.mkdirSync(path.dirname(dst), { recursive: true });
    fs.copyFileSync(src, dst);
  }
}

function main() {
  const serverCjs = path.join(ROOT, "dist", "server.cjs");
  const appHtml = path.join(ROOT, "dist", "app.html");
  if (!fs.existsSync(serverCjs) || !fs.existsSync(appHtml)) {
    console.error("[install] 缺少构建产物 dist/server.cjs 或 dist/app.html，请先运行 npm run build。");
    process.exit(1);
  }

  fs.mkdirSync(TARGET_DIR, { recursive: true });
  copyRecursive(path.join(ROOT, "plugin"), TARGET_DIR);

  const targetDist = path.join(TARGET_DIR, "dist");
  fs.mkdirSync(targetDist, { recursive: true });
  fs.copyFileSync(serverCjs, path.join(targetDist, "server.cjs"));
  fs.copyFileSync(appHtml, path.join(targetDist, "app.html"));

  console.log(`[install] 插件已安装到: ${TARGET_DIR}`);
  console.log(`[install] Chrome MV3 扩展已构建于: ${path.join(ROOT, "extension", "dist")}`);
  console.log("[install] 下一步: 在 Antigravity 左侧栏打开「Gemini Chat」，点击「配对与设置」复制一键配对码并在 Chrome 扩展弹窗粘贴即可。");
}

main();
