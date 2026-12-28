"""四维正交插件注册表(对齐并扩展 lark-twin 的 larkx/plugins):

- transport (WXTWIN_TRANSPORT): 底层传输/协议适配层 (agent_wechat / mock)
- comms     (WXTWIN_COMMS):     上层交互协议层 (default / group_autoreply)
- memory    (WXTWIN_MEMORY):    上下文与记忆策略层 (default / chat_notes)
- agent     (WXTWIN_AGENT):     AI 执行引擎层 (agy / agy_fast / hybrid / 可选遗留 codex)

内核(daemon/state/cli)只面向四个基类契约编程, 不依赖任何具体插件实现。
每个插件可声明:
- config: 插件自有配置项与默认值(自动映射 WXTWIN_<KEY>)
- configure(cfg): 加载配置最后一步的联动校验
- register_cli(sub): 向 CLI 注册插件专属子命令
- status(state) -> dict: 输出运行时自检信息
"""
import importlib

KINDS = ('transport', 'comms', 'memory', 'agent')
LABEL = {
    'transport': '传输协议',
    'comms': '交互协议',
    'memory': '记忆策略',
    'agent': '执行器',
}


def registry(kind: str) -> dict:
    if kind == 'transport':
        from .transport import REGISTRY
    elif kind == 'comms':
        from .comms import REGISTRY
    elif kind == 'memory':
        from .memory import REGISTRY
    elif kind == 'agent':
        from .agent import REGISTRY
    else:
        raise ValueError(f'未知的插件种类 {kind}')
    return REGISTRY


def names(kind: str) -> list:
    return list(registry(kind))


def plugin_class(kind: str, name: str):
    reg = registry(kind)
    if name not in reg:
        raise ValueError(f'未知的{LABEL[kind]} {name!r}, 可选: {", ".join(reg)}')
    module, _, cls = reg[name].partition(':')
    return getattr(importlib.import_module(module), cls)


def apply_config(cfg: dict) -> dict:
    """load_config 的最后一步: 校验四维插件名, 注入插件自有配置项, 再调各插件 configure(cfg)。"""
    from ..config import lookup
    file_env = cfg.get('_file_env', {})
    preset_vals = cfg.get('_preset_vals', {})
    for kind in KINDS:
        cls = plugin_class(kind, (cfg.get(kind) or '').strip())
        for key, default in (getattr(cls, 'config', None) or {}).items():
            if key not in cfg:
                fallback = preset_vals.get(key, default)
                cfg[key] = lookup(key, fallback, file_env)
        cls.configure(cfg)
    return cfg


def load(cfg: dict) -> dict:
    """按配置实例化四维插件, 返回 {'transport': ..., 'comms': ..., 'memory': ..., 'agent': ...}。"""
    return {kind: plugin_class(kind, cfg[kind])(cfg) for kind in KINDS}


def register_cli(sub):
    """向 CLI 注册所有已登记插件的自有子命令。"""
    for kind in KINDS:
        for name in names(kind):
            cls = plugin_class(kind, name)
            if hasattr(cls, 'register_cli'):
                cls.register_cli(sub)


def describe(cfg: dict) -> str:
    return ', '.join(f'{LABEL[k]} {cfg[k]}' for k in KINDS)
