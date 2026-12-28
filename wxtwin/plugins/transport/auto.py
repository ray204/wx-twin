"""自动识别传输协议插件(auto):
按确定性优先级只读探测本机环境与凭证, 自动选择个人微信或企业微信通道:
1. wecom_gateway: 配置了 WXTWIN_WECOM_GW_URL + WXTWIN_WECOM_GW_DEVICE_ID -> 企业微信本人号协议网关(多端并存)
2. wecom_aibot:   配置了 WXTWIN_WECOM_BOT_ID + WXTWIN_WECOM_SECRET -> 企业微信智能机器人长连接
3. wecom_cli:     已安装 wecom-cli 且 auth show 通过 -> 企业微信官方 CLI (@wecom/cli)
4. agent_wechat:  本机存在 wx(agent-wechat) 可执行文件 -> 个人微信

可通过 WXTWIN_AUTO_PREFER 调整探测优先级(逗号分隔, 默认 wecom_gateway,wecom_aibot,wecom_cli,agent_wechat)。
"""
import os
import shutil
import subprocess
from pathlib import Path

from ...models import ReplyOptions, SendResult
from .agent_wechat import AgentWechatTransport
from .base import Transport
from .wecom_aibot import WecomAiBotTransport
from .wecom_cli import WecomCliTransport
from .wecom_gateway import WecomGatewayTransport

CANDIDATE_CLASSES = {
    'wecom_gateway': WecomGatewayTransport,
    'wecom_aibot': WecomAiBotTransport,
    'wecom_cli': WecomCliTransport,
    'agent_wechat': AgentWechatTransport,
}


def _has_binary(bin_path: str) -> bool:
    s = str(bin_path or '').strip()
    if not s:
        return False
    if os.path.sep in s:
        return Path(s).is_file() and os.access(s, os.X_OK)
    return bool(shutil.which(s))


def probe_all_transports(cfg: dict) -> dict:
    """只读探测所有已支持微信/企业微信通道的就绪状态(支持识别扫码保存的会话凭证, 绝不发送任何消息)。"""
    saved_gw = WecomGatewayTransport._load_saved(cfg)
    gw_url = str(cfg.get('wecom_gw_url') or os.environ.get('WXTWIN_WECOM_GW_URL') or saved_gw.get('base_url') or '').strip()
    gw_dev = str(cfg.get('wecom_gw_device_id') or os.environ.get('WXTWIN_WECOM_GW_DEVICE_ID') or saved_gw.get('device_id') or '').strip()
    gw_ready = bool(gw_url and gw_dev)

    saved_bot = WecomAiBotTransport._load_saved(cfg)
    bot_id = str(cfg.get('wecom_bot_id') or os.environ.get('WXTWIN_WECOM_BOT_ID') or saved_bot.get('bot_id') or '').strip()
    secret = str(cfg.get('wecom_secret') or os.environ.get('WXTWIN_WECOM_SECRET') or saved_bot.get('secret') or '').strip()
    aibot_ready = bool(bot_id and secret)

    wecom_cli_bin = str(cfg.get('wecom_cli_bin') or os.environ.get('WXTWIN_WECOM_CLI_BIN') or 'wecom-cli')
    wecom_cli_installed = _has_binary(wecom_cli_bin)
    wecom_cli_ready = False
    wecom_cli_detail = 'not_installed'
    if wecom_cli_installed:
        try:
            out = subprocess.check_output([wecom_cli_bin, 'auth', 'show'], timeout=5, stderr=subprocess.DEVNULL, text=True)
            if 'authorized' in out.lower():
                wecom_cli_ready = True
                wecom_cli_detail = 'authenticated'
            else:
                wecom_cli_detail = 'not_authenticated'
        except Exception:
            wecom_cli_detail = 'not_authenticated'

    wx_bin = str(cfg.get('wx_bin') or os.environ.get('WXTWIN_WX_BIN') or '/opt/homebrew/bin/wx')
    wx_ready = _has_binary(wx_bin)

    return {
        'wecom_gateway': {
            'platform': 'wecom',
            'identity_mode': 'personal',
            'ready': gw_ready,
            'reason': f'configured:{gw_url}' if gw_ready else 'missing WXTWIN_WECOM_GW_URL/DEVICE_ID',
        },
        'wecom_aibot': {
            'platform': 'wecom',
            'identity_mode': 'bot',
            'ready': aibot_ready,
            'reason': 'configured' if aibot_ready else 'missing WXTWIN_WECOM_BOT_ID/SECRET',
        },
        'wecom_cli': {
            'platform': 'wecom',
            'identity_mode': 'bot',
            'ready': wecom_cli_ready,
            'reason': wecom_cli_detail,
        },
        'agent_wechat': {
            'platform': 'wechat',
            'identity_mode': 'personal',
            'ready': wx_ready,
            'reason': f'found:{wx_bin}' if wx_ready else f'missing:{wx_bin}',
        },
    }


