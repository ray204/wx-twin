"""传输协议插件: WXTWIN_TRANSPORT=<名字> 或 wxtwin --transport <名字>。
支持:
- auto:          自动识别个人微信 / 企业微信通道
- agent_wechat:  个人微信(本机 wx CLI, 个人号代发)
- wecom_gateway: 企业微信个人号协议网关(多端并存, HTTP API + HMAC Webhook, 个人号代发)
- wecom_aibot:   企业微信官方智能机器人(WebSocket 长连接, 官方机器人模式)
- wecom_cli:     企业微信官方 CLI(@wecom/cli, 官方机器人模式)
- mock:          离线内存模拟(回归测试专用)
"""
from .base import Transport

REGISTRY = {
    'auto': 'wxtwin.plugins.transport.auto:AutoTransport',
    'agent_wechat': 'wxtwin.plugins.transport.agent_wechat:AgentWechatTransport',
    'wecom_gateway': 'wxtwin.plugins.transport.wecom_gateway:WecomGatewayTransport',
    'wecom_aibot': 'wxtwin.plugins.transport.wecom_aibot:WecomAiBotTransport',
    'wecom_cli': 'wxtwin.plugins.transport.wecom_cli:WecomCliTransport',
    'mock': 'wxtwin.plugins.transport.mock:MockTransport',
}
