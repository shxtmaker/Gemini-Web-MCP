# Antigravity × 网页版 Gemini Chat 联动落地方案

> 本文档基于 7 轮 `/grill-me` 需求访谈与 GitHub 开源生态调研整理，面向 **Windows + Google Chrome + Antigravity 2.0 桌面端**，提供一套**零改盘、零封号风险、100% 消耗同账号网页版 `gemini.google.com` 额度**的可落地工程方案。

---

## 1. GitHub 开源调研结论与合规边界

| 类别 | 代表开源项目 | 可借鉴点 | 限制 / 不直接照搬原因 |
| :--- | :--- | :--- | :--- |
| **Antigravity 前端增强** | `elviscjn-cjn/antigravity-context-viewer`、`biTQ-m/awesome-antigravity-plugins` | 深浅双主题语义 Token、克制色系、Node.js 无重型依赖工程风格 | 顶栏 DOM/ASAR 注入随客户端升级需反复维护；本次改用官方 MCP App 零改盘入口 |
| **网页 Gemini 逆向代理** | `HanaokaYuzu/Gemini-API`、`Sophomoresty/gemini-web2api`、`AndyShaman/gemini-webapi-mcp` | 展示社区对「复用网页 Gemini 额度」的刚需 | 依赖提取 `__Secure-1PSID` / `__Secure-1PSIDTS` Cookie 模拟私有 RPC，易失效且存在 ToS 与账号风控风险，**不采纳** |
| **真实网页承载** | `bwendell/gemini-desktop`、`sgeraldes/gemini-app` | 真实渲染官方 `gemini.google.com` 保留全功能与原生额度 | Electron 内嵌 Google 登录偶发兼容问题；直接复用本机已登录 Chrome `--app` PWA 更稳 |
| **官方扩展与接口** | Antigravity MCP Apps (`com.google.antigravity/ui`)、`ConversationService` | 左侧栏原生全屏 `global` 入口、官方创建/列出 Agent 会话接口 | `gemini.google.com` 禁用普通 `<iframe>` 嵌套，故通过「MCP App 联动中枢 + Chrome PWA + MV3 扩展」合规桥接 |

> **核心合规原则**：不修改 Antigravity `app.asar`、不抓取或伪造任何 Google 登录 Cookie、不绕过 `X-Frame-Options`、不探测未公开本地服务；全程仅使用 Antigravity 官方 MCP App、官方文档公开的 `ConversationService` 与标准 Chrome Manifest V3 扩展能力。

---

## 2. 已确认的产品与技术共识

| 决策维度 | 最终确认结论 |
| :--- | :--- |
| **产品定位** | 轻量纯 Chat（日常问答/头脑风暴不绑项目、不触发代码工具）+ 一键转 Antigravity Agent 任务 |
| **额度来源** | 100% 消耗同账号下的网页版 `gemini.google.com` 额度，不消耗 Antigravity 额度 |
| **宿主入口** | 官方 MCP App **纯左侧栏全屏入口**（`global` 视图，标题 `Gemini Chat`），右侧辅助栏留给 Agent |
| **窗口体验** | **PWA 独立伴生窗一键唤起聚焦 + 一键左右分屏贴靠**（默认左 Antigravity 58% / 右 Gemini 42%，支持 50/50 切换与一键还原分屏前尺寸） |
| **上下文流转** | **双向流转 + 双粒度抓取**：网页端支持「整段对话 / 单条回复 / 划词」确认后转 Agent；左侧栏支持把草稿一键预填到 Gemini 输入框（默认只预填、手动回车发送） |
| **浏览器环境** | 本机 Google Chrome（实测位于 `C:\Program Files (x86)\Google\Chrome\Application\chrome.exe`），直接复用当前默认登录态 |
| **工程与技术栈** | Node.js（实测 `v24.19.0`）+ TypeScript，源码建于工作区 `h:\AI\antigravity\反重力优化\antigravity-gemini-chat\`，提供一键安装脚本部署至 `~/.gemini/config/plugins/antigravity-gemini-chat/` |

---

## 3. 关键模块详细设计

### 3.1 Antigravity 插件与 MCP App（左侧栏全屏中枢）

按照官方 `mcp-app-development` 与 `plugin` 规范封装，目录安装到 `~/.gemini/config/plugins/antigravity-gemini-chat/`：

- **`plugin.json`**（仅包含官方允许的顶层字段）：
  - `name`: `"antigravity-gemini-chat"`
  - `displayName`: `"Gemini Chat"`
  - `description`: `"连接网页版 gemini.google.com 与 Antigravity 的双向 Chat 中枢，支持独立窗一键切换、左右分屏与上下文一键转 Agent。"`
  - `logo`: `"assets/logo.svg"`
- **`mcp_config.json`**：
  - 使用 `${PLUGIN_ROOT}` 与 `${PLUGIN_DATA}` 启动 `node "${PLUGIN_ROOT}/dist/server.js" --data-dir="${PLUGIN_DATA}"`。
- **MCP 资源与工具定义**：
  - UI 资源：`ui://gemini-chat/app.html`，MIME `text/html;profile=mcp-app`，单文件打包（内联 JS/CSS，默认严格 CSP，不依赖外链）。
  - 入口工具 `open_gemini_chat`：声明 `meta`:
    - `ui.resourceUri`: `"ui://gemini-chat/app.html"`
    - `com.google.antigravity/ui.entrypoints`: `[{"type": "global", "title": "Gemini Chat"}]`
    - 无必填参数（满足宿主以 `{}` 启动入口的要求）。
  - 应用专用工具（`meta: {"ui": {"visibility": ["app"]}}`，对模型隐藏，避免污染 Agent 工具列表）：
    - `get_dashboard_state`：获取桥接端口、配对状态、Gemini 窗口运行状态、项目列表、转交历史、Prompt 模板与配置。
    - `window_action`：支持 `focus_or_launch`（唤起/置顶）、`snap_split`（58/42 或 50/50 左右分屏）、`restore_layout`（恢复分屏前窗口矩形）。
    - `send_to_gemini`：将文本写入待预填队列，并按选项自动置顶 Gemini PWA 窗口。
    - `dispatch_draft_to_agent`：从左侧栏直接将历史或待办草稿再次派发为 Agent 会话。
    - `save_settings`：管理项目显示别名、默认模型、分屏比例、模板增删与一键重置配对 Token。
