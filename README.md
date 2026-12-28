# wx-twin

微信里的插件化 AI 数字人：在任意会话发 `/ai 你要做的事`，由 AI 处理后以本人身份把结果（文字、PPT 等文件）发回原会话，并支持指定群的受控自动接话。

采用 **微内核 + 四维正交插件（Transport / Comms / Memory / Agent）+ 最佳实践预设** 分层架构（插件结构及防自回、群旁听安全门禁等核心模式对齐 `lark-twin`），详见 [docs/architecture.md](docs/architecture.md) 与 [docs/plugins.md](docs/plugins.md)。

> [!WARNING]
> **账号封禁风险提示（必读）**：默认的个人微信传输插件 `agent_wechat` 基于第三方非官方协议客户端 **[thisnick/agent-wechat](https://github.com/thisnick/agent-wechat)**（`wx` CLI），**存在较高的封号风险**。**切勿在主力个人微信号上直接使用**；如需测试个人微信通道，请仅使用可丢弃的小号/测试号，或改用企业微信官方通道（`wecom_aibot` / `wecom_cli`）。

## 致谢与底层依赖

- 个人微信传输通道基于 **[thisnick/agent-wechat](https://github.com/thisnick/agent-wechat)**（`wx` CLI / daemon），`wx-twin` 通过 `wx events watch --json` 监听实时事件并按 `chats`/`messages` 命令收发消息。
- 微内核分层与四维插件架构、三层防自回与群旁听安全门禁等核心设计模式对齐 `lark-twin`。

## 默认最佳实践（`recommended` 预设）

- **传输协议（`agent_wechat`）**：封装本机 **[thisnick/agent-wechat](https://github.com/thisnick/agent-wechat)**（`wx` CLI），自动翻译标准领域模型、群聊引用回复失败自动降级、掉线冷却自动重连；默认通过 `wx events watch --json` 实时唤醒（游标续传、突发去抖、有界退避重连、优雅退出），健康时自动切换为低频兜底轮询（`fallback_poll_seconds=60`），断线或不可用时平滑降级回 `poll_seconds=8`。
- **交互协议（`group_autoreply`）**：任意会话本人 `/ai` + 指定群（`WXTWIN_AUTOREPLY_CHATS`）受控自动接话；内置 L0 零模型预过滤、强门禁（仅 `@本人`/引用本人真实消息/点名本人）、执行前实时上下文检查（本人已回或有新消息自动跳过）。
- **记忆策略（`default` / 可选 `chat_notes`）**：近期滑窗 + 引用展开 + AI 代发标注；切到 `chat_notes` 后支持 `/ai /remember`、`/ai /notes`、`/ai /forget`。
- **执行器（`hybrid`）**：本人 `/ai` 全部走 `agy`（纯 Gemini 模型降级链 + 兜底默认模型），群自动接话/只读判定走 `agy_fast`（默认最便宜快速的 `gemini-helium-low`，降级 `gemini-4-hydrogen-low`）；仅长耗时/文件产出任务发“收到，在做了”回执。

## 一键启动（傻瓜式）

```bash
python3 -m wxtwin                    # 一键启动：选微信 -> 扫码 -> 自动套用最佳实践并运行
python3 -m wxtwin start -r           # 重新选择微信类型或重新扫码
python3 -m wxtwin stop               # 一键停止后台常驻服务
```

所有安全边界与模型配置（防自回、5 分钟时效、群强门禁、AGY 纯 Gemini 降级链、SQLite WAL）已默认填好，扫码后凭证自动保存，下次直接回车即启动；需要微调时再改 `.env` 即可。

## 多微信协议支持（个人微信 + 企业微信 + 自动识别）

通过 `WXTWIN_TRANSPORT`（或 `--transport` / `--preset`）自由切换或自动识别：

| 传输插件 | 适用平台与身份 | 协议机制 | 启用方式 |
|---|---|---|---|
| `agent_wechat` | **个人微信（本人身份）**（含企微互通 `@openim`） | 本机 **[thisnick/agent-wechat](https://github.com/thisnick/agent-wechat)** (`wx` CLI + `wx events watch` 实时唤醒) | 默认（`recommended` 预设，非官方协议、高封号风险） |
| `wecom_gateway` | **企业微信（本人身份，多端并存）** | 协议网关（`wecom-protocol-gateway` 规范：HTTP API + HMAC-SHA256 Webhook 回调，手机/电脑企微正常用、后台独立监听） | 配 `WXTWIN_WECOM_GW_URL` / `DEVICE_ID` / `OWNER_UIN`，`wxtwin preset use wecom_personal` |
| `wecom_aibot` | **企业微信（官方智能机器人）** | 官方 WebSocket 长连接 `wss://openws.work.weixin.qq.com`（零公网 IP、支持流式气泡） | 配 `WXTWIN_WECOM_BOT_ID`、`WXTWIN_WECOM_SECRET`，`wxtwin preset use wecom` |
| `wecom_cli` | **企业微信（官方 CLI）** | 官方开源 `@wecom/cli`（`wecom-cli`） | 安装 `@wecom/cli` 并 `wecom-cli auth init`，`wxtwin plugin use --transport wecom_cli` |
| `auto` | **自动识别** | 按 `WXTWIN_AUTO_PREFER`（默认 `wecom_gateway,wecom_aibot,wecom_cli,agent_wechat`）只读探测自动选择 | `wxtwin preset use auto` 或 `--transport auto` |
| `mock` | **离线模拟** | 内存模拟通道（含回推模拟），零风险回归测试 | `--transport mock` / `simulation` 预设 |

> 企微智能机器人后台开通：企业微信管理后台 → 工作台 → 智能机器人 → 创建 → API 模式 → 选择「使用长连接」获取 `BotID` 与 `Secret`。可选配置 `WXTWIN_WECOM_OWNER_ID` / `WXTWIN_ALLOWED_USERS` 限定可交互成员。

## 常用命令

```bash
python3 -m wxtwin doctor                                 # 只读健康体检(不发任何消息)
python3 -m wxtwin preset list                            # 查看最佳实践预设
python3 -m wxtwin plugin list                            # 查看四维插件
python3 -m wxtwin run --dry-run                          # 前台试跑, 只打日志不发送
python3 -m wxtwin status                                 # 最近任务
python3 -m wxtwin autoreply list                         # 查看/管理群静默状态
python3 -m unittest discover -s tests -v                 # 全量离线模拟与单元测试
```

微信内可用本人控制命令：`/ai /stop`（中断当前任务并清队列）、`/ai /status`、`/ai /mute`、`/ai /unmute`（及 `chat_notes` 下的 `/ai /remember`、`/ai /notes`、`/ai /forget`）。

## 内核安全红线（不可被插件绕过）

1. **三层防自回**：内核 `sent_messages` 账本（`msg_id` + `server_id` + 正文时间窗指纹）+ 发送前禁止 `/ai` 前缀守卫 + `-AI代发` 署名兜底；且引用 AI 代发消息不触发群自动接话。
2. **不补发历史旧消息**：启动水位 `start` + `inbox_max_age=300s` + 重启恢复自动放弃过期与 `autoreply` 任务。
3. **SQLite WAL 并发安全**：WAL + `busy_timeout=30s` + 写锁退避重试。
