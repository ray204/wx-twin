"""记忆策略基类: 负责上下文窗口构建、引用展开、会话备忘注入与记忆相关控制命令。"""
from ...models import Chat, CommandResult, Message, PluginContext, Result, Task


def format_quote(quote) -> dict:
    if quote is None:
        return None
    text = (quote.text or '').strip()
    sender = '本人' if quote.direction == 'outgoing' else (quote.sender_name or quote.sender_id or '')
    if not text and not sender:
        return None
    return {'sender': sender, 'text': text[:600]}


def summarize_message(msg: Message, *, is_agent: bool = False) -> dict:
    if is_agent:
        sender = 'AI代发'
    elif msg.direction == 'outgoing':
        sender = '本人'
    else:
        sender = msg.sender_name or msg.sender_id
    return {
        'sender': sender,
        'text': (msg.body or '')[:1200],
        'quote': format_quote(msg.quote),
        'mentionsMe': bool(msg.mentions.self_mentioned),
    }


class MemoryStrategy:
    name = ''
    description = ''
    config = {}

    def __init__(self, cfg: dict):
        self.cfg = cfg

    @classmethod
    def configure(cls, cfg: dict):
        pass

    @classmethod
    def register_cli(cls, sub):
        pass

    def build_context(self, ctx: PluginContext, chat: Chat, rows: list, idx: int) -> list:
        """基于触发消息前的消息列表构造上下文。"""
        n = int(self.cfg.get('context_size', 8))
        out = []
        for m in rows[max(0, idx - n):idx]:
            is_agent = bool(ctx.is_agent_message and ctx.is_agent_message(chat.id, m))
            out.append(summarize_message(m, is_agent=is_agent))
        return out

    def augment_prompt(self, ctx: PluginContext, task: Task) -> str:
        """可选: 返回附在 prompt 后的额外记忆上下文(默认空串)。"""
        return ''

    def handle_command(self, ctx: PluginContext, chat: Chat, msg: Message, cmd: str, rest: str) -> CommandResult:
        """可选: 处理记忆策略专属命令(如 /remember)。不认识时返回 None。"""
        return None

    def on_replied(self, ctx: PluginContext, task: Task, result: Result):
        pass

    def status(self, state=None) -> dict:
        return {}
