"""企业微信个人号协议网关传输插件(wecom_gateway, identity_mode='personal'):
适配 wecom-protocol-gateway 规范(HTTP API + HMAC-SHA256 Webhook 实时回调),
支持手机/桌面企业微信正常使用、后台 wx-twin 独立监听并以本人企业微信身份收发消息(与 lark-twin / agent-wechat 一致)。

协议要点(纯 Python 标准库, 零第三方依赖):
- 鉴权请求头: X-App-Key / X-App-Secret
- 注册回调: POST /device/callback {"device_id", "callback_url"}
- 接收回调: 本地 ThreadingHTTPServer 监听 /hook, 按 X-Signature = hex(HMAC-SHA256(webhook_secret, raw_body)) 验签
- 会话寻址: 私聊 S:<uin>, 群聊 R:<roomid>
- 发送消息: POST /v1/wecom/msg/send_text (以及 send_image / send_file)
"""
import hashlib
import hmac
import json
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from ...models import Chat, Mentions, Message, Quote, ReplyOptions, SendResult
from .base import Transport

KV_NS = 'transport:wecom_gateway'
_IMAGE_EXTS = {'.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp'}
_MSG_TYPE_MAP = {
    2: 1,    # 文本
    1: 1,
    5: 3,    # 图片
    6: 34,   # 语音
    8: 49,   # 文件/应用
}


def compute_webhook_signature(secret: str, raw_body: bytes) -> str:
    return hmac.new(secret.encode('utf-8'), raw_body, hashlib.sha256).hexdigest()


def verify_webhook_signature(secret: str, raw_body: bytes, header_sig: str) -> bool:
    if not secret:
        return True
    if not header_sig:
        return False
    expected = compute_webhook_signature(secret, raw_body)
    return hmac.compare_digest(expected.lower(), header_sig.strip().lower())


def parse_gateway_events(payload: dict, owner_uin: str = '') -> list:
    """解析网关 Webhook 推送(notify_type 11010 单条 / 11013 批量)为 list[(Chat, Message)]。"""
    notify_type = payload.get('notify_type')
    if notify_type is not None and int(notify_type) not in (11010, 11013):
        return []
    raw_items = []
    if isinstance(payload.get('messages'), list):
        raw_items = payload['messages']
    elif isinstance(payload.get('message'), dict):
        raw_items = [payload['message']]
    elif isinstance(payload.get('data'), dict):
        raw_items = [payload['data']]
    else:
        return []

    out = []
    owner = str(owner_uin or '').strip()
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        sender = str(item.get('sender') or item.get('sender_id') or item.get('from') or '').strip()
        receiver = str(item.get('receiver') or item.get('to') or '').strip()
        roomid = str(item.get('roomid') or item.get('room_id') or '').strip()
        conv_id = str(item.get('conversation_id') or '').strip()

        is_group = bool((roomid and roomid != '0') or conv_id.startswith('R:'))
        if not conv_id:
            if is_group:
                conv_id = f'R:{roomid}'
            else:
                peer = receiver if (owner and sender == owner and receiver) else sender
                conv_id = f'S:{peer}' if peer else ''
        if not conv_id:
            continue

        is_self = bool(item.get('is_self')) or (bool(owner) and sender == owner) or item.get('direction') == 'outgoing'
        direction = 'outgoing' if is_self else 'incoming'
        raw_mtype = int(item.get('msg_type') or item.get('type') or 2)
        msg_type = _MSG_TYPE_MAP.get(raw_mtype, raw_mtype)
        body = str(item.get('content') or item.get('text') or '')
        mid = str(item.get('msgid') or item.get('msg_id') or item.get('seq') or uuid.uuid4().hex)
        ts_val = item.get('send_time') or item.get('create_time') or item.get('timestamp') or time.time()
        created_at = float(ts_val) / 1000.0 if float(ts_val) > 1e12 else float(ts_val)

        at_list = tuple(str(u) for u in (item.get('at_list') or item.get('mentions') or []) if str(u))
        self_at = bool(item.get('at_me')) or (bool(owner) and owner in at_list)
        all_at = bool(item.get('at_all')) or ('all' in at_list)
        mentions = Mentions(self_mentioned=self_at, all_mentioned=all_at, user_ids=at_list)

        q_raw = item.get('quote')
        quote = None
        if isinstance(q_raw, dict):
            q_sender = str(q_raw.get('sender') or q_raw.get('sender_id') or '')
            q_dir = 'outgoing' if (owner and q_sender == owner) else str(q_raw.get('direction') or 'incoming')
            quote = Quote(
                sender_id=q_sender,
                sender_name=str(q_raw.get('sender_name') or q_sender),
                direction=q_dir,
                text=str(q_raw.get('content') or q_raw.get('text') or '').strip(),
                msg_id=str(q_raw.get('msgid') or q_raw.get('msg_id') or ''),
                server_id=str(q_raw.get('seq') or q_raw.get('server_id') or ''),
            )

        sender_name = str(item.get('sender_name') or ('本人' if is_self else sender))
        chat_name = str(item.get('room_name') or item.get('chat_name') or (conv_id if is_group else sender_name))

        msg = Message(
            id=mid, chat_id=conv_id, created_at=created_at,
            direction=direction, sender_id=sender, sender_name=sender_name,
            msg_type=msg_type, body=body, server_id=mid,
            quote=quote, mentions=mentions, raw=item,
        )
        chat = Chat(
            id=conv_id, name=chat_name, kind='group' if is_group else 'direct',
            category='wecom', last_msg_id=mid, last_msg_ts=created_at, raw=item,
        )
        out.append((chat, msg))
    return out


