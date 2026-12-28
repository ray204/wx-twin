"""交互协议: WXTWIN_COMMS=<名字> 或 wxtwin --comms <名字>。新增协议: 继承 base.CommsProtocol 并登记到 REGISTRY。"""
from .base import CommsProtocol

REGISTRY = {
    'default': 'wxtwin.plugins.comms.default:DefaultComms',
    'group_autoreply': 'wxtwin.plugins.comms.group_autoreply:GroupAutoReply',
}
