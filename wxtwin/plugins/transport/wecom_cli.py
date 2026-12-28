"""企业微信官方开源 CLI (@wecom/cli v1.3+ / WecomTeam/wecom-cli) 传输协议插件。
严格对齐 wecom-cli 1.3.6 实际命令与 Schema:
- 鉴权检查: wecom-cli auth show (纯文本 Status: authorized / Bot ID: ...)
- 扫码登录: wecom-cli auth init --noninteractive --no-browser --output-qrcode ...
- 会话列表: wecom-cli message aibot sessions list (+ 可选 chat groups list)
- 消息拉取: wecom-cli chat messages list --chat-id <id> --begin-time <t1> --end-time <t2>
- 发送消息: wecom-cli message aibot send --chat-id <id> --msg-type markdown --markdown '{"content": "..."}'
"""
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from ...models import Chat, Mentions, Message, ReplyOptions, SendResult
from .base import Transport

_BOT_ID_RE = re.compile(r'Bot\s*ID:\s*(\S+)', re.IGNORECASE)


def _parse_ts(val) -> float:
    if isinstance(val, (int, float)):
        return float(val) / 1000.0 if val > 1e12 else float(val)
    s = str(val or '').strip()
    if not s:
        return 0.0
    if s.isdigit():
        n = float(s)
        return n / 1000.0 if n > 1e12 else n
    # wecom-cli 返回本地时间 'YYYY-MM-DD HH:MM:SS'
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y/%m/%d %H:%M:%S'):
        try:
            return datetime.datetime.strptime(s, fmt).timestamp()
        except ValueError:
            pass
    try:
        return datetime.datetime.fromisoformat(s.replace('Z', '+00:00')).timestamp()
    except ValueError:
        return 0.0


def _extract_body(raw: dict) -> tuple:
    mtype = str(raw.get('msg_type') or raw.get('msgtype') or 'text').lower()
    if mtype == 'text':
        text_obj = raw.get('text')
        content = text_obj.get('content', '') if isinstance(text_obj, dict) else (raw.get('content') or raw.get('body') or '')
        return 1, str(content)
    if mtype == 'markdown':
        md_obj = raw.get('markdown')
        content = md_obj.get('content', '') if isinstance(md_obj, dict) else (raw.get('content') or '')
        return 1, str(content)
    if mtype == 'mixed':
        parts = []
        for item in (raw.get('mixed') or {}).get('items') or []:
            it = str(item.get('msg_type') or '').lower()
            if it == 'text':
                parts.append(str((item.get('text') or {}).get('content') or ''))
            elif it == 'image':
                parts.append('[图片]')
        return 49, '\n'.join(p for p in parts if p)
    if mtype == 'file':
        fname = str((raw.get('file') or {}).get('file_name') or '')
        return 49, f'[文件 {fname}]'.strip() if fname else '[文件]'
    if mtype == 'image':
        return 3, ''
    if mtype == 'voice':
        return 34, '[语音]'
    if mtype == 'video':
        return 43, '[视频]'
    return 1, str(raw.get('content') or raw.get('body') or '')


def parse_wecom_cli_chat(raw: dict) -> Chat:
    cid = str(raw.get('chat_id') or raw.get('chatid') or raw.get('id') or '')
    ctype = str(raw.get('chat_type') or raw.get('chattype') or raw.get('kind') or 'group').lower()
    kind = 'group' if ctype in ('group', 'chatroom') else 'direct'
    last_time_str = str(raw.get('last_msg_time') or (raw.get('last_message') or {}).get('create_time') or '')
    last_ts = _parse_ts(last_time_str or raw.get('updated_at'))
    explicit_mid = str((raw.get('last_message') or {}).get('msgid') or '')
    last_mid = explicit_mid or (f'{cid}@{last_time_str}' if last_time_str else '')
    return Chat(
        id=cid,
        name=str(raw.get('chat_name') or raw.get('name') or raw.get('displayName') or cid),
        kind=kind,
        category='wecom',
        last_msg_id=last_mid,
        last_msg_ts=last_ts,
        raw=raw,
    )


def _body_mentions_token(body: str, names) -> bool:
    """严格匹配独立的 @<name> 提及, 拒绝邮箱(a@b.com)与 @其他人。"""
    if not body:
        return False
    for name in names:
        n = str(name or '').strip()
        if not n:
            continue
        pat = re.compile(r'(?:^|[\s\u2005])@' + re.escape(n) + r'(?:$|[\s\u2005,:：，.!！?？])', re.IGNORECASE)
        if pat.search(body):
            return True
    return False


