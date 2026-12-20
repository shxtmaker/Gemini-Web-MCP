"""前端构建产物一致性、双浏览器扩展合规性与 Wheel 打包验证测试套件。

覆盖：
1. src/gemini_web_mcp/ui/app.html、extension/chromium/、extension/firefox/ 全部存在，
   且与 frontend/build-manifest.json 的源码哈希及产物哈希逐文件严格一致（防漏重建）
2. MCP App 单文件 HTML 体积（< 10 MiB）、零外链、无 BOM 与 LF 换行校验
3. Chromium MV3 / Firefox MV3 双扩展 manifest.json 校验：
   MV3、无 content_scripts、最小权限 + optional_host_permissions、
   真实 PNG 图标尺寸校验（16/48/128）、Firefox gecko.id == "gemini-web-mcp@lqy.local"、
   无内联脚本与无 eval
4. frontend/scripts/sign-firefox.mjs 存在、仅从环境变量读取凭据、无硬编码凭据
5. uv build --wheel 在临时目录构建出的 .whl 实际包含 gemini_web_mcp/ui/app.html 且字节一致
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import struct
import subprocess
import zipfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
FRONTEND_DIR = PROJECT_ROOT / "frontend"
APP_HTML_PATH = PROJECT_ROOT / "src" / "gemini_web_mcp" / "ui" / "app.html"
EXT_CHROMIUM_DIR = PROJECT_ROOT / "extension" / "chromium"
EXT_FIREFOX_DIR = PROJECT_ROOT / "extension" / "firefox"
BUILD_MANIFEST_PATH = FRONTEND_DIR / "build-manifest.json"
SIGN_FIREFOX_SCRIPT = FRONTEND_DIR / "scripts" / "sign-firefox.mjs"

IGNORED_FILENAMES = frozenset({".DS_Store", "Thumbs.db", "desktop.ini"})
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
MAX_APP_HTML_BYTES = 10 * 1024 * 1024


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _to_posix_rel(path: Path) -> str:
    return path.relative_to(PROJECT_ROOT).as_posix()


def _collect_files(root: Path) -> list[Path]:
    if not root.exists():
        return []
    files: list[Path] = []
    for p in root.rglob("*"):
        if p.is_file() and p.name not in IGNORED_FILENAMES:
            files.append(p)
    return files


def _read_png_dimensions(png_path: Path) -> tuple[int, int]:
    data = png_path.read_bytes()
    assert len(data) >= 24, f"PNG 文件过短：{png_path}"
    assert data[:8] == PNG_SIGNATURE, f"非合法 PNG 文件头：{png_path}"
    assert data[12:16] == b"IHDR", f"PNG 缺少 IHDR 块：{png_path}"
    width, height = struct.unpack(">II", data[16:24])
    return width, height


# -----------------------------
# 1. 构建清单与源码/产物哈希一致性校验
# -----------------------------


def test_build_manifest_matches_all_sources_and_outputs() -> None:
    """校验 frontend/build-manifest.json 与实际源码及产出文件的路径集合、SHA-256 精确一致。"""
    assert BUILD_MANIFEST_PATH.is_file(), "缺少 frontend/build-manifest.json"
    manifest = json.loads(BUILD_MANIFEST_PATH.read_text(encoding="utf-8"))
    assert manifest["version"] == "1.2.0"
    assert isinstance(manifest.get("sources"), dict) and len(manifest["sources"]) > 0
    assert isinstance(manifest.get("outputs"), dict) and len(manifest["outputs"]) > 0

    # 与 frontend/scripts/build.mjs 一致地重新扫描所有源码
    actual_source_paths = [
        FRONTEND_DIR / "package.json",
        FRONTEND_DIR / "scripts" / "build.mjs",
        *_collect_files(FRONTEND_DIR / "app"),
        *_collect_files(FRONTEND_DIR / "extension"),
    ]
    actual_sources = {
        _to_posix_rel(p): _sha256_file(p)
        for p in sorted(actual_source_paths, key=_to_posix_rel)
        if p.is_file()
    }
    assert actual_sources == manifest["sources"], (
        "前端源码与 frontend/build-manifest.json 不一致，请重新运行 npm --prefix frontend run build"
    )

    # 重新扫描全部生成产物
    assert APP_HTML_PATH.is_file(), "缺少构建产物 src/gemini_web_mcp/ui/app.html"
    assert EXT_CHROMIUM_DIR.is_dir(), "缺少构建产物目录 extension/chromium/"
    assert EXT_FIREFOX_DIR.is_dir(), "缺少构建产物目录 extension/firefox/"

    actual_output_paths = [
        APP_HTML_PATH,
        *_collect_files(EXT_CHROMIUM_DIR),
        *_collect_files(EXT_FIREFOX_DIR),
    ]
    actual_outputs = {
        _to_posix_rel(p): _sha256_file(p)
        for p in sorted(actual_output_paths, key=_to_posix_rel)
        if p.is_file()
    }
    assert actual_outputs == manifest["outputs"], (
        "前端产物与 frontend/build-manifest.json 不一致，请重新运行 npm --prefix frontend run build"
    )


def test_mcp_app_html_artifact_constraints() -> None:
    """校验 src/gemini_web_mcp/ui/app.html 非空、小于 10 MiB、无 BOM、LF 换行且零外链。"""
    assert APP_HTML_PATH.is_file()
    raw_bytes = APP_HTML_PATH.read_bytes()
    assert 0 < len(raw_bytes) < MAX_APP_HTML_BYTES
    assert not raw_bytes.startswith(b"\xef\xbb\xbf"), "app.html 不应包含 UTF-8 BOM"
    assert b"\r\n" not in raw_bytes, "app.html 应使用统一 LF 换行"

    html_text = raw_bytes.decode("utf-8")
    assert "<!doctype html>" in html_text.lower() or "<html" in html_text.lower()
    assert re.search(r"<script[^>]+src=", html_text, flags=re.IGNORECASE) is None
    assert re.search(r"<link[^>]+rel=[\"']stylesheet[\"']", html_text, flags=re.IGNORECASE) is None


# -----------------------------
# 2. 双浏览器扩展 Manifest、PNG 图标与 MV3 安全红线校验
# -----------------------------


def test_chromium_and_firefox_extension_manifests_icons_and_mv3_safety() -> None:
    """校验双扩展均为 MV3、零 content_scripts、含 optional_host_permissions、真实 PNG 图标与 Firefox gecko.id。"""
    for browser_name, ext_dir in (("chromium", EXT_CHROMIUM_DIR), ("firefox", EXT_FIREFOX_DIR)):
        manifest_file = ext_dir / "manifest.json"
        assert manifest_file.is_file(), f"缺少 {browser_name} manifest.json"
        raw = manifest_file.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf")
        manifest = json.loads(raw.decode("utf-8"))

        assert manifest["manifest_version"] == 3
        assert manifest["version"] == "1.2.0"
        assert "content_scripts" not in manifest, f"{browser_name} 严禁声明 content_scripts"

        perms = set(manifest.get("permissions", []))
        assert {"cookies", "storage", "alarms", "tabs"}.issubset(perms)

        host_perms = set(manifest.get("host_permissions", []))
        assert "https://*.google.com/*" in host_perms

        opt_host_perms = set(manifest.get("optional_host_permissions", []))
        assert {"http://127.0.0.1/*", "http://localhost/*"}.issubset(opt_host_perms)

        # 后台脚本配置与文件存在性
        bg = manifest.get("background", {})
        if browser_name == "chromium":
            assert bg.get("service_worker") == "background.js"
            assert (ext_dir / "background.js").is_file()
        else:
            assert bg.get("scripts") == ["background.js"]
            assert (ext_dir / "background.js").is_file()
            gecko = manifest.get("browser_specific_settings", {}).get("gecko", {})
            assert gecko.get("id") == "gemini-web-mcp@lqy.local"
            assert isinstance(gecko.get("strict_min_version"), str) and gecko["strict_min_version"].strip()

        # 校验 icons 与 action.default_icon 全部引用真实 PNG 且尺寸精确匹配 16/48/128
        for icon_section in (manifest.get("icons"), manifest.get("action", {}).get("default_icon")):
            assert isinstance(icon_section, dict)
            assert {"16", "48", "128"}.issubset(set(icon_section.keys()))
            for size_key, rel_path in icon_section.items():
                expected_size = int(size_key)
                icon_file = ext_dir / rel_path
                assert icon_file.is_file(), f"缺少图标文件：{icon_file}"
                width, height = _read_png_dimensions(icon_file)
                assert (width, height) == (expected_size, expected_size), (
                    f"{browser_name} 图标 {rel_path} 尺寸应为 {expected_size}x{expected_size}，实际 {width}x{height}"
                )

        # 校验 popup / options HTML 存在且无内联 <script> 代码块或 on*= 事件处理器
        for page_name in ("popup.html", "options.html"):
            page_file = ext_dir / page_name
            assert page_file.is_file(), f"缺少页面：{page_file}"
            html = page_file.read_text(encoding="utf-8")
            # 所有 script 标签必须带 src 属性且内容为空
            for match in re.finditer(r"<script\b([^>]*)>(.*?)</script>", html, flags=re.IGNORECASE | re.DOTALL):
                attrs, inner = match.group(1), match.group(2)
                assert re.search(r"\bsrc\s*=", attrs, flags=re.IGNORECASE), f"{page_file} 含内联 script"
                assert inner.strip() == "", f"{page_file} script 标签体内不应含内联代码"
            assert re.search(r"\son[a-z]+\s*=", html, flags=re.IGNORECASE) is None, (
                f"{page_file} 不应包含内联 on*= 事件属性"
            )

        # 校验打包后的扩展 JS 不含 eval(
        for js_name in ("background.js", "popup.js", "options.js"):
            js_file = ext_dir / js_name
            assert js_file.is_file(), f"缺少扩展脚本：{js_file}"
            js_code = js_file.read_text(encoding="utf-8")
            assert len(js_code.strip()) > 0
            assert re.search(r"(?<![A-Za-z0-9_$.])eval\s*\(", js_code) is None


# -----------------------------
# 3. Firefox 签名脚本安全校验
# -----------------------------


def test_sign_firefox_script_exists_and_has_no_hardcoded_credentials() -> None:
    """校验 frontend/scripts/sign-firefox.mjs 存在、从环境变量读凭据且无硬编码密钥。"""
    assert SIGN_FIREFOX_SCRIPT.is_file(), "缺少 frontend/scripts/sign-firefox.mjs"
    text = SIGN_FIREFOX_SCRIPT.read_text(encoding="utf-8")

    assert "WEB_EXT_API_KEY" in text
    assert "WEB_EXT_API_SECRET" in text
    assert "process.env.WEB_EXT_API_KEY" in text
    assert "process.env.WEB_EXT_API_SECRET" in text
    assert "--channel=unlisted" in text
    # 凭据不得通过命令行 --api-key / --api-secret 暴露在进程列表
    assert "--api-key" not in text
    assert "--api-secret" not in text
    # 严禁硬编码赋值凭据字面量
    assert re.search(r"""const\s+apiKey\s*=\s*["'][A-Za-z0-9:_-]{8,}["']""", text) is None
    assert re.search(r"""const\s+apiSecret\s*=\s*["'][A-Za-z0-9:_-]{8,}["']""", text) is None


# -----------------------------
# 4. uv build --wheel 打包内含 ui/app.html 校验
# -----------------------------


def test_wheel_build_includes_mcp_app_html(tmp_path: Path) -> None:
    """在临时目录执行 uv build --wheel，确认产出的 .whl 包含 gemini_web_mcp/ui/app.html 且字节一致。"""
    out_dir = tmp_path / "wheel_out"
    out_dir.mkdir(parents=True, exist_ok=True)

    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"

    proc = subprocess.run(
        [
            "uv",
            "build",
            "--wheel",
            "--out-dir",
            str(out_dir),
            str(PROJECT_ROOT),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=False,
        timeout=60,
    )
    assert proc.returncode == 0, f"uv build --wheel 失败：\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"

    wheels = list(out_dir.glob("*.whl"))
    assert len(wheels) == 1, f"预期生成 1 个 wheel，实际：{wheels}"
    wheel_path = wheels[0]

    with zipfile.ZipFile(wheel_path, "r") as zf:
        names = set(zf.namelist())
        assert "gemini_web_mcp/ui/app.html" in names, (
            f"wheel 缺少 gemini_web_mcp/ui/app.html，实际内容：{sorted(names)}"
        )
        wheel_html_bytes = zf.read("gemini_web_mcp/ui/app.html")
        assert wheel_html_bytes == APP_HTML_PATH.read_bytes()
