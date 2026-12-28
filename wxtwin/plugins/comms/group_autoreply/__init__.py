"""交互协议 group_autoreply: 继承 default(任意会话本人 /ai + /stop + /status),
在 WXTWIN_AUTOREPLY_CHATS 指定的群里增加受控旁听自动接话:
- L0 零模型旁听预过滤(空文本/非文本/他人AI署名/@他人/纯媒体/短回执吐槽);
- 强门禁(WXTWIN_LISTEN_STRICT, 默认开): 仅明确 @本人、引用本人真实消息、点名本人或命中关键词白名单时放行;
- 反自回/反雪球: 引用 AI 代发消息不算回复本人;
- 时效控制(listen_max_age);
- 执行前实时检查最新消息(本人已亲自回复或出现新消息则跳过);
- 专属命令(/mute, /unmute)与 CLI(wxtwin autoreply)通过内核 plugin_kv 持久化, 内核完全无感知。
"""
import re
import time
from pathlib import Path

from ....models import Chat, CommandResult, Message, PluginContext, RouteDecision, Task
from ..base import CommsProtocol

RULES = (Path(__file__).with_name('autoreply.md')).read_text()
KV_NS = 'comms:group_autoreply'

_PURE_MEDIA_RE = re.compile(
    r'^(?:\[(?:图片|表情|表情包|动画表情|语音|视频|文件|Sticker|Image|Voice|Video)[^\]]*\]\s*)+$',
    re.IGNORECASE,
)
_SHORT_ACK_RE = re.compile(
    r'^(?:收到|好的|好嘞|好哒|好|ok|okay|行|嗯+|哦+|噢+|啊+|了解|明白|知道|知道了|谢谢|感谢|多谢|辛苦|辛苦了|麻烦了|'
    r'没问题|可以|赞|棒|牛|牛逼|nb|6+|哈哈+|呵呵+|嘿嘿+|笑死|逆天|离谱|无语|确实|确实啊|是啊|对啊|难绷|寄|草|艹|'
    r'\+1|done|lgtm|approved|已合|已合入|已看|在看|已处理|已解决|已修复|已发|已上|已推|👍|👌|✅|🙏|😂|🤣|😅|❓|？|\?)+$',
    re.IGNORECASE,
)
_ACK_STRIP_RE = re.compile(r'[\s~～!！。.,，、?？·\-—_]+')
_OTHER_AI_MARKER_RE = re.compile(r'(?:-AI代发|【AI\s*代发|🤖\s*lark-twin|🤖【[^】]+】|——\s*🤖)')
_OTHER_AI_ACK_RE = re.compile(r'^收到[，,！!。 ]*(?:在做了|正在|马上|已|我先).{0,60}(?:发这里|随后回|马上回|核对|复核)')
_LEADING_AT_RE = re.compile(r'^@([^\s\u2005/@]+)')


def _csv(raw) -> list:
    return [x.strip() for x in str(raw or '').split(',') if x.strip()]


def mentions_owner(msg: Message, owner_id: str) -> bool:
    if msg.mentions.self_mentioned:
        return True
    return bool(owner_id and str(owner_id) in msg.mentions.user_ids)


def mentions_other_only(msg: Message, owner_id: str, owner_names: list) -> bool:
    if msg.mentions.all_mentioned or mentions_owner(msg, owner_id):
        return False
    if msg.mentions.user_ids:
        return True
    body = (msg.body or '').strip()
    if body.startswith('@'):
        hit = _LEADING_AT_RE.match(body)
        if hit:
            target = hit.group(1).strip().lower()
            if target not in ('all', '所有人') and target not in [n.lower() for n in owner_names]:
                return True
    return False


def replies_to_owner_real(msg: Message, owner_id: str, signature: str = '-AI代发',
                          state=None, chat_id: str = '', bot_signature: str = '') -> bool:
    """是否直接引用了本人的真实消息(排除引用 AI 自己代发的消息, 防止吐槽 AI 引发雪球)。"""
    q = msg.quote
    if q is None:
        return False
    is_owner_quote = (q.direction == 'outgoing' or (owner_id and q.sender_id == str(owner_id)))
    if not is_owner_quote:
        return False
    embedded = (q.text or '').strip()
    for sig in (signature, bot_signature):
        s = (sig or '').strip()
        if s and embedded.endswith(s):
            return False
    if state is not None:
        q_msg = Message(
            id=q.msg_id, chat_id=chat_id or msg.chat_id, created_at=msg.created_at,
            direction=q.direction or 'outgoing', sender_id=q.sender_id,
            body=embedded, server_id=q.server_id,
        )
        if state.is_agent_sent(chat_id or msg.chat_id, q_msg):
            return False
    return True


