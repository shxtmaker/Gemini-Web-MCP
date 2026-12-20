# Gemini Web MCP (`gemini-web`)

[![Version](https://img.shields.io/badge/version-v1.0.0-2563EB.svg)](#v100-版本说明)
[![Python](https://img.shields.io/badge/python-3.11%20~%203.14-3776AB.svg)](#1-环境准备)
[![MCP](https://img.shields.io/badge/MCP-stdio%20v2.4-06B6D4.svg)](#4-mcp-工具规格5-个工具)
[![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20Linux%20Desktop%20%7C%20Linux%20Headless-4F46E5.svg)](#2-三环境副账号-cookie-配置10-分钟上手)

**将专用副账号的网页端 Gemini（`gemini.google.com`）独立额度封装为 Antigravity 本地 stdio MCP 插件**，面向非敏感公开信息的联网调研、长文总结、第二意见与两段式异步 Deep Research，并内置发送前敏感信息拦截、本地防风控限流与 7 天过期会话自动清理。

> [!WARNING]
> **副账号隔离与使用风险声明**
> - 本项目基于非官方网页端接口（`gemini-webapi`），**请务必仅使用专用副 Google 账号**，严禁导入日常主账号 Cookie，以彻底隔离账号风控或接口变更风险。
> - **绝不扫描默认浏览器**：默认仅读取受限权限文件 `~/.config/gemini-web-mcp/cookies.json`，仅在显式配置 `GEMINI_WEB_PROFILE=<browser>:<profile>` 时读取指定专用 Profile。
> - **严禁外发工作区源码与机密**：本插件面向公开/非敏感议题，内置 `ContentGuard` 会在任何网络请求与限流之前强制拦截密钥、私钥与敏感文件。

---

## 核心特性亮点

- **账号与会话强隔离**：完整支持 `.google.com` 与 `gemini.google.com`（`OSID` / `__Secure-OSID`）分域 Cookie 隔离，屏蔽上游默认浏览器扫描并防护 `gemini-webapi` 初始化锁死锁（Issue #381）。
- **两段式异步 Deep Research + 跨重启报告落盘**：`deep_research_start` 原子持久化网页会话 `cid` 至 `tasks.json`，即使 MCP 进程重启，`deep_research_result` 仍可零额外额度轮询取回完整 Markdown 报告并原子写入 `reports/<task_id>.md`，仅向主模型返回 `<=600` 字精简摘要。
- **中文界面模型精准路由与绝不自动降级**：通过稳定 `model_id`、`model_number` 与多语言别名将 `flash` / `pro` / `thinking` / `auto` 精准映射至副账号动态模型列表；额度耗尽或不可用时明确返回结构化错误码，绝不静默降级。
- **本地防风控限流器**：严格串行（并发 `1`）、默认最小冷却间隔 `8s`、按本地自然日滚动清零的每日软上限（`ask/chat` 150 次/日、`deep_research` 5 次/日）；只读 `status` 与 Deep Research 轮询不消耗每日配额。
- **发送前安全网关（`ContentGuard`）**：拦截 16 类敏感文件名（含符号链接原路径与 `resolve()` 真实目标双校验）、8 类文本密钥/高熵串及二进制内嵌私钥头，命中即返 `BLOCKED_BY_GUARD`，零明文回显、零配额消耗。
- **7 天后台自动清理与权限加固（`SessionJanitor`）**：启动即非阻塞运行一次，随后每 24 小时清理超期网页端 `chat` 与 `deep_research` 会话（保留本地完整报告），并同步收紧数据目录与文件权限（POSIX `0700`/`0600`；Windows `icacls`）。

---

## 系统架构

```mermaid
flowchart LR
    AGY["Antigravity 主模型 + Skill"] <-->|"MCP stdio (JSON-RPC)"| SRV["server.py (MCPServer)"]

    subgraph Local["本地受控运行边界 (gemini-web-mcp)"]
        direction TB
        SRV --> GRD["guard.py (ContentGuard 敏感拦截)"]
        GRD --> LIM["limiter.py (并发=1 / 8s冷却 / 每日软上限)"]
        LIM --> CLI["client.py (单实例 / 本地化模型路由 / sessions.json)"]
        LIM --> TSK["tasks.py (两段式 Deep Research / tasks.json)"]
        AUTH["auth.py (cookies.json 分域隔离)"] --> CLI
        JAN["janitor.py (7天过期清理 + 权限加固)"] -.->|"acquire_serial 零扣次"| CLI
        JAN -.-> TSK
        TSK --> RPT["~/.config/gemini-web-mcp/reports/*.md"]
    end

    CLI <-->|"HTTPS (专用副账号 Cookie)"| WEB["gemini.google.com (网页端 Gemini)"]
```

---

## 1. 环境准备

- [uv](https://docs.astral.sh/uv/)（用于通过 `uv.lock` 锁定依赖版本，推荐 `>= 0.5`）
- Python `>= 3.11`（`< 3.15`，推荐 `3.12`，`uv sync --frozen` 可自动管理虚拟环境）

在项目根目录初始化锁定依赖：

```bash
uv sync --frozen
```

---

## 2. 三环境副账号 Cookie 配置（10 分钟上手）

### 重要前置说明：Chrome 127+ ABE 与 Chrome 146+ DBSC

1. **Windows Chrome / Edge 127+（App-Bound Encryption, ABE）**：Windows 上新版 Chromium 浏览器对 Cookie 启用了系统服务级 `v20` 加密，第三方库（`browser-cookie3`）无法直接解密。因此 **Windows 统一使用 `scripts/import_cookies.py` 导入至受限文件 `cookies.json`**（配合运行期自动刷新）。
2. **Chrome 146+（Device Bound Session Credentials, DBSC）与无痕会话**：
   - 部分账号在常规 Chrome 中会签发与本机 TPM 绑定的 DBSC Cookie，复制到独立客户端后容易短时失效；
   - 无痕/隐私窗口关闭后，服务端通常较快回收对应会话。
3. **获得长效副账号会话的推荐做法（二选一）**：
   - **首选（最稳，跨平台）**：新建一个**非无痕的专用 Firefox Profile**（运行 `firefox -P` 创建独立 Profile 如 `gemini-secondary`），仅用于登录专用副账号并打开 `https://gemini.google.com/app`（免 ABE / 免 DBSC，导出后直接关闭浏览器，切勿点“退出登录”）。
   - **备选（Chrome 独立 Profile）**：用独立用户数据目录并关闭 Chromium DBSC 特性开关启动非无痕 Chrome：
     ```powershell
     # Windows PowerShell 示例（自动兼容 Program Files 与 Program Files (x86) 安装路径）
     $ChromeExe = @(
       "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
       "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
       "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe"
     ) | Where-Object { Test-Path $_ } | Select-Object -First 1
     if (-not $ChromeExe) { throw "未找到 chrome.exe，请手动指定安装路径。" }

     & $ChromeExe `
       --user-data-dir="$env:LOCALAPPDATA\gemini-web-secondary-profile" `
       --enable-features=BoundSessionCredentialsKillSwitch `
       --disable-features=EnableBoundSessionCredentials,DeviceBoundSessions,DeviceBoundSessionsForRestrictedSites,EnableChromeRefreshTokenBinding,EnableOAuthMultiloginCookiesBinding,EnableOAuthMultiloginCookiesBindingServerExperiment,EnableOAuthMultiloginStandardCookiesBinding,EnableOAuthMultiloginStandardCookiesBindingForSecondaryPartitions `
       "https://gemini.google.com/app"
     ```
     ```bash
     # Linux Bash 示例
     google-chrome \
       --user-data-dir="$HOME/.local/share/gemini-web-secondary-profile" \
       --enable-features=BoundSessionCredentialsKillSwitch \
       --disable-features=EnableBoundSessionCredentials,DeviceBoundSessions,DeviceBoundSessionsForRestrictedSites,EnableChromeRefreshTokenBinding,EnableOAuthMultiloginCookiesBinding,EnableOAuthMultiloginCookiesBindingServerExperiment,EnableOAuthMultiloginStandardCookiesBinding,EnableOAuthMultiloginStandardCookiesBindingForSecondaryPartitions \
       "https://gemini.google.com/app"
     ```

> [!TIP]
> Google 现已对 `gemini.google.com/app` 强制校验 host-only Cookie（`OSID` / `__Secure-OSID`）。**切勿**从 Chrome DevTools 折叠视图直接复制 `Request Headers`（会在 1024 字符处插入 `…` 中间截断）；请始终使用 **DevTools -> Network -> 右键 `app` 文档请求 -> `Copy` -> `Copy as cURL (bash)`**（Windows 亦支持 `Copy as cURL (cmd)` 或开启 `Raw` 开关复制完整请求头）。

---

### 环境 A：Windows 桌面端

1. 在上述**非无痕专用 Firefox Profile**（或禁用 DBSC 的独立 Chrome Profile）登录副账号并打开 `https://gemini.google.com/app`。
2. 按 `F12` 打开 DevTools → `Network` → 刷新页面 → 右键顶部 `app` 文档请求 → `Copy` → **`Copy as cURL (bash)`**（或 `Copy as cURL (cmd)`）。
3. 在插件目录运行安全导入脚本（自动防截断校验、写入 `~/.config/gemini-web-mcp/cookies.json`、收紧 `icacls` 仅当前用户可读，并默认自动清空剪贴板）：

```powershell
uv run --frozen python scripts/import_cookies.py
```

4. 导入成功后**直接关闭**副账号浏览器窗口（**不要点击“退出登录 / Sign out”**）。

---

### 环境 B：Linux 桌面端

- **方式 1（推荐，与 Windows 体验一致）**：在专用副账号浏览器复制 `Copy as cURL (bash)` 后运行：
  ```bash
  uv run --frozen python scripts/import_cookies.py
  ```
  （若未安装 `wl-paste` / `xclip` / `xsel`，可将 cURL 存为临时文件后执行 `--input-file <path>` 并立刻 `rm -f` 删除临时文件。）
- **方式 2（可选，直读专用浏览器 Profile）**：在 `mcp_config.json` 或环境变量中**显式**指定专用 Profile（绝不扫描默认浏览器）：
  ```bash
  export GEMINI_WEB_PROFILE="firefox:gemini-secondary"
  # 或 Linux 非 ABE 场景：export GEMINI_WEB_PROFILE="chrome:Profile 2" / "chromium:Secondary"
  ```
  若指定 Profile 读取失败，会自动记录脱敏告警并安全回退至 `cookies.json`。

---

### 环境 C：Linux 无头服务器（Headless）

在**有桌面环境的本机**完成登录与导出，再通过 `scp` 安全导入无头机：

1. **桌面机导出**（二选一，绝不修改已有父目录权限，仅对导出文件收紧 `0600` / `icacls`）：
   ```bash
   # 从本机已导入的 cookies.json 打包导出
   uv run --frozen python scripts/export_cookies.py --output ./gemini-web-cookies-export.json

   # 或直接从显式指定的非无痕专用 Firefox / Linux Chrome Profile 导出
   uv run --frozen python scripts/export_cookies.py \
     --profile firefox:gemini-secondary \
     --output ./gemini-web-cookies-export.json
   ```
2. **传输至无头 Linux 机**：
   ```bash
   scp ./gemini-web-cookies-export.json <user>@<host>:/tmp/gemini-web-cookies-export.json
   ```
3. **无头 Linux 机导入**（自动校验并落盘 `0600` 权限至 `~/.config/gemini-web-mcp/cookies.json`）：
   ```bash
   chmod 600 /tmp/gemini-web-cookies-export.json
   uv run --frozen python scripts/import_cookies.py --input-file /tmp/gemini-web-cookies-export.json
   ```
4. **立刻清理两端临时导出文件**：
   ```bash
   # 无头 Linux 机
   rm -f /tmp/gemini-web-cookies-export.json
   # 桌面机（Linux/macOS）
   rm -f ./gemini-web-cookies-export.json
   # 桌面机（Windows PowerShell）
   Remove-Item -Force .\gemini-web-cookies-export.json
   ```

---

## 3. 安装到 Antigravity

> [!NOTE]
> 请先完成上方依赖同步与副账号 Cookie 导入，再将本插件安装至 `~/.gemini/config/plugins/gemini-web/`（安装过程不会修改 `~/.gemini/config/config.json`）。

### Windows（PowerShell）

```powershell
$Target = "$env:USERPROFILE\.gemini\config\plugins\gemini-web"
New-Item -ItemType Directory -Force -Path $Target | Out-Null

# 仅复制插件发布文件（跳过 .git / .venv / tests / 缓存与临时文件）
robocopy "." "$Target" /E /XD .git .venv __pycache__ .pytest_cache tests /XF *.pyc verify_phase0.py gemini-web-cookies-export.json | Out-Null

# 预热安装目录锁定虚拟环境
uv sync --project "$Target" --frozen
```

### Linux / macOS（Bash）

```bash
TARGET="$HOME/.gemini/config/plugins/gemini-web"
mkdir -p "$TARGET"

rsync -av \
  --exclude '.git' --exclude '.venv' --exclude '__pycache__' \
  --exclude '.pytest_cache' --exclude 'tests' --exclude 'scripts/verify_phase0.py' \
  --exclude 'gemini-web-cookies-export.json' \
  ./ "$TARGET/"

uv sync --project "$TARGET" --frozen
```

安装完成后重启或重载 Antigravity（在 **Additional Options (...) > MCP Servers / Plugins** 中可见 `gemini-web`），在对话中调用 `status` 工具即可验证副账号登录态与可用模型列表。

---

## 4. MCP 工具规格（5 个工具）

| 工具名 | 参数 | 核心行为与返回结构 |
| :--- | :--- | :--- |
| `ask` | `prompt: str`, `model?: str`, `files?: list[str]` | 单轮无痕问答（底层启用 `temporary=True` 且用完即删网页会话）。`model` 支持 `"flash"` / `"pro"` / `"thinking"` / `"auto"` 或精确模型名/ID，绝不自动降级；`files` 仅允许用户明确点名的本地常规文件。返回 `{ok, text, model, thoughts?}`。 |
| `chat` | `message: str`, `session_id?: str`, `model?: str`, `reset?: bool` | 多轮持久化对话，将完整 10 槽 `metadata` 原子持久化至 `sessions.json`，支持跨重启按 `session_id` 续接；`reset=true` 立即删除旧网页会话并移除旧记录后重开。返回 `{ok, session_id, text, model, thoughts?}`。 |
| `deep_research_start` | `topic: str`, `model?: str` | 发起两段式异步深度调研（共享 `ChatSession` 生成计划 → 确认启动 → 持久化 `cid` 至 `tasks.json`），立即返回 `{ok, task_id, status: "running", plan_title, step_count, model}`。 |
| `deep_research_result` | `task_id: str` | 查询 Deep Research 进度（走 `acquire_serial()` 串行冷却，**不扣减**每日配额）。完成后将完整 Markdown 报告原子写入 `reports/<task_id>.md`（UTF-8 无 BOM），返回 `{ok, task_id, status: "completed", summary, report_path, source_count}`；再次查询零网络直返缓存。 |
| `status` | （无） | 只读查询副账号 Cookie 有效性、8 位 SHA-256 指纹、可用模型、上游额度、进行中/已完成任务数、今日本地限流用量、`janitor` 后台状态与 `last_error`（**零配额消耗、零 8s 冷却**）。 |

---

## 5. 可配环境变量与限流配置

支持通过 `mcp_config.json` 的 `env`、系统环境变量或 `$GEMINI_WEB_HOME/config.json` 配置（环境变量优先级高于 `config.json`）：

| 环境变量 | `config.json` 键名 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `GEMINI_WEB_HOME` | `home_dir` | `~/.config/gemini-web-mcp` | 数据根目录（存放 `cookies.json`、`cache/`、`sessions.json`、`tasks.json`、`usage.json`、`reports/`） |
| `GEMINI_WEB_PROFILE` | `browser_profile` | （空） | 可选显式专用副账号浏览器 Profile（如 `firefox:gemini-secondary`）；留空则仅用 `cookies.json` |
| `GEMINI_WEB_PROXY` | `proxy` | （空） | 可选 HTTP/SOCKS 代理地址 |
| `GEMINI_WEB_MIN_INTERVAL` | `min_interval_seconds` | `8.0` | 两次上游请求最小冷却间隔（秒），并发恒为 `1` |
| `GEMINI_WEB_DAILY_ASK_CHAT_LIMIT` | `daily_ask_chat_limit` | `150` | `ask` + `chat` 每日本地软上限（按本地自然日滚动清零） |
| `GEMINI_WEB_DAILY_DR_LIMIT` | `daily_deep_research_limit` | `5` | `deep_research_start` 每日本地软上限 |
| `GEMINI_WEB_TIMEOUT` | `request_timeout_seconds` | `120.0` | 单次上游请求超时（秒） |
| `GEMINI_WEB_INIT_TIMEOUT` | `init_timeout_seconds` | `60.0` | 初始化超时兜底（秒，防护上游锁死锁） |
| `GEMINI_WEB_SESSION_TTL_DAYS` | `session_ttl_days` | `7` | 网页端过期会话自动清理周期（天） |
| `GEMINI_WEB_LOG_LEVEL` | — | `WARNING` | 脱敏 `stderr` 日志级别（严禁向 `stdout` 写日志） |

---

## 6. 安全防护与 7 天自动清理机制

- **`ContentGuard`（发送前敏感扫描）**：
  - **附件路径白名单**：仅接受显式传入常规文件（`stat.S_ISREG`），拒绝目录/特殊设备/坏软链；同时对原始路径名与 `resolve()` 后真实目标拦截 16 类敏感文件名模式（`.env` / `.env.*` / `*.env` / `*.pem` / `*.key` / `*.p12` / `*.pfx` / `*.jks` / `*.keystore` / `id_*` / `credentials*` / `cookies.json` / `.cached_cookies_*` / `.npmrc` / `.pypirc` / `.netrc`）。文本附件扫全文，二进制附件仅扫 PEM 私钥头与高置信度明文前缀，不误杀正常 PNG/PDF。
  - **8 类文本扫描**：私钥块、AWS Key/Secret、GCP API Key / Service Account JSON、GitHub Token、OpenAI/Anthropic/Slack/Stripe/HuggingFace Token、Google Cookie/`SNlM0e`、高熵环境变量密钥赋值与独立高熵串（排除 URL、文件路径、UUID、独立纯十六进制哈希与中英文正文）。
  - 命中即在限流前直接返回 `BLOCKED_BY_GUARD`（零配额、零冷却等待、绝不回显密钥明文）。
- **`SessionJanitor`（后台清理与权限加固）**：
  - 服务启动后在后台非阻塞运行一次，随后每 24 小时周期执行：清理超过 `session_ttl_days`（默认 7 天）的网页端 `chat` 会话与 `deep_research` 会话（经 `acquire_serial()` 串行执行，**不消耗每日配额**，且**保留**本地 `reports/<task_id>.md` 完整报告）。
  - 若当前无有效 Cookie（`AUTH_EXPIRED`），跳过远端删除并保留记录待下次登录补清，绝不影响服务启动。
  - 每次运行在后台线程同步加固 `home_dir`、`cache_dir`、`reports_dir` 及已有数据文件权限（POSIX `0700`/`0600`；Windows `icacls` 仅授权当前用户）。

---

## 7. 7 类结构化错误码与排障指南

所有工具失败均返回脱敏结构 `{ok: false, error_code, error, details?}`，主模型在遇到任意错误码时会直接接手完成用户任务：

| `error_code` | 常见原因 | 建议处理方式 |
| :--- | :--- | :--- |
| `AUTH_EXPIRED` | `cookies.json` 缺失、包含 `…` 截断、缺少 `OSID` 或副账号 Cookie 已过期 | 在非无痕专用副账号浏览器重新打开 `gemini.google.com/app`，运行 `uv run --frozen python scripts/import_cookies.py` 重新导入（切勿把明文贴进聊天框）。 |
| `RATE_LIMITED` | 上游触发 HTTP 429 / 临时风控 | 暂停调用几分钟，必要时调大 `GEMINI_WEB_MIN_INTERVAL`。 |
| `QUOTA_EXHAUSTED` | 所选模型（如 `pro` / `thinking`）达上游额度上限 | 插件严禁自动降级；由主模型接手或显式改选其它可用模型。 |
| `LOCAL_LIMIT` | 触达今日本地软上限（默认 `ask/chat` 150 次、`deep_research` 5 次） | 保护副账号不再外呼；明日自然日自动清零，或按需调高对应环境变量。 |
| `BLOCKED_BY_GUARD` | 请求文本或附件命中敏感密钥/禁止文件名规则 | 移除敏感凭据或更换非敏感文件，或改由主模型在本地安全处理。 |
| `UPSTREAM_CHANGED` | 网页端接口变更、参数为空或模型名称无效 | 运行 `status` 检查 `available_models`；若为上游协议变更，更新锁定依赖版本。 |
| `TIMEOUT` | 上游网络超时、代理异常或连接中断 | 检查网络与 `GEMINI_WEB_PROXY`，或适当增大 `GEMINI_WEB_TIMEOUT`。 |

---

## 8. 开发自检与测试

```powershell
# Windows PowerShell
$env:PYTHONUTF8 = "1"
uv lock --check
uv run --frozen pytest -v
uv run --frozen python scripts/verify_phase0.py --inspect
```

```bash
# Linux / macOS
PYTHONUTF8=1 uv lock --check
PYTHONUTF8=1 uv run --frozen pytest -v
PYTHONUTF8=1 uv run --frozen python scripts/verify_phase0.py --inspect
```

---

## `v1.0.0` 版本说明

`v1.0.0` 为首个跨平台正式发布版本（从早期 Windows 桌面 Chrome 扩展原型全面重构为标准 Python stdio MCP 插件），提供完整的 5 个 MCP 工具、两段式异步 Deep Research、发送前敏感扫描（`ContentGuard`）、7 天后台自动清理（`SessionJanitor`）、三环境 Cookie 导入/迁移脚本与 120 项自动化回归测试。完整变更记录请参阅 [CHANGELOG.md](./CHANGELOG.md)。