def parse_wecom_cli_message(raw: dict, default_chat_id: str = '', bot_id: str = '',
                          chat_kind: str = 'direct', bot_name: str = '') -> Message:
    cid = str(raw.get('chat_id') or raw.get('chatid') or default_chat_id)
    sender = raw.get('from') if isinstance(raw.get('from'), dict) else {}
    sender_id = str(raw.get('userid') or sender.get('userid') or raw.get('sender_id') or '')
    sender_name = str(raw.get('user_name') or sender.get('name') or raw.get('sender_name') or sender_id)
    send_time = str(raw.get('send_time') or raw.get('create_time') or raw.get('createdAt') or '')
    created_at = _parse_ts(send_time)
    msg_type, body = _extract_body(raw)

    explicit_id = str(raw.get('msgid') or raw.get('id') or '')
    if explicit_id:
        mid = explicit_id
    else:
        fp = f'{cid}|{send_time}|{sender_id}|{msg_type}|{body}'
        mid = 'wc_' + hashlib.sha256(fp.encode('utf-8')).hexdigest()[:24]

    is_bot_self = bool(bot_id and sender_id == bot_id)
    sender_type = str(raw.get('sender_type') or raw.get('from_type') or sender.get('type') or '').lower()
    if is_bot_self or sender_type in ('bot', 'aibot'):
        direction = 'outgoing'
    elif raw.get('direction'):
        direction = str(raw['direction'])
    elif not bot_id:
        # bot_id 缺失时禁止静默把未知发送者标为 incoming(防止 auth show 失败导致自问自答)
        direction = 'unknown'
    else:
        direction = 'incoming'

    mentions_raw = raw.get('mentions') if isinstance(raw.get('mentions'), dict) else {}
    raw_uids = (
        mentions_raw.get('userIds')
        or raw.get('at_list')
        or raw.get('mentioned_list')
        or ()
    )
    user_ids = tuple(str(u) for u in raw_uids if str(u))
    all_mentioned = bool(mentions_raw.get('all') or '@all' in user_ids or 'all' in user_ids)
    bot_names = [n.strip() for n in str(bot_name or '').split(',') if n.strip()]
    self_mentioned = bool(
        mentions_raw.get('self')
        or raw.get('at_me')
        or (bot_id and bot_id in user_ids)
        or (chat_kind == 'group' and _body_mentions_token(body, [*bot_names, bot_id]))
    )
    mentions = Mentions(
        self_mentioned=self_mentioned,
        all_mentioned=all_mentioned,
        user_ids=user_ids,
    )
    return Message(
        id=mid, chat_id=cid, created_at=created_at,
        direction=direction, sender_id=sender_id, sender_name=sender_name,
        msg_type=msg_type, body=body, server_id=mid,
        mentions=mentions, raw=raw,
    )


