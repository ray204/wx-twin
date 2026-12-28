"""微内核运行时(Kernel):
严格面向四维插件契约(Transport / Comms / Memory / Agent)编排, 不含任何具体协议字段或具体业务插件逻辑。

内核强制保证的安全与可靠性不变量(任何插件不可绕过):
1. 防自回账本: 入站第一关查 sent_messages + 署名(含 bot_signature); 出站先过 comms.sanitize_outgoing,
   调用 transport.send() 前先预登记指纹, 返回后回填 msg_id/server_id(超时/异常保留指纹防止自回)。
2. 去重与防重放: state.start 水位 + inbox_max_age 时效窗口 + tasks 幂等去重 + 重启安全 recover。
3. 并发隔离与即时中断: 同会话串行锁 + 跨会话线程池 + epoch/cancel_event 子进程及时终止。
4. 执行前实时刷新: 拿到锁开跑前重拉最新消息, 交给 comms.before_execute 门禁和 memory.build_context。
"""
import json
import signal
import tempfile
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import plugins
from .models import Chat, Message, PluginContext, ReplyOptions, Task, TaskCancelled
from .state import State


def log(event, **details):
    print(time.strftime('%Y-%m-%d %H:%M:%S %z'), event, json.dumps(details, ensure_ascii=False), flush=True)


