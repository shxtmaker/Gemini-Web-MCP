# 更新日志 (Changelog)

本文件记录 `gemini-web`（Gemini Web MCP）Antigravity 插件的正式版本变更。版本号遵循 [Semantic Versioning](https://semver.org/) 规范。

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
