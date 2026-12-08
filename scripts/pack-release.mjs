import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { execFileSync } from "node:child_process";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(__dirname, "..");
const pkg = JSON.parse(fs.readFileSync(path.join(ROOT, "package.json"), "utf8"));
const VERSION_TAG = `V${pkg.version}`;
const RELEASE_DIR = path.join(ROOT, "release");
const STAGE_ROOT = path.join(RELEASE_DIR, "_stage");
const BUNDLE_DIR = path.join(STAGE_ROOT, `antigravity-gemini-chat-${VERSION_TAG}`);
const ZIP_NAME = `antigravity-gemini-chat-${VERSION_TAG}.zip`;
const ZIP_PATH = path.join(RELEASE_DIR, ZIP_NAME);
const SHA_PATH = `${ZIP_PATH}.sha256`;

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
  const requiredFiles = [
    path.join(ROOT, "dist", "server.cjs"),
    path.join(ROOT, "dist", "app.html"),
    path.join(ROOT, "extension", "dist", "manifest.json"),
    path.join(ROOT, "extension", "dist", "service-worker.js"),
    path.join(ROOT, "extension", "dist", "content.js"),
    path.join(ROOT, "extension", "dist", "popup.html"),
    path.join(ROOT, "extension", "dist", "popup.js"),
  ];
  for (const file of requiredFiles) {
    if (!fs.existsSync(file)) {
      console.error(`[pack] 缺少构建产物: ${file}，请先运行 npm run build`);
      process.exit(1);
    }
  }

  fs.rmSync(STAGE_ROOT, { recursive: true, force: true });
  fs.mkdirSync(BUNDLE_DIR, { recursive: true });

  // 复制预构建插件运行时、安装脚本、文档与即装即用的 Chrome MV3 扩展
  copyRecursive(path.join(ROOT, "plugin"), path.join(BUNDLE_DIR, "plugin"));
  copyRecursive(path.join(ROOT, "dist"), path.join(BUNDLE_DIR, "dist"));
  copyRecursive(path.join(ROOT, "extension", "dist"), path.join(BUNDLE_DIR, "extension", "dist"));
  fs.mkdirSync(path.join(BUNDLE_DIR, "scripts"), { recursive: true });
  fs.copyFileSync(
    path.join(ROOT, "scripts", "install-plugin.mjs"),
    path.join(BUNDLE_DIR, "scripts", "install-plugin.mjs"),
  );
  fs.copyFileSync(
    path.join(ROOT, "scripts", "uninstall-plugin.mjs"),
    path.join(BUNDLE_DIR, "scripts", "uninstall-plugin.mjs"),
  );
  for (const file of ["install.bat", "uninstall.bat", "README.md", "CHANGELOG.md"]) {
    const src = path.join(ROOT, file);
    if (fs.existsSync(src)) {
      fs.copyFileSync(src, path.join(BUNDLE_DIR, file));
    }
  }

  if (fs.existsSync(ZIP_PATH)) {
    fs.rmSync(ZIP_PATH, { force: true });
  }

  if (process.platform === "win32") {
    execFileSync(
      "powershell.exe",
      [
        "-NoLogo",
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        `Compress-Archive -Path '${BUNDLE_DIR.replace(/'/g, "''")}' -DestinationPath '${ZIP_PATH.replace(/'/g, "''")}' -CompressionLevel Optimal -Force`,
      ],
      { stdio: "inherit" },
    );
  } else {
    execFileSync("zip", ["-rq", ZIP_PATH, path.basename(BUNDLE_DIR)], {
      cwd: STAGE_ROOT,
      stdio: "inherit",
    });
  }

  const hash = crypto.createHash("sha256").update(fs.readFileSync(ZIP_PATH)).digest("hex");
  fs.writeFileSync(SHA_PATH, `${hash}  ${ZIP_NAME}\n`, "utf8");
  fs.rmSync(STAGE_ROOT, { recursive: true, force: true });

  const sizeKb = (fs.statSync(ZIP_PATH).size / 1024).toFixed(1);
  console.log(`[pack] 已生成发布包: ${ZIP_PATH} (${sizeKb} KB)`);
  console.log(`[pack] SHA256: ${hash}`);
}

main();
