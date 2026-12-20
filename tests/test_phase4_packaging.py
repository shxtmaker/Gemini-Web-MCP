"""阶段 4 插件打包、Skill 规范、导出/导入闭环与 mcp_config.json 真实启动冒烟测试套件。

覆盖：
1. plugin.json 合法性（UTF-8 无 BOM、仅允许顶层字段、name/displayName/version/suggestedPrompts）与 assets/logo.svg 校验
2. mcp_config.json 合法性（严格匹配 uv --project ${PLUGIN_ROOT} --frozen 规范、无非法变量位置、零 Cookie）
3. skills/gemini-web/SKILL.md YAML frontmatter 与全部核心约定（3 类白名单场景、安全禁令、5 工具、7 类错误码）
4. README.md 三环境上手指南、ABE/DBSC 说明与手动安装指引完整性
5. scripts/export_cookies.py -> scripts/import_cookies.py --input-file 全链路闭环（权限收紧、零明文输出、拒绝无参扫描默认浏览器、ABE 友好提示）
6. 按真实 mcp_config.json 展开 ${PLUGIN_ROOT} 启动 MCP stdio 子进程冒烟测试（PYTHONUTF8=1，5 工具、status、BLOCKED_BY_GUARD、零 stderr 异常）
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from gemini_web_mcp import __version__
from gemini_web_mcp.auth import load_cookies
from gemini_web_mcp.config import ErrorCode, SecretRedactor, Settings

PROJECT_ROOT = Path(__file__).resolve().parents[1]

FAKE_PSID = "g.a000FAKE_PHASE4_EXPORT_PSID_111111"
FAKE_PSIDTS = "sidts-FAKE_PHASE4_EXPORT_TS_222222"
FAKE_OSID = "g.a000FAKE_PHASE4_EXPORT_OSID_333333"
FAKE_SOSID = "g.a000FAKE_PHASE4_EXPORT_SOSID_444444"
ALL_FAKE_SECRETS = (FAKE_PSID, FAKE_PSIDTS, FAKE_OSID, FAKE_SOSID)


def _extract_tool_json(call_result: Any) -> dict[str, Any]:
    structured = getattr(call_result, "structuredContent", None) or getattr(
        call_result, "structured_content", None
    )
    if isinstance(structured, dict):
        return structured
    for block in getattr(call_result, "content", None) or []:
        text = getattr(block, "text", None)
        if isinstance(text, str) and text.strip().startswith("{"):
            return json.loads(text)
    raise AssertionError(f"无法从 CallToolResult 提取 JSON：{call_result!r}")


def _load_export_cookies_module() -> Any:
    script_path = PROJECT_ROOT / "scripts" / "export_cookies.py"
    spec = importlib.util.spec_from_file_location("export_cookies_under_test", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# -----------------------------
# 1. plugin.json 与 assets/logo.svg 校验
# -----------------------------


def test_plugin_json_and_logo_svg_compliance() -> None:
    manifest_path = PROJECT_ROOT / "plugin.json"
    assert manifest_path.is_file()

    raw_bytes = manifest_path.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf"), "plugin.json 不应包含 UTF-8 BOM"
    data = json.loads(raw_bytes.decode("utf-8"))
    assert isinstance(data, dict)

    # 仅使用允许的顶层字段，禁止出现未知字段
    expected_keys = {
        "name",
        "displayName",
        "version",
        "description",
        "homepage",
        "repository",
        "logo",
        "suggestedPrompts",
    }
    assert set(data.keys()) == expected_keys
    assert data["name"] == "gemini-web"
    assert data["displayName"] == "Gemini Web MCP"
    assert data["version"] == "1.2.0"
    assert __version__ == "1.2.0"
    assert data["homepage"] == "https://github.com/shxtmaker/Gemini-Web-MCP"
    assert data["repository"] == "https://github.com/shxtmaker/Gemini-Web-MCP"
    assert isinstance(data["description"], str) and len(data["description"].strip()) >= 15

    prompts = data["suggestedPrompts"]
    assert isinstance(prompts, list) and len(prompts) == 3
    for item in prompts:
        assert isinstance(item, str) and len(item.strip()) >= 8

    # 校验 logo 路径与合法 SVG
    assert data["logo"] == "assets/logo.svg"
    logo_path = PROJECT_ROOT / data["logo"]
    assert logo_path.is_file()
    svg_text = logo_path.read_text(encoding="utf-8")
    root = ET.fromstring(svg_text)
    assert root.tag.endswith("svg")
    assert root.attrib.get("viewBox") == "0 0 128 128"
    assert "<script" not in svg_text.lower()

    # 若本机装有 agy CLI，则附加执行原生校验
    if shutil.which("agy"):
        proc = subprocess.run(
            ["agy", "plugin", "validate", str(PROJECT_ROOT)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=30,
        )
        assert proc.returncode == 0, f"agy plugin validate 失败：{proc.stdout}\n{proc.stderr}"


# -----------------------------
# 2. mcp_config.json 校验
# -----------------------------


def test_mcp_config_json_compliance() -> None:
    cfg_path = PROJECT_ROOT / "mcp_config.json"
    assert cfg_path.is_file()

    raw_bytes = cfg_path.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf"), "mcp_config.json 不应包含 UTF-8 BOM"
    raw_text = raw_bytes.decode("utf-8")
    data = json.loads(raw_text)

    assert set(data.keys()) == {"mcpServers"}
    servers = data["mcpServers"]
    assert set(servers.keys()) == {"gemini-web"}

    srv = servers["gemini-web"]
    assert srv["command"] == "uv"
    assert "${PLUGIN_ROOT}" not in srv["command"]
    assert srv["args"] == ["run", "--project", "${PLUGIN_ROOT}", "--frozen", "gemini-web-mcp"]

    env = srv["env"]
    assert isinstance(env, dict)
    assert env == {"GEMINI_WEB_HOME": "~/.config/gemini-web-mcp"}
    assert "PLUGIN_ROOT" not in env
    assert "PLUGIN_DATA" not in env

    # 严禁在 mcp_config.json 中写入任何 Cookie 键或明文
    for forbidden in ("__Secure-1PSID", "__Secure-1PSIDTS", "__Secure-OSID", "SNlM0e", "cookie_header"):
        assert forbidden not in raw_text


# -----------------------------
# 3. skills/gemini-web/SKILL.md 与 README.md 校验
# -----------------------------


def test_skill_md_frontmatter_and_rules() -> None:
    skill_path = PROJECT_ROOT / "skills" / "gemini-web" / "SKILL.md"
    assert skill_path.is_file()
    content = skill_path.read_text(encoding="utf-8")

    # 校验 YAML frontmatter 格式
    fm_match = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n", content, flags=re.DOTALL)
    assert fm_match is not None, "SKILL.md 必须以标准 YAML frontmatter 开头"
    frontmatter = fm_match.group(1)
    assert re.search(r"(?m)^name:\s*gemini-web\s*$", frontmatter) is not None
    assert re.search(r"(?m)^description:\s*", frontmatter) is not None

    # 校验全部核心业务规则关键词
    required_keywords = (
        # 三类白名单自主场景
        "联网调研",
        "长文总结",
        "第二意见",
        # 严格数据外发禁令
        ".env",
        "源码",
        "私钥",
        "Cookie",
        "明确点名",
        # 5 个工具与关键字段
        "ask",
        "chat",
        "session_id",
        "deep_research_start",
        "deep_research_result",
        "summary",
        "report_path",
        "status",
        "open_settings",
        # 7 类结构化错误码与导入提示
        "AUTH_EXPIRED",
        "RATE_LIMITED",
        "QUOTA_EXHAUSTED",
        "LOCAL_LIMIT",
        "BLOCKED_BY_GUARD",
        "UPSTREAM_CHANGED",
        "TIMEOUT",
        "import_cookies.py",
    )
    for kw in required_keywords:
        assert kw in content, f"SKILL.md 缺少关键规范内容：{kw}"


def test_readme_covers_three_environments_and_reference_tables() -> None:
    readme_path = PROJECT_ROOT / "README.md"
    assert readme_path.is_file()
    content = readme_path.read_text(encoding="utf-8")

    for kw in (
        "Windows",
        "Linux",
        "无头",
        "ABE",
        "DBSC",
        "BoundSessionCredentialsKillSwitch",
        "EnableBoundSessionCredentials",
        "ProgramFiles(x86)",
        ">= 3.11",
        "Firefox",
        "import_cookies.py",
        "export_cookies.py",
        "~/.gemini/config/plugins/gemini-web/",
        "GEMINI_WEB_HOME",
        "GEMINI_WEB_PROFILE",
        "GEMINI_WEB_MIN_INTERVAL",
        "GEMINI_WEB_DAILY_ASK_CHAT_LIMIT",
        "GEMINI_WEB_DAILY_DR_LIMIT",
        "GEMINI_WEB_SESSION_TTL_DAYS",
        "GEMINI_WEB_BRIDGE_PORT",
        "open_settings",
        "extension/chromium",
        "sign:firefox",
        "node_modules",
        "release",
        "残余风险",
        "ask",
        "chat",
        "deep_research_start",
        "deep_research_result",
        "status",
        "AUTH_EXPIRED",
        "RATE_LIMITED",
        "QUOTA_EXHAUSTED",
        "LOCAL_LIMIT",
        "BLOCKED_BY_GUARD",
        "UPSTREAM_CHANGED",
        "TIMEOUT",
    ):
        assert kw in content, f"README.md 缺少必要说明：{kw}"


# -----------------------------
# 4. export_cookies.py -> import_cookies.py --input-file 全链路闭环测试
# -----------------------------


def test_export_and_import_cookies_closed_loop_from_file(tmp_path: Path) -> None:
    """验证桌面机 cookies.json -> export_cookies.py -> import_cookies.py --input-file -> load_cookies 完整闭环。"""
    src_home = tmp_path / "desktop_home"
    dst_home = tmp_path / "headless_home"
    src_home.mkdir(parents=True, exist_ok=True)
    dst_home.mkdir(parents=True, exist_ok=True)

    # 源端使用 cookie_header 字典格式，验证导出器会自动规范化分域列表
    (src_home / "cookies.json").write_text(
        json.dumps(
            {
                "cookie_header": (
                    f"__Secure-1PSID={FAKE_PSID}; "
                    f"__Secure-1PSIDTS={FAKE_PSIDTS}; "
                    f"OSID={FAKE_OSID}; "
                    f"__Secure-OSID={FAKE_SOSID}; "
                    "UNRELATED_TRACKER=ignore_me"
                )
            }
        ),
        encoding="utf-8",
    )

    export_file = tmp_path / "transfer" / "gemini-web-cookies-export.json"

    env_export = dict(os.environ)
    env_export["GEMINI_WEB_HOME"] = str(src_home)
    env_export["PYTHONUTF8"] = "1"

    proc_exp = subprocess.run(
        [
            "uv",
            "run",
            "--project",
            str(PROJECT_ROOT),
            "--frozen",
            "python",
            str(PROJECT_ROOT / "scripts" / "export_cookies.py"),
            "--output",
            str(export_file),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env_export,
        check=False,
        timeout=30,
    )
    assert proc_exp.returncode == 0, f"export_cookies.py 失败：{proc_exp.stderr}"
    exp_json = json.loads(proc_exp.stdout)
    assert exp_json["ok"] is True
    assert exp_json["summary"]["has_1psid"] is True
    assert exp_json["summary"]["has_osid"] is True
    assert export_file.is_file()

    # 校验 UTF-8 无 BOM、权限及零明文输出
    exported_bytes = export_file.read_bytes()
    assert not exported_bytes.startswith(b"\xef\xbb\xbf")
    exported_items = json.loads(exported_bytes.decode("utf-8"))
    assert isinstance(exported_items, list)
    exported_names = {c["name"] for c in exported_items}
    assert "UNRELATED_TRACKER" not in exported_names
    assert {"__Secure-1PSID", "__Secure-1PSIDTS", "OSID", "__Secure-OSID"}.issubset(exported_names)
    if os.name == "posix":
        assert (export_file.stat().st_mode & 0o777) == 0o600

    for secret in ALL_FAKE_SECRETS:
        assert secret not in proc_exp.stdout
        assert secret not in proc_exp.stderr
    assert "scp" in proc_exp.stderr
    assert "import_cookies.py --input-file" in proc_exp.stderr

    # 目标无头机执行 import_cookies.py --input-file 导入
    env_import = dict(os.environ)
    env_import["GEMINI_WEB_HOME"] = str(dst_home)
    env_import["PYTHONUTF8"] = "1"

    proc_imp = subprocess.run(
        [
            "uv",
            "run",
            "--project",
            str(PROJECT_ROOT),
            "--frozen",
            "python",
            str(PROJECT_ROOT / "scripts" / "import_cookies.py"),
            "--input-file",
            str(export_file),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env_import,
        check=False,
        timeout=30,
    )
    assert proc_imp.returncode == 0, f"import_cookies.py 失败：{proc_imp.stderr}"
    imp_json = json.loads(proc_imp.stdout)
    assert imp_json["ok"] is True
    assert imp_json["detected_format"] == "json_cookie_list"
    for secret in ALL_FAKE_SECRETS:
        assert secret not in proc_imp.stdout
        assert secret not in proc_imp.stderr

    # 使用正式 auth.load_cookies 加载目标端 cookies.json，验证指纹与域隔离完全一致
    src_bundle = load_cookies(Settings(home_dir=src_home), SecretRedactor())
    dst_bundle = load_cookies(Settings(home_dir=dst_home), SecretRedactor())
    assert dst_bundle.fingerprint == src_bundle.fingerprint
    assert dst_bundle.has_osid is True
    assert dst_bundle.gemini_cookies["OSID"] == FAKE_OSID
    assert dst_bundle.gemini_cookies["__Secure-OSID"] == FAKE_SOSID
    assert "OSID" not in dst_bundle.google_cookies
    assert "__Secure-OSID" not in dst_bundle.google_cookies


def test_export_cookies_profile_mode_abe_guidance_and_no_default_browser_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证无参绝不扫描默认浏览器、非法 profile 拒绝、显式 firefox profile 导出及 Windows ABE 友好提示。"""
    exp_mod = _load_export_cookies_module()

    # 1. 无 cookies.json 且未指定 --profile：严禁扫描浏览器，干净报错
    browser_called = False

    def _forbidden_browser_call(*args: Any, **kwargs: Any) -> Any:
        nonlocal browser_called
        browser_called = True
        raise AssertionError("严禁在未指定 --profile 时扫描本机浏览器")

    monkeypatch.setattr(exp_mod, "_load_from_explicit_browser_profile", _forbidden_browser_call)
    with pytest.raises(FileNotFoundError):
        exp_mod.export_cookies(
            output_path=tmp_path / "out.json",
            input_file=tmp_path / "missing_cookies.json",
            profile=None,
        )
    assert browser_called is False

    # 2. 非法 --profile（缺少冒号）直接拒绝
    with pytest.raises(ValueError, match="<browser>:<profile>"):
        exp_mod.export_cookies(output_path=tmp_path / "out.json", profile="chrome")

    # 3. 显式 --profile 遇 Windows ABE BrowserCookieError -> 清晰提示改用 import_cookies.py
    class BrowserCookieError(Exception):
        pass

    def _raise_abe(profile_spec: str) -> Any:
        raise BrowserCookieError("Unable to get key for cookie decryption")

    monkeypatch.setattr(exp_mod, "_load_from_explicit_browser_profile", _raise_abe)
    with pytest.raises(RuntimeError) as abe_exc:
        exp_mod.export_cookies(output_path=tmp_path / "out.json", profile="chrome:Profile 2")
    assert "App-Bound Encryption" in str(abe_exc.value)
    assert "import_cookies.py" in str(abe_exc.value)

    # 4. 显式 --profile firefox:secondary 成功导出且不泄露明文
    from gemini_web_mcp.auth import CookieBundle

    fake_bundle = CookieBundle(
        source="profile:firefox:secondary",
        google_cookies={
            "__Secure-1PSID": FAKE_PSID,
            "__Secure-1PSIDTS": FAKE_PSIDTS,
        },
        gemini_cookies={"OSID": FAKE_OSID, "__Secure-OSID": FAKE_SOSID},
        secure_1psid=FAKE_PSID,
        secure_1psidts=FAKE_PSIDTS,
    )
    monkeypatch.setattr(exp_mod, "_load_from_explicit_browser_profile", lambda spec: fake_bundle)

    out_path = tmp_path / "firefox_export.json"
    res = exp_mod.export_cookies(output_path=out_path, profile="firefox:secondary")
    assert res["ok"] is True
    assert res["source"] == "profile:firefox:secondary"
    assert out_path.is_file()
    res_json = json.dumps(res, ensure_ascii=False)
    for secret in ALL_FAKE_SECRETS:
        assert secret not in res_json


