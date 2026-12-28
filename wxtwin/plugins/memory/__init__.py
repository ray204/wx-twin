"""记忆与上下文策略插件: WXTWIN_MEMORY=<名字> 或 wxtwin --memory <名字>。"""
from .base import MemoryStrategy

REGISTRY = {
    'default': 'wxtwin.plugins.memory.default:WindowMemory',
    'chat_notes': 'wxtwin.plugins.memory.chat_notes:ChatNotesMemory',
}