- **左侧栏 UI 布局与视觉规范**：
  - 使用 `@modelcontextprotocol/ext-apps` 的 `App`、`applyDocumentTheme`、`applyHostStyleVariables` 实时响应宿主深浅色切换；配色参考同工作区 `antigravity-context-viewer/DESIGN.md` 的克制中性灰阶与单主强调色。
  - 页面分为 4 个高信噪比区域：
    1. 顶部 Codex 风格控制条：状态指示灯（Gemini 窗口 / 扩展连接 / Bridge 端口）+「打开 / 聚焦 Gemini」「左右分屏」「还原布局」。
    2. 快速发往 Gemini 卡片：多行草稿输入框 + 常用模板胶囊 +「预填到 Gemini 输入框」按钮。
    3. 网页 → Agent 转交记录流：按时间倒序展示转交任务（标题、来源链接、目标项目、模型、状态、一键复制 Prompt 或再次派发）。
    4. 设置与扩展一键配对抽屉：配对码（端口 + Bearer Token）、项目别名映射、默认模型选择与安装指引。

### 3.2 本地安全桥接服务（Loopback Bridge）

内嵌于 MCP Server 同一 Node.js 进程中，随插件启用自动启动、禁用自动退出：

- **端口策略**：默认尝试固定本地端口 `17632`，若被占用则递增探测 `17633..17642` 并持久化至 `${PLUGIN_DATA}/bridge.json`。
- **鉴权与防滥用**：
  - 仅监听 `127.0.0.1`，拒绝非回环访问。
  - 首次运行通过 `crypto.randomBytes(32).toString('hex')` 生成本地 Bearer Token。
  - 所有 `/api/*` 请求强制校验 `Authorization: Bearer <token>` 与 `Origin` 白名单（仅放行 `chrome-extension://*` 或无 `Origin` 的本机调用）。
- **核心端点**：
  - `GET /api/health`
  - `GET /api/projects`
  - `POST /api/handoff/to-agent`
  - `GET /api/inbox/stream`（SSE）与 `GET /api/inbox/pending`、`POST /api/inbox/:id/ack`
  - `POST /api/window/focus-antigravity`

### 3.3 官方 `ConversationService` 对接与 M0 兜底机制

根据官方 `conversations` 文档：
- `POST http://$ANTIGRAVITY_LS_ADDRESS/product.v1.ConversationService/CreateConversation`
- `POST http://$ANTIGRAVITY_LS_ADDRESS/product.v1.ConversationService/ListConversations`
- 必需 Header：`Content-Type: application/json`、`Connect-Protocol-Version: 1`、`x-antigravity-csrf-token: $ANTIGRAVITY_CSRF_TOKEN`