def test_export_cookies_never_alters_existing_parent_dir_permissions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """向已存在父目录导出时绝不调用 ensure_secure_dir，但必须对临时文件与目标文件调用 secure_file。"""
    exp_mod = _load_export_cookies_module()

    src_file = tmp_path / "src_cookies.json"
    src_file.write_text(
        json.dumps(
            [
                {"name": "__Secure-1PSID", "value": FAKE_PSID, "domain": ".google.com", "path": "/", "secure": True},
                {"name": "__Secure-1PSIDTS", "value": FAKE_PSIDTS, "domain": ".google.com", "path": "/", "secure": True},
                {"name": "OSID", "value": FAKE_OSID, "domain": "gemini.google.com", "path": "/", "secure": True},
            ]
        ),
        encoding="utf-8",
    )

    dir_calls: list[Path] = []
    file_calls: list[Path] = []
    orig_ensure_dir = exp_mod.ensure_secure_dir
    orig_secure_file = exp_mod.secure_file

    def _spy_dir(p: Path) -> Path:
        dir_calls.append(Path(p).resolve())
        return orig_ensure_dir(p)

    def _spy_file(p: Path) -> None:
        file_calls.append(Path(p).resolve())
        orig_secure_file(p)

    monkeypatch.setattr(exp_mod, "ensure_secure_dir", _spy_dir)
    monkeypatch.setattr(exp_mod, "secure_file", _spy_file)

    # 场景 1：向已存在的父目录（如当前目录 / 桌面 / $HOME / /tmp）导出 -> 绝不调用 ensure_secure_dir
    existing_dir = tmp_path / "existing_dir"
    existing_dir.mkdir(parents=True, exist_ok=True)
    target_in_existing = existing_dir / "gemini-web-cookies-export.json"

    res1 = exp_mod.export_cookies(output_path=target_in_existing, input_file=src_file)
    assert res1["ok"] is True
    assert dir_calls == [], f"不应修改已存在父目录权限：{dir_calls}"
    # 临时文件（写入前）与最终目标文件（replace 后）均需调用 secure_file
    assert len(file_calls) >= 2
    assert target_in_existing.resolve() in file_calls

    # 场景 2：向尚未存在的新子目录导出 -> 允许对新建目录调用 ensure_secure_dir
    new_dir = tmp_path / "brand_new_subdir"
    target_in_new = new_dir / "gemini-web-cookies-export.json"
    res2 = exp_mod.export_cookies(output_path=target_in_new, input_file=src_file)
    assert res2["ok"] is True
    assert new_dir.resolve() in dir_calls
    assert target_in_new.resolve() in file_calls