def body_mentions_owner_name(body: str, owner_names: list) -> bool:
    low = (body or '').lower()
    return any(n.lower() in low for n in owner_names if len(n) >= 2)


def listen_prefilter_reason(cfg: dict, msg: Message, *, state=None, chat_id: str = '', owner_id: str = None) -> str:
    """L0 零模型旁听预过滤: 返回跳过原因; 应放行给 LLM 时返回空串。"""
    body = (msg.body or '').strip()
    if not body:
        return 'empty_body'
    if msg.msg_type not in (1, 49):
        return 'non_text_type'
    if not cfg.get('listen_prefilter', True):
        return ''

    owner_id = str(owner_id if owner_id is not None else (cfg.get('owner_id') or ''))
    owner_names = _csv(cfg.get('owner_name'))
    sig = (cfg.get('signature') or '').strip()
    bot_sig = (cfg.get('bot_signature') or '').strip()
    keywords = _csv(cfg.get('listen_keywords'))
    body_lower = body.lower()

    if _OTHER_AI_MARKER_RE.search(body) or _OTHER_AI_ACK_RE.search(body):
        return 'other_ai_chatter'

    addressed_to_owner = (
        mentions_owner(msg, owner_id)
        or replies_to_owner_real(msg, owner_id, sig, state=state, chat_id=chat_id, bot_signature=bot_sig)
        or body_mentions_owner_name(body, owner_names)
        or (bool(keywords) and any(kw.lower() in body_lower for kw in keywords))
    )
    if addressed_to_owner:
        return ''

    if cfg.get('listen_strict', True):
        return 'not_addressed_to_owner'

    if mentions_other_only(msg, owner_id, owner_names):
        return 'addressed_to_other'
    if _PURE_MEDIA_RE.fullmatch(body):
        return 'pure_media'
    compact = _ACK_STRIP_RE.sub('', body)
    if not compact or (len(compact) <= 12 and _SHORT_ACK_RE.fullmatch(compact)):
        return 'short_ack'
    return ''