**M0 必须优先实机验证的关键假设**：核验 Antigravity 托管的 MCP Server 子进程是否自动继承 `ANTIGRAVITY_LS_ADDRESS` 与 `ANTIGRAVITY_CSRF_TOKEN`：
- **主路径（已继承）**：Bridge 直接调用 `CreateConversation` / `ListConversations`，实现一键直发。
- **合规兜底（未继承）**：绝不探测未公开接口；Bridge 将任务存入 `${PLUGIN_DATA}` 待派发队列并同步复制到剪贴板，随插件附带只读工具 `get_pending_gemini_handoffs` 与 `/gemini-handoff` 技能在对话中一键拉取执行。

### 3.4 Windows 窗口编排引擎（零第三方依赖）

封装在 `src/window-manager.ts`，通过 PowerShell + Win32 P/Invoke（标准 `user32.dll` API）：
1. Chrome 路径探测：用户配置覆盖 → 注册表 `App Paths\chrome.exe` → `Program Files (x86)` → `Program Files` → `%LOCALAPPDATA%`。
2. 启动独立伴生窗：`chrome.exe --app=https://gemini.google.com --new-window`（复用默认登录态）。
3. 精准匹配防重开：按进程 `chrome` + 标题/扩展上报窗口标题命中现有 Gemini 窗，`ShowWindow(SW_RESTORE)` + `SetForegroundWindow` 置顶；未命中再启动。
4. 一键左右分屏与还原：基于当前 Antigravity 所在显示器 `MonitorInfo.rcWork` 排除任务栏，支持 `58/42`（默认）与 `50/50`，分屏前缓存双方 `RECT` 支持一键还原。

### 3.5 Chrome Manifest V3 伴生扩展

源码位于 `extension/`，严格遵循 MV3 最佳实践：
- 最小权限：`permissions: ["storage", "contextMenus", "tabs"]`，`host_permissions: ["https://gemini.google.com/*", "http://127.0.0.1/*"]`。
- 真实生成 `icons/icon-16.png`、`48.png`、`128.png`；异步全用 `async/await`；Service Worker 无内存状态（全存 `chrome.storage.local`）；`127.0.0.1` 通信由 Service Worker 代理避免页面 CSP 拦截。
- 页内 Shadow DOM 非侵入 UI：顶栏「整段转 Agent」胶囊 + 每条回复「此条转 Agent」按钮 + 划词右键菜单（带 Toast 反馈）+ 确认派发抽屉（预览 Markdown、选项目与模型、可选派发后切回 Antigravity）。
- `selectors.ts` 多级回退策略与 Markdown 清洗；双向预填只写入输入框并派发 `InputEvent`，默认不自动点击发送。

---

## 4. 目录结构规划

```text
antigravity-gemini-chat/
├── package.json
├── tsconfig.json
├── plugin/
│   ├── plugin.json
│   ├── mcp_config.json
│   ├── assets/logo.svg
│   └── skills/gemini-handoff/SKILL.md
├── src/
│   ├── server.ts
│   ├── mcp-tools.ts
│   ├── bridge-http.ts
│   ├── antigravity-api.ts
│   ├── window-manager.ts
│   ├── store.ts
│   └── types.ts
├── ui/
│   ├── index.html
│   ├── app.ts
│   └── styles.css
├── extension/
│   ├── manifest.json
│   ├── icons/
│   └── src/
│       ├── service-worker.ts
│       ├── content.ts
│       ├── selectors.ts
│       └── popup.html / popup.ts
├── scripts/
│   ├── build.mjs
│   ├── install-plugin.mjs
│   └── uninstall-plugin.mjs
├── test/
│   ├── bridge-auth.test.ts
│   ├── selectors.test.ts
│   └── window-layout.test.ts
├── install.bat
├── uninstall.bat
└── README.md
```

---

## 5. 分阶段落地里程碑与验收标准

- **Milestone 0（实机冒烟验证）**：探针 MCP App 验证左侧栏 `global` 入口、检测 MCP Server 子进程是否继承 `ANTIGRAVITY_LS_ADDRESS` / `ANTIGRAVITY_CSRF_TOKEN`、验证 `chrome.exe --app=https://gemini.google.com` 窗口定位与分屏。
- **Milestone 1（插件骨架 + 左侧栏中枢 + 窗口编排 MVP）**：完成 MCP Server、Bridge、窗口编排、单文件 MCP App UI、`install.bat` / `uninstall.bat`。
- **Milestone 2（Chrome MV3 扩展 + 网页 → Agent 回流）**：完成配对、双粒度抓取、Shadow DOM 确认抽屉、对接 `ConversationService` 与历史记录流。
- **Milestone 3（双向预填 + 模板与体验打磨）**：完成左侧栏→Gemini 输入框安全预填、模板库、项目别名与双主题打磨。
- **Milestone 4（自动化测试与交付文档）**：`node --test` 全绿 + 中文使用与配对文档 + 端到端实机验证。