# -----------------------------
# 5. 按 mcp_config.json 展开 ${PLUGIN_ROOT} 启动真实 MCP stdio 冒烟测试
# -----------------------------


async def test_mcp_config_expanded_plugin_root_real_stdio_smoke(tmp_path: Path) -> None:
    """按 mcp_config.json 真实展开 ${PLUGIN_ROOT} 启动服务，校验 5 工具、status、BLOCKED_BY_GUARD 与零 stderr 异常。"""
    from mcp import ClientSession, StdioServerParameters, stdio_client

    mcp_cfg = json.loads((PROJECT_ROOT / "mcp_config.json").read_text(encoding="utf-8"))
    srv_cfg = mcp_cfg["mcpServers"]["gemini-web"]

    expanded_args = [arg.replace("${PLUGIN_ROOT}", str(PROJECT_ROOT)) for arg in srv_cfg["args"]]
    assert str(PROJECT_ROOT) in expanded_args

    isolated_home = tmp_path / "phase4_smoke_home"
    isolated_home.mkdir(parents=True, exist_ok=True)
    stderr_log = tmp_path / "phase4_smoke_stderr.log"

    env = dict(os.environ)
    env.update(srv_cfg.get("env", {}))
    # 冒烟测试覆盖至隔离临时目录，严禁触碰宿主机真实 ~/.config/gemini-web-mcp
    env["GEMINI_WEB_HOME"] = str(isolated_home)
    env["PYTHONUTF8"] = "1"
    env.pop("GEMINI_WEB_PROFILE", None)

    server_params = StdioServerParameters(
        command=srv_cfg["command"],
        args=expanded_args,
        env=env,
    )

    fake_aws = "".join(("AKIA", "IOSFODNN7EXAMPLE"))

    with stderr_log.open("w+", encoding="utf-8") as errlog:
        async with stdio_client(server_params, errlog=errlog) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                init_result = await session.initialize()
                assert init_result.server_info.name == "gemini-web"
                assert init_result.server_info.version == "1.2.0"

                tools_result = await session.list_tools()
                tools_by_name = {t.name: t for t in tools_result.tools}
                expected_core_tools = {
                    "ask",
                    "chat",
                    "deep_research_start",
                    "deep_research_result",
                    "status",
                }
                expected_model_tools = expected_core_tools | {"open_settings"}
                expected_app_only_tools = {
                    "app_get_snapshot",
                    "app_verify_cookies",
                    "app_import_cookies_clipboard",
                    "app_import_cookies_file",
                    "app_import_cookies_text",
                    "app_clear_cookies",
                    "app_bridge_control",
                    "app_copy_pairing_string",
                    "app_get_pairing_info",
                    "app_rotate_bridge_token",
                    "app_save_settings",
                }

                model_visible_names: set[str] = set()
                app_only_names: set[str] = set()
                for name, tool in tools_by_name.items():
                    meta = getattr(tool, "meta", None) or {}
                    ui_meta = meta.get("ui") if isinstance(meta, dict) else None
                    visibility = ui_meta.get("visibility") if isinstance(ui_meta, dict) else None
                    if visibility == ["app"]:
                        app_only_names.add(name)
                    else:
                        model_visible_names.add(name)

                # model 可见工具集合 = 原 5 核心工具 + open_settings
                assert model_visible_names == expected_model_tools
                # app-only 工具严格声明 _meta.ui.visibility == ["app"]
                assert app_only_names == expected_app_only_tools
                # 原 5 个核心工具保持 100% 纯 JSON 契约，不附带 UI meta
                for core_name in expected_core_tools:
                    core_meta = getattr(tools_by_name[core_name], "meta", None) or {}
                    assert "ui" not in core_meta, f"核心工具 {core_name} 不应附带 UI meta"

                # 1. status 正常返回 AUTH_EXPIRED 与 janitor 状态
                status_payload = _extract_tool_json(await session.call_tool("status", {}))
                assert status_payload["ok"] is False
                assert status_payload["error_code"] == ErrorCode.AUTH_EXPIRED.value
                assert "janitor" in status_payload
                assert status_payload["janitor"]["session_ttl_days"] == 7

                # 2. ask 传假密钥在 AUTH_EXPIRED 前被 BLOCKED_BY_GUARD 拦截且零明文回显
                ask_payload = _extract_tool_json(
                    await session.call_tool("ask", {"prompt": f"调试 {fake_aws}"})
                )
                assert ask_payload["ok"] is False
                assert ask_payload["error_code"] == ErrorCode.BLOCKED_BY_GUARD.value
                assert fake_aws not in json.dumps(ask_payload, ensure_ascii=False)

    stderr_text = stderr_log.read_text(encoding="utf-8", errors="replace")
    assert "Traceback" not in stderr_text
    assert "UnicodeDecodeError" not in stderr_text
    assert fake_aws not in stderr_text