def detect_transport(cfg: dict) -> tuple:
    """根据探测结果与 WXTWIN_AUTO_PREFER 选择最佳通道。返回 (chosen_name, probe_report)。"""
    report = probe_all_transports(cfg)
    raw_prefer = str(cfg.get('auto_prefer') or 'wecom_gateway,wecom_aibot,wecom_cli,agent_wechat')
    order = [x.strip() for x in raw_prefer.split(',') if x.strip() in CANDIDATE_CLASSES]
    for k in CANDIDATE_CLASSES:
        if k not in order:
            order.append(k)
    for name in order:
        if report.get(name, {}).get('ready'):
            return name, report
    return '', report


class AutoTransport(Transport):
    name = 'auto'
    description = '自动识别个人微信(agent_wechat)或企业微信(wecom_gateway / wecom_aibot / wecom_cli)'
    platform = 'auto'
    identity_mode = 'personal'
    config = {
        'auto_prefer': 'wecom_gateway,wecom_aibot,wecom_cli,agent_wechat',
        **WecomGatewayTransport.config,
        **WecomAiBotTransport.config,
        **WecomCliTransport.config,
        **AgentWechatTransport.config,
    }

    def __init__(self, cfg: dict):
        super().__init__(cfg)
        chosen, report = detect_transport(cfg)
        self.probe_report = report
        if not chosen:
            raise RuntimeError(
                '未检测到可用的微信或企业微信通道。请任选其一配置:\n'
                '  1. 企业微信本人号协议网关: 配置 WXTWIN_WECOM_GW_URL 与 WXTWIN_WECOM_GW_DEVICE_ID\n'
                '  2. 企业微信智能机器人: 配置 WXTWIN_WECOM_BOT_ID 与 WXTWIN_WECOM_SECRET\n'
                '  3. 企业微信 CLI: 安装 @wecom/cli 并执行 wecom-cli auth init\n'
                '  4. 个人微信: 安装本机 agent-wechat (wx CLI)'
            )
        self.resolved_name = chosen
        self.inner = CANDIDATE_CLASSES[chosen](cfg)
        self.platform = self.inner.platform
        self.identity_mode = self.inner.identity_mode
        if hasattr(self.inner, 'poll_hint'):
            self.poll_hint = self.inner.poll_hint

    def start(self):
        return self.inner.start()

    def stop(self):
        return self.inner.stop()

    def wake(self):
        return self.inner.wake()

    def has_realtime_events(self) -> bool:
        return self.inner.has_realtime_events()

    def wait_for_events(self, timeout: float) -> list:
        return self.inner.wait_for_events(timeout)

    def get_chat(self, chat_id: str):
        return self.inner.get_chat(chat_id)

    def list_chats(self, limit: int = 40) -> list:
        return self.inner.list_chats(limit)

    def list_messages(self, chat_id: str, limit: int = 30) -> list:
        return self.inner.list_messages(chat_id, limit)

    def send(self, chat_id: str, *, text: str = None, file: str = None, key: str,
             options: ReplyOptions = None) -> SendResult:
        return self.inner.send(chat_id, text=text, file=file, key=key, options=options)

    def ensure_connected(self) -> tuple:
        return self.inner.ensure_connected()

    def login(self, state=None, **kwargs) -> dict:
        return self.inner.login(state=state, **kwargs)

    def member_name(self, chat_id: str, sender_id: str) -> str:
        return self.inner.member_name(chat_id, sender_id)

    def status(self, state=None) -> dict:
        return {
            'resolved': self.resolved_name,
            'platform': self.platform,
            'identity_mode': self.identity_mode,
            'inner': self.inner.status(state),
            'detected': self.probe_report,
        }
