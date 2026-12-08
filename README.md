# Antigravity × 网页版 Gemini Chat 联动插件

面向 **Windows + Google Chrome + Antigravity 2.0 桌面端** 的零改盘双向 Chat 中枢。  
日常问答、头脑风暴与方案讨论直接走同账号网页版 `gemini.google.com` 独立额度，讨论定稿后一键回流至 Antigravity Agent 执行。

---

## 核心特性与合规边界

- **100% 消耗网页版 Gemini 额度**：通过本机 Google Chrome `--app=https://gemini.google.com/app` 独立无地址栏伴生窗真实承载官方网页，复用 Chrome 登录态。
- **零改盘、零封号风险**：
  - 不修改 Antigravity `app.asar`；
  - 不提取、不模拟任何 Google 登录 Cookie（如 `__Secure-1PSID`）；
  - 不探测任何未公开本地服务；
  - 全程仅基于 Antigravity 官方 MCP App (`com.google.antigravity/ui` `global` 入口)、官方 `ConversationService` 规范与标准 Chrome Manifest V3 扩展。
- **多账号 Chrome Profile 选择**：支持读取本机 Chrome Profile 列表标签，快速切换与当前 Antigravity 登录账号一致的 Chrome Profile（亦可指定 `/u/1/app` 地址），避免多账号串号。
- **一键唤起聚焦与左右分屏**：支持 `58/42`（默认）与 `50/50` 左右分屏，自动感知 200% DPI 缩放与 DWM 隐形边框，并支持一键无损还原分屏前窗口尺寸。
- **双向安全流转**：
  - **网页 → Agent**：支持「整段对话」「单条回复」「划词右键」三种粒度提取为带代码语言标注的干净 Markdown，确认后回流 Antigravity；
  - **左侧栏 → 网页**：支持模板草稿一键预填至 Gemini 输入框（默认**仅预填、绝不自动点击发送**）。

---

## 一、快速安装（约 2 分钟）

### 1. 构建并安装 Antigravity 插件

双击工作区目录下的 [install.bat](file:///h:/AI/antigravity/反重力优化/antigravity-gemini-chat/install.bat)，或在终端执行：

```powershell
cd "h:\AI\antigravity\反重力优化\antigravity-gemini-chat"
npm install
npm run build
npm run install-plugin
```

安装脚本会将插件部署到 `%USERPROFILE%\.gemini\config\plugins\antigravity-gemini-chat\`，Antigravity 会自动发现并在左侧栏显示 **「Gemini Chat」**。

### 2. 加载 Chrome Manifest V3 伴生扩展

1. 在 Google Chrome 地址栏打开 `chrome://extensions`。
2. 开启右上角 **「开发者模式」**。
3. 点击左上角 **「加载已解压的扩展程序」**，选择本目录下的 **`extension\dist`** 文件夹。
4. 建议将 **Antigravity Gemini Chat Bridge** 固定到 Chrome 工具栏。

### 3. 一键配对

1. 在 Antigravity 左侧栏打开 **「Gemini Chat」**，点击右上角 **「配对与设置」**。
2. 点击 **「复制配对码」**（格式为 `agy-gc:v1:...`，仅指向本机 `127.0.0.1` + 256-bit 随机 Bearer Token）。
3. 点击 Chrome 扩展图标，粘贴配对码并点击 **「保存并测试连接」**，看到绿色 **「已连接」** 即完成。

---

## 二、日常使用指南

### 1. 选择与 Antigravity 同账号的 Chrome Profile（重要）

如果您的 Chrome 登录了多个 Google 账号（多个 Profile）：

1. 在 Antigravity 左侧栏 **「Gemini Chat」** 顶部下拉框选择与当前 Antigravity 账号一致的 Chrome Profile。
2. 点击 **「按此账号新开」** 或 **「打开 / 聚焦 Gemini」** 即可拉起对应账号的独立伴生窗。
3. 若同一 Chrome Profile 下登录了多个 Google 账号，可在「配对与设置 → Gemini 启动地址」填写 `https://gemini.google.com/u/1/app`（数字为 Google 账号序号）。

### 2. 一键分屏与布局还原

- 点击 **「左右分屏」**：自动在 Antigravity 当前所在显示器工作区按左 Antigravity / 右 Gemini 贴靠；若 Gemini 窗尚未打开会自动拉起后再分屏。
- 点击比例按钮 **`58/42`** 可切换为 **`50/50`**。
- 点击 **「还原布局」**：无损恢复分屏前双方窗口的位置、尺寸及最大化状态。

### 3. 网页 Gemini → Antigravity Agent 回流

在 `gemini.google.com` 页面中：

- **整段对话**：点击页面右上角悬浮胶囊 **「整段转 Agent」**；
- **单条回复**：点击任意一条 Gemini 回复底部的 **「此条转 Agent」**；
- **划词摘录**：选中任意文本 → 右键 **「发送到 Antigravity Agent」**。

在弹出的 Shadow DOM 确认抽屉中可编辑标题、裁剪 Markdown、选择目标项目与模型，点击 **「确认转交 Agent」** 后：

- **合规队列模式**（Antigravity 当前版本 MCP Server 子进程不继承 LS 凭据时自动启用）：任务自动存入 Antigravity 左侧栏转交记录并同步到系统剪贴板。您只需在任意 Antigravity 对话中输入 **`/gemini-handoff`** 即可拉取执行，或直接 `Ctrl+V` 粘贴。
- **会话直发模式**（宿主向 MCP Server 透传 `ANTIGRAVITY_LS_ADDRESS` 与 `ANTIGRAVITY_CSRF_TOKEN` 时自动启用）：直接调用官方 `ConversationService/CreateConversation` 创建新会话。

### 4. Antigravity 左侧栏 → Gemini 网页安全预填

在左侧栏「快速发往网页版 Gemini」卡片中选择常用模板或输入草稿，点击 **「预填到 Gemini 输入框」**（或按 `Ctrl + Enter`）：

- 插件会自动置顶 Gemini 伴生窗，并将文本安全写入输入框；
- **不会自动点击发送**，避免误发敏感代码，请审阅后手动按回车发送。

---

## 三、开发与测试

```powershell
npm run typecheck   # TypeScript 严格类型检查
npm run build       # 构建 dist/server.cjs、dist/app.html 与 extension/dist
npm test            # 运行 node:test 自动化单元测试
```

---

## 四、常见问题排查

| 现象 | 排查方式 |
| :--- | :--- |
| 左侧栏未出现「Gemini Chat」 | 打开 Antigravity Customizations 检查 `antigravity-gemini-chat` 是否已启用，或重跑 `install.bat`。 |
| Chrome 扩展提示「未连接」 | 确认 Antigravity 已打开且插件运行中；若曾重置 Token，请重新复制配对码粘贴到扩展弹窗。 |
| 打开的 Gemini 账号与 Antigravity 不同 | 在左侧栏顶部下拉框切换 Chrome Profile，然后点击「按此账号新开」。 |
| 网页改版导致无法自动抓取整段对话 | 直接用鼠标选中目标文字 → 右键 **「发送到 Antigravity Agent」** 即可兜底发送。 |

---

## 五、卸载

双击 [uninstall.bat](file:///h:/AI/antigravity/反重力优化/antigravity-gemini-chat/uninstall.bat) 或运行 `npm run uninstall-plugin`，即可卸载 Antigravity 插件（不会删除源码目录）；Chrome 扩展请在 `chrome://extensions` 中移除。
