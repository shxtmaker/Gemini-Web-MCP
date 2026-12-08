import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import zlib from "node:zlib";
import { fileURLToPath } from "node:url";
import * as esbuild from "esbuild";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(__dirname, "..");
const DIST_DIR = path.join(ROOT, "dist");
const EXT_DIR = path.join(ROOT, "extension");
const EXT_DIST_DIR = path.join(EXT_DIR, "dist");
const EXT_ICONS_DIR = path.join(EXT_DIR, "icons");

// 纯 Node.js 生成真实有效 RGBA PNG（零外部依赖，严格匹配 16/48/128 像素尺寸）
function crc32(buf) {
  let c = 0xffffffff;
  for (let i = 0; i < buf.length; i++) {
    c ^= buf[i];
    for (let k = 0; k < 8; k++) {
      c = (c >>> 1) ^ (c & 1 ? 0xedb88320 : 0);
    }
  }
  return (c ^ 0xffffffff) >>> 0;
}

function pngChunk(type, data) {
  const len = Buffer.alloc(4);
  len.writeUInt32BE(data.length, 0);
  const typeBuf = Buffer.from(type, "ascii");
  const crcBuf = Buffer.alloc(4);
  crcBuf.writeUInt32BE(crc32(Buffer.concat([typeBuf, data])), 0);
  return Buffer.concat([len, typeBuf, data, crcBuf]);
}

function renderIconPng(size) {
  const raw = Buffer.alloc(size * (1 + size * 4));
  const half = (size - 1) / 2;
  const pad = Math.max(1, size * 0.08);
  const inner = size / 2 - pad;
  const radius = size * 0.24;

  for (let y = 0; y < size; y++) {
    const rowStart = y * (1 + size * 4);
    raw[rowStart] = 0; // filter type None
    for (let x = 0; x < size; x++) {
      const dx = Math.abs(x - half);
      const dy = Math.abs(y - half);

      // 圆角矩形距离场
      const qx = Math.max(dx - (inner - radius), 0);
      const qy = Math.max(dy - (inner - radius), 0);
      const dist = Math.hypot(qx, qy) - radius;

      const px = rowStart + 1 + x * 4;
      if (dist > 0.75) {
        raw[px] = 0;
        raw[px + 1] = 0;
        raw[px + 2] = 0;
        raw[px + 3] = 0;
        continue;
      }

      const edgeAlpha = dist <= -0.75 ? 1 : Math.max(0, Math.min(1, (0.75 - dist) / 1.5));
      const t = (x + y) / (2 * size);
      // 蓝青渐变 #0EA5E9 -> #2563EB
      let r = Math.round(14 + (37 - 14) * t);
      let g = Math.round(165 + (99 - 165) * t);
      let b = Math.round(233 + (235 - 233) * t);

      // 居中四芒星形（|u|^0.55 + |v|^0.55 <= r^0.55）
      const nx = Math.abs((x - half) / (size * 0.3));
      const ny = Math.abs((y - half) / (size * 0.3));
      const star = Math.pow(nx, 0.58) + Math.pow(ny, 0.58);
      if (star < 1.0) {
        const blend = star < 0.85 ? 1 : (1.0 - star) / 0.15;
        r = Math.round(r + (255 - r) * blend);
        g = Math.round(g + (255 - g) * blend);
        b = Math.round(b + (255 - b) * blend);
      }

      raw[px] = r;
      raw[px + 1] = g;
      raw[px + 2] = b;
      raw[px + 3] = Math.round(255 * edgeAlpha);
    }
  }

  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(size, 0);
  ihdr.writeUInt32BE(size, 4);
  ihdr[8] = 8; // bit depth
  ihdr[9] = 6; // RGBA
  ihdr[10] = 0;
  ihdr[11] = 0;
  ihdr[12] = 0;

  const signature = Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]);
  const idat = zlib.deflateSync(raw, { level: 9 });
  return Buffer.concat([
    signature,
    pngChunk("IHDR", ihdr),
    pngChunk("IDAT", idat),
    pngChunk("IEND", Buffer.alloc(0)),
  ]);
}

function generateIcons() {
  fs.mkdirSync(EXT_ICONS_DIR, { recursive: true });
  const outIconsDir = path.join(EXT_DIST_DIR, "icons");
  fs.mkdirSync(outIconsDir, { recursive: true });

  for (const size of [16, 48, 128]) {
    const png = renderIconPng(size);
    const filename = `icon-${size}.png`;
    fs.writeFileSync(path.join(EXT_ICONS_DIR, filename), png);
    fs.writeFileSync(path.join(outIconsDir, filename), png);
  }
}

