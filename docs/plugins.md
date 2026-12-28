# 插件体系（四维正交）

`wx-twin` 将所有可变能力拆成四个正交插件维度，各自独立注册表，内核（`daemon.py`）只面向基类契约调用：

| 维度 | 目录 | 管什么 | 配置项 | 现有插件 |
|---|---|---|---|---|
| 传输协议 | `wxtwin/plugins/transport/` | 通道收发、原始数据翻译、断连恢复 | `WXTWIN_TRANSPORT` | `auto`, `agent_wechat`, `wecom_gateway`, `wecom_aibot`, `wecom_cli`, `mock` |
| 交互协议 | `wxtwin/plugins/comms/` | 触发路由、L0 预过滤、强门禁、命令、回复包装 | `WXTWIN_COMMS` | `default`, `group_autoreply` |
| 记忆策略 | `wxtwin/plugins/memory/` | 上下文构建、引用展开、会话备忘 | `WXTWIN_MEMORY` | `default`, `chat_notes` |
| 执行器 | `wxtwin/plugins/agent/` | 模型调用、降级链、文件产出、可中断执行 | `WXTWIN_AGENT` | `agy`, `agy_fast`, `hybrid`（可选遗留 `codex`） |

## 预设与切换

```bash
python3 -m wxtwin preset list
python3 -m wxtwin preset use recommended                 # 默认最佳实践
python3 -m wxtwin plugin list
python3 -m wxtwin plugin use --memory chat_notes         # 单独切换某一维插件
python3 -m wxtwin doctor                                 # 只读体检(不发消息)
python3 -m wxtwin autoreply list                         # group_autoreply 注册的专属子命令
python3 -m wxtwin autoreply mute <chat_id>               # CLI 静默指定群
```

## 扩展一个新插件

1. 在对应插件目录新建模块并继承对应基类（`Transport` / `CommsProtocol` / `MemoryStrategy` / `Agent`）。
2. 在同目录 `__init__.py` 的 `REGISTRY` 注册 `'name': 'module:Class'`。
3. 插件自有配置声明在类属性 `config = {'my_opt': default}`，自动映射 `WXTWIN_MY_OPT`。
4. 需要持久化数据时使用内核通用 `ctx.state.plugin_get/set/delete/list('kind:name', key)`，不要改动内核表结构。
5. 需要专属 CLI 子命令时实现类方法 `register_cli(sub)`。
