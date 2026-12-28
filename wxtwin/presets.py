"""场景化最佳实践预设(上层应用装配):
一键选用经过验证的四维插件组合与安全参数, 仍允许用环境变量 / .env / CLI 参数覆写任意单项。"""

DEFAULT_PRESET = 'recommended'

PRESETS = {
    'recommended': {
        'description': '默认最佳实践: 个人微信 + 任意会话/ai走AGY(纯Gemini降级链) + 指定群强门禁/L0预过滤走AGY轻量模型(gemini-helium-low) + 滑窗记忆',
        'plugins': {
            'transport': 'agent_wechat',
            'comms': 'group_autoreply',
            'memory': 'default',
            'agent': 'hybrid',
        },
        'settings': {
            'inbox_max_age': 300,
            'listen_prefilter': True,
            'listen_strict': True,
            'listen_max_age': 300,
            'ack_enabled': False,
            'quote_reply': True,
            'auto_reconnect': True,
        },
    },
    'recommended_notes': {
        'description': '最佳实践 + 会话备忘记忆: 同 recommended, 额外启用 chat_notes(/remember, /notes, /forget)',
        'plugins': {
            'transport': 'agent_wechat',
            'comms': 'group_autoreply',
            'memory': 'chat_notes',
            'agent': 'hybrid',
        },
        'settings': {
            'inbox_max_age': 300,
            'listen_prefilter': True,
            'listen_strict': True,
            'listen_max_age': 300,
            'ack_enabled': False,
            'quote_reply': True,
            'auto_reconnect': True,
        },
    },
    'safe_ai': {
        'description': '纯 /ai 助手(零群自动接话): 仅本人 /ai 触发, 全部交由 agy 执行',
        'plugins': {
            'transport': 'agent_wechat',
            'comms': 'default',
            'memory': 'default',
            'agent': 'agy',
        },
        'settings': {
            'inbox_max_age': 300,
            'ack_enabled': False,
            'quote_reply': True,
            'auto_reconnect': True,
        },
    },
    'fast_qa': {
        'description': '轻量只读问答: 仅本人 /ai 触发, agy_fast (gemini-helium-low) 快速文本回复',
        'plugins': {
            'transport': 'agent_wechat',
            'comms': 'default',
            'memory': 'default',
            'agent': 'agy_fast',
        },
        'settings': {
            'inbox_max_age': 300,
            'ack_enabled': False,
            'quote_reply': True,
            'auto_reconnect': True,
        },
    },
    'wecom_personal': {
        'description': '企业微信本人号最佳实践(多端并存): wecom_gateway 协议网关 + 指定群强门禁/L0预过滤 + hybrid(AGY Gemini 降级链)',
        'plugins': {
            'transport': 'wecom_gateway',
            'comms': 'group_autoreply',
            'memory': 'default',
            'agent': 'hybrid',
        },
        'settings': {
            'inbox_max_age': 300,
            'listen_prefilter': True,
            'listen_strict': True,
            'listen_max_age': 300,
            'ack_enabled': False,
            'quote_reply': True,
            'auto_reconnect': True,
        },
    },
    'wecom': {
        'description': '企业微信智能机器人最佳实践: 官方 WebSocket 长连接(零公网IP) + chat_notes 备忘 + hybrid(AGY Gemini 降级链)',
        'plugins': {
            'transport': 'wecom_aibot',
            'comms': 'default',
            'memory': 'chat_notes',
            'agent': 'hybrid',
        },
        'settings': {
            'inbox_max_age': 300,
            'ack_enabled': False,
            'quote_reply': True,
            'auto_reconnect': True,
            'bot_signature': '',
        },
    },
    'auto': {
        'description': '自动识别微信/企业微信: 自动探测 wecom_aibot / wecom_cli / agent_wechat, 统一上层最佳实践',
        'plugins': {
            'transport': 'auto',
            'comms': 'group_autoreply',
            'memory': 'default',
            'agent': 'hybrid',
        },
        'settings': {
            'inbox_max_age': 300,
            'listen_prefilter': True,
            'listen_strict': True,
            'listen_max_age': 300,
            'ack_enabled': False,
            'quote_reply': True,
            'auto_reconnect': True,
        },
    },
    'simulation': {
        'description': '离线模拟演练: 内存 MockTransport + 强门禁/L0预过滤 + chat_notes, 绝不触碰真实微信',
        'plugins': {
            'transport': 'mock',
            'comms': 'group_autoreply',
            'memory': 'chat_notes',
            'agent': 'hybrid',
        },
        'settings': {
            'inbox_max_age': 300,
            'listen_prefilter': True,
            'listen_strict': True,
            'listen_max_age': 300,
            'ack_enabled': False,
            'quote_reply': True,
        },
    },
}


def names() -> list:
    return list(PRESETS)


def get_preset(name: str) -> dict:
    key = (name or DEFAULT_PRESET).strip()
    if key not in PRESETS:
        raise ValueError(f'未知的预设 {key!r}, 可选: {", ".join(PRESETS)}')
    return PRESETS[key]
