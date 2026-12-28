"""默认记忆策略(滑窗): 取触发消息前最近 N 条消息, 标注 AI代发/本人/群友并展开引用内容。"""
from .base import MemoryStrategy


class WindowMemory(MemoryStrategy):
    name = 'default'
    description = '无状态近期滑窗(最近 N 条上下文 + 引用展开 + AI代发角色标注)'
