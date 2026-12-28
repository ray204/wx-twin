"""向后兼容 shim: agent-wechat 协议实现已迁移至 wxtwin.plugins.transport.agent_wechat。"""
from .plugins.transport.agent_wechat import (
    OK_STATES,
    AgentWechatTransport as WxClient,
    extract_sent_ids,
    parse_iso_ts as stamp,
)

__all__ = ['OK_STATES', 'WxClient', 'extract_sent_ids', 'stamp']
