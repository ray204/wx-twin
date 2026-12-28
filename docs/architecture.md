# wx-twin 插件化架构设计

核心原则：**微内核 + 四维正交插件 + 强类型领域模型 + 场景最佳实践预设**。

## 分层边界：协议 vs 核心基础 vs 上层应用

```
Layer 4: 上层应用与装配 (cli.py, presets.py, .env)
  - 场景预设(recommended / recommended_notes / safe_ai / fast_qa)
  - CLI 管理(run / replay / status / doctor / plugin / preset)

Layer 3: 四维正交插件层 (wxtwin/plugins/)
  1. transport (底层传输协议适配)  agent_wechat / mock (/ 未来可扩展 wecom 等)
  2. comms     (上层交互协议)      default / group_autoreply
  3. memory    (上下文与记忆策略)  default(滑窗) / chat_notes(会话备忘)
  4. agent     (AI 执行引擎)       agy(Gemini降级链) / agy_fast(gemini-helium-low) / hybrid

Layer 2: 微内核运行时 (wxtwin/models.py, state.py, daemon.py, config.py)
  - 强类型领域模型(Chat / Message / Quote / Mentions / Task / Result / SendResult)
  - 不可绕过的内核安全红线:
    * 防自回账本(sent_messages: msg_id + server_id + 正文指纹三合一)
    * 去重与防重放(state.start 水位 + inbox_max_age 时效 + tasks 幂等 + 安全 recover)
    * 并发隔离与即时取消(同会话串行锁 + 跨会话并发池 + epoch/cancel_event)
    * 统一出站守卫(sanitize_outgoing + record_sent)
  - SQLite WAL + 写锁退避重试 + 通用 plugin_kv(内核零感知具体插件业务状态)
```

### 1. 哪些属于「协议」？
分为两类，彻底解耦：
- **底层传输协议（`plugins/transport/`）**：只负责和微信/企业微信/其他 IM 通道对话，把原始协议 JSON 翻译为标准 `Chat`/`Message`/`Quote`/`Mentions`，处理消息发送、引用降级、掉线重连。**严禁出现 `/ai`、`-AI代发`、`autoreply` 等业务概念。**
- **上层交互协议（`plugins/comms/`）**：负责“人机怎么互动”——触发规则、L0 零模型旁听预过滤、强门禁、频率限流、执行前过期检查、控制命令、署名与引用选项、发送前禁发 `/ai` 守卫。

### 2. 哪些属于「核心基础（Kernel）」？
- `models.py`：跨层强类型契约，切断插件对原始协议 JSON 的依赖。
- `state.py`：SQLite WAL 持久化、防自回账本 `sent_messages`、通用插件命名空间 `plugin_kv`。
- `daemon.py`：纯粹的事件编排内核，只调用四维插件基类钩子，零反向依赖具体插件。
- `plugins/__init__.py` & `config.py`：插件发现、配置合并（`CLI > ENV > .env > Preset > Plugin > Kernel`）、CLI 扩展注册。

### 3. 哪些属于「上层应用」？
- 具体插件实现（`group_autoreply` 群旁听规则、`chat_notes` 会话备忘、`hybrid` 路由与轻重 Ack 降噪、`agy` 纯 Gemini 降级链）。
- 场景最佳实践预设（`presets.py`），默认开箱即用 `recommended`。
