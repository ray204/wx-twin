from .base import CommsProtocol


class DefaultComms(CommsProtocol):
    name = 'default'
    description = '任意会话里本人发的 /ai 指令交给执行器, 其他消息不管'
