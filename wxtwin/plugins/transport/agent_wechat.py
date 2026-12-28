"""agent-wechat 传输协议插件: 全项目唯一知道 `wx` CLI 命令与原始 JSON 字段的地方。
职责严格限定在协议翻译、消息收发、引用降级与账号断连恢复, 不含任何上层业务语义。"""
import datetime
import hashlib
import json
import os
import signal
import subprocess
import threading
import time

from ...models import Chat, Mentions, Message, Quote, ReplyOptions, SendResult
from .base import Transport

OK_STATES = ('accepted', 'succeeded', 'sent', 'delivered')
_EVENT_INITIAL_BACKOFF = 1.0
_EVENT_HEALTHY_GRACE = 0.25
_EVENT_STABLE_RESET = 10.0


def parse_event_line(line: str):
    """解析 `wx events watch --json` 单行 NDJSON 事件。
    返回 {'cursor', 'kind', 'thread_id', 'direction', 'origin', 'is_message'} 或 None(空行/非法 JSON)。
    实测 schema (wx 3.5.0):
      {"cursor":"21191","kind":"message.committed",
       "data":{"direction":"incoming","messageId":"...","origin":"live","threadId":"...@chatroom"}}
    非 message.committed 事件仍保留 cursor 以便断线续传, 但 is_message=False。"""
    raw = (line or '').strip()
    if not raw:
        return None
    try:
        obj = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(obj, dict):
        return None
    raw_cursor = obj.get('cursor')
    cursor = '' if raw_cursor is None else str(raw_cursor).strip()
    kind = str(obj.get('kind') or '').strip()
    data = obj.get('data') if isinstance(obj.get('data'), dict) else {}
    thread_id = str(data.get('threadId') or '').strip()
    direction = str(data.get('direction') or '').strip()
    origin = str(data.get('origin') or '').strip()
    # local_send 为本机 wx daemon API 刚发出的回声; 手机/PC 本人发送仍为 live, 必须放行给上层判定
    is_message = (kind == 'message.committed' and origin != 'local_send')
    return {
        'cursor': cursor,
        'kind': kind,
        'thread_id': thread_id,
        'direction': direction,
        'origin': origin,
        'is_message': is_message,
    }


def parse_iso_ts(raw: str) -> float:
    if not raw:
        return 0.0
    return datetime.datetime.fromisoformat(raw.replace('Z', '+00:00')).timestamp()


def _parse_quote(raw) -> Quote:
    if not isinstance(raw, dict):
        return None
    return Quote(
        sender_id=str(raw.get('senderId') or ''),
        sender_name=str(raw.get('senderName') or ''),
        direction=str(raw.get('direction') or ''),
        text=str(raw.get('embeddedText') or raw.get('body') or '').strip(),
        msg_id=str(raw.get('messageId') or ''),
        server_id=str(raw.get('serverId') or ''),
    )


def _parse_mentions(raw) -> Mentions:
    if not isinstance(raw, dict):
        return Mentions()
    return Mentions(
        self_mentioned=bool(raw.get('self')),
        all_mentioned=bool(raw.get('all')),
        user_ids=tuple(str(u) for u in (raw.get('userIds') or []) if str(u)),
    )


def parse_chat(raw: dict) -> Chat:
    cls = raw.get('classification') or {}
    last = raw.get('lastMessage') or {}
    return Chat(
        id=str(raw.get('id') or ''),
        name=str(raw.get('displayName') or raw.get('id') or ''),
        kind=str(raw.get('kind') or ''),
        category=str(cls.get('category') or ''),
        last_msg_id=str(last.get('id') or ''),
        last_msg_ts=parse_iso_ts(last.get('createdAt') or ''),
        raw=raw,
    )


def parse_message(raw: dict) -> Message:
    return Message(
        id=str(raw.get('id') or ''),
        chat_id=str(raw.get('threadId') or raw.get('peerId') or ''),
        created_at=parse_iso_ts(raw.get('createdAt') or ''),
        direction=str(raw.get('direction') or ''),
        sender_id=str(raw.get('senderId') or ''),
        sender_name=str(raw.get('senderName') or ''),
        msg_type=int(raw.get('type') or 0),
        body=str(raw.get('body') or ''),
        server_id=str(raw.get('serverId') or ''),
        quote=_parse_quote(raw.get('quote')),
        mentions=_parse_mentions(raw.get('mentions')),
        raw=raw,
    )


