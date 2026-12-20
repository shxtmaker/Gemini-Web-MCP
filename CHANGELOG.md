# 更新日志 (Changelog)

本文件记录 `gemini-web`（Gemini Web MCP）Antigravity 插件的正式版本变更。版本号遵循 [Semantic Versioning](https://semver.org/) 规范。

## v1.2.0 (2026-12-21)

在 100% 保持 `v1.0.0` 纯 Python 运行时与原有 5 个核心 MCP 工具纯 JSON 契约向后兼容的前提下，正式发布 **Antigravity 插件内可视化配置面板（MCP App）** 与 **Chromium / Firefox MV3 配套 Cookie 受控自动同步扩展**（注：`v1.1.0` 为内部预签名测试版本，已直接合并并跳升至 `v1.2.0` 正式发布）。

### 新增功能
- **插件内可视化配置面板（MCP App，`frontend/app/` -> `src/gemini_web_mcp/ui/app.html`、`src/gemini_web_mcp/server.py`）**：
  - 注册单文件内联资源 `ui://gemini-web/settings.html`（MIME `text/html;profile=mcp-app`，零外链、跟随宿主主题变量，支持 `GEMINI_WEB_APP_HTML` 开发热刷新）。
  - 新增 model 可见无参入口工具 `open_settings`（`global` + `aux_pane` 双入口），零网络快速返回全脱敏快照。
  - 新增 11 个严格隔离的 app-only 私有工具（`_meta.ui.visibility == ["app"]`，主模型不可见）：`app_get_snapshot`、`app_verify_cookies`、`app_import_cookies_clipboard`、`app_import_cookies_file`、`app_import_cookies_text`、`app_clear_cookies`、`app_bridge_control`、`app_copy_pairing_string`、`app_get_pairing_info`、`app_rotate_bridge_token`、`app_save_settings`。
  - 依据 Step 1 审计结论（MCP App `tools/call` 保持可审计），面板默认主推「服务端直读剪贴板」「本地文件路径直读」与「浏览器扩展桥接」（明文完全不经过面板 iframe 与工具参数），手动粘贴文本折叠并显著标注审计风险警告；配对串复制改由服务端直写剪贴板并在 60 秒后若内容未变自动清空。
- **跨浏览器配套扩展与 Firefox AMO 签名链（`frontend/extension/` -> `extension/chromium/`、`extension/firefox/`、`frontend/scripts/sign-firefox.mjs`）**：
  - 完整交付 Chromium MV3（`service_worker`）与 Firefox MV3（`background.scripts`，`gecko.id = "gemini-web-mcp@lqy.local"`）双扩展，零 `content_scripts`、零内联脚本、零 `eval()`、真实 16/48/128 PNG 图标。
  - 最小权限声明：`host_permissions: ["https://*.google.com/*"]` 与 `optional_host_permissions`（`http://127.0.0.1/*`、`http://localhost/*`，在用户点击配对按钮的首个同步回合按需申请）。
  - **Firefox 分区 Cookie（Total Cookie Protection / CHIPS）与 FPI 兼容读取**：`cookies.getAll` 主查询支持 `partitionKey: {}` 与 Firefox `firstPartyDomain: null`（带逐级降级重试），缺失 `__Secure-1PSIDTS`/`__Secure-3PSIDTS` 时追加受限 `.google.com` 兜底查询；严格拦截无关第三方 `topLevelSite` 分区、非 HTTPS 及 `accounts.google.com` 同名 `OSID`，确保未分区 Cookie 严格优先于分区 Cookie；并在 Popup 新增缺失 `__Secure-1PSIDTS` 诊断提示。
  - **受控自动同步**：副账号确认绑定当前 `cookieStoreId`（切换容器/Profile 须重新确认），至少手动同步 1 次后解锁自动同步；仅在稳定会话指纹 `SHA-256(__Secure-1PSID ‖ OSID ‖ __Secure-OSID)[:16]` 变化时经 ≥30s `alarms` 防抖推送，刻意排除 `__Secure-1PSIDTS` / `SIDCC` 日常轮换，避免与 MCP 端 `auto_refresh=True` 互相覆盖；同步通道关闭时静默记录待补推并标红点 `!`；保留一键复制标准 JSON / 导出 JSON 跨机兜底。
  - 新增 `frontend/scripts/sign-firefox.mjs`：支持 `--lint-only`（`web-ext lint --self-hosted` 零错误零告警）与基于环境变量 `WEB_EXT_API_KEY` / `WEB_EXT_API_SECRET` 的 AMO unlisted 签名输出 `release/gemini-web-mcp-firefox-1.2.0.xpi`（格式 `gemini-web-mcp-firefox-<version>.xpi`）+ `.sha256`（零凭据落盘）。
- **按需开启的本地加固 HTTP 桥接（`src/gemini_web_mcp/bridge.py`）**：
  - 基于纯标准库 `asyncio.start_server`，严格仅绑定 `127.0.0.1`、**默认关闭**、按需开启；256-bit `secrets.token_hex(32)` 持久化于 `0600`/`icacls` 受限文件 `bridge.json` 并即时脱敏注册。
  - 支持 `auto_10m`（默认 10 分钟自动关闭）、`once`（首次成功落盘并刷出响应后立即关闭）、`manual` 三种模式；多实例端口占用返回友好中文指引。
  - 完整安全加固：Host 白名单防 DNS Rebinding（403）、Origin 扩展白名单（403 无 CORS）、白名单 `OPTIONS` CORS + PNA 预检、`hmac.compare_digest` Bearer 鉴权 + 连续 5 次失败锁定 60 秒（429 + `Retry-After`）、64 KB 请求体上限（413）、拒绝 `Transfer-Encoding`、5s 读头/读体超时断开（408）、强制 `Connection: close` / `Cache-Control: no-store` / `X-Content-Type-Options: nosniff`、严格只写不读并记录最近 20 条脱敏指纹变更历史。
- **核心 Cookie I/O 抽离、无打断签名热重载与三级参数热生效（`cookie_io.py`、`config.py`、`auth.py`、`client.py`、`limiter.py`、`janitor.py`、`tasks.py`）**：
  - 新增纯标准库 `src/gemini_web_mcp/cookie_io.py`（`scripts/import_cookies.py` 重构为薄封装保持 CLI 与导出完全兼容），新增 `compute_session_fingerprint`（与扩展端字节级一致）、跨平台 `write_clipboard` / `clear_clipboard_if_unchanged`、`clear_cookies_file` 与 `compute_file_signature`。
  - `GeminiWebService` 新增外部 `cookies.json` 文件签名监测：空闲 `ensure_ready()` 时清理旧 `.cached_cookies_*.json` 并重建客户端，正在执行的请求或 Deep Research 期间绝不打断；自身通过 `save_and_verify_cookies` 写入后登记新签名防自触发重载，并明确区分「本地保存成功（`saved=True`）」与「在线校验结果（`online_verified`）」。
  - `config.py` 新增 `bridge_port`（默认 `18971`、`GEMINI_WEB_BRIDGE_PORT`）、`SETTINGS_METADATA`、`Settings.env_overrides()` 与 `save_config()`；`apply_settings()` 实现三级热生效（即时同步至 `RateLimiter`/`SessionJanitor`/`DeepResearchManager`、下次空闲重建客户端生效、桥接端口关闭态即时/运行态待重启），禁止编辑 `home_dir`。

### 构建、打包与测试改进
- 统一 `frontend/` TypeScript + esbuild 构建链（`npm --prefix frontend run build` 一次产出 `ui/app.html`、`extension/chromium/`、`extension/firefox/` 与精确字节 SHA-256 清单 `frontend/build-manifest.json`）。
- 修订 `.gitignore`（`/dist/`、精确 Cookie 规则、忽略 `node_modules/` / `bridge.json` / `.web-ext-artifacts/`），更新 `pyproject.toml` 确保 wheel 稳定打包 `gemini_web_mcp/ui/app.html`，更新 README 本机安装排除清单（排除 `frontend`、`node_modules`、`extension`、`release`）并补充浏览器与 MCP 共用会话残余风险提示。
- 新增 5 套自动化测试套件（`test_cookie_io.py`、`test_bridge.py`、`test_hot_reload_and_settings.py`、`test_mcp_app.py`、`test_frontend_artifacts.py`）并更新既有测试断言，全量 **148 项测试**（含真实 MCP stdio 与 wheel 打包检验）全绿通过。

---

## v1.0.0 (2026-12-20)

首个跨平台正式发布版本，面向 **Windows 桌面 / Linux 桌面 / Linux 无头服务器**，全面重构为标准 Python 本地 stdio MCP 插件（基于 `mcp==2.4.0` 与 `gemini-webapi==2.1.1`，通过 `uv.lock` 锁定全部依赖）。

### 新增功能
- **5 个标准 MCP 工具（`src/gemini_web_mcp/server.py`、`client.py`、`tasks.py`）**：
  - `ask`：单轮无痕问答（启用 `temporary=True` 且尽力删除网页会话，不污染网页历史；支持显式常规文件附件上传）。
  - `chat`：多轮持久化对话，完整保存 10 槽 `metadata` 至 `sessions.json`，支持跨 MCP 重启按 `session_id` 续接与 `reset=true` 重开。
  - `deep_research_start` / `deep_research_result`：两段式异步 Deep Research 引擎；持久化网页会话 `cid` 至 `tasks.json`，支持跨重启零额外额度轮询，完成后将完整 Markdown 报告原子落盘至 `reports/<task_id>.md`（UTF-8 无 BOM），仅返回 `<=600` 字符精简摘要与文件路径，后续查询零网络直返缓存。
  - `status`：只读诊断副账号 Cookie 有效性、8 位 SHA-256 指纹、可用模型列表、上游额度、任务数、本地限流用量、`janitor` 状态与最近脱敏错误（零配额消耗、零 8 秒冷却）。
- **专用副账号隔离与认证模块（`src/gemini_web_mcp/auth.py`、`config.py`）**：
  - 支持 `.google.com` 与 `gemini.google.com`（`OSID` / `__Secure-OSID`）严格分域隔离，兼容 `cookie_header`、扁平字典与 Cookie-Editor 列表 3 种 `cookies.json` 格式，自动识别并拦截 Chrome DevTools 1024 字符省略号（`…`）截断。
  - 彻底屏蔽上游默认浏览器扫描，防护 `gemini-webapi==2.1.1` 初始化锁死锁（Issue #381），并执行四重严格鉴权。
  - 中文/多语言账号本地化模型语义映射（`flash` / `pro` / `thinking` / `auto`），严禁自动降级。
  - 全链路 `SecretRedactor` 脱敏器与强制 `stderr` 日志，杜绝 `stdout` JSON-RPC 帧污染与任何 Cookie / `SNlM0e` / `.cached_cookies_<1PSID>` 明文泄露。
- **防风控限流器（`src/gemini_web_mcp/limiter.py`）**：
  - 严格串行并发控制（`Semaphore(1)`）、默认最小间隔 `8.0s`、按本地自然日滚动清零的每日软上限（默认 `ask/chat` 150 次、`deep_research` 5 次），提供零扣次串行通道 `acquire_serial()` 专供轮询与清理。
- **发送前数据安全拦截器（`src/gemini_web_mcp/guard.py`）**：
  - 附件白名单校验（覆盖原路径与 `resolve()` 目标路径，拒绝目录/特殊设备及 16 类敏感文件名模式）+ 文本全文与二进制高置信度私钥头/Token 前缀扫描。
  - 8 类文本密钥与高熵字符串规则，命中即在限流前返回 `BLOCKED_BY_GUARD`，绝不回显密钥明文、零配额消耗。
- **7 天后台自动清理与权限加固（`src/gemini_web_mcp/janitor.py`）**：
  - 启动非阻塞执行一次 + 24 小时周期清理超过 `session_ttl_days`（默认 7 天）的网页端 `chat` 与 `deep_research` 会话（保留本地完整 Markdown 报告）；无 Cookie 时优雅跳过不阻断启动；每次运行同步收紧目录与数据文件权限（POSIX `0700`/`0600`；Windows `icacls`）。
  - `tasks.json` 与 `sessions.json` 全量读-改-写加异步锁合并原子落盘，消除并发写覆盖风险。
- **跨平台工具链与 Antigravity 原生插件打包**：
  - 新增 `scripts/import_cookies.py`（多格式 cURL/Headers/JSON 安全导入、防截断、原子写、自动清空剪贴板）与 `scripts/export_cookies.py`（桌面端至无头 Linux 机标准化导出迁移，绝不篡改已存在父目录权限）。
  - 交付完整 Antigravity 插件清单 `plugin.json`、`mcp_config.json`、`assets/logo.svg`、`skills/gemini-web/SKILL.md` 与中文指南 `README.md`。
  - 全量 120 项自动化单元与真实 MCP stdio 子进程集成测试（`PYTHONUTF8=1` 零警告通过）。

---

## 历史原型记录（V0.1.0 – V0.1.1）

- **V0.1.1 / V0.1.0 (2026-12-08)**：早期基于 Node.js / TypeScript + Chrome MV3 扩展的 Windows 桌面伴生窗口联动原型，现已由 `v1.0.0` 跨平台 Python stdio MCP 架构正式取代。