class Daemon:
    def __init__(self, cfg: dict, *, dry_run: bool = False, transport=None, comms=None, memory=None, agent=None):
        self.cfg = cfg
        self.dry_run = dry_run
        self.state = State(cfg['data_dir'])
        loaded = plugins.load(cfg)
        self.transport = transport or loaded['transport']
        self.comms = comms or loaded['comms']
        self.memory = memory or loaded['memory']
        self.agent = agent or loaded['agent']

        self.pool = ThreadPoolExecutor(max_workers=int(cfg['workers']))
        self.chat_locks = {}
        self.active_cancels = {}     # chat_id -> threading.Event
        self.chat_epochs = {}        # chat_id -> int(每次取消递增)
        self.ctrl_lock = threading.Lock()
        self.last_seen = {}          # chat_id -> last_msg_id
        self.last_reconnect_at = 0.0
        self.heartbeat = Path(cfg['data_dir']) / 'heartbeat'

        self.ctx = PluginContext(
            cfg=self.cfg,
            state=self.state,
            transport=self.transport,
            comms=self.comms,
            memory=self.memory,
            agent=self.agent,
            cancel_chat=self.cancel_chat,
            is_agent_message=self.is_agent_message,
        )

    # ---- 内核安全不变量 ----
    def is_agent_message(self, chat_id: str, msg: Message) -> bool:
        """内核级自发消息判定: 优先查内核 sent_messages 账本, 再兜底查交互协议署名。"""
        if self.state.is_agent_sent(chat_id, msg):
            return True
        return bool(self.comms.has_signature(msg.body))

    def _is_stale(self, ts: float, now: float = None) -> bool:
        max_age = float(self.cfg.get('inbox_max_age', 300))
        if max_age <= 0 or not ts:
            return False
        now = time.time() if now is None else now
        return now - ts > max_age

    def _chat_epoch(self, chat_id: str) -> int:
        with self.ctrl_lock:
            return self.chat_epochs.get(chat_id, 0)

    def cancel_chat(self, chat_id: str) -> tuple:
        """中断该会话当前执行中的任务并取消所有排队任务。返回 (stopped_active, cancelled_queued)。"""
        with self.ctrl_lock:
            self.chat_epochs[chat_id] = self.chat_epochs.get(chat_id, 0) + 1
            ev = self.active_cancels.get(chat_id)
            stopped = ev is not None and not ev.is_set()
            if ev is not None:
                ev.set()
        cancelled = self.state.cancel_queued(chat_id)
        return stopped, cancelled

    # ---- 命令分发(按插件链委派: comms -> memory -> agent) ----
    def _dispatch_command(self, chat: Chat, msg: Message, cmd: str, rest: str):
        for plugin in (self.comms, self.memory, self.agent):
            handler = getattr(plugin, 'handle_command', None)
            if handler is None:
                continue
            res = handler(self.ctx, chat, msg, cmd, rest)
            if res is not None:
                return res
        return None

    # ---- 扫描 ----
    def scan(self):
        now = time.time()
        for chat in self.transport.list_chats(int(self.cfg['chat_scan'])):
            if not chat.last_msg_id or chat.last_msg_ts < self.state.start:
                continue
            if self._is_stale(chat.last_msg_ts, now=now):
                continue
            if self.last_seen.get(chat.id) == chat.last_msg_id or not self.comms.want_chat(chat):
                continue
            self.scan_chat(chat)
            self.last_seen[chat.id] = chat.last_msg_id

    def scan_hints(self, chat_ids: list):
        """实时事件唤醒后优先定向扫描命中的会话; 仍完整经过 want_chat / is_agent_message / 时效 / 账本守卫。"""
        if '*' in chat_ids:
            self.scan()
            return
        need_full = False
        seen = set()
        for cid in chat_ids:
            if not cid or cid in seen:
                continue
            seen.add(cid)
            chat = self.transport.get_chat(cid)
            if chat is None:
                need_full = True
                break
            if not self.comms.want_chat(chat):
                continue
            self.scan_chat(chat)
            if chat.last_msg_id:
                self.last_seen[chat.id] = chat.last_msg_id
        if need_full:
            self.scan()

    def scan_chat(self, chat: Chat, *, force_ids=()):
        if not force_ids and not self.comms.want_chat(chat):
            return
        rows = self.transport.list_messages(chat.id, 30)
        now = time.time()
        for i, msg in enumerate(rows):
            forced = msg.id in force_ids
            if force_ids and not forced:
                continue
            if not forced and (msg.created_at < self.state.start or self.state.known(msg.id)):
                continue
            if not forced and self._is_stale(msg.created_at, now=now):
                self.state.mark_seen(msg.id, chat.id)
                continue
            # 内核第一关: 自发消息绝不进入路由
            if not forced and self.is_agent_message(chat.id, msg):
                self.state.mark_seen(msg.id, chat.id)
                continue

            decision = self.comms.route(self.ctx, chat, msg)
            if decision.action == 'ignore':
                if not forced:
                    self.state.mark_seen(msg.id, chat.id)
                continue

            task = None
            if decision.action == 'command':
                res = self._dispatch_command(chat, msg, decision.command, decision.command_args)
                if res is None:
                    # 未知 /xxx 命令回退为普通提问, 避免吞掉用户合法提问
                    raw_q = f'/{decision.command}' + (f' {decision.command_args}' if decision.command_args else '')
                    task = self.comms.make_ask_task(chat, msg, raw_q, ctx=self.ctx)
                else:
                    log('控制命令', 命令=decision.command, 会话=chat.name, 已完结=res.handled, 详情=res.meta)
                    if res.handled:
                        self.state.mark_seen(msg.id, chat.id)
                        if res.reply:
                            ctrl_task = Task(chat_id=chat.id, chat_name=chat.name, chat_kind=chat.kind,
                                             message=msg, mode='control',
                                             meta={'identity_mode': getattr(self.transport, 'identity_mode', 'personal')})
                            formatted = self.comms.format_reply(ctrl_task, res.reply)
                            self.send(ctrl_task, text=formatted, key=msg.id + ':ctrl')
                        continue
                    task = self.comms.make_ask_task(chat, msg, res.continue_question, ctx=self.ctx)
            elif decision.action == 'task':
                task = decision.task

            if task is None:
                if not forced:
                    self.state.mark_seen(msg.id, chat.id)
                continue

            task.context = self.memory.build_context(self.ctx, chat, rows, i)
            task.meta['epoch'] = self._chat_epoch(chat.id)
            log('收到任务', 会话=task.chat_name, 模式=task.mode,
                内容=task.question if task.question is not None else msg.body)
            self.state.add(task)
            self.pool.submit(self.execute, task)

    # ---- 执行 ----
    def _refresh_before_run(self, task: Task) -> str:
        """拿到会话锁开跑前, 拉取最新消息并把过期门禁与上下文刷新委托给 Comms + Memory。"""
        chat = Chat(id=task.chat_id, name=task.chat_name, kind=task.chat_kind)
        try:
            latest_rows = self.transport.list_messages(task.chat_id, 30)
        except Exception:
            return ''
        idx = next((i for i, m in enumerate(latest_rows) if m.id == task.key), None)
        if idx is None:
            return ''
        skip_reason = self.comms.before_execute(self.ctx, task, latest_rows, idx)
        if skip_reason:
            return skip_reason
        task.context = self.memory.build_context(self.ctx, chat, latest_rows, idx)
        return ''

    def execute(self, task: Task):
        lock = self.chat_locks.setdefault(task.chat_id, threading.Lock())
        with lock:                    # 同会话串行, 跨会话并行
            if task.meta.get('epoch', 0) < self._chat_epoch(task.chat_id):
                self.state.update(task.key, status='cancelled')
                log('任务已取消', 会话=task.chat_name, 原因='排队期间收到取消信号')
                return
            cancel_ev = threading.Event()
            with self.ctrl_lock:
                self.active_cancels[task.chat_id] = cancel_ev
            task.meta['cancel_event'] = cancel_ev
            try:
                self._execute(task, cancel_ev)
            except TaskCancelled:
                self.state.update(task.key, status='cancelled')
                log('任务已取消', 会话=task.chat_name, 原因='执行中被中断')
            except Exception as exc:
                log('任务失败', 会话=task.chat_name, 错误=f'{type(exc).__name__}: {exc}')
                self.state.update(task.key, status='failed', error=traceback.format_exc()[-2000:])
                if self.comms.notify_on_error(task) and not cancel_ev.is_set():
                    err_text = self.comms.format_reply(task, f'这次没做成（{type(exc).__name__}），稍后再试或换个说法')
                    self.send(task, text=err_text, key=task.key + ':error')
            finally:
                with self.ctrl_lock:
                    if self.active_cancels.get(task.chat_id) is cancel_ev:
                        self.active_cancels.pop(task.chat_id, None)

    def _execute(self, task: Task, cancel_ev: threading.Event):
        skip_reason = self._refresh_before_run(task)
        if skip_reason:
            self.state.update(task.key, status='skipped')
            log('跳过过期任务', 会话=task.chat_name, 模式=task.mode, 原因=skip_reason)
            return

        extra_mem = self.memory.augment_prompt(self.ctx, task)
        if extra_mem:
            task.prompt = task.prompt + extra_mem

        workdir = Path(tempfile.mkdtemp(prefix=time.strftime('%Y%m%d-%H%M%S-'), dir=self.jobs_dir()))
        self.state.update(task.key, status='running', workdir=str(workdir))
        if self.agent.is_long(task):
            ack = self.comms.ack(task)
            if ack:
                self.send(task, text=ack, key=task.key + ':ack', is_final=False)
        log('开始执行', 会话=task.chat_name, 执行器=self.agent.name, 目录=str(workdir))
        result = self.agent.run(task, workdir)
        if cancel_ev.is_set():
            raise TaskCancelled()

        text = self.comms.format_reply(task, result.text) if (result.text or not result.files) else ''
        if not text and not result.files:
            self.state.update(task.key, status='skipped')
            log('不回复', 会话=task.chat_name)
            return
        for i, f in enumerate(result.files):
            self.send(task, file=f, key=f'{task.key}:file:{i}', is_final=not bool(text))
        sent_text = self.send(task, text=text, key=task.key + ':text', is_final=True) if text else ''
        self.state.update(task.key, status='replied', reply=sent_text, files=json.dumps(result.files, ensure_ascii=False))
        self.memory.on_replied(self.ctx, task, result)
        log('已回复', 会话=task.chat_name, 正文=sent_text, 文件=result.files)

    def send(self, task: Task, *, text: str = None, file: str = None, key: str, is_final: bool = True):
        """统一出站出口: 发送前守卫 + 预登记防自回指纹 + 发送后回填 ID(超时/异常保留指纹)。返回实际发出的正文。"""
        safe_text = self.comms.sanitize_outgoing(text) if text is not None else None
        if self.dry_run:
            log('[dry-run] 不发送', 会话=task.chat_name, 正文=safe_text, 文件=file)
            return safe_text or ''
        options = self.comms.reply_options(task, is_final=is_final) if safe_text is not None else ReplyOptions()
        sent_row_id = None
        if safe_text is not None:
            # 必须在调用 transport.send() 前先落指纹, 堵住回推竞态与超时送达后自问自答
            sent_row_id = self.state.record_sent(task.chat_id, safe_text)
        try:
            res = self.transport.send(task.chat_id, text=safe_text, file=file, key=key, options=options)
        except Exception:
            # 发送异常/超时时消息可能已实际送达, 保留预登记指纹防自回
            raise
        if sent_row_id is not None and (res.msg_id or res.server_id):
            self.state.update_sent_ids(sent_row_id, msg_id=res.msg_id, server_id=res.server_id)
        log('发送结果', 会话=task.chat_name, 状态=res.state, 文件=file)
        return safe_text or ''

    def jobs_dir(self) -> Path:
        d = Path(self.cfg['data_dir']) / 'jobs'
        d.mkdir(parents=True, exist_ok=True)
        return d

    # ---- 启动恢复与主循环 ----
    def recover(self):
        now = time.time()
        requeued, abandoned = 0, 0
        for msg_id, mode, created in self.state.unfinished_rows():
            age = max(0.0, now - float(created or 0))
            if self.comms.should_recover(mode or '', age):
                self.state.delete_task(msg_id)
                requeued += 1
            else:
                self.state.update(msg_id, status='abandoned', error='daemon 重启前未完成，已过期跳过')
                abandoned += 1
        if requeued or abandoned:
            log('重启恢复', 重新排队=requeued, 过期放弃=abandoned)

    def _maybe_reconnect(self):
        if not self.cfg.get('auto_reconnect', True):
            return
        now = time.monotonic()
        cooldown = float(self.cfg.get('reconnect_cooldown', 60))
        if now - self.last_reconnect_at < cooldown:
            return
        self.last_reconnect_at = now
        try:
            ok, detail = self.transport.ensure_connected()
            if detail != 'online':
                log('通道重连', 成功=ok, 结果=detail)
        except Exception as exc:
            log('通道重连失败', 错误=f'{type(exc).__name__}: {exc}')

    def run_forever(self, stop_event: threading.Event = None):
        base_poll = float(getattr(self.transport, 'poll_hint', None) or self.cfg['poll_seconds'])
        fallback_poll = max(base_poll, float(self.cfg.get('fallback_poll_seconds', 60.0)))
        identity_mode = getattr(self.transport, 'identity_mode', '')
        stop_ev = stop_event or threading.Event()
        prev_handlers = {}
        if threading.current_thread() is threading.main_thread():
            def _on_signal(signum, frame):
                stop_ev.set()
                self.transport.wake()
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    prev_handlers[sig] = signal.getsignal(sig)
                    signal.signal(sig, _on_signal)
                except (ValueError, OSError):
                    pass

        self.recover()
        self.transport.start()
        rt_healthy = bool(self.transport.has_realtime_events())
        log('启动', 预设=self.cfg.get('preset'), 插件=plugins.describe(self.cfg),
            平台=getattr(self.transport, 'platform', ''), 身份模式=identity_mode,
            模式='realtime+fallback' if rt_healthy else 'polling',
            轮询秒=base_poll, 兜底间隔秒=fallback_poll,
            实时事件='已连接' if rt_healthy else '未连接/降级',
            dry_run=self.dry_run, inbox_max_age=self.cfg.get('inbox_max_age'))
        if identity_mode == 'bot':
            allow = {u.strip() for u in (
                str(self.cfg.get('wecom_owner_id') or '').split(',')
                + str(self.cfg.get('allowed_users') or '').split(',')
            ) if u.strip()}
            if not allow:
                if self.cfg.get('bot_allow_anyone', False):
                    log('安全警告', 说明='bot 模式未配置 WXTWIN_WECOM_OWNER_ID / WXTWIN_ALLOWED_USERS，且已显式开启 WXTWIN_BOT_ALLOW_ANYONE=true，将放行所有成员')
                else:
                    log('安全警告', 说明='bot 模式未配置 WXTWIN_WECOM_OWNER_ID / WXTWIN_ALLOWED_USERS，已按安全默认拒绝所有入站消息')
        self._maybe_reconnect()
        next_status = 0.0
        last_full_scan = None
        hint_chats = []
        last_rt_state = rt_healthy
        try:
            while not stop_ev.is_set():
                now_mono = time.monotonic()
                rt_healthy = bool(self.transport.has_realtime_events())
                if rt_healthy != last_rt_state:
                    log('实时事件状态', 状态='已连接' if rt_healthy else '已断开/降级轮询',
                        当前间隔秒=fallback_poll if rt_healthy else base_poll)
                    last_rt_state = rt_healthy
                eff_poll = fallback_poll if rt_healthy else base_poll
                due_full_scan = (last_full_scan is None) or ((now_mono - last_full_scan) >= eff_poll)
                try:
                    if due_full_scan:
                        self.scan()
                        last_full_scan = time.monotonic()
                    elif hint_chats:
                        self.scan_hints(hint_chats)
                except Exception as exc:
                    log('扫描异常', 错误=f'{type(exc).__name__}: {exc}')
                    self._maybe_reconnect()
                else:
                    self.heartbeat.touch()
                    if time.monotonic() >= next_status:
                        log('轮询正常', 模式='realtime+fallback' if rt_healthy else 'polling',
                            兜底间隔秒=eff_poll)
                        next_status = time.monotonic() + 300
                if stop_ev.is_set():
                    break
                rt_healthy = bool(self.transport.has_realtime_events())
                eff_poll = fallback_poll if rt_healthy else base_poll
                remaining = max(0.05, eff_poll - (time.monotonic() - last_full_scan))
                if not rt_healthy:
                    remaining = min(remaining, base_poll)
                hint_chats = self.transport.wait_for_events(remaining) or []
        finally:
            self.transport.stop()
            for sig, handler in prev_handlers.items():
                try:
                    signal.signal(sig, handler)
                except (ValueError, OSError):
                    pass
