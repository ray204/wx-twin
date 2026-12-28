"""内存模拟传输插件: 用于完全离线、零风险的端到端模拟测试, 绝不触碰真实微信。
支持模拟微信的真实回推行为(echo_to_chat=True 时, AI 发出的消息会自动回写进会话列表, 检验防自回机制)。"""
import threading
import time

from ...models import Chat, Mentions, Message, Quote, ReplyOptions, SendResult
from .base import Transport


class MockTransport(Transport):
    name = 'mock'
    description = '内存模拟传输(离线演练与回归测试, 绝不发送真实微信消息)'
    platform = 'mock'
    identity_mode = 'personal'
    config = {}

    def __init__(self, cfg: dict, *, echo_to_chat: bool = True, return_ids: bool = False,
                 platform: str = 'mock', identity_mode: str = 'personal'):
        super().__init__(cfg)
        self.platform = platform
        self.identity_mode = identity_mode
        self.echo_to_chat = echo_to_chat
        self.return_ids = return_ids
        self.lock = threading.Lock()
        self._chats = {}         # chat_id -> Chat
        self._messages = {}      # chat_id -> list[Message]
        self.sent = []           # list[dict]
        self._seq = 10000
        self.online = True

    def add_chat(self, chat_id: str, name: str = '', kind: str = 'direct', category: str = 'personal') -> Chat:
        with self.lock:
            c = Chat(id=chat_id, name=name or chat_id, kind=kind, category=category)
            self._chats[chat_id] = c
            self._messages.setdefault(chat_id, [])
            return c

    def push_message(self, chat_id: str, body: str, *, mine: bool = False, sender_id: str = '',
                     sender_name: str = '', msg_type: int = 1, created_at: float = None,
                     msg_id: str = '', server_id: str = '', quote: Quote = None,
                     mentions: Mentions = None) -> Message:
        with self.lock:
            self._seq += 1
            mid = msg_id or f'sim_{self._seq}'
            sid = server_id or str(self._seq)
            ts = time.time() if created_at is None else float(created_at)
            owner = self.cfg.get('owner_id', 'wxid_owner')
            m = Message(
                id=mid, chat_id=chat_id, created_at=ts,
                direction='outgoing' if mine else 'incoming',
                sender_id=owner if mine else (sender_id or 'wxid_peer'),
                sender_name='本人' if mine else (sender_name or sender_id or '群友'),
                msg_type=msg_type, body=body, server_id=sid,
                quote=quote, mentions=mentions or Mentions(),
            )
            if chat_id not in self._chats:
                self._chats[chat_id] = Chat(id=chat_id, name=chat_id, kind='group' if '@chatroom' in chat_id else 'direct',
                                            category='personal')
            self._messages.setdefault(chat_id, []).append(m)
            c = self._chats[chat_id]
            c.last_msg_id = m.id
            c.last_msg_ts = max(c.last_msg_ts, m.created_at)
            return m

    def list_chats(self, limit: int = 40) -> list:
        with self.lock:
            chats = sorted(self._chats.values(), key=lambda c: c.last_msg_ts, reverse=True)
            return list(chats[:limit])

    def list_messages(self, chat_id: str, limit: int = 30) -> list:
        with self.lock:
            msgs = sorted(self._messages.get(chat_id, []), key=lambda m: (m.created_at, m.id))
            return list(msgs[-limit:])

    def send(self, chat_id: str, *, text: str = None, file: str = None, key: str,
             options: ReplyOptions = None) -> SendResult:
        with self.lock:
            self._seq += 1
            rec = {
                'chat_id': chat_id, 'text': text, 'file': file, 'key': key,
                'quote_msg_id': options.quote_msg_id if options else '',
                'quote_server_id': options.quote_server_id if options else '',
                'ts': time.time(),
            }
            self.sent.append(rec)
            mid = f'sent_{self._seq}' if self.return_ids else ''
            sid = str(self._seq) if self.return_ids else ''
            echo_mid = mid or f'echo_{self._seq}'
            echo_sid = sid or str(self._seq)
        if self.echo_to_chat and text is not None:
            # 模拟微信发送后在消息列表里出现一条 outgoing 消息(即使 send 当时返回 accepted 无 msg_id)
            self.push_message(chat_id, text, mine=True, msg_id=echo_mid, server_id=echo_sid)
        return SendResult(state='accepted', msg_id=mid, server_id=sid)

    def ensure_connected(self) -> tuple:
        if self.online:
            return True, 'online'
        self.online = True
        return True, 'reconnected:mock'