async function buildServer() {
  fs.mkdirSync(DIST_DIR, { recursive: true });
  await esbuild.build({
    entryPoints: [path.join(ROOT, "src", "server.ts")],
    bundle: true,
    outfile: path.join(DIST_DIR, "server.cjs"),
    format: "cjs",
    platform: "node",
    target: "node22",
    sourcemap: false,
    logLevel: "warning",
  });
}

async function buildMcpAppHtml() {
  const uiRes = await esbuild.build({
    entryPoints: [path.join(ROOT, "ui", "app.ts")],
    bundle: true,
    write: false,
    format: "iife",
    platform: "browser",
    target: "es2022",
    minify: true,
    logLevel: "warning",
  });
  const jsCode = uiRes.outputFiles[0].text.replace(/<\/script/gi, "<\\/script");
  const cssCode = fs
    .readFileSync(path.join(ROOT, "ui", "styles.css"), "utf8")
    .replace(/<\/style/gi, "<\\/style");
  const template = fs.readFileSync(path.join(ROOT, "ui", "index.html"), "utf8");

  // 必须使用函数返回值，防止 JS/CSS 中的 $`、$&、$'、$$ 被 String.prototype.replace 误当作替换模板展开
  const html = template
    .replace("<!-- INLINE_STYLE_PLACEHOLDER -->", () => `<style>\n${cssCode}\n</style>`)
    .replace("<!-- INLINE_SCRIPT_PLACEHOLDER -->", () => `<script>\n${jsCode}\n</script>`);

  if (
    html.includes("<!-- INLINE_STYLE_PLACEHOLDER -->") ||
    html.includes("<!-- INLINE_SCRIPT_PLACEHOLDER -->")
  ) {
    throw new Error("[build] dist/app.html 占位符替换不完整");
  }

  const scriptMatches = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)];
  if (scriptMatches.length !== 1) {
    throw new Error(`[build] dist/app.html 预期包含 1 个内联 <script>，实际为 ${scriptMatches.length}`);
  }
  // 校验内联脚本语法完整，杜绝打包损坏导致全部按钮失效
  new vm.Script(scriptMatches[0][1], { filename: "dist/app.html#<script>" });

  fs.writeFileSync(path.join(DIST_DIR, "app.html"), html, "utf8");
}

async function buildExtension() {
  fs.mkdirSync(EXT_DIST_DIR, { recursive: true });
  generateIcons();

  await Promise.all([
    esbuild.build({
      entryPoints: [path.join(EXT_DIR, "src", "service-worker.ts")],
      bundle: true,
      outfile: path.join(EXT_DIST_DIR, "service-worker.js"),
      format: "esm",
      platform: "browser",
      target: "chrome120",
      minify: true,
      logLevel: "warning",
    }),
    esbuild.build({
      entryPoints: [path.join(EXT_DIR, "src", "content.ts")],
      bundle: true,
      outfile: path.join(EXT_DIST_DIR, "content.js"),
      format: "iife",
      platform: "browser",
      target: "chrome120",
      minify: true,
      logLevel: "warning",
    }),
    esbuild.build({
      entryPoints: [path.join(EXT_DIR, "src", "popup.ts")],
      bundle: true,
      outfile: path.join(EXT_DIST_DIR, "popup.js"),
      format: "iife",
      platform: "browser",
      target: "chrome120",
      minify: true,
      logLevel: "warning",
    }),
  ]);

  fs.copyFileSync(
    path.join(EXT_DIR, "manifest.json"),
    path.join(EXT_DIST_DIR, "manifest.json"),
  );
  fs.copyFileSync(
    path.join(EXT_DIR, "src", "popup.html"),
    path.join(EXT_DIST_DIR, "popup.html"),
  );
}

async function main() {
  const start = Date.now();
  await Promise.all([buildServer(), buildMcpAppHtml(), buildExtension()]);
  const serverSize = (fs.statSync(path.join(DIST_DIR, "server.cjs")).size / 1024).toFixed(1);
  const htmlSize = (fs.statSync(path.join(DIST_DIR, "app.html")).size / 1024).toFixed(1);
  console.log(
    `[build] 完成 (${Date.now() - start}ms): dist/server.cjs (${serverSize} KB), dist/app.html (${htmlSize} KB), extension/dist/`,
  );
}

main().catch((err) => {
  console.error("[build] 失败:", err);
  process.exit(1);
});