def extract_sent_ids(result: dict) -> tuple:
    if not isinstance(result, dict):
        return '', ''
    nested = result.get('result') if isinstance(result.get('result'), dict) else {}
    msg = result.get('message') if isinstance(result.get('message'), dict) else {}
    msg_id = (
        result.get('messageId') or result.get('msgId')
        or nested.get('messageId') or nested.get('msgId')
        or msg.get('id') or ''
    )
    server_id = result.get('serverId') or nested.get('serverId') or msg.get('serverId') or ''
    return str(msg_id or ''), str(server_id or '')


class AgentWechatTransport(Transport):
    name = 'agent_wechat'
    description = '个人微信: 基于本机 agent-wechat (wx CLI) 的传输协议适配'
    platform = 'wechat'
    identity_mode = 'personal'
    config = {
        'wx_bin': '/opt/homebrew/bin/wx',
        'account': 'me',
        'wx_events_enabled': True,
        'wx_events_debounce': 0.1,
        'wx_events_backoff_max': 30.0,
    }

    def __init__(self, cfg: dict):
        super().__init__(cfg)
        self.bin = cfg.get('wx_bin') or '/opt/homebrew/bin/wx'
        self.account = cfg.get('account') or 'me'
        self.env = dict(os.environ)
        # 本机 daemon 走 127.0.0.1, 必须绕开系统代理
        for k in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy'):
            self.env.pop(k, None)
        self.env['NO_PROXY'] = self.env['no_proxy'] = '127.0.0.1,localhost'

        self._events_enabled = bool(cfg.get('wx_events_enabled', True))
        self._debounce_sec = max(0.0, float(cfg.get('wx_events_debounce', 0.1)))
        self._backoff_max = max(1.0, float(cfg.get('wx_events_backoff_max', 30.0)))
        self._ev_lock = threading.Lock()
        self._ev_wakeup = threading.Event()
        self._ev_stop = threading.Event()
        self._ev_thread = None
        self._ev_proc = None
        self._ev_connected = False
        self._ev_cursor = ''
        self._ev_pending_chats = set()
        self._ev_pending_any = False
        self._ev_last_event_at = 0.0
        self._ev_reconnects = 0
        self._ev_last_error = ''
        self._ev_first_checked = threading.Event()

    def _run(self, *args, timeout=100) -> dict:
        out = subprocess.check_output(
            [self.bin, '--json', '--account', self.account, *args],
            timeout=timeout, stderr=subprocess.DEVNULL, env=self.env,
        )
        return json.loads(out)

    def account_status(self) -> dict:
        return self._run('accounts', 'get', self.account, timeout=15)

    def ensure_connected(self) -> tuple:
        info = self.account_status()
        if info.get('authenticated') and info.get('connection') == 'online':
            return True, 'online'
        res = self._run('accounts', 'connect', timeout=30)
        ok = res.get('state') in ('succeeded', 'online') or bool(res.get('authenticated'))
        return ok, f'reconnected:{res.get("state")}'

    def login(self, state=None, **kwargs) -> dict:
        """个人微信登录: 优先用已有会话重连, 失效时直接拉起 `wx auth login` 终端扫码。"""
        try:
            ok, detail = self.ensure_connected()
            if ok:
                info = self.account_status()
                return {'ok': True, 'detail': detail, 'owner_id': info.get('ownUsername', '')}
        except Exception:
            pass
        subprocess.run([self.bin, '--account', self.account, 'auth', 'login'], env=self.env, check=True)
        info = self.account_status()
        return {
            'ok': bool(info.get('authenticated')),
            'detail': info.get('connection', 'unknown'),
            'owner_id': info.get('ownUsername', ''),
        }

    # ---- 实时事件流 (wx events watch --json) ----

    def _build_events_cmd(self, cursor: str) -> list:
        cmd = [self.bin, 'events', 'watch', '--json', '--account', self.account]
        if cursor:
            cmd.extend(['--after', cursor])
        return cmd

    def _terminate_proc(self, proc):
        if proc is None or proc.poll() is not None:
            return
        try:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except (OSError, ProcessLookupError, PermissionError):
                proc.terminate()
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            try:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (OSError, ProcessLookupError, PermissionError):
                    proc.kill()
                proc.wait(timeout=1.0)
            except (OSError, subprocess.SubprocessError):
                pass
        except (OSError, subprocess.SubprocessError):
            pass

    def _handle_event_line(self, line: str, *, proc=None) -> bool:
        ev = parse_event_line(line)
        if ev is None:
            return False
        now = time.time()
        alive = (proc is None) or (proc.poll() is None)
        with self._ev_lock:
            if ev['cursor']:
                self._ev_cursor = ev['cursor']
            self._ev_last_event_at = now
            if alive:
                self._ev_connected = True
            if ev['is_message']:
                if ev['thread_id']:
                    self._ev_pending_chats.add(ev['thread_id'])
                else:
                    self._ev_pending_any = True
                self._ev_wakeup.set()
        return True

    def _watch_loop(self):
        backoff = _EVENT_INITIAL_BACKOFF
        quick_cursor_failures = 0
        while not self._ev_stop.is_set():
            with self._ev_lock:
                cursor = self._ev_cursor
            cmd = self._build_events_cmd(cursor)
            proc = None
            err_lines = []
            started_at = time.monotonic()
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                    env=self.env,
                    start_new_session=True,
                )
            except OSError as exc:
                with self._ev_lock:
                    self._ev_connected = False
                    self._ev_last_error = f'{type(exc).__name__}: {exc}'
                self._ev_first_checked.set()
                if self._ev_stop.wait(backoff):
                    break
                backoff = min(self._backoff_max, backoff * 2.0)
                with self._ev_lock:
                    self._ev_reconnects += 1
                continue

            with self._ev_lock:
                self._ev_proc = proc
                stopping = self._ev_stop.is_set()
            if stopping:
                self._terminate_proc(proc)
                break

            def _drain_stderr(stream, sink):
                try:
                    for eline in stream:
                        s = eline.strip()
                        if s:
                            sink.append(s[-240:])
                            if len(sink) > 4:
                                del sink[:-4]
                except Exception:
                    pass

            err_thread = None
            if proc.stderr is not None:
                err_thread = threading.Thread(
                    target=_drain_stderr, args=(proc.stderr, err_lines), daemon=True, name='wx-events-stderr',
                )
                err_thread.start()

            # 若进程在宽限期内未立即退出, 视为已稳定挂起监听长连接事件
            if not self._ev_stop.wait(_EVENT_HEALTHY_GRACE) and proc.poll() is None:
                with self._ev_lock:
                    self._ev_connected = True
                    self._ev_last_error = ''
                self._ev_first_checked.set()

            try:
                if proc.stdout is not None:
                    for line in proc.stdout:
                        if self._ev_stop.is_set():
                            break
                        if self._handle_event_line(line, proc=proc):
                            self._ev_first_checked.set()
            except Exception as exc:
                err_lines.append(f'{type(exc).__name__}: {exc}')
            finally:
                if self._ev_stop.is_set():
                    self._terminate_proc(proc)
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    self._terminate_proc(proc)
                except (OSError, subprocess.SubprocessError):
                    pass
                for pipe in (proc.stdout, proc.stderr):
                    if pipe is not None:
                        try:
                            pipe.close()
                        except OSError:
                            pass
                if err_thread is not None:
                    err_thread.join(timeout=0.5)
                with self._ev_lock:
                    was_connected = self._ev_connected
                    if self._ev_proc is proc:
                        self._ev_proc = None
                    self._ev_connected = False
                if was_connected and not self._ev_stop.is_set():
                    # 断线立刻唤醒主循环, 让 daemon 立即从 fallback_poll_seconds 降级回 poll_seconds
                    self._ev_wakeup.set()

            self._ev_first_checked.set()
            if self._ev_stop.is_set():
                break

            lived = time.monotonic() - started_at
            rc = proc.returncode
            err_msg = err_lines[-1] if err_lines else f'exit:{rc}'
            with self._ev_lock:
                self._ev_last_error = err_msg
                self._ev_reconnects += 1
                # 带旧 cursor 连续快速失败时清空 cursor, 避免卡死在过期游标上
                if cursor and lived < _EVENT_STABLE_RESET:
                    quick_cursor_failures += 1
                    if quick_cursor_failures >= 2 or 'cursor' in err_msg.lower():
                        self._ev_cursor = ''
                        quick_cursor_failures = 0
                else:
                    quick_cursor_failures = 0

            backoff = _EVENT_INITIAL_BACKOFF if lived >= _EVENT_STABLE_RESET else min(self._backoff_max, backoff * 2.0)
            if self._ev_stop.wait(backoff):
                break

    def start(self):
        if not self._events_enabled:
            return
        with self._ev_lock:
            if self._ev_thread is not None and self._ev_thread.is_alive():
                return
            self._ev_stop.clear()
            self._ev_wakeup.clear()
            self._stop_event.clear()
            self._ev_first_checked.clear()
            t = threading.Thread(target=self._watch_loop, daemon=True, name='wx-events-watch')
            self._ev_thread = t
        t.start()
        self._ev_first_checked.wait(timeout=0.6)

    def wake(self):
        self._ev_stop.set()
        self._ev_wakeup.set()
        super().wake()

    def stop(self):
        self.wake()
        with self._ev_lock:
            proc = self._ev_proc
            thread = self._ev_thread
            self._ev_connected = False
        self._terminate_proc(proc)
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)
        with self._ev_lock:
            self._ev_thread = None
            self._ev_proc = None

    def has_realtime_events(self) -> bool:
        with self._ev_lock:
            return bool(self._events_enabled and self._ev_connected)

    def wait_for_events(self, timeout: float) -> list:
        delay = max(0.0, float(timeout))
        if not self._events_enabled:
            self._stop_event.wait(timeout=delay)
            return []
        woken = self._ev_wakeup.wait(timeout=delay)
        if woken and not self._ev_stop.is_set() and self._debounce_sec > 0:
            with self._ev_lock:
                has_pending = bool(self._ev_pending_chats or self._ev_pending_any)
            if has_pending:
                self._ev_stop.wait(timeout=min(self._debounce_sec, delay))
        with self._ev_lock:
            chats = sorted(self._ev_pending_chats)
            need_any = self._ev_pending_any
            self._ev_pending_chats.clear()
            self._ev_pending_any = False
            self._ev_wakeup.clear()
        if need_any and not chats:
            return ['*']
        return chats

    def get_chat(self, chat_id: str):
        try:
            data = self._run('chats', 'get', chat_id, timeout=15)
            return parse_chat(data) if isinstance(data, dict) and data.get('id') else None
        except (subprocess.SubprocessError, ValueError, OSError):
            return None

    def list_chats(self, limit: int = 40) -> list:
        return [parse_chat(c) for c in self._run('chats', 'list', '--limit', str(limit))['items']]

    def list_messages(self, chat_id: str, limit: int = 30) -> list:
        items = [parse_message(m) for m in self._run('messages', 'list', chat_id, '--limit', str(limit))['items']
                 if m.get('threadId') == chat_id]
        items.sort(key=lambda m: (m.created_at, int(m.server_id) if m.server_id.isdigit() else 0))
        return items

    def member_name(self, chat_id: str, sender_id: str) -> str:
        try:
            m = self._run('groups', 'members', 'get', chat_id, sender_id, timeout=5).get('member') or {}
        except (subprocess.SubprocessError, ValueError, OSError):
            return sender_id
        return m.get('roomDisplayName') or m.get('displayName') or m.get('nickname') or sender_id

    def send(self, chat_id: str, *, text: str = None, file: str = None, key: str,
             options: ReplyOptions = None) -> SendResult:
        base = ['messages', 'send', chat_id, '--idempotency-key',
                hashlib.sha256(key.encode()).hexdigest()]
        payload = ['--text', text] if text is not None else ['--file', file]
        quote_args = []
        if text is not None and options and options.quote_msg_id and options.quote_server_id:
            quote_args = [
                '--quote-message-id', str(options.quote_msg_id),
                '--quote-server-id', str(options.quote_server_id),
            ]
        try:
            result = self._run(*base, *quote_args, *payload, timeout=300)
        except (subprocess.SubprocessError, ValueError, OSError):
            if not quote_args:
                raise
            # 引用参数被服务端拒收时自动降级普通发送
            fallback_key = hashlib.sha256((key + ':noquote').encode()).hexdigest()
            result = self._run('messages', 'send', chat_id, '--idempotency-key', fallback_key, *payload, timeout=300)
        if result.get('state') not in OK_STATES:
            raise RuntimeError(f'send {result.get("state")} {result.get("errorCode")}')
        mid, sid = extract_sent_ids(result)
        return SendResult(state=str(result.get('state') or 'accepted'), msg_id=mid, server_id=sid, raw=result)

    def status(self, state=None) -> dict:
        with self._ev_lock:
            ev_info = {
                'enabled': self._events_enabled,
                'connected': self._ev_connected,
                'cursor': self._ev_cursor,
                'reconnects': self._ev_reconnects,
                'last_event_at': self._ev_last_event_at,
                'last_error': self._ev_last_error,
            }
        try:
            info = self.account_status()
            return {
                'account': self.account,
                'authenticated': bool(info.get('authenticated')),
                'connection': info.get('connection', 'unknown'),
                'events': ev_info,
            }
        except Exception as exc:
            return {'account': self.account, 'error': f'{type(exc).__name__}: {exc}', 'events': ev_info}