class WecomGatewayTransport(Transport):
    name = 'wecom_gateway'
    description = '企业微信个人号协议网关(多端并存, HTTP API + HMAC Webhook 回调, 以本人企微身份收发)'
    platform = 'wecom'
    identity_mode = 'personal'
    poll_hint = 0.5
    config = {
        'wecom_gw_url': '',
        'wecom_gw_app_key': '',
        'wecom_gw_app_secret': '',
        'wecom_gw_device_id': '',
        'wecom_gw_owner_uin': '',
        'wecom_gw_webhook_secret': '',
        'wecom_gw_listen_host': '127.0.0.1',
        'wecom_gw_listen_port': 18799,
        'wecom_gw_callback_url': '',
        'wecom_gw_history_limit': 100,
    }

    def __init__(self, cfg: dict):
        super().__init__(cfg)
        saved = self._load_saved(cfg)
        self.base_url = str(cfg.get('wecom_gw_url') or saved.get('base_url') or '').strip().rstrip('/')
        self.app_key = str(cfg.get('wecom_gw_app_key') or saved.get('app_key') or '').strip()
        self.app_secret = str(cfg.get('wecom_gw_app_secret') or saved.get('app_secret') or '').strip()
        self.device_id = str(cfg.get('wecom_gw_device_id') or saved.get('device_id') or '').strip()
        self.owner_uin = str(cfg.get('wecom_gw_owner_uin') or cfg.get('wecom_owner_id') or saved.get('owner_uin') or '').strip()
        self.webhook_secret = str(cfg.get('wecom_gw_webhook_secret') or saved.get('webhook_secret') or '').strip()
        self.listen_host = str(cfg.get('wecom_gw_listen_host') or '127.0.0.1').strip()
        self.listen_port = int(cfg.get('wecom_gw_listen_port', 18799))
        self.callback_url = str(cfg.get('wecom_gw_callback_url') or saved.get('callback_url') or '').strip()
        self.history_limit = max(20, int(cfg.get('wecom_gw_history_limit', 100)))
        # 把恢复出的 owner_uin 同步回 cfg, 方便 Comms.effective_owner_id 读取
        if self.owner_uin and not cfg.get('wecom_gw_owner_uin'):
            cfg['wecom_gw_owner_uin'] = self.owner_uin

        self._lock = threading.Lock()
        self._chats = {}
        self._messages = {}
        self._server = None
        self._thread = None
        self.bound_port = 0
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

    def _save_session(self, state, data: dict):
        if state is not None:
            state.plugin_set(KV_NS, 'session', data)
        elif self.cfg.get('data_dir'):
            from ...state import State
            st = State(self.cfg['data_dir'])
            try:
                st.plugin_set(KV_NS, 'session', data)
            finally:
                st.close()

    def login(self, state=None, *, url: str = '', app_key: str = '', app_secret: str = '',
              callback_url: str = '', poll_interval: float = 1.5, timeout: float = 180.0,
              on_qrcode=None) -> dict:
        """一步扫码登录企业微信个人号网关:
        只需提供网关地址(url), 自动获取登录二维码、轮询等待企微 App 扫码确认,
        成功后自动把 device_id / owner_uin / webhook_secret 持久化到本地 plugin_kv, 免手填环境变量。"""
        if url:
            self.base_url = url.strip().rstrip('/')
        if app_key:
            self.app_key = app_key.strip()
        if app_secret:
            self.app_secret = app_secret.strip()
        if callback_url:
            self.callback_url = callback_url.strip()
        if not self.base_url:
            raise ValueError('请提供企微协议网关地址: wxtwin --transport wecom_gateway login --url http://<网关地址>')

        # 1) 获取扫码登录二维码
        qr_res = self._post_json('/v1/wecom/login/qrcode', {}, timeout=20.0)
        qdata = qr_res.get('data') if isinstance(qr_res.get('data'), dict) else qr_res
        login_key = str(qdata.get('login_key') or qdata.get('uuid') or qdata.get('key') or qdata.get('device_id') or '')
        qr_url = str(qdata.get('qrcode_url') or qdata.get('qr_url') or qdata.get('url') or '')
        if on_qrcode:
            on_qrcode(qr_url, qdata)
        else:
            print('请使用企业微信 App 扫码登录:', qr_url or json.dumps(qdata, ensure_ascii=False), flush=True)

        # 2) 轮询登录状态直至成功
        deadline = time.monotonic() + float(timeout)
        while time.monotonic() < deadline:
            chk = self._post_json('/v1/wecom/login/check', {'login_key': login_key, 'uuid': login_key}, timeout=20.0)
            cdata = chk.get('data') if isinstance(chk.get('data'), dict) else chk
            st_text = str(cdata.get('status') or chk.get('status') or '').lower()
            if st_text in ('success', 'logged_in', 'confirmed', 'ok') or cdata.get('device_id'):
                self.device_id = str(cdata.get('device_id') or login_key)
                self.owner_uin = str(cdata.get('owner_uin') or cdata.get('uin') or cdata.get('userid') or '')
                if cdata.get('webhook_secret'):
                    self.webhook_secret = str(cdata['webhook_secret'])
                session = {
                    'base_url': self.base_url,
                    'app_key': self.app_key,
                    'app_secret': self.app_secret,
                    'device_id': self.device_id,
                    'owner_uin': self.owner_uin,
                    'webhook_secret': self.webhook_secret,
                    'callback_url': self.callback_url,
                }
                self._save_session(state, session)
                if self.owner_uin:
                    self.cfg['wecom_gw_owner_uin'] = self.owner_uin
                return {'ok': True, 'device_id': self.device_id, 'owner_uin': self.owner_uin}
            if st_text in ('expired', 'cancelled', 'failed'):
                raise RuntimeError(f'扫码登录失败: {st_text}')
            time.sleep(poll_interval)
        raise TimeoutError('等待企业微信扫码登录超时')

    # ---- HTTP API 客户端 ----

    def _post_json(self, path: str, body: dict, timeout: float = 30.0) -> dict:
        if not self.base_url:
            raise RuntimeError('wecom_gateway 缺少 WXTWIN_WECOM_GW_URL')
        url = f'{self.base_url}{path}'
        data = json.dumps(body, ensure_ascii=False).encode('utf-8')
        headers = {'Content-Type': 'application/json'}
        if self.app_key:
            headers['X-App-Key'] = self.app_key
        if self.app_secret:
            headers['X-App-Secret'] = self.app_secret
        req = urllib.request.Request(url, data=data, headers=headers, method='POST')
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode('utf-8', errors='replace').strip()
            return json.loads(raw) if raw else {}

    def register_callback(self, callback_url: str = '') -> dict:
        target = callback_url or self.callback_url
        if not target or not self.device_id:
            return {}
        return self._post_json('/device/callback', {'device_id': self.device_id, 'callback_url': target}, timeout=15.0)

    # ---- 本地 Webhook 服务器 ----

    def _ingest_payload(self, payload: dict) -> int:
        events = parse_gateway_events(payload, owner_uin=self.owner_uin)
        count = 0
        with self._lock:
            for chat, msg in events:
                self._chats[chat.id] = chat
                buf = self._messages.setdefault(chat.id, deque(maxlen=self.history_limit))
                if not any(m.id == msg.id for m in buf):
                    buf.append(msg)
                    count += 1
        return count

    def _make_handler(self):
        transport = self

        class _HookHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get('Content-Length') or 0)
                raw = self.rfile.read(length) if length > 0 else b''
                sig = self.headers.get('X-Signature', '')
                if not verify_webhook_signature(transport.webhook_secret, raw, sig):
                    self.send_response(403)
                    self.end_headers()
                    self.wfile.write(b'{"code":403,"msg":"invalid signature"}')
                    return
                try:
                    payload = json.loads(raw.decode('utf-8')) if raw else {}
                    accepted = transport._ingest_payload(payload)
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.end_headers()
                    self.wfile.write(json.dumps({'code': 0, 'accepted': accepted}).encode('utf-8'))
                except Exception as exc:
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(json.dumps({'code': 400, 'error': str(exc)}).encode('utf-8'))

            def do_GET(self):
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(b'{"ok":true,"transport":"wecom_gateway"}')

            def log_message(self, format, *args):
                pass

        return _HookHandler

    def start(self):
        if self._server is not None:
            return
        self._server = ThreadingHTTPServer((self.listen_host, self.listen_port), self._make_handler())
        self.bound_port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, name='wecom-gw-hook', daemon=True)
        self._thread.start()
        if self.callback_url and self.base_url and self.device_id:
            try:
                self.register_callback(self.callback_url)
            except Exception as exc:
                self._last_error = f'register_callback:{type(exc).__name__}: {exc}'

    def stop(self):
        srv = self._server
        self._server = None
        if srv is not None:
            srv.shutdown()
            srv.server_close()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)

    # ---- Transport 标准接口 ----

    def ensure_connected(self) -> tuple:
        if not self.base_url or not self.device_id:
            return False, 'missing_gateway_config'
        if self._server is None:
            self.start()
        return True, 'online'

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
        if not self.device_id:
            raise RuntimeError('wecom_gateway 缺少 WXTWIN_WECOM_GW_DEVICE_ID')
        if text is not None:
            body = {
                'device_id': self.device_id,
                'conversation_id': chat_id,
                'content': text,
            }
            res = self._post_json('/v1/wecom/msg/send_text', body, timeout=60.0)
        else:
            p = Path(file)
            endpoint = '/v1/wecom/msg/send_image' if p.suffix.lower() in _IMAGE_EXTS else '/v1/wecom/msg/send_file'
            try:
                res = self._post_json(endpoint, {
                    'device_id': self.device_id,
                    'conversation_id': chat_id,
                    'file_path': str(p),
                    'file_name': p.name,
                }, timeout=120.0)
            except (urllib.error.URLError, OSError):
                # 若网关未启用本地路径上传接口, 降级文本通知文件路径
                res = self._post_json('/v1/wecom/msg/send_text', {
                    'device_id': self.device_id,
                    'conversation_id': chat_id,
                    'content': f'已生成文件：{p.name}（路径：{p}）',
                }, timeout=60.0)

        data = res.get('data') if isinstance(res.get('data'), dict) else {}
        mid = str(res.get('msgid') or res.get('msg_id') or data.get('msgid') or data.get('msg_id') or '')
        return SendResult(state='sent', msg_id=mid, server_id=mid, raw=res)

    def status(self, state=None) -> dict:
        return {
            'platform': self.platform,
            'identity_mode': self.identity_mode,
            'gateway_url': self.base_url,
            'configured': bool(self.base_url and self.device_id),
            'webhook_listening': self._server is not None,
            'listen_addr': f'{self.listen_host}:{self.bound_port or self.listen_port}',
            'signature_enforced': bool(self.webhook_secret),
            'last_error': self._last_error,
        }
