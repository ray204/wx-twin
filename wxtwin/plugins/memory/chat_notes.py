"""会话备忘记忆策略: 在滑窗上下文基础上, 支持按会话保存轻量长期备忘(存内核 plugin_kv)。
本人可在任意会话发:
- /ai /remember <要记住的约定或背景>
- /ai /notes
- /ai /forget (清空当前会话备忘)
"""
from ...models import Chat, CommandResult, Message, PluginContext, Task
from .default import WindowMemory

NAMESPACE = 'memory:chat_notes'


class ChatNotesMemory(WindowMemory):
    name = 'chat_notes'
    description = '近期滑窗 + 按会话持久化轻量备忘(/remember, /notes, /forget)'
    config = {'chat_notes_max': 20}

    def supported_commands(self) -> set:
        return {'remember', 'notes', 'forget'}

    def _get_notes(self, state, chat_id: str) -> list:
        notes = state.plugin_get(NAMESPACE, chat_id, [])
        return notes if isinstance(notes, list) else []

    def augment_prompt(self, ctx: PluginContext, task: Task) -> str:
        notes = self._get_notes(ctx.state, task.chat_id)
        if not notes:
            return ''
        lines = '\n'.join(f'- {n}' for n in notes)
        return f'\n\n<chat_notes note="本人在该会话记下的长期约定/背景">\n{lines}\n</chat_notes>'

    def handle_command(self, ctx: PluginContext, chat: Chat, msg: Message, cmd: str, rest: str) -> CommandResult:
        if cmd == 'remember':
            note = (rest or '').strip()
            if not note:
                return CommandResult(handled=True, reply='用法：/ai /remember 要记住的内容')
            notes = self._get_notes(ctx.state, chat.id)
            notes.append(note[:300])
            limit = int(self.cfg.get('chat_notes_max', 20))
            if limit > 0:
                notes = notes[-limit:]
            ctx.state.plugin_set(NAMESPACE, chat.id, notes)
            return CommandResult(handled=True, reply=f'📝 已记住（当前会话共 {len(notes)} 条备忘）')
        if cmd == 'notes':
            notes = self._get_notes(ctx.state, chat.id)
            if not notes:
                return CommandResult(handled=True, reply='当前会话暂无备忘，发 /ai /remember <内容> 添加')
            body = '\n'.join(f'{i}. {n}' for i, n in enumerate(notes, 1))
            return CommandResult(handled=True, reply=f'当前会话备忘：\n{body}')
        if cmd == 'forget':
            ctx.state.plugin_delete(NAMESPACE, chat.id)
            return CommandResult(handled=True, reply='🧹 已清空当前会话备忘')
        return None

    def status(self, state=None) -> dict:
        if state is None:
            return {}
        return {'chats_with_notes': len(state.plugin_list(NAMESPACE))}
