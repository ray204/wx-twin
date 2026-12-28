"""分层配置加载: CLI overrides > WXTWIN_<KEY> 环境变量 > .env > Preset 最佳实践 > 插件默认 > 内核默认。"""
import os
from pathlib import Path

from .presets import DEFAULT_PRESET, get_preset

ROOT = Path(__file__).resolve().parent.parent

DEFAULTS = {
    'preset': DEFAULT_PRESET,
    'transport': 'agent_wechat',              # 底层传输协议: plugins/transport/
    'comms': 'group_autoreply',               # 上层交互协议: plugins/comms/
    'memory': 'default',                      # 上下文与记忆: plugins/memory/
    'agent': 'hybrid',                        # 执行引擎:     plugins/agent/
    'owner_id': '',                           # 个人微信本人 wxid(在 .env 配置 WXTWIN_OWNER_ID)
    'owner_name': '',                         # 本人称呼/昵称(逗号分隔, 用于群旁听识别点名)
    'wecom_owner_id': '',                     # 企业微信本人 userid
    'allowed_users': '',                      # 企业微信机器人额外允许的成员 userid 白名单(逗号分隔)
    'bot_allow_anyone': False,                # bot 模式白名单为空时是否放行所有人(默认 False 封闭保护)
    'allow_chats': '',                        # 允许扫描的群聊 ID 白名单(逗号分隔); 单聊与系统会话不受影响
    'scan_all_groups': False,                 # 是否盲扫所有群聊(默认 False, 防止无关群全量扫描)
    'trigger': '/ai',
    'signature': '-AI代发',                   # 个人号代发回复后缀; 配合内核 sent_messages 账本双重防自回
    'bot_signature': '',                      # 官方机器人模式(企业微信)回复后缀, 默认空(不加 -AI代发)
    'data_dir': str(Path.home() / '.local/share/wx-twin'),
    'poll_seconds': 8,
    'fallback_poll_seconds': 60.0,            # 实时事件流健康时的低频兜底轮询间隔(秒)
    'chat_scan': 40,                          # 每轮看最近活跃的多少个会话
    'context_size': 8,                        # 滑窗上下文条数
    'workers': 2,                             # 跨会话并发执行线程数(同会话串行)
    'inbox_max_age': 300,                     # 超过这么久(秒)的旧消息绝不处理(防重启补发)
    'ack_enabled': False,                     # 简单 /ai 不刷“收到在做了”; 重任务或显式开启时发
    'quote_reply': True,                      # 群聊回复默认引用触发消息
    'auto_reconnect': True,                   # 传输通道掉线时自动重连
    'reconnect_cooldown': 60,                 # 自动重连冷却秒数
}


def _cast(default, value: str):
    if isinstance(default, bool):
        return str(value).strip().lower() in ('1', 'true', 'yes', 'on')
    if isinstance(default, int):
        return int(value)
    if isinstance(default, float):
        return float(value)
    return value


def read_env_file(path: Path = None) -> dict:
    path = path or ROOT / '.env'
    out = {}
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith('#') and '=' in line:
                k, _, v = line.partition('=')
                out[k.strip()] = v.strip().strip('"\'')
    return out


def lookup(key: str, default, file_env: dict):
    name = 'WXTWIN_' + key.upper()
    v = os.environ.get(name, file_env.get(name))
    return _cast(default, v) if v not in (None, '') else default


def load_config(**overrides) -> dict:
    file_env = read_env_file()
    preset_name = overrides.get('preset') or lookup('preset', DEFAULT_PRESET, file_env)
    preset = get_preset(preset_name)
    preset_vals = {**preset['plugins'], **preset['settings']}

    cfg = {}
    for k, default in DEFAULTS.items():
        base = preset_vals.get(k, default)
        cfg[k] = lookup(k, base, file_env)
    cfg['preset'] = preset_name
    cfg.update({k: v for k, v in overrides.items() if v is not None})
    cfg['_file_env'] = file_env
    cfg['_preset_vals'] = preset_vals

    from . import plugins
    return plugins.apply_config(cfg)


def write_env(updates: dict, path: Path = None):
    """把 WXTWIN_<KEY>=值 写进 .env, 保留其他行。"""
    path = path or ROOT / '.env'
    lines = path.read_text().splitlines() if path.exists() else []
    keys = {'WXTWIN_' + k.upper(): str(v) for k, v in updates.items()}
    out = []
    for line in lines:
        k = line.split('=', 1)[0].strip()
        out.append(f'{k}={keys.pop(k)}' if k in keys else line)
    out += [f'{k}={v}' for k, v in keys.items()]
    path.write_text('\n'.join(out) + '\n')