class WecomCliTransport(Transport):
    name = 'wecom_cli'
    description = '企业微信官方 CLI (@wecom/cli): 扫码绑定机器人收发单聊/群聊消息'
    platform = 'wecom'
    identity_mode = 'bot'
    config = {
        'wecom_cli_bin': 'wecom-cli',
        'wecom_cli_config_dir': '',
        'wecom_cli_lookback_hours': 24,
        'wecom_cli_include_groups': False,
        'wecom_cli_bot_id': '',
        'wecom_cli_bot_name': '',
    }

    def __init__(self, cfg: dict):
        super().__init__(cfg)
        self.bin = str(cfg.get('wecom_cli_bin') or 'wecom-cli')
        self.lookback_hours = max(1, int(cfg.get('wecom_cli_lookback_hours', 24)))
        self.include_groups = bool(cfg.get('wecom_cli_include_groups', False))
        self.env = dict(os.environ)
        if cfg.get('wecom_cli_config_dir'):
            self.env['WECOM_CLI_CONFIG_DIR'] = str(cfg['wecom_cli_config_dir'])
        self.bot_id = str(cfg.get('wecom_cli_bot_id') or '').strip()
        self.bot_name = str(cfg.get('wecom_cli_bot_name') or '').strip()
        self._bot_id_warned = False
        self._chat_kinds = {}

    def _run_text(self, *args, timeout=60) -> str:
        out = subprocess.check_output([self.bin, *args], timeout=timeout, stderr=subprocess.DEVNULL, env=self.env)
        return out.decode('utf-8', errors='replace').strip()

    def _run(self, *args, timeout=60) -> dict:
        text = self._run_text(*args, timeout=timeout)
        return json.loads(text) if text else {}

    def _time_window(self) -> tuple:
        now = datetime.datetime.now()
        begin = (now - datetime.timedelta(hours=self.lookback_hours)).strftime('%Y-%m-%d %H:%M:%S')
        # 结束时间向后宽容 2 分钟, 避免本机与企微服务轻微时钟偏差漏拉最新消息
        end = (now + datetime.timedelta(minutes=2)).strftime('%Y-%m-%d %H:%M:%S')
        return begin, end

    def ensure_connected(self) -> tuple:
        if not shutil.which(self.bin):
            return False, f'missing_binary:{self.bin}'
        try:
            text = self._run_text('auth', 'show', timeout=10)
            m = _BOT_ID_RE.search(text)
            if m:
                self.bot_id = m.group(1).strip()
            if 'authorized' in text.lower():
                return True, 'online'
            return False, 'unauthorized'
        except Exception as exc:
            return False, f'auth_error:{type(exc).__name__}'

    def login(self, state=None, **kwargs) -> dict:
        """企业微信官方 CLI 扫码登录: 直接调用 `wecom-cli auth init`。"""
        if not shutil.which(self.bin):
            raise RuntimeError('未安装 wecom-cli，请先执行: npm install -g --registry=https://registry.npmjs.org @wecom/cli')
        subprocess.run([self.bin, 'auth', 'init'], env=self.env, check=True)
        ok, detail = self.ensure_connected()
        return {'ok': ok, 'detail': detail, 'bot_id': self.bot_id}

    def list_chats(self, limit: int = 40) -> list:
        chats = {}
        res = self._run('message', 'aibot', 'sessions', 'list', timeout=30)
        for raw in res.get('sessions') or []:
            c = parse_wecom_cli_chat(raw)
            if c.id:
                chats[c.id] = c
                self._chat_kinds[c.id] = c.kind
        if self.include_groups:
            begin, end = self._time_window()
            gres = self._run('chat', 'groups', 'list', '--begin-time', begin, '--end-time', end, timeout=30)
            for raw in gres.get('chats') or []:
                c = parse_wecom_cli_chat(raw)
                if c.id and c.id not in chats:
                    chats[c.id] = c
                    self._chat_kinds[c.id] = c.kind
        ordered = sorted(chats.values(), key=lambda c: c.last_msg_ts, reverse=True)
        return ordered[:limit]

    def list_messages(self, chat_id: str, limit: int = 30) -> list:
        if not self.bot_id:
            self.ensure_connected()
        if not self.bot_id and not self._bot_id_warned:
            self._bot_id_warned = True
            print(
                '警告: wecom_cli 未获取到 bot_id(auth show 失败或未返回 Bot ID)，'
                '无法仅凭 sender_id 识别机器人自发消息；未标注 direction 的消息将按 unknown 处理并依赖 sent_messages 账本防自回',
                file=sys.stderr,
                flush=True,
            )
        begin, end = self._time_window()
        res = self._run(
            'chat', 'messages', 'list',
            '--chat-id', chat_id,
            '--begin-time', begin,
            '--end-time', end,
            timeout=30,
        )
        kind = self._chat_kinds.get(chat_id, 'direct')
        msgs = [
            parse_wecom_cli_message(
                m, default_chat_id=chat_id, bot_id=self.bot_id,
                chat_kind=kind, bot_name=self.bot_name,
            )
            for m in (res.get('messages') or [])
        ]
        msgs.sort(key=lambda m: (m.created_at, m.id))
        return msgs[-limit:]

    def send(self, chat_id: str, *, text: str = None, file: str = None, key: str,
             options: ReplyOptions = None) -> SendResult:
        content = text if text is not None else f'已生成文件：`{Path(file).name}`（本地路径：`{file}`）'
        try:
            res = self._run(
                'message', 'aibot', 'send',
                '--chat-id', chat_id,
                '--msg-type', 'markdown',
                '--markdown', json.dumps({'content': content}, ensure_ascii=False),
                timeout=60,
            )
        except subprocess.TimeoutExpired:
            # 超时时消息可能已实际发出, 不再盲目二次重发
            raise
        except (subprocess.SubprocessError, ValueError, OSError):
            res = self._run(
                'message', 'send',
                '--chat-id', chat_id,
                '--msg-type', 'text',
                '--text', json.dumps({'content': content[:2048]}, ensure_ascii=False),
                timeout=60,
            )
        mid = str(res.get('msgid') or res.get('id') or '')
        return SendResult(state='sent', msg_id=mid, server_id=mid, raw=res)

    def status(self, state=None) -> dict:
        installed = bool(shutil.which(self.bin))
        ok, detail = self.ensure_connected() if installed else (False, 'not_installed')
        return {
            'platform': self.platform,
            'identity_mode': self.identity_mode,
            'bin': self.bin,
            'installed': installed,
            'authenticated': ok,
            'bot_id': self.bot_id,
            'detail': detail,
        }