class GroupAutoReply(CommsProtocol):
    name = 'group_autoreply'
    description = '任意会话 /ai + 在指定群受控替本人接话(L0 预过滤/强门禁/静默)'
    config = {
        'autoreply_chats': '',
        'autoreply_max_chars': 220,
        'listen_prefilter': True,
        'listen_strict': True,
        'listen_keywords': '',
        'listen_max_age': 300,
    }

    def __init__(self, cfg: dict):
        super().__init__(cfg)
        self.chats = set(_csv(cfg.get('autoreply_chats')))

    def _allowed_group_chats(self) -> set:
        return super()._allowed_group_chats() | self.chats

    @classmethod
    def register_cli(cls, sub):
        p = sub.add_parser('autoreply', help='管理 group_autoreply 群自动接话静默状态')
        sp = p.add_subparsers(dest='ar_action', required=True)
        sp.add_parser('list', help='查看配置的群与静默列表')
        m = sp.add_parser('mute', help='静默指定群的自动接话')
        m.add_argument('chat_id')
        u = sp.add_parser('unmute', help='恢复指定群的自动接话')
        u.add_argument('chat_id')
        p.set_defaults(func=cls._cli_handle)

    @classmethod
    def _cli_handle(cls, args, cfg):
        from ....state import State
        st = State(cfg['data_dir'])
        try:
            if args.ar_action == 'list':
                chats = _csv(cfg.get('autoreply_chats'))
                muted = sorted(cls.muted_chats(st))
                print('配置的自动接话群:', ', '.join(chats) or '(空)')
                print('当前已静默的群:', ', '.join(muted) or '(无)')
            elif args.ar_action == 'mute':
                cls.set_muted(st, args.chat_id, True)
                print('已静默:', args.chat_id)
            elif args.ar_action == 'unmute':
                cls.set_muted(st, args.chat_id, False)
                print('已恢复:', args.chat_id)
        finally:
            st.close()

    # ---- 插件专属持久化状态(走内核 plugin_kv) ----

    @staticmethod
    def muted_chats(state) -> set:
        if state is None:
            return set()
        raw = state.plugin_get(KV_NS, 'muted_chats', [])
        return {str(c).strip() for c in raw if str(c).strip()} if isinstance(raw, list) else set()

    @classmethod
    def is_muted(cls, state, chat_id: str) -> bool:
        return str(chat_id) in cls.muted_chats(state)

    @classmethod
    def set_muted(cls, state, chat_id: str, muted: bool):
        chats = cls.muted_chats(state)
        cid = str(chat_id).strip()
        if muted:
            chats.add(cid)
        else:
            chats.discard(cid)
        state.plugin_set(KV_NS, 'muted_chats', sorted(chats))

    # ---- 命令、路由与执行前校验 ----

    def supported_commands(self) -> set:
        return super().supported_commands() | {'mute', 'unmute'}

    def handle_command(self, ctx: PluginContext, chat: Chat, msg: Message, cmd: str, rest: str) -> CommandResult:
        if cmd == 'mute':
            self.set_muted(ctx.state, chat.id, True)
            if ctx.cancel_chat:
                ctx.cancel_chat(chat.id)
            return CommandResult(handled=True, reply='🔇 已关闭本群自动接话（/ai 仍可用，发 /ai /unmute 恢复）')
        if cmd == 'unmute':
            self.set_muted(ctx.state, chat.id, False)
            return CommandResult(handled=True, reply='🔊 已恢复本群自动接话')
        return super().handle_command(ctx, chat, msg, cmd, rest)

    def status_line(self, ctx: PluginContext, chat: Chat) -> str:
        base = super().status_line(ctx, chat)
        if chat.id not in self.chats:
            st = '未配置'
        elif self.is_muted(ctx.state, chat.id):
            st = '已静默'
        else:
            st = '开启(强门禁)' if self.cfg.get('listen_strict', True) else '开启(宽松)'
        return f'{base} | 本群自动接话={st}'

    def route(self, ctx: PluginContext, chat: Chat, msg: Message) -> RouteDecision:
        decision = super().route(ctx, chat, msg)
        if decision.action != 'ignore' or chat.id not in self.chats:
            return decision
        if self.is_muted(ctx.state, chat.id):
            return RouteDecision(action='ignore', reason='chat_muted')
        owner_id = self.effective_owner_id(ctx)
        if msg.direction != 'incoming' or (owner_id and msg.sender_id == owner_id):
            return RouteDecision(action='ignore', reason='not_incoming_peer')
        if ctx.is_agent_message and ctx.is_agent_message(chat.id, msg):
            return RouteDecision(action='ignore', reason='agent_sent')
        max_age = float(self.cfg.get('listen_max_age', 300))
        if max_age > 0 and msg.created_at and time.time() - msg.created_at > max_age:
            return RouteDecision(action='ignore', reason='listen_too_old')
        skip_reason = listen_prefilter_reason(self.cfg, msg, state=ctx.state, chat_id=chat.id, owner_id=owner_id)
        if skip_reason:
            return RouteDecision(action='ignore', reason=skip_reason)
        return RouteDecision(
            action='task',
            task=Task(
                chat_id=chat.id, chat_name=chat.name or chat.id, chat_kind=chat.kind,
                message=msg, question=None, mode='autoreply',
                prompt=RULES.replace('{群名}', chat.name or ''),
                meta={'readonly': True},
            ),
        )

    def before_execute(self, ctx: PluginContext, task: Task, latest_rows: list, idx: int = None) -> str:
        if task.mode != 'autoreply':
            return ''
        if self.is_muted(ctx.state, task.chat_id):
            return '群自动接话已静默'
        if idx is None:
            idx = next((i for i, m in enumerate(latest_rows) if m.id == task.key), None)
        if idx is None:
            return ''
        owner_id = self.effective_owner_id(ctx)
        for later in latest_rows[idx + 1:]:
            if ctx.is_agent_message and ctx.is_agent_message(task.chat_id, later):
                continue
            if later.direction == 'outgoing' or (owner_id and later.sender_id == owner_id):
                return '本人已亲自回复'
            if later.direction == 'incoming' and later.msg_type in (1, 49) and (later.body or '').strip():
                return '后续已有新消息'
        return ''

    def should_recover(self, mode: str, age_sec: float) -> bool:
        if mode == 'autoreply':
            return False
        return super().should_recover(mode, age_sec)

    def format_reply(self, task: Task, text: str) -> str:
        if task.mode == 'autoreply':
            sig = self._signature_for(task)
            text = (text or '').strip()
            if sig and text.endswith(sig):
                text = text[:-len(sig)].strip()
            text = text[:int(self.cfg['autoreply_max_chars'])]
        return super().format_reply(task, text)

    def status(self, state=None, *, chat_id: str = '') -> dict:
        muted = sorted(self.muted_chats(state))
        info = {
            'autoreply_chats': sorted(self.chats),
            'listen_strict': bool(self.cfg.get('listen_strict', True)),
            'muted_chats': muted,
        }
        if chat_id:
            if chat_id not in self.chats:
                info['本群自动接话'] = '未配置'
            elif chat_id in muted:
                info['本群自动接话'] = '已静默'
            else:
                info['本群自动接话'] = '开启(强门禁)' if self.cfg.get('listen_strict', True) else '开启(宽松)'
        return info
