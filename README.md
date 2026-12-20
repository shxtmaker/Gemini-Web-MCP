# Gemini Web MCP (`gemini-web`)

[![Version](https://img.shields.io/badge/version-v1.2.0-2563EB.svg)](#v120-版本说明)
[![Python](https://img.shields.io/badge/python-3.11%20~%203.14-3776AB.svg)](#1-环境准备)
[![MCP](https://img.shields.io/badge/MCP-stdio%20v2.4%20%2B%20MCP%20App-06B6D4.svg)](#5-mcp-工具规格6-个模型工具--11-个面板私有工具)
[![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20Linux%20Desktop%20%7C%20Linux%20Headless-4F46E5.svg)](#3-三环境副账号-cookie-配置与命令行迁移)

**将专用副账号的网页端 Gemini（`gemini.google.com`）独立额度封装为 Antigravity 本地 stdio MCP 插件**，面向非敏感公开信息的联网调研、长文总结、第二意见与两段式异步 Deep Research；`v1.2.0` 新增 **插件内可视化配置面板（MCP App）** 与 **Chromium / Firefox MV3 配套 Cookie 受控自动同步扩展**，运行期保持纯 Python、零 Node.js 依赖。

> [!WARNING]
> **副账号隔离与使用风险声明**
> - 本项目基于非官方网页端接口（`gemini-webapi`），**请务必仅使用专用副 Google 账号**，且必须在**独立浏览器 Profile 或 Firefox 容器**中登录，严禁导入日常主账号 Cookie（同一 Profile 下登录多个 Google 账号处于同一会话，确认框无法替代物理隔离）。
> - **浏览器与 MCP 共用会话的残余风险提示**：即使扩展仅在会话指纹变化时推送、已避开 `1PSIDTS` 双端轮换覆盖，浏览器与 MCP 长期同时活跃共用同一副账号会话时仍存在触发 Google 上游风控或提前失效的残余风险。**强烈建议完成导入或同步后直接关闭副账号浏览器窗口（切勿点“退出登录 / Sign out”），日常仅偶尔打开复核或在重新登录后触发同步。**
> - **绝不扫描默认浏览器**：默认仅读取受限权限文件 `~/.config/gemini-web-mcp/cookies.json`，仅在显式配置 `GEMINI_WEB_PROFILE=<browser>:<profile>` 时读取指定专用 Profile。
> - **严禁外发工作区源码与机密**：本插件面向公开/非敏感议题，内置 `ContentGuard` 会在任何网络请求与限流之前强制拦截密钥、私钥与敏感文件。

---

## 核心特性亮点

- **插件内可视化配置面板（MCP App，`v1.2.0`）**：通过 `open_settings`（支持 `global` 与 `aux_pane` 无参启动）在 Antigravity 内直接打开单文件内联面板 `ui://gemini-web/settings.html`；全部敏感操作由 11 个 `visibility: ["app"]` 私有工具承载，Cookie 明文绝不进入主模型上下文，主推「服务端直读本机剪贴板」「本地文件路径直读」与「扩展桥接」三条零明文经面板路径。
- **跨浏览器配套扩展与受控自动同步（`v1.2.0`）**：提供零 Content Script、最小权限（`host_permissions: ["https://*.google.com/*"]` + `optional_host_permissions` 动态授权）的 Chromium MV3（`extension/chromium/`）与 Firefox MV3（`extension/firefox/`，支持 AMO unlisted 签名 `.xpi` 永久安装）扩展；兼容 CHIPS / Firefox Total Cookie Protection 分区 Cookie 与 Firefox First-Party Isolation（严格拦截第三方 `topLevelSite`）；绑定已确认的 `cookieStoreId`，**仅在会话指纹 `SHA-256(__Secure-1PSID ‖ OSID ‖ __Secure-OSID)[:16]` 变化时**经 ≥30s `alarms` 防抖推送，刻意忽略 `__Secure-1PSIDTS`/`SIDCC` 高频轮换，避免与 MCP 端 `auto_refresh=True` 互相覆盖。
- **加固按需本地同步桥接（`v1.2.0`）**：仅绑定 `127.0.0.1`、**默认关闭**、按需开启；256-bit 配对 Token 持久化于 `0600`/`icacls` 受限文件 `bridge.json`；支持 `auto_10m`（默认 10 分钟自动关闭）/ `once`（首次同步成功后立即关闭）/ `manual` 三种模式；完整加固 Host 防 DNS Rebinding、Origin 扩展白名单、CORS + PNA 预检、`hmac.compare_digest` 鉴权、连续 5 次失败锁定 60 秒（`429 + Retry-After`）、64 KB 限长（`413`）、5s 超时断开、`Connection: close` 与严格只写不读。
- **无打断签名热重载与三级参数热生效（`v1.2.0`）**：自动监测 `cookies.json` 外部文件签名并在空闲时清旧缓存重建客户端，绝不打断进行中的问答或 Deep Research；常用运行参数按「即时生效 / 下次重建客户端生效 / 通道重启生效」分级热应用，并清晰标识环境变量覆盖项。
- **两段式异步 Deep Research + 跨重启报告落盘**：`deep_research_start` 原子持久化网页会话 `cid` 至 `tasks.json`，即使 MCP 进程重启，`deep_research_result` 仍可零额外额度轮询取回完整 Markdown 报告并原子写入 `reports/<task_id>.md`，仅向主模型返回 `<=600` 字精简摘要。
- **中文界面模型精准路由、防风控限流、发送前安全网关与 7 天自动清理**：支持 `flash` / `pro` / `thinking` / `auto` 精准路由且绝不静默降级；严格串行（并发 `1`）、默认 `8s` 冷却、每日软上限（`ask/chat` 150 次、`deep_research` 5 次）；`ContentGuard` 16 类敏感文件名 + 8 类密钥规则发送前拦截；`SessionJanitor` 7 天过期会话清理与目录/文件权限加固。

---

## 系统架构

```mermaid
flowchart LR
    subgraph Browser["配套浏览器扩展（Chromium / Firefox MV3）"]
        EXT["Popup + 设置页<br/>绑定已确认 cookieStoreId<br/>仅会话指纹变化时推送"]
    end

    subgraph AGY["Antigravity"]
        UI["MCP App 配置面板<br/>ui://gemini-web/settings.html"]
        LLM["主模型 + Skill<br/>原 5 工具 + open_settings"]
    end

    subgraph Local["本地受控运行边界 (gemini-web-mcp · 纯 Python)"]
        direction TB
        SRV["server.py (MCPServer)<br/>6 Model 工具 + 11 App-Only 工具"]
        BRG["bridge.py (按需 127.0.0.1:18971)<br/>默认关闭 · Host/Origin/Bearer 加固"]
        GRD["guard.py (ContentGuard)"]
        LIM["limiter.py (并发=1 / 8s冷却 / 每日软上限)"]
        CORE["cookie_io.py + auth.py + client.py<br/>原子落盘 + 签名热重载 + 分级生效"]
        TSK["tasks.py (Deep Research / tasks.json)"]
        JAN["janitor.py (7天过期清理 + 权限加固)"]
        FS["~/.config/gemini-web-mcp/<br/>cookies.json / config.json / bridge.json / reports/"]
        SRV --> GRD --> LIM --> CORE
        LIM --> TSK
        BRG --> CORE
        JAN -.->|"acquire_serial 零扣次"| CORE
        JAN -.-> TSK
        CORE <--> FS
        TSK --> FS
    end

    EXT -->|"POST /api/v1/cookies/sync (只写不读)"| BRG
    EXT -.->|"复制 / 导出分域 JSON (跨机兜底)"| UI
    UI -->|"callServerTool (visibility: app)"| SRV
    LLM <-->|"MCP stdio (JSON-RPC)"| SRV
    CORE <-->|"HTTPS (专用副账号 Cookie)"| WEB["gemini.google.com (网页端 Gemini)"]
```

---

## 1. 环境准备

- [uv](https://docs.astral.sh/uv/)（通过 `uv.lock` 锁定依赖版本，推荐 `>= 0.5`）
- Python `>= 3.11`（`< 3.15`，推荐 `3.12`，`uv sync --frozen` 可自动管理虚拟环境）
- **运行期零 Node.js 依赖**：MCP App 单文件 HTML（`src/gemini_web_mcp/ui/app.html`）与双浏览器扩展目录（`extension/chromium/`、`extension/firefox/`）均已预构建入库；仅在修改前端源码或执行 Firefox AMO 签名时需要 Node.js `>= 20`。

在项目根目录初始化锁定依赖：

```bash
uv sync --frozen
```

---

## 2. 插件内可视化配置面板与浏览器扩展（v1.2.0 推荐上手）

### 2.1 打开 MCP App 配置面板

安装插件后，可通过以下任意方式打开 **Gemini Web 配置** 面板（无需传参）：
- 在 Antigravity 全局入口 / 侧栏（`global` / `aux_pane`）点击 **Gemini Web 配置**；
- 或在对话中直接说“打开 gemini-web 配置面板 / 导入 Cookie / 查看配置”，主模型将调用 `open_settings`。

面板包含四个分区（全部敏感操作走 `visibility: ["app"]` 私有工具，明文绝不进主模型）：
1. **认证与运行诊断**：分别展示「本地 `cookies.json` 完整度与 16 位会话指纹」及「在线验证状态、套餐等级、可用模型列表、今日限流余量、会话与 Deep Research 任务计数、最近脱敏错误」，支持一键在线校验与刷新快照。
2. **Cookie 导入与管理**：
   - **方式一（主推荐）——从本机剪贴板安全导入**：由本机 Python 服务端直读系统剪贴板，明文完全不经过面板 iframe 与 MCP 工具参数，默认勾选导入成功后自动清空剪贴板；
   - **方式二（次选）——本地文件路径直读导入**：仅传路径，由服务端读取本地导出文件；
   - **方式三（应急折叠区）——手动粘贴文本**：面板内会显著提示 MCP App `tools/call` 参数可能被宿主审计或留存，仅作无剪贴板环境的应急手段；
   - 支持页内二次确认「清除本地 Cookie 与缓存」，结果双栏清晰区分「本地保存成功」与「在线校验状态」。
3. **扩展同步通道与配对**：
   - 通道默认关闭，按需开启并可切换三种关闭模式：**10 分钟后自动关闭（`auto_10m`，默认）** / **同步成功后立即关闭（`once`）** / **手动常驻（`manual`）**；
   - 点击 **复制配对串（60 秒自动清空剪贴板）** 时，由服务端直接将配对 JSON 写入本机剪贴板（不经过 iframe），60 秒后若剪贴板未被新内容覆盖则自动清空；无头/远程场景可展开次选折叠区临时查看配对串；支持一键轮换 256-bit Token 与查看最近 20 条脱敏指纹变更历史（`旧指纹 → 新指纹`）。
4. **常用运行参数**：
   - 展示只读 `home_dir` 与 9 项可编辑运行参数，逐项标注**生效级别徽章**（`即时生效` / `下次重建客户端生效` / `通道重启生效`）与**环境变量覆盖徽章**（若被环境变量覆盖，会写盘保留但继续尊重环境变量生效值）。

### 2.2 安装配套浏览器扩展

#### Chromium（Chrome / Edge / Brave）
1. 打开 `chrome://extensions`（Edge 为 `edge://extensions`），开启右上角 **开发者模式**。
2. 点击 **加载已解压的扩展程序**，选择本仓库下的 `extension/chromium/` 目录。

#### Firefox（临时加载自测 vs AMO Unlisted 永久安装）
- **开发自测（临时加载）**：打开 `about:debugging#/runtime/this-firefox` → 点击 **临时载入附加组件** → 选择 `extension/firefox/manifest.json`（浏览器关闭后失效）。
- **正式版 Firefox 永久安装（AMO Unlisted 签名流程）**：
  1. 在 Mozilla Add-ons 开发者中心（`https://addons.mozilla.org/developers/addon/api/key/`）生成 API 凭据（JWT issuer 与 secret）。
  2. 在当前终端仅通过环境变量注入凭据（**严禁写入代码库或磁盘文件**），然后执行签名脚本：
     ```powershell
     # Windows PowerShell
     npm --prefix frontend install   # 首次需安装 web-ext 依赖
     npm --prefix frontend run lint:firefox
     $env:WEB_EXT_API_KEY = "user:12345678:999"
     $env:WEB_EXT_API_SECRET = "<your-jwt-secret>"
     npm --prefix frontend run sign:firefox
     ```
     ```bash
     # Linux / macOS
     npm --prefix frontend install
     npm --prefix frontend run lint:firefox
     WEB_EXT_API_KEY="user:12345678:999" WEB_EXT_API_SECRET="<your-jwt-secret>" \
       npm --prefix frontend run sign:firefox
     ```
  3. 脚本会自动校验 `extension/firefox/manifest.json`（`gecko.id = "gemini-web-mcp@lqy.local"`）与 PNG 图标、运行 `web-ext lint --self-hosted` 并调用 `web-ext sign --channel=unlisted`，最终产出 `release/gemini-web-mcp-firefox-1.2.0.xpi`（格式 `gemini-web-mcp-firefox-<version>.xpi`）与 `.sha256` 校验文件并清理临时目录。
  4. 将产出的 `.xpi` 文件**直接拖入 Firefox 浏览器窗口**即可永久安装（注意：每次向 AMO 重新签名必须先递增扩展版本号）。

> [!NOTE]
> **Firefox 分区 Cookie（Total Cookie Protection / CHIPS）与缺 `__Secure-1PSIDTS` 排查说明**
> - 扩展已通过 `host_permissions: ["https://*.google.com/*"]`、`partitionKey: {}`（CHIPS / Total Cookie Protection）及 Firefox `firstPartyDomain: null` 兼容查询自动读取发往 `gemini.google.com/app` 的未分区及 Google 域分区 Cookie，并严格拦截无关第三方 `topLevelSite` 分区与 `accounts.google.com` 同名 `OSID`。
> - 若 Popup 仍提示暂未发现 `__Secure-1PSIDTS`：部分副账号在 Firefox 登录初期不会立即下发该轮换 Cookie，只要 MCP 面板显示「在线校验通过」即可正常使用；若在线校验失败，请在 `https://gemini.google.com/app` 发送一条普通消息并刷新页面，或暂时点击地址栏左侧保护盾关闭该站点的增强型跟踪保护后刷新，再点击「一键同步到本机 MCP」。

### 2.3 扩展配对与受控自动同步流程

1. **隔离准备**：在**独立非无痕浏览器 Profile**（或 Firefox 专用容器）登录专用副账号并访问 `https://gemini.google.com/app`。
2. **配对与按需授权**：
   - 在 Antigravity 配置面板 →「扩展同步通道与配对」开启通道，点击 **复制配对串**；
   - 打开扩展设置页（Options），粘贴配对串（自动回填地址与 Token），点击 **保存并申请本机权限**（动态向浏览器申请 `http://127.0.0.1/*` 与 `http://localhost/*` 权限），点击 **测试连通** 确认鉴权通过。
3. **首次确认与手动同步**：
   - 在 `https://gemini.google.com/app` 标签页点击扩展图标打开 Popup，核对 Cookie 完整度与 16 位会话指纹；
   - 勾选 **确认当前浏览器 Profile/容器仅登录专用副账号**（将绑定当前 `cookieStoreId`，切换容器或 Profile 须重新确认）；
   - 点击 **一键同步到本机 MCP**（跨机/无头环境也可点 **复制标准 JSON** 或 **导出 JSON 文件** 兜底）。
4. **受控自动同步（可选）**：
   - 满足「已配对 + 已绑定 store + 至少手动同步成功 1 次」后方可开启自动同步；
   - 扩展仅监听已绑定 `cookieStoreId` 中 `__Secure-1PSID` / `OSID` / `__Secure-OSID` 的变更，经 ≥30 秒 `alarms` 防抖后重新计算会话指纹，**仅当新指纹与上次成功同步的指纹不同才推送**（彻底忽略 `__Secure-1PSIDTS` / `SIDCC` 日常轮换，不与 MCP 端 `auto_refresh=True` 冲突）；
   - 若当时本地通道未开启，扩展仅静默记录「待补推」并在图标上显示 `!` 角标，绝不弹窗；开启通道后在 Popup 一键补推即可。
5. **降低风控残余风险**：同步完成后**建议直接关闭副账号浏览器窗口（不要点击“退出登录”）**，平时仅在 Cookie 真正失效或重新登录时打开。

---

## 3. 三环境副账号 Cookie 配置与命令行迁移

除了插件内面板与配套扩展外，仍完整保留跨平台 CLI 工具链（`scripts/import_cookies.py` 与 `scripts/export_cookies.py`），适合终端习惯或无头 Linux 服务器场景。

### 重要前置说明：Chrome 127+ ABE 与 Chrome 146+ DBSC

1. **Windows Chrome / Edge 127+（App-Bound Encryption, ABE）**：Windows 上新版 Chromium 浏览器对 Cookie 启用了系统服务级 `v20` 加密，第三方库（`browser-cookie3`）无法直接解密。因此 **Windows 推荐使用配套扩展同步、MCP App 剪贴板导入或 `scripts/import_cookies.py` 导入至受限文件 `cookies.json`**（配合运行期自动刷新）。
2. **Chrome 146+（Device Bound Session Credentials, DBSC）与无痕会话**：
   - 部分账号在常规 Chrome 中会签发与本机 TPM 绑定的 DBSC Cookie，复制到独立客户端后容易短时失效；
   - 无痕/隐私窗口关闭后，服务端通常较快回收对应会话。
3. **获得长效副账号会话的推荐做法（二选一）**：
   - **首选（最稳，跨平台）**：新建一个**非无痕的专用 Firefox Profile**（运行 `firefox -P` 创建独立 Profile 如 `gemini-secondary`），仅用于登录专用副账号并打开 `https://gemini.google.com/app`（免 ABE / 免 DBSC，导入/同步后直接关闭浏览器，切勿点“退出登录”）。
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
> Google 现已对 `gemini.google.com/app` 强制校验 host-only Cookie（`OSID` / `__Secure-OSID`）。**切勿**从 Chrome DevTools 折叠视图直接复制 `Request Headers`（会在 1024 字符处插入 `…` 中间截断）；请使用配套浏览器扩展，或通过 **DevTools -> Network -> 右键 `app` 文档请求 -> `Copy` -> `Copy as cURL (bash)`**（Windows 亦支持 `Copy as cURL (cmd)` 或开启 `Raw` 开关复制完整请求头）。

### 环境 A：Windows 桌面端

1. 优先通过 **MCP App 面板 + 配套扩展** 一键同步或剪贴板导入；
2. 若走命令行：在专用副账号浏览器复制 `Copy as cURL (bash)` / `Copy as cURL (cmd)`，运行：
   ```powershell
   uv run --frozen python scripts/import_cookies.py
   ```
3. 导入成功后**直接关闭**副账号浏览器窗口（**不要点击“退出登录 / Sign out”**）。

### 环境 B：Linux 桌面端

- **方式 1（推荐）**：使用 MCP App 面板 + 配套扩展，或复制 `Copy as cURL (bash)` 后运行：
  ```bash
  uv run --frozen python scripts/import_cookies.py
  ```
  （若未安装 `wl-paste` / `xclip` / `xsel`，可将 cURL 或扩展导出的 JSON 存为临时文件后执行 `--input-file <path>` 或在面板内使用「本地文件路径直读」，导入后立刻 `rm -f` 删除临时文件。）
- **方式 2（可选，直读专用浏览器 Profile）**：在 `mcp_config.json`、环境变量或配置面板中**显式**指定专用 Profile（绝不扫描默认浏览器）：
  ```bash
  export GEMINI_WEB_PROFILE="firefox:gemini-secondary"
  # 或 Linux 非 ABE 场景：export GEMINI_WEB_PROFILE="chrome:Profile 2" / "chromium:Secondary"
  ```
  若指定 Profile 读取失败，会自动记录脱敏告警并安全回退至 `cookies.json`。

### 环境 C：Linux 无头服务器（Headless）

在**有桌面环境的本机**完成登录与导出（可通过配套扩展 Popup 点击 **导出 JSON 文件**，或运行 `scripts/export_cookies.py`），再通过 `scp` 安全导入无头机：

1. **桌面机导出**（使用扩展导出或以下 CLI 命令二选一，绝不修改已有父目录权限，仅对导出文件收紧 `0600` / `icacls`）：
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
3. **无头 Linux 机导入**（在面板内用「本地文件路径直读」或运行 CLI，均自动校验并落盘 `0600` 权限至 `~/.config/gemini-web-mcp/cookies.json`）：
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

## 4. 安装到 Antigravity

> [!NOTE]
> 将插件同步至本机 `~/.gemini/config/plugins/gemini-web/` 时**无需复制前端构建源码与浏览器扩展目录**（`frontend`、`node_modules`、`extension`、`release` 等），插件运行目录仅需 Python 源码、预构建单文件 `src/gemini_web_mcp/ui/app.html` 及插件清单文件（安装过程不会修改 `~/.gemini/config/config.json`）。

### Windows（PowerShell）

```powershell
$Target = "$env:USERPROFILE\.gemini\config\plugins\gemini-web"
New-Item -ItemType Directory -Force -Path $Target | Out-Null

# 仅复制插件运行时文件（排除开发源码、node_modules、浏览器扩展与临时文件，保留 src/gemini_web_mcp/ui/app.html）
robocopy "." "$Target" /E /XD .git .venv __pycache__ .pytest_cache tests reports frontend node_modules extension release .web-ext-artifacts /XF *.pyc verify_phase0.py gemini-web-cookies-export.json bridge.json *.xpi.tmp | Out-Null

# 预热安装目录锁定虚拟环境
$env:PYTHONUTF8 = "1"
uv sync --project "$Target" --frozen
```

### Linux / macOS（Bash）

```bash
TARGET="$HOME/.gemini/config/plugins/gemini-web"
mkdir -p "$TARGET"

rsync -av \
  --exclude '.git' --exclude '.venv' --exclude '__pycache__' \
  --exclude '.pytest_cache' --exclude 'tests' --exclude 'reports' \
  --exclude 'frontend' --exclude 'node_modules' --exclude 'extension' \
  --exclude 'release' --exclude '.web-ext-artifacts' \
  --exclude 'scripts/verify_phase0.py' \
  --exclude 'gemini-web-cookies-export.json' --exclude 'bridge.json' \
  --exclude '*.pyc' --exclude '*.xpi.tmp' \
  ./ "$TARGET/"

PYTHONUTF8=1 uv sync --project "$TARGET" --frozen
```

安装完成后重载或重启 Antigravity（在 **Additional Options (...) > MCP Servers / Plugins** 中可见 `gemini-web`），即可打开 **Gemini Web 配置** 面板或调用 `status` 验证副账号状态与可用模型列表。

---

## 5. MCP 工具规格（6 个模型工具 + 11 个面板私有工具）

### 模型可见工具（6 个）

| 工具名 | 参数 | 核心行为与返回结构 |
| :--- | :--- | :--- |
| `ask` | `prompt: str`, `model?: str`, `files?: list[str]` | 单轮无痕问答（底层启用 `temporary=True` 且用完即删网页会话）。`model` 支持 `"flash"` / `"pro"` / `"thinking"` / `"auto"` 或精确模型名/ID，绝不自动降级；`files` 仅允许用户明确点名的本地常规文件。返回纯 JSON `{ok, text, model, thoughts?}`。 |
| `chat` | `message: str`, `session_id?: str`, `model?: str`, `reset?: bool` | 多轮持久化对话，将完整 10 槽 `metadata` 原子持久化至 `sessions.json`，支持跨重启按 `session_id` 续接；`reset=true` 立即删除旧网页会话并移除旧记录后重开。返回纯 JSON `{ok, session_id, text, model, thoughts?}`。 |
| `deep_research_start` | `topic: str`, `model?: str` | 发起两段式异步深度调研（共享 `ChatSession` 生成计划 → 确认启动 → 持久化 `cid` 至 `tasks.json`），立即返回纯 JSON `{ok, task_id, status: "running", plan_title, step_count, model}`。 |
| `deep_research_result` | `task_id: str` | 查询 Deep Research 进度（走 `acquire_serial()` 串行冷却，**不扣减**每日配额）。完成后将完整 Markdown 报告原子写入 `reports/<task_id>.md`（UTF-8 无 BOM），返回纯 JSON `{ok, task_id, status: "completed", summary, report_path, source_count}`；再次查询零网络直返缓存。 |
| `status` | （无） | 只读查询副账号 Cookie 有效性、8 位 SHA-256 指纹、16 位会话指纹、可用模型、上游额度、进行中/已完成任务数、今日本地限流用量、`janitor` 后台状态与 `last_error`（**零配额消耗、零 8s 冷却**）。 |
| `open_settings` | `section?: str` | 打开插件内 MCP App 配置面板（`ui://gemini-web/settings.html`，支持 `global` / `aux_pane` 无参 `{}` 启动；可选 `section`: `"diagnostics"` / `"cookies"` / `"bridge"` / `"settings"`），零网络快速返回全脱敏运行快照，**绝不含任何 Cookie 或 Token 明文**。 |

### 面板私有工具（11 个，严格声明 `_meta.ui.visibility == ["app"]`，主模型不可见）

- **诊断与校验**：`app_get_snapshot`、`app_verify_cookies`
- **Cookie 管理**：`app_import_cookies_clipboard`（主推荐，服务端直读剪贴板 + 可选自动清空）、`app_import_cookies_file`（次选，服务端按路径直读）、`app_import_cookies_text`（折叠区应急次选）、`app_clear_cookies`
- **本地桥接与配对**：`app_bridge_control`（`start` / `stop` / `set_mode`）、`app_copy_pairing_string`（服务端直写剪贴板 + 60s 未变自动清空）、`app_get_pairing_info`（无头/远程显式次选）、`app_rotate_bridge_token`
- **运行参数**：`app_save_settings`（校验合并写盘并分级热生效）

---

## 6. 可配环境变量、限流与三级热生效配置

支持通过 `mcp_config.json` 的 `env`、系统环境变量、`$GEMINI_WEB_HOME/config.json` 或配置面板的「常用运行参数」修改（**环境变量优先级高于 `config.json`**，面板会明确标注被环境变量覆盖的项）：

| 环境变量 | `config.json` 键名 | 默认值 | 生效级别 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| `GEMINI_WEB_HOME` | `home_dir` | `~/.config/gemini-web-mcp` | 只读（仅环境变量） | 数据根目录（存放 `cookies.json`、`config.json`、`bridge.json`、`cache/`、`sessions.json`、`tasks.json`、`usage.json`、`reports/`） |
| `GEMINI_WEB_MIN_INTERVAL` | `min_interval_seconds` | `8.0` | **即时生效** | 两次上游请求最小冷却间隔（秒），并发恒为 `1` |
| `GEMINI_WEB_DAILY_ASK_CHAT_LIMIT` | `daily_ask_chat_limit` | `150` | **即时生效** | `ask` + `chat` 每日本地软上限（按本地自然日滚动清零） |
| `GEMINI_WEB_DAILY_DR_LIMIT` | `daily_deep_research_limit` | `5` | **即时生效** | `deep_research_start` 每日本地软上限 |
| `GEMINI_WEB_TIMEOUT` | `request_timeout_seconds` | `120.0` | **即时生效** | 单次上游请求超时（秒） |
| `GEMINI_WEB_SESSION_TTL_DAYS` | `session_ttl_days` | `7` | **即时生效** | 网页端过期会话自动清理周期（天） |
| `GEMINI_WEB_PROXY` | `proxy` | （空） | **下次重建客户端生效** | 可选 HTTP/SOCKS 代理地址 |
| `GEMINI_WEB_PROFILE` | `browser_profile` | （空） | **下次重建客户端生效** | 可选显式专用副账号浏览器 Profile（如 `firefox:gemini-secondary`）；留空则仅用 `cookies.json` |
| `GEMINI_WEB_INIT_TIMEOUT` | `init_timeout_seconds` | `60.0` | **下次重建客户端生效** | 初始化超时兜底（秒，防护上游锁死锁） |
| `GEMINI_WEB_BRIDGE_PORT` | `bridge_port` | `18971` | **通道关闭时即时 / 运行中需重启通道** | 本地 `127.0.0.1` 浏览器扩展同步桥接端口（`1024–65535`） |
| `GEMINI_WEB_APP_HTML` | — | （内置 `ui/app.html`） | 开发热刷新 | 可选覆盖 MCP App 面板 HTML 文件路径，便于本地前端联调 |
| `GEMINI_WEB_LOG_LEVEL` | — | `WARNING` | 需重启服务 | 脱敏 `stderr` 日志级别（严禁向 `stdout` 写日志） |

---

## 7. 安全防护与 7 天自动清理机制

- **`ContentGuard`（发送前敏感扫描）**：
  - **附件路径白名单**：仅接受显式传入常规文件（`stat.S_ISREG`），拒绝目录/特殊设备/坏软链；同时对原始路径名与 `resolve()` 后真实目标拦截 16 类敏感文件名模式（`.env` / `.env.*` / `*.env` / `*.pem` / `*.key` / `*.p12` / `*.pfx` / `*.jks` / `*.keystore` / `id_*` / `credentials*` / `cookies.json` / `.cached_cookies_*` / `.npmrc` / `.pypirc` / `.netrc`）。文本附件扫全文，二进制附件仅扫 PEM 私钥头与高置信度明文前缀，不误杀正常 PNG/PDF。
  - **8 类文本扫描**：私钥块、AWS Key/Secret、GCP API Key / Service Account JSON、GitHub Token、OpenAI/Anthropic/Slack/Stripe/HuggingFace Token、Google Cookie/`SNlM0e`、高熵环境变量密钥赋值与独立高熵串（排除 URL、文件路径、UUID、独立纯十六进制哈希与中英文正文）。
  - 命中即在限流前直接返回 `BLOCKED_BY_GUARD`（零配额、零冷却等待、绝不回显密钥明文）。
- **`SessionJanitor`（后台清理与权限加固）**：
  - 服务启动后在后台非阻塞运行一次，随后每 24 小时周期执行：清理超过 `session_ttl_days`（默认 7 天）的网页端 `chat` 会话与 `deep_research` 会话（经 `acquire_serial()` 串行执行，**不消耗每日配额**，且**保留**本地 `reports/<task_id>.md` 完整报告）。
  - 若当前无有效 Cookie（`AUTH_EXPIRED`），跳过远端删除并保留记录待下次登录补清，绝不影响服务启动。
  - 每次运行在后台线程同步加固 `home_dir`、`cache_dir`、`reports_dir` 及 `cookies.json`、`config.json`、`bridge.json` 等已有数据文件权限（POSIX `0700`/`0600`；Windows `icacls` 仅授权当前用户）。

---

## 8. 7 类结构化错误码与排障指南

所有核心工具失败均返回脱敏结构 `{ok: false, error_code, error, details?}`，主模型在遇到任意错误码时会直接接手完成用户任务：

| `error_code` | 常见原因 | 建议处理方式 |
| :--- | :--- | :--- |
| `AUTH_EXPIRED` | `cookies.json` 缺失、包含 `…` 截断、缺少 `OSID` 或副账号 Cookie 已过期 | 打开配置面板（`open_settings`）使用剪贴板直读/扩展同步重新导入，或运行 `uv run --frozen python scripts/import_cookies.py`（**严禁把明文 Cookie 贴进聊天框**）。 |
| `RATE_LIMITED` | 上游触发 HTTP 429 / 临时风控 | 暂停调用几分钟，必要时在配置面板调大 `min_interval_seconds`（即时生效）。 |
| `QUOTA_EXHAUSTED` | 所选模型（如 `pro` / `thinking`）达上游额度上限 | 插件严禁自动降级；由主模型接手或显式改选其它可用模型。 |
| `LOCAL_LIMIT` | 触达今日本地软上限（默认 `ask/chat` 150 次、`deep_research` 5 次） | 保护副账号不再外呼；明日自然日自动清零，或按需在配置面板调高上限（即时生效）。 |
| `BLOCKED_BY_GUARD` | 请求文本或附件命中敏感密钥/禁止文件名规则 | 移除敏感凭据或更换非敏感文件，或改由主模型在本地安全处理。 |
| `UPSTREAM_CHANGED` | 网页端接口变更、参数为空或模型名称无效 | 运行 `status` 或打开诊断面板检查 `available_models`；若为上游协议变更，更新锁定依赖版本。 |
| `TIMEOUT` | 上游网络超时、代理异常或连接中断 | 检查网络与 `proxy` / `GEMINI_WEB_PROXY`，或在配置面板调大 `request_timeout_seconds`（即时生效）。 |

---

## 9. 开发自检、前端构建与测试

```powershell
# Windows PowerShell
$env:PYTHONUTF8 = "1"
uv lock --check
npm --prefix frontend run typecheck
npm --prefix frontend run build
npm --prefix frontend run lint:firefox
uv run --frozen pytest -v
```

```bash
# Linux / macOS
PYTHONUTF8=1 uv lock --check
npm --prefix frontend run typecheck
npm --prefix frontend run build
npm --prefix frontend run lint:firefox
PYTHONUTF8=1 uv run --frozen pytest -v
```

---

## `v1.2.0` 版本说明

`v1.2.0` 在保持 `v1.0.0` 纯 Python 运行时与原有 5 个核心 MCP 工具纯 JSON 契约 100% 向后兼容的前提下，正式发布 **Antigravity 插件内可视化配置面板（MCP App）**、**Chromium / Firefox MV3 配套 Cookie 受控自动同步扩展**（含 Firefox 分区 Cookie / Total Cookie Protection / CHIPS / FPI 兼容读取与 AMO unlisted 签名脚本）、**按需加固本地 `127.0.0.1` 桥接通道**、**无打断文件签名热重载与三级运行参数热生效**，并扩充至 **148 项全量自动化测试**。完整变更记录请参阅 [CHANGELOG.md](./CHANGELOG.md)。
