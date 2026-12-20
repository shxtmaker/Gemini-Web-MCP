---
name: gemini-web
description: >-
  通过本地 MCP 服务调用专用副账号网页端 Gemini（gemini.google.com），并提供可视化配置面板（open_settings）。
  当用户明确点名调用 gemini-web / 网页端 Gemini / Deep Research、需要配置或诊断本插件，
  或处于白名单三类自主场景（联网调研、长文总结、第二意见）时使用；严禁外发工作区源码、密钥或凭据。
---

# gemini-web 使用规范

本插件通过本地 stdio MCP 服务（`gemini-web`）以**专用副账号**访问网页端 Gemini（`gemini.google.com`），面向**非敏感公开信息**的调研、总结与独立参考，并提供插件内可视化配置面板（MCP App）用于安全导入 Cookie、诊断状态、控制浏览器扩展桥接与调整运行参数；日常编码与本地隐私任务仍由主模型直接完成。

## 1. 调用时机（严格边界）

仅在以下三类情况下调用本插件工具：

1. **用户明确点名**：用户直接要求使用 `gemini-web`、网页端 Gemini 或 Deep Research（如“用 gemini-web 查一下……”“发起一个 Deep Research”）。
2. **插件配置与状态诊断**：用户希望打开配置面板、导入/刷新/清除副账号 Cookie、开启或配对浏览器扩展同步通道、调整限流/代理/超时参数或查看运行诊断时，可调用 `open_settings`（或只读 `status`）。
3. **白名单三类自主场景**（仅限非敏感公开议题）：
   - **联网调研**：需要获取最新公开资料、对比生态方案或做深度技术调研；
   - **长文总结**：对用户明确给出的公开文档、论文或长文本进行要点提炼；
   - **第二意见**：就通用架构设计、技术选型或公开方案获取独立的第二视角参考。

除上述场景外，不得主动外呼本插件；单次任务中应控制调用频次，避免触发副账号风控。

## 2. 严格数据外发禁令（安全红线）

- **严禁外发源码与机密**：绝对禁止把工作区源代码、内部业务数据、未脱敏日志、`.env`、私钥（`*.pem`、`*.key`、`id_*`、`*.p12`/`*.pfx`/`*.jks`）、`credentials*`、API Token、Cookie 凭据或 `SNlM0e` 拼入 `prompt`、`message` 或 `topic`。
- **严禁让用户在聊天框粘贴 Cookie 或配对 Token**：引导用户使用 `open_settings` 面板内的「从本机剪贴板安全导入」「本地文件路径直读」「配套浏览器扩展同步」或本地终端脚本 `scripts/import_cookies.py`，切勿索要或要求粘贴原始 Cookie 明文。
- **附件白名单原则**：`ask` 的 `files` 参数**仅允许传入用户明确点名的本地常规文件路径**，绝不自行扫描或附带工作区其它文件。
- **严禁绕过拦截**：服务端内置 `ContentGuard` 会在限流前自动扫描全部文本与附件；若返回 `BLOCKED_BY_GUARD`，必须立刻中止外发，切勿拆分、编码或改写密钥以试图绕过检查。

## 3. 工具使用指引

| 工具 | 适用场景与关键参数 | 注意事项 |
| :--- | :--- | :--- |
| `ask` | 单轮无痕问答：`prompt`、`model`（可选）、`files`（可选） | 底层启用 `temporary=True` 且用完即删，不污染网页历史；`model` 支持 `"flash"` / `"pro"` / `"thinking"` / `"auto"` 或精确模型名/ID，省略用默认模型，**绝不自动降级**。 |
| `chat` | 多轮持久化对话：`message`、`session_id`（可选）、`model`（可选）、`reset`（默认 `false`） | 首轮省略 `session_id` 会返回新 `session_id`，后续务必传入同一 `session_id` 续接（支持 MCP 重启后恢复）；需清空旧上下文重开时设 `reset=true`。超过 7 天未活跃会话由后台 `SessionJanitor` 自动清理。 |
| `deep_research_start` | 发起两段式异步深度调研：`topic`、`model`（可选） | 返回 `task_id`（`dr_...`）、`plan_title` 与 `step_count` 后立即告知用户任务已在后台运行，**切勿阻塞死等**。 |
| `deep_research_result` | 查询深度调研进度并取回报告：`task_id` | 轮询不消耗每日 Deep Research 额度。完成后返回 `summary`（精简摘要）与 `report_path`（本地完整 Markdown 路径）：**优先只读 `summary` 汇报给用户**，仅在用户需要深入细节或核对引用时再按需读取 `report_path`，避免把数万字全文一次性塞入主模型上下文。 |
| `status` | 只读检查运行态（无参数） | 返回副账号 Cookie 有效性、可用模型、上游额度、进行中/已完成任务数、今日本地限流用量、`janitor` 清理状态与 `last_error`；**不消耗每日配额与 8 秒冷却间隔**。 |
| `open_settings` | 打开可视化配置面板：`section`（可选，`"diagnostics"` / `"cookies"` / `"bridge"` / `"settings"`） | 用于可视化诊断状态、安全导入/清除 Cookie、开启并配对 Chromium/Firefox 扩展本地同步通道或编辑运行参数；零网络、零配额消耗，返回全脱敏快照且所有敏感操作仅由面板私有工具执行，明文绝不进入主模型上下文。 |

## 4. 故障接手与错误处理规则

凡任意工具返回 `ok: false` 与结构化 `error_code`，**立即由主模型自己接手完成任务**（不要盲目重试循环），并向用户简洁说明原因：

- **`AUTH_EXPIRED`**：副账号 Cookie 缺失、被截断或已过期。先由主模型接手当前任务，并引导用户通过 `open_settings` 打开可视化配置面板（推荐「从本机剪贴板安全导入」或配套浏览器扩展同步），或在本地终端执行 `uv run --frozen python scripts/import_cookies.py` 重新导入专用副账号 Cookie（**严禁让用户把原始 Cookie 明文直接粘贴到聊天框**）。
- **`RATE_LIMITED`**：上游触发 HTTP 429 或临时风控。停止继续调用，由主模型接手并建议稍后再试（可在配置面板调大最小请求间隔）。
- **`QUOTA_EXHAUSTED`**：指定模型已达上游额度上限（插件严禁自动降级）。由主模型接手或询问用户是否显式改用其它可用模型。
- **`LOCAL_LIMIT`**：已达到今日本地安全软上限（默认 `ask`/`chat` 150 次/日、`deep_research` 5 次/日）。停止调用以保护副账号，由主模型接手。
- **`BLOCKED_BY_GUARD`**：请求文本或附件命中本地敏感信息 / 禁止文件名规则。立即停止外发，改由主模型在本地安全处理。
- **`UPSTREAM_CHANGED`**：网页端接口/协议变更或参数不合法。向用户说明现象并由主模型接手。
- **`TIMEOUT`**：请求上游网络超时或连接失败。由主模型接手完成当前任务，必要时提示稍后重试或在配置面板检查代理与超时参数。
