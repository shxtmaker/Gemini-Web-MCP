# 更新日志 (Changelog)

## V0.1.1 (2026-12-08)

修复 Antigravity 左侧栏 MCP App 界面所有按钮无响应的核心构建缺陷，并加固窗口编排、编码与扩展交互可靠性。

### 问题修复
- **修复构建产物 `dist/app.html` 内联脚本语法损坏（导致全部按钮失效）**：`scripts/build.mjs` 使用字符串形式 `String.prototype.replace` 注入打包后的 JS 时，将 `@modelcontextprotocol/ext-apps`（内含 Zod 正则模板中的 `` $` ``）误展开为整段前置 HTML，导致 `<script>` 解析报 `SyntaxError`、全部事件监听未能绑定。现已改为函数替换，并在构建阶段自动执行 `vm.Script` 语法校验与占位符完整性断言。
- **加固 MCP App 左侧栏按钮交互与状态同步**：
  - 增加 `ensureConnected()` 序列化连接保护，防止握手完成前点击按钮竞态；为 6 秒后台轮询增加并发锁（`pollInFlight`）防止请求堆积；操作进行中点击给出明确提示而非静默丢弃。
  - 修复后台轮询每隔 6 秒无条件重建 DOM 导致下拉框被收起、未保存设置被覆盖、已展开转交记录被折叠的问题。
  - 为「还原布局」提供 `aria-disabled` 聚焦与点击引导提示；修复「刷新」失败时错误提示被覆盖、未加载状态点击「添加别名/模板」无反馈的问题；点击「配对与设置」展开时自动滚动到可视区。
- **修复 Windows 中文窗口标题与剪贴板乱码及高频编译卡顿**：
  - `WindowManager` 升级为常驻轻量 UTF-8 PowerShell Win32 Worker，避免每 6 秒及启动轮询反复拉起 `powershell.exe` 重新编译 C#，显著降低按钮响应延迟并避免超时。
  - 修复 `copyTextToWindowsClipboard` 在中文 Windows 下读取标准输入未指定 UTF-8 导致的剪贴板中文乱码。
  - 精简 `get_pending_gemini_handoffs` 参数 Schema（并在处理函数内做范围裁剪），提升宿主参数 Schema 兼容性。
- **加固 Chrome MV3 扩展按钮反馈与边界处理**：
  - 为网页胶囊「回 AGY」按钮补充错误 Toast 反馈；为确认抽屉补充 `role="dialog"`、`Escape` 关闭与焦点恢复；修复扩展热重载后重复挂载 Shadow DOM 报错及后开启注入开关未绑定 `MutationObserver` 的问题；为扩展弹窗 `sendMessage` 补充异常捕获。
- **新增端到端自动化验证**：新增 `test/mcp-app-e2e.test.ts`，覆盖 `dist/app.html` 语法完整性、MCP 全工具链读写与常驻 Win32 Worker 测试（19/19 全部通过）。

## V0.1.0 (2026-12-08)

首个完整可安装版本，面向 **Windows + Google Chrome + Antigravity 2.0 桌面端**，提供零改盘、合规复用同账号网页版 `gemini.google.com` 额度的双向 Chat 中枢。

### 新增特性
- **Antigravity 官方 MCP App 左侧栏全屏中枢（`global` 入口）**：
  - 实时响应宿主深浅双主题（76 项宿主 CSS 变量 + 中性蓝青语义 Token）。
  - 顶部 Codex 风格控制条：Gemini 窗 / Chrome 扩展 / Loopback Bridge / 对接模式状态灯、Chrome 多账号 Profile 快速选择器、「按此账号新开」「打开 / 聚焦 Gemini」「左右分屏（58/42 与 50/50 切换）」「还原布局」。
  - 快速发往 Gemini 卡片：Prompt 模板胶囊 + `Ctrl + Enter` 快捷键 + 默认仅预填不误发策略。
  - 网页 → Agent 转交记录流：展示标题、粒度、项目、模型、状态、原对话链接、Markdown 预览、复制 Prompt 与再次派发。
  - 一键配对与设置抽屉：配对码复制与 Token 重置、Chrome Profile 与自定义 Gemini URL（支持 `/u/1/app`）、项目别名映射、模板库增删。
- **Windows Win32 窗口编排引擎**：
  - 自动探测本机 Chrome 与多 Profile 配置列表（仅读目录名与显示标签，不碰 Cookie/凭据）。
  - 启用 `SetProcessDpiAwarenessContext(-4)`（Per-Monitor DPI Aware v2）配合 `DwmGetWindowAttribute` 精确补偿高分屏 DWM 隐形边框，分屏前布局持久化支持无损还原。
- **Loopback 安全桥接与合规会话对接**：
  - 仅监听 `127.0.0.1:17632..17642`，强制 256-bit Bearer Token（时间安全比对）与 `chrome-extension://*` Origin 白名单。
  - 兼容 `ConversationService` 直调主路径，并在 MCP 子进程未继承 LS 凭据时自动启用合规兜底路径（队列持久化 + 剪贴板同步 + `get_pending_gemini_handoffs` / `mark_gemini_handoff_done` + `/gemini-handoff` 技能）。
- **Chrome Manifest V3 伴生扩展**：
  - Shadow DOM 隔离的顶栏「整段转 Agent」胶囊、每条回复「此条转 Agent」按钮、划词右键「发送到 Antigravity Agent」与确认派发抽屉。
  - 多级回退 DOM 选择器与代码块语言保留清洗；支持接收 Antigravity 左侧栏草稿并安全预填至 Gemini 输入框（绝不自动发送）。
- **工程化与质量保障**：
  - 提供 `install.bat` / `uninstall.bat`、纯 Node 构建与真实 PNG 图标生成、`scripts/pack-release.mjs` 完整离线发布包打包脚本，以及 14 项 `node:test` 自动化单元测试全绿通过。
