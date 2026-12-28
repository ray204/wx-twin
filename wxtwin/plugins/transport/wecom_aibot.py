"""企业微信智能机器人长连接协议插件(WeCom AI Bot WebSocket):
对接企业微信官方长连接网关 `wss://openws.work.weixin.qq.com`:
- 无需公网 URL、无需固定 IP、无需 AES 加解密, 纯标准库零第三方依赖;
- 鉴权: aibot_subscribe (bot_id + secret);
- 保活: 定时 ping 心跳 + 断线指数退避自动重连;
- 收包: aibot_msg_callback -> 标准 Chat / Message 模型(写入线程安全内存滑窗);
- 回复: 优先走 aibot_respond_msg (stream 流式气泡: ack 用 finish=false, 最终答复用同一 stream.id + finish=true 覆盖);
        无关联 req_id 或主动推送时走 aibot_send_msg (markdown)。
"""
import json
import socket
import threading
import time
import uuid
from collections import deque
from pathlib import Path

from ...models import Chat, Mentions, Message, Quote, ReplyOptions, SendResult
from ._ws import SimpleWebSocket, WebSocketError
from .base import Transport

KV_NS = 'transport:wecom_aibot'
DEFAULT_WS_URL = 'wss://openws.work.weixin.qq.com'


def _extract_callback_text(body: dict) -> tuple:
    """从 aibot_msg_callback body 提取 (msg_type_int, text_body)。"""
    mtype = str(body.get('msgtype') or 'text').lower()
    if mtype == 'text':
        return 1, str((body.get('text') or {}).get('content') or '')
    if mtype == 'markdown':
        return 1, str((body.get('markdown') or {}).get('content') or '')
    if mtype == 'voice':
        return 1, str((body.get('voice') or {}).get('content') or '[语音]')
    if mtype == 'mixed':
        parts = []
        for item in (body.get('mixed') or {}).get('msg_item') or []:
            it = str(item.get('msgtype') or '').lower()
            if it == 'text':
                parts.append(str((item.get('text') or {}).get('content') or ''))
            elif it == 'image':
                url = (item.get('image') or {}).get('url') or ''
                parts.append(f'[图片 {url}]'.strip())
        return 49, '\n'.join(p for p in parts if p)
    if mtype == 'image':
        url = (body.get('image') or {}).get('url') or ''
        return 3, f'[图片 {url}]'.strip() if url else ''
    if mtype == 'file':
        fname = (body.get('file') or {}).get('name') or ''
        return 49, f'[文件 {fname}]'.strip() if fname else '[文件]'
    return 1, str(body.get('content') or '')


def parse_aibot_callback(frame: dict) -> tuple:
    """解析企业微信 aibot_msg_callback 帧为 (Chat, Message, req_id)。非消息帧返回 (None, None, '')。"""
    if frame.get('cmd') != 'aibot_msg_callback':
        return None, None, ''
    headers = frame.get('headers') or {}
    req_id = str(headers.get('req_id') or '')
    body = frame.get('body') or {}
    msgid = str(body.get('msgid') or req_id or uuid.uuid4().hex)
    chattype = str(body.get('chattype') or 'single').lower()
    kind = 'group' if chattype == 'group' else 'direct'
    sender = body.get('from') or {}
    sender_id = str(sender.get('userid') or sender.get('corpid') or '')
    sender_name = str(sender.get('name') or sender_id)
    chat_id = str(body.get('chatid') or sender_id or 'wecom_default')
    chat_name = str(body.get('chatname') or (chat_id if kind == 'group' else sender_name) or chat_id)
    created_at = float(body.get('create_time') or time.time())
    msg_type, text = _extract_callback_text(body)

    quote_raw = body.get('quote')
    quote = None
    if isinstance(quote_raw, dict):
        qtype = str(quote_raw.get('msgtype') or 'text').lower()
        qtext = str((quote_raw.get(qtype) or {}).get('content') or quote_raw.get('content') or '').strip()
        quote = Quote(
            sender_id=str((quote_raw.get('from') or {}).get('userid') or ''),
            text=qtext,
            msg_id=str(quote_raw.get('msgid') or ''),
        )

    # 企微智能机器人群聊只有 @ 机器人时才会推回调, 单聊天然直达机器人
    mentions = Mentions(self_mentioned=(kind == 'group'))
    msg = Message(
        id=msgid, chat_id=chat_id, created_at=created_at,
        direction='incoming', sender_id=sender_id, sender_name=sender_name,
        msg_type=msg_type, body=text, server_id=msgid,
        quote=quote, mentions=mentions, raw=frame,
    )
    chat = Chat(
        id=chat_id, name=chat_name, kind=kind, category='wecom',
        last_msg_id=msgid, last_msg_ts=created_at, raw=body,
    )
    return chat, msg, req_id


class WecomAiBotTransport(Transport):
    name = 'wecom_aibot'
    description = '企业微信智能机器人(官方 WebSocket 长连接 wss://openws.work.weixin.qq.com, 零公网IP)'
    platform = 'wecom'
    identity_mode = 'bot'
    poll_hint = 0.5
    config = {
        'wecom_ws_url': DEFAULT_WS_URL,
        'wecom_bot_id': '',
        'wecom_secret': '',
        'wecom_heartbeat_seconds': 30,
        'wecom_history_limit': 100,
    }

    def __init__(self, cfg: dict):
        super().__init__(cfg)
        saved = self._load_saved(cfg)
        self.ws_url = str(cfg.get('wecom_ws_url') or saved.get('ws_url') or DEFAULT_WS_URL).strip()
        self.bot_id = str(cfg.get('wecom_bot_id') or saved.get('bot_id') or '').strip()
        self.secret = str(cfg.get('wecom_secret') or saved.get('secret') or '').strip()
        self.heartbeat_sec = max(5.0, float(cfg.get('wecom_heartbeat_seconds', 30)))
        self.history_limit = max(20, int(cfg.get('wecom_history_limit', 100)))

        self._lock = threading.Lock()
        self._chats = {}             # chat_id -> Chat
        self._messages = {}          # chat_id -> deque[Message]
        self._req_ids = {}           # msg_id -> (callback_req_id, ts)
        self._ws = None
        self._connected = threading.Event()
        self._stop_ev = threading.Event()
        self._thread = None
        self._last_error = ''

    @staticmethod
    def _load_saved(cfg: dict) -> dict:
        data_dir = cfg.get('data_dir')
        if not data_dir or not (Path(data_dir) / 'state.db').exists():
            return {}
        try:
            from ...state import State
            st = State(data_dir)
            try:
                val = st.plugin_get(KV_NS, 'session', {})
                return val if isinstance(val, dict) else {}
            finally:
                st.close()
        except Exception:
            return {}

    def login(self, state=None, *, bot_id: str = '', secret: str = '', ws_url: str = '') -> dict:
        """保存企业微信智能机器人长连接凭证到 plugin_kv, 免手改 .env。"""
        if bot_id:
            self.bot_id = bot_id.strip()
        if secret:
            self.secret = secret.strip()
        if ws_url:
            self.ws_url = ws_url.strip()
        if not self.bot_id or not self.secret:
            raise ValueError('需要 BotID 和 Secret（企微管理后台 -> 工作台 -> 智能机器人 -> API模式 -> 使用长连接）')
        payload = {'bot_id': self.bot_id, 'secret': self.secret, 'ws_url': self.ws_url}
        if state is not None:
            state.plugin_set(KV_NS, 'session', payload)
        elif self.cfg.get('data_dir'):
            from ...state import State
            st = State(self.cfg['data_dir'])
            try:
                st.plugin_set(KV_NS, 'session', payload)
            finally:
                st.close()
        return {'ok': True, 'bot_id': self.bot_id, 'ws_url': self.ws_url}

    # ---- 生命周期与长连接 ----

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        if not self.bot_id or not self.secret:
            raise ValueError('wecom_aibot 缺少凭证: 请设置 WXTWIN_WECOM_BOT_ID 和 WXTWIN_WECOM_SECRET')
        self._stop_ev.clear()
        self._thread = threading.Thread(target=self._run_loop, name='wecom-aibot-ws', daemon=True)
        self._thread.start()

    def stop(self):
        self._stop_ev.set()
        self._connected.clear()
        with self._lock:
            ws = self._ws
            self._ws = None
        if ws is not None:
            ws.close()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)

    def wait_connected(self, timeout: float = 10.0) -> bool:
        return self._connected.wait(timeout=timeout)

    def _subscribe(self, ws: SimpleWebSocket):
        req_id = f'sub_{uuid.uuid4().hex[:12]}'
        frame = {
            'cmd': 'aibot_subscribe',
            'headers': {'req_id': req_id},
            'body': {'bot_id': self.bot_id, 'secret': self.secret},
        }
        ws.send_text(json.dumps(frame, ensure_ascii=False))
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            raw = ws.recv_text(timeout=max(0.5, deadline - time.monotonic()))
            resp = json.loads(raw)
            if (resp.get('headers') or {}).get('req_id') == req_id:
                errcode = int(resp.get('errcode', 0))
                if errcode != 0:
                    raise WebSocketError(f'aibot_subscribe 失败: errcode={errcode} errmsg={resp.get("errmsg")}')
                return
            # 订阅确认前若已收到回调帧, 不丢弃
            self._ingest_frame(resp)
        raise WebSocketError('aibot_subscribe 等待确认超时')

    def _ingest_frame(self, frame: dict):
        chat, msg, req_id = parse_aibot_callback(frame)
        if chat is None or msg is None:
            return
        with self._lock:
            self._chats[chat.id] = chat
            buf = self._messages.setdefault(chat.id, deque(maxlen=self.history_limit))
            if not any(m.id == msg.id for m in buf):
                buf.append(msg)
            if req_id:
                self._req_ids[msg.id] = (req_id, time.time())
                # 控制映射表上限, 清理过期 req_id
                if len(self._req_ids) > 500:
                    cutoff = time.time() - 3600
                    self._req_ids = {k: v for k, v in self._req_ids.items() if v[1] >= cutoff}

    def _run_loop(self):
        backoff = 1.0
        while not self._stop_ev.is_set():
            ws = SimpleWebSocket(self.ws_url, timeout=15.0)
            try:
                ws.connect()
                self._subscribe(ws)
                with self._lock:
                    self._ws = ws
                    self._last_error = ''
                self._connected.set()
                backoff = 1.0
                next_ping = time.monotonic() + self.heartbeat_sec

                while not self._stop_ev.is_set():
                    now = time.monotonic()
                    if now >= next_ping:
                        ping_frame = {'cmd': 'ping', 'headers': {'req_id': f'ping_{uuid.uuid4().hex[:8]}'}}
                        ws.send_text(json.dumps(ping_frame))
                        next_ping = now + self.heartbeat_sec
                    try:
                        raw = ws.recv_text(timeout=1.0)
                    except socket.timeout:
                        continue
                    try:
                        frame = json.loads(raw)
                    except ValueError:
                        continue
                    self._ingest_frame(frame)
            except Exception as exc:
                self._last_error = f'{type(exc).__name__}: {exc}'
            finally:
                self._connected.clear()
                with self._lock:
                    if self._ws is ws:
                        self._ws = None
                ws.close()
            if not self._stop_ev.is_set():
                self._stop_ev.wait(timeout=backoff)
                backoff = min(backoff * 2.0, 30.0)

    # ---- Transport 标准接口 ----

    def ensure_connected(self) -> tuple:
        if not self.bot_id or not self.secret:
            return False, 'missing_credentials'
        if not (self._thread and self._thread.is_alive()):
            self.start()
        if self._connected.is_set():
            return True, 'online'
        ok = self.wait_connected(timeout=8.0)
        return ok, 'reconnected:wecom_ws' if ok else f'disconnected:{self._last_error}'

    def list_chats(self, limit: int = 40) -> list:
        with self._lock:
            chats = sorted(self._chats.values(), key=lambda c: c.last_msg_ts, reverse=True)
            return list(chats[:limit])

    def list_messages(self, chat_id: str, limit: int = 30) -> list:
        with self._lock:
            msgs = list(self._messages.get(chat_id, ()))
        msgs.sort(key=lambda m: (m.created_at, m.id))
        return msgs[-limit:]

    def send(self, chat_id: str, *, text: str = None, file: str = None, key: str,
             options: ReplyOptions = None) -> SendResult:
        if not self._connected.is_set():
            ok, detail = self.ensure_connected()
            if not ok:
                raise RuntimeError(f'wecom_aibot 未连接: {detail}')
        with self._lock:
            ws = self._ws
        if ws is None:
            raise RuntimeError('wecom_aibot WebSocket 未就绪')

        content = text if text is not None else f'已生成文件：{Path(file).name}（当前企微长连接暂以文本通知路径：{file}）'
        reply_to = options.reply_to_msg_id if options else ''
        req_id = ''
        if reply_to:
            with self._lock:
                entry = self._req_ids.get(reply_to)
                req_id = entry[0] if entry else ''

        if req_id:
            stream_id = (options.stream_id if options and options.stream_id else f's_{uuid.uuid4().hex[:12]}')
            is_final = options.is_final if options is not None else True
            frame = {
                'cmd': 'aibot_respond_msg',
                'headers': {'req_id': req_id},
                'body': {
                    'msgtype': 'stream',
                    'stream': {
                        'id': stream_id,
                        'finish': bool(is_final),
                        'content': content,
                    },
                },
            }
            ws.send_text(json.dumps(frame, ensure_ascii=False))
            if is_final:
                with self._lock:
                    self._req_ids.pop(reply_to, None)
            return SendResult(state='sent', msg_id=stream_id, raw=frame)

        # 无回调 req_id 时走主动推送 aibot_send_msg
        push_req = f'send_{uuid.uuid4().hex[:12]}'
        frame = {
            'cmd': 'aibot_send_msg',
            'headers': {'req_id': push_req},
            'body': {
                'chatid': chat_id,
                'msgtype': 'markdown',
                'markdown': {'content': content},
            },
        }
        ws.send_text(json.dumps(frame, ensure_ascii=False))
        return SendResult(state='sent', msg_id=push_req, raw=frame)

    def status(self, state=None) -> dict:
        return {
            'platform': self.platform,
            'identity_mode': self.identity_mode,
            'ws_url': self.ws_url,
            'configured': bool(self.bot_id and self.secret),
            'connected': self._connected.is_set(),
            'last_error': self._last_error,
        }
