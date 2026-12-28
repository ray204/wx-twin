"""离线全链路模拟测试 + 架构边界守卫测试(基于 MockTransport, 绝不发送真实微信消息)。
运行: python3 -m unittest discover -s tests -v"""
import ast
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from wxtwin import plugins
from wxtwin.config import load_config
from wxtwin.daemon import Daemon
from wxtwin.models import Mentions, Message, Quote, ReplyOptions, Result, Task
from wxtwin.plugins.agent.agy import AgyAgent, AgyTriageAgent, candidate_models, is_retryable_model_error, parse_triage_output
from wxtwin.plugins.agent.base import Agent, run_cancellable
from wxtwin.plugins.agent.hybrid import HybridAgent
from wxtwin.plugins.comms.group_autoreply import listen_prefilter_reason, replies_to_owner_real
from wxtwin.plugins.transport.agent_wechat import AgentWechatTransport, parse_chat, parse_event_line, parse_message
from wxtwin.plugins.transport.mock import MockTransport
from wxtwin.plugins.transport.wecom_cli import WecomCliTransport, parse_wecom_cli_message
from wxtwin.presets import PRESETS
from wxtwin.state import State

OWNER = 'wxid_owner'
ROOT = Path(__file__).resolve().parent.parent
_ENV_PATCHER = None


def setUpModule():
    # 隔离测试与本机 .env 文件, 避免开发机本地配置污染单元测试
    global _ENV_PATCHER
    _ENV_PATCHER = mock.patch('wxtwin.config.read_env_file', return_value={})
    _ENV_PATCHER.start()


def tearDownModule():
    global _ENV_PATCHER
    if _ENV_PATCHER is not None:
        _ENV_PATCHER.stop()
        _ENV_PATCHER = None


class EchoAgent(Agent):
    name = 'echo'
    files = []

    def run(self, task, workdir):
        return Result(text=f'答:{task.question}' if task.question is not None else '', files=list(self.files))


def make_daemon(*, preset='recommended', comms=None, memory=None, agent_obj=None, echo_to_chat=True,
                return_ids=False, **extra):
    env_keys = ('WXTWIN_DATA_DIR', 'WXTWIN_OWNER_ID', 'WXTWIN_COMMS', 'WXTWIN_AGENT', 'WXTWIN_AUTOREPLY_CHATS')
    backup = {k: os.environ.get(k) for k in env_keys}
    os.environ['WXTWIN_DATA_DIR'] = tempfile.mkdtemp()
    os.environ['WXTWIN_OWNER_ID'] = OWNER
    try:
        cfg = load_config(
            preset=preset,
            transport='mock',
            comms=comms,
            memory=memory,
            agent='agy_fast',
            **extra,
        )
        tr = MockTransport(cfg, echo_to_chat=echo_to_chat, return_ids=return_ids)
        d = Daemon(cfg, transport=tr, agent=agent_obj or EchoAgent(cfg))
        d.state.set('start', 0)
        return d, tr
    finally:
        for k, v in backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def drain(d):
    d.pool.shutdown(wait=True)


class ArchitectureBoundaryReview(unittest.TestCase):
    """自动化架构 Review: 强制校验分层边界, 防止内核与具体插件/协议发生逆向耦合。"""

    def _imported_names(self, path: Path) -> set:
        tree = ast.parse(path.read_text(encoding='utf-8'))
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    names.add(alias.name)
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    names.add(node.module)
                for alias in node.names:
                    names.add(alias.name)
        return names

    def test_kernel_daemon_does_not_import_concrete_plugins(self):
        imports = self._imported_names(ROOT / 'wxtwin' / 'daemon.py')
        forbidden = {'agent_wechat', 'group_autoreply', 'chat_notes', 'hybrid', 'agy', 'codex', 'wx'}
        self.assertEqual(imports & forbidden, set())

    def test_state_has_no_plugin_specific_hardcoding(self):
        src = (ROOT / 'wxtwin' / 'state.py').read_text(encoding='utf-8')
        for forbidden in ('muted_chats', 'autoreply', '/ai', '-AI代发'):
            self.assertNotIn(forbidden, src)

    def test_transport_protocol_layer_has_no_app_business_concepts(self):
        for fname in ('agent_wechat.py', 'wecom_gateway.py', 'wecom_aibot.py', 'wecom_cli.py'):
            src = (ROOT / 'wxtwin' / 'plugins' / 'transport' / fname).read_text(encoding='utf-8')
            for forbidden in ('/ai', '-AI代发', 'autoreply', 'trigger', 'listen_strict'):
                self.assertNotIn(forbidden, src, f'{fname} 不应包含上层业务概念 {forbidden}')

    def test_no_plugin_imports_daemon(self):
        for py in (ROOT / 'wxtwin' / 'plugins').rglob('*.py'):
            imports = self._imported_names(py)
            self.assertNotIn('daemon', imports, f'{py} 不应反向依赖 daemon')


class SimulatedIncidentReplay(unittest.TestCase):
    """完整模拟回放「测试群A」群翻车场景 + 微信真实回推(echo_to_chat=True, accepted 无 msg_id)。"""

    def test_dec10_incident_no_runaway_no_self_reply_no_ack_spam(self):
        d, tr = make_daemon(
            comms='group_autoreply',
            autoreply_chats='10000000001@chatroom',
            listen_strict=True,
            ack_enabled=False,
        )
        # 挂载 Hybrid 决策(但把底层 agy/triage 替换成离线假执行器, 检验真实 is_long / pick 行为)
        h = HybridAgent(d.cfg)
        h.agy = EchoAgent(d.cfg)
        h.triage = EchoAgent(d.cfg)
        d.agent = h

        gid = '10000000001@chatroom'
        tr.add_chat(gid, '测试群A', kind='group')
        tr.push_message(gid, '[Link] 建校十周年邀请函', mine=False, msg_type=49)
        tr.push_message(gid, '', mine=True, msg_type=3)
        tr.push_message(gid, '这个是谁', mine=True)
        tr.push_message(gid, '？', mine=False)
        tr.push_message(gid, '教地理的', mine=False)
        d.scan()
        # 群友闲聊/未 @本人/未引用本人: 零模型调用、零回复
        self.assertEqual(tr.sent, [])

        # 本人发 /ai 谁让你回了 -> 简单提问不应发“收到在做了”ack 刷屏, 只回 1 条答案
        tr.push_message(gid, '/ai 谁让你回了', mine=True)
        d.scan()
        # 等待本次线程池执行完成
        while any(r[4] in ('queued', 'running') for r in d.state.recent(5)):
            time.sleep(0.02)
        self.assertEqual(len(tr.sent), 1)
        self.assertEqual(tr.sent[0]['text'], '答:谁让你回了 -AI代发')
        self.assertTrue(tr.sent[0]['quote_msg_id'])

        # 微信回推刚刚 AI 发出的消息 + 群友吐槽「逆天」「别在这里吵架」「管好你的智障」+ 引用 AI 消息打趣
        tr.push_message(gid, '逆天', mine=False)
        tr.push_message(gid, '别在这里吵架', mine=False)
        tr.push_message(gid, '管好你的智障', mine=False)
        tr.push_message(
            gid, '笑死', mine=False,
            quote=Quote(sender_id=OWNER, direction='outgoing', text='答:谁让你回了 -AI代发'),
        )
        d.scan()
        drain(d)
        # 全程只有那 1 条对 /ai 的正常回复, 绝不自回、绝不乱插嘴、绝不滚雪球!
        self.assertEqual(len(tr.sent), 1)


class AntiSelfReplyAndSafety(unittest.TestCase):
    def test_trigger_prefix_sanitized_and_echo_blocked_even_without_signature(self):
        class LoopTryingAgent(Agent):
            name = 'loop'
            def run(self, task, workdir):
                return Result(text='/ai 试图触发自己循环')

        d, tr = make_daemon(comms='default', agent_obj=LoopTryingAgent({}), signature='', echo_to_chat=True, return_ids=False)
        tr.add_chat('filehelper', '文件传输助手', kind='system', category='system')
        tr.push_message('filehelper', '/ai 测试防自回', mine=True)
        d.scan()
        while len(tr.sent) < 1:
            time.sleep(0.02)
        # 发送侧把 /ai 重写成了安全前缀
        self.assertEqual(tr.sent[0]['text'], '· /ai 试图触发自己循环')

        # 再多轮扫描回推的 outgoing 消息(即使没有 signature 也没有返回 msg_id): 内核 sent_messages 账本必须 100% 拦住
        for _ in range(3):
            d.last_seen.clear()
            d.scan()
        drain(d)
        self.assertEqual(len(tr.sent), 1)

    def test_stale_messages_and_restart_recover(self):
        d, tr = make_daemon(comms='group_autoreply', autoreply_chats='g1', inbox_max_age=300)
        tr.add_chat('g1', '测试群', kind='group')
        old_ts = time.time() - 3600
        tr.push_message('g1', '/ai 十天前的指令', mine=True, created_at=old_ts, msg_id='old_ask')
        tr.push_message('g1', '今天的一条无关消息', mine=False, created_at=time.time() - 2, msg_id='now_msg')
        d.scan(); drain(d)
        self.assertEqual(tr.sent, [])
        self.assertTrue(d.state.known('old_ask'))

        # 模拟重启前遗留 3 条任务: 过期 autoreply / 过期 ask / 新鲜 ask
        d2, _ = make_daemon(comms='group_autoreply', autoreply_chats='g1', inbox_max_age=300)
        m1 = Message('u1', 'g1', time.time() - 900, 'incoming', 'u', body='旧接话')
        m2 = Message('u2', 'g1', time.time() - 900, 'outgoing', OWNER, body='/ai 旧问')
        m3 = Message('u3', 'g1', time.time() - 10, 'outgoing', OWNER, body='/ai 新问')
        d2.state.add(Task('g1', '群', 'group', m1, mode='autoreply'))
        d2.state.add(Task('g1', '群', 'group', m2, question='旧问', mode='ask'))
        d2.state.add(Task('g1', '群', 'group', m3, question='新问', mode='ask'))
        d2.state.db.execute('UPDATE tasks SET created=? WHERE msg_id IN (?,?)', (time.time() - 900, 'u1', 'u2'))
        d2.state.db.commit()
        d2.recover()
        self.assertTrue(d2.state.known('u1'))
        self.assertTrue(d2.state.known('u2'))
        self.assertFalse(d2.state.known('u3'))


class CommsMemoryAndCommands(unittest.TestCase):
    def test_group_strict_vs_loose_prefilter(self):
        d, tr = make_daemon(comms='group_autoreply', autoreply_chats='g1', listen_strict=True,
                            owner_name='林小北,Demo')
        g1 = tr.add_chat('g1', '核心群', kind='group')
        m_at = tr.push_message('g1', '@本人 晚上开会吗', mine=False, mentions=Mentions(self_mentioned=True, user_ids=(OWNER,)))
        m_name = tr.push_message('g1', '林小北帮忙看下这个', mine=False)
        m_more = tr.push_message('g1', '林小北再来一条也不限流', mine=False)
        self.assertEqual(d.comms.route(d.ctx, g1, m_at).action, 'task')
        self.assertEqual(d.comms.route(d.ctx, g1, m_name).action, 'task')
        self.assertEqual(d.comms.route(d.ctx, g1, m_more).action, 'task')

        # 宽松模式 L0 噪音过滤
        cfg_loose = load_config(comms='group_autoreply', transport='mock', agent='agy_fast',
                                listen_strict=False, owner_name='林小北')
        self.assertEqual(listen_prefilter_reason(cfg_loose, Message('1', 'g1', time.time(), 'incoming', 'u', msg_type=3, body='')), 'empty_body')
        self.assertEqual(listen_prefilter_reason(cfg_loose, Message('2', 'g1', time.time(), 'incoming', 'u', body='逆天')), 'short_ack')
        self.assertEqual(listen_prefilter_reason(cfg_loose, Message('3', 'g1', time.time(), 'incoming', 'u', body='@张三 看下',
                                                                    mentions=Mentions(user_ids=('wxid_other',)))), 'addressed_to_other')
        self.assertEqual(listen_prefilter_reason(cfg_loose, Message('4', 'g1', time.time(), 'incoming', 'u', body='林小北在吗')), '')

    def test_owner_already_replied_skips_queued_autoreply(self):
        d, tr = make_daemon(comms='group_autoreply', autoreply_chats='g1', listen_strict=True)
        g1 = tr.add_chat('g1', '测试群', kind='group')
        m1 = tr.push_message('g1', '@我 在吗', mine=False, mentions=Mentions(self_mentioned=True, user_ids=(OWNER,)))
        task = d.comms.route(d.ctx, g1, m1).task
        d.state.add(task)
        # 在拿到锁执行前, 本人已经亲自回复
        tr.push_message('g1', '在的，马上看', mine=True)
        called = []
        d.agent.run = lambda t, wd: (called.append(t.key), Result(text='在'))[1]
        d.execute(task)
        self.assertEqual(called, [])
        self.assertEqual(tr.sent, [])

    def test_mute_unmute_and_chat_notes_memory_commands(self):
        d, tr = make_daemon(comms='group_autoreply', memory='chat_notes', autoreply_chats='g1')
        g1 = tr.add_chat('g1', '测试群', kind='group')

        # 记忆插件专属命令: /remember, /notes, 注入 prompt, /forget
        tr.push_message('g1', '/ai /remember 周五晚上打羽毛球', mine=True)
        d.scan()
        self.assertIn('已记住', tr.sent[-1]['text'])

        tr.push_message('g1', '/ai /notes', mine=True)
        d.scan()
        self.assertIn('周五晚上打羽毛球', tr.sent[-1]['text'])

        captured = []
        done = threading.Event()
        def capture_run(t, wd):
            captured.append(t.prompt)
            done.set()
            return Result(text='好的')
        d.agent.run = capture_run
        tr.push_message('g1', '/ai 周五干嘛', mine=True)
        d.scan()
        self.assertTrue(done.wait(timeout=3.0), 'agent.run 未在 3s 内执行')
        self.assertIn('<chat_notes', captured[0])
        self.assertIn('周五晚上打羽毛球', captured[0])

        # 交互插件专属命令: /mute & /unmute
        tr.push_message('g1', '/ai /mute', mine=True)
        d.scan()
        self.assertIn('已关闭本群自动接话', tr.sent[-1]['text'])
        m_at = tr.push_message('g1', '@我 还在吗', mine=False, mentions=Mentions(self_mentioned=True, user_ids=(OWNER,)))
        self.assertEqual(d.comms.route(d.ctx, g1, m_at).reason, 'chat_muted')

        tr.push_message('g1', '/ai /unmute', mine=True)
        d.scan()
        self.assertIn('已恢复本群自动接话', tr.sent[-1]['text'])
        self.assertEqual(d.comms.route(d.ctx, g1, m_at).action, 'task')

        # /forget 清空备忘
        tr.push_message('g1', '/ai /forget', mine=True)
        d.scan()
        self.assertIn('已清空', tr.sent[-1]['text'])
        drain(d)

    def test_real_subprocess_cancellation_via_stop(self):
        """真实子进程中断演练: 模拟耗时子进程运行中收到 /ai /stop, 必须在 1.5s 内终止且不发送结果。"""
        started = threading.Event()

        class SlowSubprocAgent(Agent):
            name = 'slow'
            def run(self, task, workdir):
                started.set()
                run_cancellable(
                    [sys.executable, '-c', 'import time; time.sleep(10)'],
                    cwd=workdir, timeout=30, cancel_event=task.meta.get('cancel_event'),
                )
                return Result(text='绝不应发出')

        d, tr = make_daemon(comms='default', agent_obj=SlowSubprocAgent({}))
        tr.add_chat('c1', '文件传输助手', kind='system', category='system')
        tr.push_message('c1', '/ai 跑个慢任务', mine=True)
        d.scan()
        self.assertTrue(started.wait(timeout=3.0))

        t0 = time.monotonic()
        tr.push_message('c1', '/ai /stop', mine=True)
        d.scan()
        drain(d)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 2.0)
        # 只发出 /stop 的控制回执, 不发出慢任务的结果
        texts = [r['text'] for r in tr.sent]
        self.assertEqual(len(texts), 1)
        self.assertIn('已停止当前任务', texts[0])
        self.assertEqual(d.state.recent(1)[0][4], 'cancelled')


class PluginsPresetsAndTransport(unittest.TestCase):
    def test_all_four_plugin_dimensions_and_presets_load(self):
        for kind in plugins.KINDS:
            for name in plugins.names(kind):
                cls = plugins.plugin_class(kind, name)
                self.assertEqual(cls.name, name)
        for preset_name in PRESETS:
            cfg = load_config(preset=preset_name, transport='mock')
            loaded = plugins.load(cfg)
            self.assertEqual(set(loaded.keys()), set(plugins.KINDS))

    def test_agy_gemini_fallback_chain(self):
        cfg = load_config(transport='mock', agent='agy', agy_model='gemini-4-neon-high',
                          agy_fallback_models='gemini-4-neon-medium,gemini-4-carbon-high')
        self.assertEqual(candidate_models(cfg), ['gemini-4-neon-high', 'gemini-4-neon-medium', 'gemini-4-carbon-high', ''])
        self.assertTrue(is_retryable_model_error('invalid model selection'))
        self.assertTrue(is_retryable_model_error('quota exceeded'))
        self.assertFalse(is_retryable_model_error('TypeError: bad arg'))

        agent = AgyAgent(cfg)
        tried = []

        def fake_run(args, *, cwd, timeout, cancel_event=None, stdin_text=None, stdout=None, stderr=None):
            m = args[args.index('--model') + 1] if '--model' in args else ''
            tried.append(m)
            if m == 'gemini-4-neon-high':
                stdout.write('invalid model selection\n')
                return 1
            (Path(cwd) / 'reply.txt').write_text('降级成功')
            return 0

        with tempfile.TemporaryDirectory() as td, \
                mock.patch('wxtwin.plugins.agent.agy.run_cancellable', side_effect=fake_run):
            m = Message('m1', 'c1', time.time(), 'outgoing', OWNER, body='/ai 测试')
            res = agent.run(Task('c1', '测试', 'direct', m, question='测试'), Path(td))
            self.assertEqual(res.text, '降级成功')
            self.assertEqual(tried, ['gemini-4-neon-high', 'gemini-4-neon-medium'])

    def test_agent_wechat_protocol_parsing_and_quote_fallback(self):
        raw_chat = {
            'id': '10000000002@openim', 'displayName': '企微外部联系人', 'kind': 'direct',
            'classification': {'category': 'openim', 'namespace': 'openim'},
            'lastMessage': {'id': 'm1', 'createdAt': '2026-12-20T06:00:00+00:00'},
        }
        c = parse_chat(raw_chat)
        self.assertEqual(c.category, 'openim')
        raw_msg = {
            'id': 'm1', 'threadId': 'g1', 'createdAt': '2026-12-20T06:00:00+00:00',
            'direction': 'incoming', 'senderId': 'wxid_a', 'type': 49, 'body': '@我 看下',
            'serverId': '999', 'mentions': {'all': False, 'self': True, 'userIds': [OWNER]},
            'quote': {'direction': 'outgoing', 'senderId': OWNER, 'embeddedText': '原问题', 'serverId': '888'},
        }
        m = parse_message(raw_msg)
        self.assertTrue(m.mentions.self_mentioned)
        self.assertEqual(m.quote.text, '原问题')

        cfg = load_config(transport='agent_wechat', agent='agy_fast')
        tr = AgentWechatTransport(cfg)
        calls = []

        def fake_run(*args, timeout=100):
            calls.append(args)
            if '--quote-message-id' in args:
                raise subprocess.CalledProcessError(1, args)
            return {'state': 'accepted'}

        tr._run = fake_run
        res = tr.send('g1', text='你好', key='k1', options=ReplyOptions(quote_msg_id='m1', quote_server_id='999'))
        self.assertEqual(res.state, 'accepted')
        self.assertEqual(len(calls), 2)
        self.assertIn('--quote-message-id', calls[0])
        self.assertNotIn('--quote-message-id', calls[1])

    def test_sqlite_wal_and_plugin_kv(self):
        with tempfile.TemporaryDirectory() as td:
            s1, s2 = State(td), State(td)
            try:
                self.assertEqual(str(s1.db.execute('PRAGMA journal_mode').fetchone()[0]).lower(), 'wal')
                s1.plugin_set('ns1', 'k1', {'a': 1})
                self.assertEqual(s2.plugin_get('ns1', 'k1'), {'a': 1})
                s1.record_sent('c1', 'hello world', msg_id='m10')
                self.assertTrue(s2.is_agent_sent('c1', Message('m10', 'c1', time.time(), 'outgoing', body='hello world')))
            finally:
                s1.close()
                s2.close()


class _LoopbackWecomWsServer:
    """本地 127.0.0.1 模拟企业微信 openws.work.weixin.qq.com 服务器(RFC6455), 零外网依赖。"""

    def __init__(self, expected_bot_id='bot_123', expected_secret='sec_456'):
        import socket
        self.expected_bot_id = expected_bot_id
        self.expected_secret = expected_secret
        self.received = []
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(('127.0.0.1', 0))
        self.port = self._sock.getsockname()[1]
        self._sock.listen(4)
        self._sock.settimeout(0.5)
        self._client = None
        self._send_lock = threading.Lock()
        self._stop = threading.Event()
        self.subscribed = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    @property
    def url(self):
        return f'ws://127.0.0.1:{self.port}/'

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._client:
            try:
                self._client.close()
            except OSError:
                pass
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=3.0)

    def _send_frame(self, text: str):
        import struct
        data = text.encode('utf-8')
        hdr = bytearray([0x81])
        if len(data) < 126:
            hdr.append(len(data))
        elif len(data) < 65536:
            hdr.append(126)
            hdr.extend(struct.pack('!H', len(data)))
        else:
            hdr.append(127)
            hdr.extend(struct.pack('!Q', len(data)))
        with self._send_lock:
            self._client.sendall(bytes(hdr) + data)

    def push_json(self, obj: dict):
        import json
        self._send_frame(json.dumps(obj, ensure_ascii=False))

    def _recv_exact(self, conn, buf: bytearray, n: int) -> bytes:
        while len(buf) < n:
            chunk = conn.recv(4096)
            if not chunk:
                raise EOFError('client closed')
            buf.extend(chunk)
        out = bytes(buf[:n])
        del buf[:n]
        return out

    def _serve(self):
        import base64
        import hashlib
        import json
        import socket
        import struct
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self._client = conn
            conn.settimeout(0.5)
            buf = bytearray()
            try:
                while b'\r\n\r\n' not in buf and not self._stop.is_set():
                    try:
                        chunk = conn.recv(4096)
                    except socket.timeout:
                        continue
                    if not chunk:
                        return
                    buf.extend(chunk)
                sep = buf.index(b'\r\n\r\n')
                head = buf[:sep].decode('latin1')
                del buf[:sep + 4]
                key = ''
                for line in head.split('\r\n')[1:]:
                    if line.lower().startswith('sec-websocket-key:'):
                        key = line.split(':', 1)[1].strip()
                accept = base64.b64encode(
                    hashlib.sha1((key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()
                ).decode('ascii')
                conn.sendall(
                    b'HTTP/1.1 101 Switching Protocols\r\n'
                    b'Upgrade: websocket\r\nConnection: Upgrade\r\n'
                    + f'Sec-WebSocket-Accept: {accept}\r\n\r\n'.encode('ascii')
                )
                while not self._stop.is_set():
                    try:
                        b1, b2 = self._recv_exact(conn, buf, 2)
                    except socket.timeout:
                        continue
                    opcode = b1 & 0x0F
                    masked = bool(b2 & 0x80)
                    length = b2 & 0x7F
                    if length == 126:
                        length = struct.unpack('!H', self._recv_exact(conn, buf, 2))[0]
                    elif length == 127:
                        length = struct.unpack('!Q', self._recv_exact(conn, buf, 8))[0]
                    mkey = self._recv_exact(conn, buf, 4) if masked else b''
                    payload = self._recv_exact(conn, buf, length) if length else b''
                    if masked:
                        payload = bytes(b ^ mkey[i & 3] for i, b in enumerate(payload))
                    if opcode == 0x8:
                        break
                    if opcode == 0x1:
                        frame = json.loads(payload.decode('utf-8'))
                        self.received.append(frame)
                        if frame.get('cmd') == 'aibot_subscribe':
                            b = frame.get('body') or {}
                            ok = (b.get('bot_id') == self.expected_bot_id and b.get('secret') == self.expected_secret)
                            self.push_json({
                                'headers': {'req_id': (frame.get('headers') or {}).get('req_id', '')},
                                'errcode': 0 if ok else 40001,
                                'errmsg': 'ok' if ok else 'invalid secret',
                            })
                            if ok:
                                self.subscribed.set()
            except Exception:
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass


class WecomAndAutoTransportTests(unittest.TestCase):
    """企业微信智能机器人长连接(真实本地 WS 模拟)、企业微信 CLI、以及 auto 自动识别测试。"""

    def test_wecom_aibot_websocket_e2e_stream_and_bot_mode(self):
        from wxtwin.plugins.transport.wecom_aibot import WecomAiBotTransport
        srv = _LoopbackWecomWsServer('bot_ok', 'sec_ok')
        srv.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg = load_config(
                    preset='wecom',
                    data_dir=td,
                    wecom_ws_url=srv.url,
                    wecom_bot_id='bot_ok',
                    wecom_secret='sec_ok',
                    wecom_owner_id='demo_user',
                    allow_chats='wr_group_1',
                )
                tr = WecomAiBotTransport(cfg)
                hybrid = HybridAgent(cfg)
                agent = EchoAgent(cfg)
                agent.is_long = hybrid.is_long
                d = Daemon(cfg, transport=tr, agent=agent)
                d.state.set('start', 0)
                tr.start()
                self.assertTrue(tr.wait_connected(timeout=5.0))
                self.assertTrue(srv.subscribed.wait(timeout=3.0))

                # 1) 单聊直接发问题(不写 /ai 前缀) -> 命中 bot 模式, 不带 -AI代发, 走 aibot_respond_msg finish=True
                srv.push_json({
                    'cmd': 'aibot_msg_callback',
                    'headers': {'req_id': 'cb_single_1'},
                    'body': {
                        'msgid': 'wm_1', 'chatid': 'single_demo_user', 'chattype': 'single',
                        'from': {'userid': 'demo_user', 'name': '林小北'},
                        'msgtype': 'text', 'text': {'content': '今天有什么安排'},
                        'create_time': int(time.time()),
                    },
                })
                # 2) 未授权成员发消息 -> 被 wecom_owner_id 白名单拦截
                srv.push_json({
                    'cmd': 'aibot_msg_callback',
                    'headers': {'req_id': 'cb_stranger'},
                    'body': {
                        'msgid': 'wm_stranger', 'chatid': 'single_other', 'chattype': 'single',
                        'from': {'userid': 'stranger_99', 'name': '陌生人'},
                        'msgtype': 'text', 'text': {'content': '帮我查机密'},
                        'create_time': int(time.time()),
                    },
                })
                # 3) 群聊 @机器人 重任务(帮我做个PPT) -> 先发 stream finish=False, 再用同一 stream.id 发 finish=True
                srv.push_json({
                    'cmd': 'aibot_msg_callback',
                    'headers': {'req_id': 'cb_group_ppt'},
                    'body': {
                        'msgid': 'wm_2', 'chatid': 'wr_group_1', 'chattype': 'group',
                        'chatname': '项目讨论群',
                        'from': {'userid': 'demo_user', 'name': '林小北'},
                        'msgtype': 'text', 'text': {'content': '@小助手 帮我做个PPT'},
                        'create_time': int(time.time()),
                    },
                })
                # 4) 企微机器人内直接用 /remember 备忘命令(无需 /ai 前缀)
                srv.push_json({
                    'cmd': 'aibot_msg_callback',
                    'headers': {'req_id': 'cb_remember'},
                    'body': {
                        'msgid': 'wm_3', 'chatid': 'single_demo_user', 'chattype': 'single',
                        'from': {'userid': 'demo_user', 'name': '林小北'},
                        'msgtype': 'text', 'text': {'content': '/remember 周三下午同步架构'},
                        'create_time': int(time.time()),
                    },
                })

                # 等待回调入内存缓冲后扫描并执行
                deadline = time.monotonic() + 3.0
                while len(tr.list_chats()) < 3 and time.monotonic() < deadline:
                    time.sleep(0.05)
                d.scan()
                drain(d)

                # 等待服务端收到全部响应帧
                deadline = time.monotonic() + 3.0
                while len([f for f in srv.received if f.get('cmd') == 'aibot_respond_msg']) < 4 and time.monotonic() < deadline:
                    time.sleep(0.05)

                resps = [f for f in srv.received if f.get('cmd') == 'aibot_respond_msg']
                by_req = {}
                for f in resps:
                    by_req.setdefault(f['headers']['req_id'], []).append(f['body']['stream'])

                # 单聊: 无 -AI代发, 1 帧 finish=True
                self.assertEqual(len(by_req.get('cb_single_1', [])), 1)
                self.assertEqual(by_req['cb_single_1'][0]['content'], '答:今天有什么安排')
                self.assertTrue(by_req['cb_single_1'][0]['finish'])

                # 陌生人: 被拦截无回复
                self.assertNotIn('cb_stranger', by_req)

                # 群聊重任务: 2 帧, 同一 stream.id, 先 finish=False(收到在做了) 后 finish=True(答:帮我做个PPT)
                ppt_frames = by_req.get('cb_group_ppt', [])
                self.assertEqual(len(ppt_frames), 2)
                self.assertEqual(ppt_frames[0]['id'], ppt_frames[1]['id'])
                self.assertFalse(ppt_frames[0]['finish'])
                self.assertIn('收到', ppt_frames[0]['content'])
                self.assertTrue(ppt_frames[1]['finish'])
                self.assertEqual(ppt_frames[1]['content'], '答:帮我做个PPT')

                # /remember 命令生效
                self.assertIn('已记住', by_req['cb_remember'][0]['content'])

                # 5) 主动推送(无 callback req_id) -> 走 aibot_send_msg
                tr.send('wr_group_1', text='定时提醒：下午三点开会', key='push1')
                deadline = time.monotonic() + 2.0
                while not any(f.get('cmd') == 'aibot_send_msg' for f in srv.received) and time.monotonic() < deadline:
                    time.sleep(0.05)
                pushes = [f for f in srv.received if f.get('cmd') == 'aibot_send_msg']
                self.assertEqual(len(pushes), 1)
                self.assertEqual(pushes[0]['body']['chatid'], 'wr_group_1')
                self.assertEqual(pushes[0]['body']['markdown']['content'], '定时提醒：下午三点开会')

                tr.stop()
                d.state.close()
        finally:
            srv.stop()

    def test_wecom_cli_transport_parsing_and_send(self):
        from wxtwin.plugins.transport.wecom_cli import WecomCliTransport
        cfg = load_config(transport='wecom_cli', agent='agy_fast')
        tr = WecomCliTransport(cfg)
        tr.bot_id = 'aib_bot_1'
        calls = []

        def fake_run(*args, timeout=60):
            calls.append(args)
            if args[:4] == ('message', 'aibot', 'sessions', 'list'):
                return {'sessions': [{'chat_id': 'wc_1', 'chat_name': '林小北(Demo)', 'chat_type': 'single',
                                      'last_msg_time': '2026-12-20 15:10:00'}]}
            if args[:3] == ('chat', 'messages', 'list'):
                return {'messages': [
                    {'userid': 'u1', 'user_name': '林小北', 'msg_type': 'text',
                     'text': {'content': '帮我查一下'}, 'send_time': '2026-12-20 15:10:00'},
                    {'userid': 'aib_bot_1', 'user_name': '林小北的机器人', 'msg_type': 'text',
                     'text': {'content': '好的'}, 'send_time': '2026-12-20 15:10:02'},
                ]}
            if args[:3] == ('message', 'aibot', 'send'):
                return {'errcode': 0}
            return {}

        tr._run = fake_run
        chats = tr.list_chats()
        self.assertEqual(len(chats), 1)
        self.assertEqual((chats[0].id, chats[0].kind, chats[0].category), ('wc_1', 'direct', 'wecom'))
        msgs = tr.list_messages('wc_1')
        self.assertEqual(len(msgs), 2)
        self.assertEqual((msgs[0].direction, msgs[0].body), ('incoming', '帮我查一下'))
        self.assertEqual(msgs[1].direction, 'outgoing')  # 识别出机器人自己发的消息
        res = tr.send('wc_1', text='已查到', key='k1')
        self.assertEqual(res.state, 'sent')
        self.assertEqual(calls[-1][:3], ('message', 'aibot', 'send'))

    def test_auto_transport_detection_and_priority(self):
        from wxtwin.plugins.transport.auto import AutoTransport, detect_transport

        # 1) 配置了企微个人号网关 -> 默认优先选 wecom_gateway (personal 身份)
        cfg_gw = load_config(preset='auto', wecom_gw_url='http://127.0.0.1:9999',
                             wecom_gw_device_id='dev_1', wecom_bot_id='b1', wecom_secret='s1', wx_bin='/bin/sh')
        chosen, _ = detect_transport(cfg_gw)
        self.assertEqual(chosen, 'wecom_gateway')
        tr_gw = AutoTransport(cfg_gw)
        self.assertEqual((tr_gw.resolved_name, tr_gw.platform, tr_gw.identity_mode),
                         ('wecom_gateway', 'wecom', 'personal'))

        # 2) 未配企微网关但配了企微 bot 凭证 -> 选 wecom_aibot
        cfg_wecom = load_config(preset='auto', wecom_gw_url='', wecom_gw_device_id='',
                                wecom_bot_id='b1', wecom_secret='s1', wx_bin='/bin/sh')
        chosen, _ = detect_transport(cfg_wecom)
        self.assertEqual(chosen, 'wecom_aibot')
        tr = AutoTransport(cfg_wecom)
        self.assertEqual((tr.resolved_name, tr.platform, tr.identity_mode), ('wecom_aibot', 'wecom', 'bot'))

        # 3) 通过 auto_prefer 改为个人微信优先 -> 选 agent_wechat
        cfg_prefer_wx = load_config(preset='auto', wecom_bot_id='b1', wecom_secret='s1',
                                    wx_bin='/bin/sh', auto_prefer='agent_wechat,wecom_aibot')
        tr2 = AutoTransport(cfg_prefer_wx)
        self.assertEqual((tr2.resolved_name, tr2.platform, tr2.identity_mode), ('agent_wechat', 'wechat', 'personal'))

        # 4) 没有任何可用通道 -> 抛出清晰引导错误
        cfg_none = load_config(preset='auto', wecom_gw_url='', wecom_gw_device_id='',
                               wecom_bot_id='', wecom_secret='',
                               wecom_cli_bin='__nonexistent_wecom_cli__', wx_bin='/__nonexistent__/wx')
        with self.assertRaises(RuntimeError) as ctx:
            AutoTransport(cfg_none)
        self.assertIn('WXTWIN_WECOM_GW_URL', str(ctx.exception))

    def test_wecom_gateway_personal_mode_loopback_e2e(self):
        """端到端模拟企业微信本人号协议网关: 回调注册、HMAC 验签、本人 /ai、防自回 echo、群强门禁 @本人、/mute。"""
        import json
        import urllib.error
        import urllib.request
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from wxtwin.plugins.transport.wecom_gateway import WecomGatewayTransport, compute_webhook_signature

        gw_requests = []

        class _FakeGwHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get('Content-Length') or 0)
                body = json.loads(self.rfile.read(n).decode('utf-8')) if n else {}
                gw_requests.append({
                    'path': self.path,
                    'app_key': self.headers.get('X-App-Key'),
                    'app_secret': self.headers.get('X-App-Secret'),
                    'body': body,
                })
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps({'code': 0, 'msgid': f'gw_sent_{len(gw_requests)}'}).encode('utf-8'))

            def log_message(self, format, *args):
                pass

        gw_srv = ThreadingHTTPServer(('127.0.0.1', 0), _FakeGwHandler)
        gw_port = gw_srv.server_address[1]
        gw_thread = threading.Thread(target=gw_srv.serve_forever, daemon=True)
        gw_thread.start()

        try:
            with tempfile.TemporaryDirectory() as td:
                hook_secret = 'wh_sec_test'
                cfg = load_config(
                    preset='wecom_personal',
                    data_dir=td,
                    wecom_gw_url=f'http://127.0.0.1:{gw_port}',
                    wecom_gw_app_key='ak_1',
                    wecom_gw_app_secret='as_2',
                    wecom_gw_device_id='dev_me',
                    wecom_gw_owner_uin='uin_me_888',
                    wecom_gw_webhook_secret=hook_secret,
                    wecom_gw_listen_host='127.0.0.1',
                    wecom_gw_listen_port=0,
                    wecom_gw_callback_url='http://127.0.0.1:18799/hook',
                    autoreply_chats='R:9001',
                    listen_strict=True,
                )
                tr = WecomGatewayTransport(cfg)
                agent = EchoAgent(cfg)
                d = Daemon(cfg, transport=tr, agent=agent)
                d.state.set('start', 0)
                tr.start()
                try:
                    # 1) start() 自动向网关注册 /device/callback
                    self.assertEqual(gw_requests[0]['path'], '/device/callback')
                    self.assertEqual(gw_requests[0]['app_key'], 'ak_1')
                    self.assertEqual(gw_requests[0]['body']['device_id'], 'dev_me')

                    hook_url = f'http://127.0.0.1:{tr.bound_port}/hook'

                    def push_hook(payload: dict, *, bad_sig: bool = False):
                        raw = json.dumps(payload, ensure_ascii=False).encode('utf-8')
                        sig = 'deadbeef' if bad_sig else compute_webhook_signature(hook_secret, raw)
                        req = urllib.request.Request(
                            hook_url, data=raw,
                            headers={'Content-Type': 'application/json', 'X-Signature': sig},
                            method='POST',
                        )
                        with urllib.request.urlopen(req, timeout=5) as resp:
                            return resp.status, json.loads(resp.read().decode('utf-8'))

                    # 2) 非法 HMAC 签名必须 403 拒绝
                    with self.assertRaises(urllib.error.HTTPError) as err:
                        push_hook({'notify_type': 11010, 'message': {'sender': 'x', 'roomid': '0', 'content': 'hi'}}, bad_sig=True)
                    self.assertEqual(err.exception.code, 403)

                    # 3) 本人在企微群 R:9001 发 /ai -> 以本人身份发回 R:9001(带 -AI代发)
                    now_ts = int(time.time())
                    status, _ = push_hook({
                        'device_id': 'dev_me', 'notify_type': 11010,
                        'message': {
                            'msgid': 'gwm_1', 'msg_type': 2, 'sender': 'uin_me_888',
                            'roomid': '9001', 'room_name': '企微核心群',
                            'content': '/ai 总结一下方案', 'send_time': now_ts,
                        },
                    })
                    self.assertEqual(status, 200)
                    # 群友闲聊(未 @ 本人) -> 强门禁拦截
                    push_hook({
                        'device_id': 'dev_me', 'notify_type': 11010,
                        'message': {
                            'msgid': 'gwm_2', 'msg_type': 2, 'sender': 'uin_colleague',
                            'roomid': '9001', 'room_name': '企微核心群',
                            'content': '今天午饭吃啥', 'send_time': now_ts + 1,
                        },
                    })
                    # 群友 @本人 -> 触发 group_autoreply
                    push_hook({
                        'device_id': 'dev_me', 'notify_type': 11010,
                        'message': {
                            'msgid': 'gwm_3', 'msg_type': 2, 'sender': 'uin_colleague',
                            'roomid': '9001', 'room_name': '企微核心群',
                            'content': '@林小北 下午评审几点', 'at_list': ['uin_me_888'],
                            'send_time': now_ts + 2,
                        },
                    })

                    d.agent.run = lambda t, wd: Result(text=f'答:{t.question}' if t.mode == 'ask' else '三点准时开始')
                    d.scan()
                    drain(d)

                    sent_calls = [r for r in gw_requests if r['path'] == '/v1/wecom/msg/send_text']
                    self.assertEqual(len(sent_calls), 2)
                    self.assertEqual(sent_calls[0]['body']['conversation_id'], 'R:9001')
                    self.assertEqual(sent_calls[0]['body']['content'], '答:总结一下方案 -AI代发')
                    self.assertEqual(sent_calls[1]['body']['content'], '三点准时开始 -AI代发')

                    # 4) 模拟网关把 AI 刚发出去的消息作为 outgoing echo 推回来 -> 内核防自回账本 100% 拦截!
                    d.pool = __import__('concurrent.futures').futures.ThreadPoolExecutor(max_workers=2)
                    push_hook({
                        'device_id': 'dev_me', 'notify_type': 11010,
                        'message': {
                            'msgid': 'gw_sent_2', 'msg_type': 2, 'sender': 'uin_me_888',
                            'roomid': '9001', 'content': sent_calls[0]['body']['content'],
                            'send_time': now_ts + 3,
                        },
                    })
                    d.last_seen.clear()
                    d.scan()
                    drain(d)
                    self.assertEqual(len([r for r in gw_requests if r['path'] == '/v1/wecom/msg/send_text']), 2)
                finally:
                    tr.stop()
                    d.state.close()
        finally:
            gw_srv.shutdown()
            gw_srv.server_close()

    def test_wecom_gateway_qr_login_auto_saves_and_auto_detects_without_env(self):
        """扫码登录后自动保存凭证到 plugin_kv, 下次启动零环境变量即可被 auto 自动识别并恢复。"""
        import json
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from wxtwin.plugins.transport.auto import AutoTransport
        from wxtwin.plugins.transport.wecom_gateway import WecomGatewayTransport

        poll_count = {'n': 0}

        class _QrGwHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get('Content-Length') or 0)
                if n:
                    self.rfile.read(n)
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                if self.path == '/v1/wecom/login/qrcode':
                    resp = {'code': 0, 'data': {'login_key': 'lk_99', 'qrcode_url': 'https://example.invalid/qr/99'}}
                elif self.path == '/v1/wecom/login/check':
                    poll_count['n'] += 1
                    if poll_count['n'] == 1:
                        resp = {'code': 0, 'data': {'status': 'waiting'}}
                    else:
                        resp = {'code': 0, 'data': {
                            'status': 'success', 'device_id': 'dev_scanned',
                            'owner_uin': 'uin_scanned', 'webhook_secret': 'sec_scanned',
                        }}
                else:
                    resp = {'code': 0}
                self.wfile.write(json.dumps(resp).encode('utf-8'))

            def log_message(self, format, *args):
                pass

        srv = ThreadingHTTPServer(('127.0.0.1', 0), _QrGwHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg = load_config(transport='wecom_gateway', data_dir=td,
                                  wecom_gw_url='', wecom_gw_device_id='', wecom_gw_owner_uin='')
                st = State(td)
                seen_qr = []
                try:
                    tr = WecomGatewayTransport(cfg)
                    res = tr.login(state=st, url=f'http://127.0.0.1:{port}', poll_interval=0.05,
                                   on_qrcode=lambda u, d: seen_qr.append(u))
                    self.assertTrue(res['ok'])
                    self.assertEqual(seen_qr, ['https://example.invalid/qr/99'])
                    self.assertEqual((res['device_id'], res['owner_uin']), ('dev_scanned', 'uin_scanned'))
                finally:
                    st.close()

                # 下次零环境变量启动 auto -> 自动从 plugin_kv 识别到已扫码的 wecom_gateway!
                cfg2 = load_config(preset='auto', data_dir=td, wecom_gw_url='', wecom_gw_device_id='',
                                   wecom_bot_id='', wecom_secret='', wx_bin='/__nonexistent__/wx')
                auto_tr = AutoTransport(cfg2)
                self.assertEqual(auto_tr.resolved_name, 'wecom_gateway')
                self.assertEqual(auto_tr.inner.device_id, 'dev_scanned')
                self.assertEqual(auto_tr.inner.owner_uin, 'uin_scanned')
                self.assertEqual(auto_tr.inner.webhook_secret, 'sec_scanned')
        finally:
            srv.shutdown()
            srv.server_close()

    def test_interactive_one_click_wizard_flows(self):
        """模拟傻瓜式一键启动向导: 选个人微信(直接回车)、选企微本人号(扫码)、选企微机器人, 全程零真实微信交互。"""
        from wxtwin.wizard import interactive_start

        # 1) 已就绪时直接回车秒启(个人微信)
        with tempfile.TemporaryDirectory() as td:
            env_file = Path(td) / '.env'
            cfg = load_config(preset='recommended', data_dir=td, wx_bin='/bin/sh')
            answers = iter(['', '1'])   # 直接回车确认当前通道 -> 前台运行
            launched = []
            with mock.patch('wxtwin.plugins.transport.agent_wechat.AgentWechatTransport.login',
                            return_value={'ok': True, 'detail': 'online', 'owner_id': 'wxid_demo'}):
                interactive_start(
                    cfg, input_fn=lambda _: next(answers), print_fn=lambda *a: None,
                    env_path=env_file, launcher_fn=lambda c, background, dry_run: launched.append((c, background)),
                )
            self.assertEqual(len(launched), 1)
            self.assertEqual(launched[0][0]['transport'], 'agent_wechat')
            self.assertFalse(launched[0][1])
            self.assertIn('WXTWIN_PRESET=recommended', env_file.read_text())

        # 2) 切换选择 3(企业微信智能机器人) -> 凭证自动落 plugin_kv, 下次免填
        with tempfile.TemporaryDirectory() as td:
            env_file = Path(td) / '.env'
            cfg = load_config(preset='recommended', data_dir=td, wx_bin='/__nonexistent__/wx',
                              wecom_bot_id='', wecom_secret='')
            answers = iter(['3', 'bot_id_demo', 'bot_sec_demo', '2'])  # 选3 -> 填凭证 -> 后台常驻
            launched = []
            interactive_start(
                cfg, reconfigure=True, input_fn=lambda _: next(answers), print_fn=lambda *a: None,
                env_path=env_file, launcher_fn=lambda c, background, dry_run: launched.append((c, background)),
            )
            self.assertEqual(launched[0][0]['transport'], 'wecom_aibot')
            self.assertTrue(launched[0][1])
            st = State(td)
            try:
                saved = st.plugin_get('transport:wecom_aibot', 'session')
                self.assertEqual(saved['bot_id'], 'bot_id_demo')
                self.assertEqual(saved['secret'], 'bot_sec_demo')
            finally:
                st.close()


class SecurityAndAgyMigrationTests(unittest.TestCase):
    """覆盖 codex→agy 切换、轻量分流模型、群白名单、bot 封闭保护、pre-send 防自回与 wecom_cli 边界。"""

    def test_no_codex_default_in_presets_or_hybrid(self):
        for preset_name, info in PRESETS.items():
            self.assertNotEqual(info['plugins']['agent'], 'codex', f'preset {preset_name} 不应默认使用 codex')
        cfg = load_config(transport='mock', agent='hybrid')
        h = HybridAgent(cfg)
        self.assertIsInstance(h.agy, AgyAgent)
        self.assertIsInstance(h.triage, AgyTriageAgent)
        self.assertEqual(h.triage.cfg['agy_triage_model'], 'gemini-helium-low')
        self.assertEqual(h.triage.cfg['agy_triage_fallback_models'], 'gemini-4-hydrogen-low')
        self.assertEqual(
            h.status()['triage_models'],
            ['gemini-helium-low', 'gemini-4-hydrogen-low', '(default)'],
        )
        m = Message('m1', 'g1', time.time(), 'incoming', 'u1', body='@我 在吗')
        ask_task = Task('g1', '群', 'group', m, question='帮我做个PPT', mode='ask')
        ar_task = Task('g1', '群', 'group', m, question=None, mode='autoreply', meta={'readonly': True})
        self.assertIs(h.pick(ask_task), h.agy)
        self.assertIs(h.pick(ar_task), h.triage)
        self.assertTrue(h.is_long(ask_task))
        self.assertFalse(h.is_long(ar_task))

    def test_agy_triage_invocation_and_output_parsing(self):
        self.assertEqual(
            parse_triage_output('{"status":"SUCCESS","structured_output":{"reply":"三点见"}}'),
            '三点见',
        )
        self.assertEqual(
            parse_triage_output('{"status":"SUCCESS","response":"{\\"reply\\":\\"ok\\"}\\n{\\"reply\\":\\"{\\\\\\"reply\\\\\\":\\\\\\"ok\\\\\\"}\\"}"}'),
            'ok',
        )
        self.assertEqual(parse_triage_output('纯文本兜底'), '纯文本兜底')

        cfg = load_config(transport='mock', agent='agy_fast')
        agent = AgyTriageAgent(cfg)
        seen = []

        def fake_run(args, *, cwd, timeout, cancel_event=None, stdin_text=None, stdout=None, stderr=None):
            seen.append(list(args))
            stdout.write('{"status":"SUCCESS","structured_output":{"reply":"轻量回复"}}')
            return 0

        with tempfile.TemporaryDirectory() as td, \
                mock.patch('wxtwin.plugins.agent.agy.run_cancellable', side_effect=fake_run):
            m = Message('m1', 'g1', time.time(), 'incoming', 'u1', body='@我 在吗')
            res = agent.run(Task('g1', '群', 'group', m, question=None, mode='autoreply'), Path(td))
            self.assertEqual(res.text, '轻量回复')
            self.assertEqual(len(seen), 1)
            self.assertIn('--model', seen[0])
            self.assertEqual(seen[0][seen[0].index('--model') + 1], 'gemini-helium-low')
            self.assertIn('--disable-slash-commands', seen[0])
            self.assertIn('--sandbox', seen[0])

    def test_group_allowlist_blocks_unrelated_groups_but_keeps_dms(self):
        d, tr = make_daemon(comms='group_autoreply', autoreply_chats='g_allowed', scan_all_groups=False)
        tr.add_chat('g_unrelated', '无关群', kind='group')
        tr.add_chat('g_allowed', '白名单群', kind='group')
        tr.add_chat('dm_1', '好友私聊', kind='direct')
        tr.add_chat('filehelper', '文件传输助手', kind='system', category='system')

        # 在无关群、白名单群、私聊、文件助手里同时发 /ai
        tr.push_message('g_unrelated', '/ai 不应扫描', mine=True)
        tr.push_message('g_allowed', '/ai 白名单群', mine=True)
        tr.push_message('dm_1', '/ai 私聊测试', mine=True)
        tr.push_message('filehelper', '/ai 助手测试', mine=True)

        scanned_chats = []
        orig_list = tr.list_messages
        def spy_list(cid, limit=30):
            scanned_chats.append(cid)
            return orig_list(cid, limit)
        tr.list_messages = spy_list

        d.scan()
        drain(d)
        self.assertNotIn('g_unrelated', scanned_chats)
        sent_chats = {r['chat_id'] for r in tr.sent}
        self.assertEqual(sent_chats, {'g_allowed', 'dm_1', 'filehelper'})

        # 显式配置 allow_chats 也允许扫描指定群(但不开启自动接话)
        d2, tr2 = make_daemon(comms='default', allow_chats='g_only_ask', scan_all_groups=False)
        tr2.add_chat('g_other', '其他群', kind='group')
        tr2.add_chat('g_only_ask', '提问群', kind='group')
        tr2.push_message('g_other', '/ai 不扫', mine=True)
        tr2.push_message('g_only_ask', '/ai 可问', mine=True)
        d2.scan()
        drain(d2)
        self.assertEqual([r['chat_id'] for r in tr2.sent], ['g_only_ask'])

    def test_bot_mode_fail_closed_when_allowlist_empty(self):
        cfg = load_config(
            transport='mock', comms='default', agent='agy_fast',
            wecom_owner_id='', allowed_users='', bot_allow_anyone=False,
        )
        tr = MockTransport(cfg, identity_mode='bot', platform='wecom')
        d = Daemon(cfg, transport=tr, agent=EchoAgent(cfg))
        d.state.set('start', 0)
        dm = tr.add_chat('dm_stranger', '陌生人', kind='direct')
        msg = tr.push_message('dm_stranger', '你好', mine=False, sender_id='stranger_1')
        with mock.patch('sys.stderr') as _:
            self.assertIsNone(d.comms.owner_question(d.ctx, dm, msg))

        # 显式开启 bot_allow_anyone=True 后放行
        cfg_open = load_config(
            transport='mock', comms='default', agent='agy_fast',
            wecom_owner_id='', allowed_users='', bot_allow_anyone=True,
        )
        tr_open = MockTransport(cfg_open, identity_mode='bot', platform='wecom')
        d_open = Daemon(cfg_open, transport=tr_open, agent=EchoAgent(cfg_open))
        d_open.state.set('start', 0)
        self.assertEqual(d_open.comms.owner_question(d_open.ctx, dm, msg), '你好')

    def test_wecom_cli_group_mention_strict_and_missing_bot_id_safe(self):
        base = {'chat_id': 'grp_1', 'userid': 'alice', 'msg_type': 'text', 'send_time': '2026-12-20 15:10:00'}

        # 拒绝邮箱与 @他人
        m_email = parse_wecom_cli_message(
            {**base, 'text': {'content': '联系我 test@example.com'}},
            bot_id='bot_1', chat_kind='group', bot_name='小助手',
        )
        self.assertFalse(m_email.mentions.self_mentioned)
        self.assertEqual(m_email.direction, 'incoming')

        m_other = parse_wecom_cli_message(
            {**base, 'text': {'content': '@张三 帮看下需求'}},
            bot_id='bot_1', chat_kind='group', bot_name='小助手',
        )
        self.assertFalse(m_other.mentions.self_mentioned)

        m_email_like_bot = parse_wecom_cli_message(
            {**base, 'text': {'content': 'mail@bot_1.com'}},
            bot_id='bot_1', chat_kind='group', bot_name='小助手',
        )
        self.assertFalse(m_email_like_bot.mentions.self_mentioned)

        # 接受真实 @bot_name / 结构化 userIds / at_me / mentions.self
        m_bot_name = parse_wecom_cli_message(
            {**base, 'text': {'content': '@小助手 帮我总结'}},
            bot_id='bot_1', chat_kind='group', bot_name='小助手',
        )
        self.assertTrue(m_bot_name.mentions.self_mentioned)

        m_structured = parse_wecom_cli_message(
            {**base, 'text': {'content': '你好'}, 'at_list': ['bot_1']},
            bot_id='bot_1', chat_kind='group',
        )
        self.assertTrue(m_structured.mentions.self_mentioned)

        # bot_id 缺失时不能静默翻为 incoming, 必须 fail-closed 为 unknown 并告警
        m_nobot = parse_wecom_cli_message(
            {**base, 'text': {'content': '不知道是谁发的'}},
            bot_id='', chat_kind='group',
        )
        self.assertEqual(m_nobot.direction, 'unknown')

        cfg = load_config(transport='wecom_cli', agent='agy_fast', wecom_cli_bot_id='')
        tr = WecomCliTransport(cfg)
        with mock.patch.object(tr, 'ensure_connected', return_value=(False, 'auth_error')), \
                mock.patch.object(tr, '_run', return_value={'messages': [{**base, 'text': {'content': 'hi'}}]}), \
                mock.patch('sys.stderr') as fake_err:
            msgs = tr.list_messages('grp_1')
            self.assertEqual(msgs[0].direction, 'unknown')
            self.assertTrue(fake_err.write.called)

    def test_presend_ledger_blocks_echo_race_and_timeout_exception(self):
        d, tr = make_daemon(comms='default', return_ids=True, echo_to_chat=False)
        tr.add_chat('c1', '私聊', kind='direct')
        trigger_msg = tr.push_message('c1', '/ai 测试预登记', mine=True)
        task = Task('c1', '私聊', 'direct', trigger_msg, question='测试预登记', mode='ask',
                    meta={'identity_mode': 'personal'})

        # 1) 竞态: 在 transport.send() 尚未返回时, 回推消息已经到达 -> 必须被预登记指纹拦截!
        echo_checked = []
        def racing_send(chat_id, *, text=None, file=None, key='', options=None):
            early_echo = Message('race_mid', chat_id, time.time(), 'incoming', 'bot_or_self', body=text)
            echo_checked.append(d.is_agent_message(chat_id, early_echo))
            return type('R', (), {'state': 'sent', 'msg_id': 'real_mid', 'server_id': 'real_sid'})()
        tr.send = racing_send
        d.send(task, text='你好 -AI代发', key='k_race')
        self.assertEqual(echo_checked, [True])
        # 返回后也应回填真实 msg_id / server_id
        self.assertTrue(d.state.is_agent_sent('c1', Message('real_mid', 'c1', time.time(), 'outgoing', body='其他内容')))

        # 2) 超时异常: transport.send() 抛出 TimeoutExpired, 指纹必须保留防止随后到达的消息自触发!
        def timeout_send(chat_id, *, text=None, file=None, key='', options=None):
            raise subprocess.TimeoutExpired(['wecom-cli'], 30)
        tr.send = timeout_send
        with self.assertRaises(subprocess.TimeoutExpired):
            d.send(task, text='可能已送达 -AI代发', key='k_timeout')
        later_echo = Message('late_mid', 'c1', time.time(), 'incoming', 'bot_or_self', body='可能已送达 -AI代发')
        self.assertTrue(d.is_agent_message('c1', later_echo))
        drain(d)

    def test_bot_signature_matching_in_has_signature_and_quote_guard(self):
        cfg = load_config(
            transport='mock', comms='group_autoreply', agent='agy_fast',
            signature='', bot_signature='[AI回复]',
        )
        tr = MockTransport(cfg, identity_mode='bot', platform='wecom')
        d = Daemon(cfg, transport=tr, agent=EchoAgent(cfg))
        self.assertTrue(d.comms.has_signature('这是回答 [AI回复]'))
        self.assertFalse(d.comms.has_signature('普通消息'))
        self.assertTrue(d.is_agent_message('c1', Message('m1', 'c1', time.time(), 'incoming', body='你好 [AI回复]')))

        # 引用带 bot_signature 的 AI 消息不算引用本人真实消息
        q_msg = Message(
            'm2', 'g1', time.time(), 'incoming', 'u1', body='笑死',
            quote=Quote(sender_id=OWNER, direction='outgoing', text='回答 [AI回复]'),
        )
        self.assertFalse(replies_to_owner_real(q_msg, OWNER, signature='', bot_signature='[AI回复]'))


class RealtimeEventsTests(unittest.TestCase):
    """覆盖 wx events 实时唤醒、低频兜底轮询、降级重连、安全守卫与优雅退出。"""

    def test_parse_event_line_real_wx_shapes(self):
        import json

        # 1) 真实入站 message.committed (带 threadId / cursor)
        ev_in = parse_event_line(json.dumps({
            'accountId': 'account-demo',
            'createdAt': '2026-12-28T15:59:36.095346+00:00',
            'cursor': '21191',
            'data': {
                'direction': 'incoming',
                'messageId': 'msg_in_1',
                'origin': 'live',
                'threadId': '10000000001@chatroom',
            },
            'kind': 'message.committed',
        }))
        self.assertEqual(ev_in['cursor'], '21191')
        self.assertEqual(ev_in['thread_id'], '10000000001@chatroom')
        self.assertTrue(ev_in['is_message'])

        # 2) 本人在手机/PC 发出的 live outgoing 消息必须放行(用于 /ai 指令)
        ev_owner = parse_event_line(json.dumps({
            'cursor': '21192',
            'data': {'direction': 'outgoing', 'messageId': 'msg_o', 'origin': 'live', 'threadId': 'filehelper'},
            'kind': 'message.committed',
        }))
        self.assertTrue(ev_owner['is_message'])
        self.assertEqual(ev_owner['thread_id'], 'filehelper')

        # 3) local_send 是本机 wx API 发送的回声, 不必触发无效唤醒
        ev_local = parse_event_line(json.dumps({
            'cursor': '21201',
            'data': {'direction': 'outgoing', 'messageId': 'msg_ls', 'origin': 'local_send', 'threadId': '10000000001@chatroom'},
            'kind': 'message.committed',
        }))
        self.assertEqual(ev_local['cursor'], '21201')
        self.assertFalse(ev_local['is_message'])

        # 4) 非消息事件 (sync.committed / account.push / send.updated) 只更新游标不唤醒
        for kind in ('sync.committed', 'sync.received', 'account.push', 'send.updated'):
            ev = parse_event_line(json.dumps({'cursor': '21205', 'data': {}, 'kind': kind}))
            self.assertEqual(ev['cursor'], '21205')
            self.assertFalse(ev['is_message'])

        # 5) 空行、非法 JSON、非对象 JSON 容错返回 None
        self.assertIsNone(parse_event_line(''))
        self.assertIsNone(parse_event_line('   \n'))
        self.assertIsNone(parse_event_line('not-json{'))
        self.assertIsNone(parse_event_line('["list"]'))

    def _make_fake_wx(self, td: str, body: str) -> str:
        p = Path(td) / 'fake_wx'
        p.write_text(f'#!{sys.executable}\n{body}\n', encoding='utf-8')
        p.chmod(0o755)
        return str(p)

    def test_realtime_wakeup_coalescing_and_clean_shutdown(self):
        with tempfile.TemporaryDirectory() as td:
            ready_file = Path(td) / 'ready'
            go_file = Path(td) / 'go'
            script = (
                'import json, os, sys, time\n'
                f'open({str(ready_file)!r}, "w").write("1")\n'
                f'while not os.path.exists({str(go_file)!r}):\n'
                '    time.sleep(0.01)\n'
                'for i, tid in enumerate(["g1", "g1", "g2", "g1"]):\n'
                '    print(json.dumps({"cursor": str(100+i), "kind": "message.committed", '
                '"data": {"direction": "incoming", "origin": "live", "threadId": tid}}), flush=True)\n'
                '    time.sleep(0.01)\n'
                'print(json.dumps({"cursor": "104", "kind": "sync.committed", "data": {}}), flush=True)\n'
                'while True:\n'
                '    time.sleep(1.0)\n'
            )
            fake_wx = self._make_fake_wx(td, script)
            cfg = load_config(
                transport='agent_wechat', data_dir=td,
                wx_bin=fake_wx, wx_events_enabled=True, wx_events_debounce=0.08,
            )
            tr = AgentWechatTransport(cfg)
            tr.start()
            try:
                self.assertTrue(tr.has_realtime_events())
                deadline = time.monotonic() + 5.0
                while not ready_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(ready_file.exists())
                t0 = time.monotonic()
                go_file.write_text('1')
                chats = tr.wait_for_events(timeout=60.0)
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 0.5)
                self.assertEqual(chats, ['g1', 'g2'])
                self.assertEqual(tr.status()['events']['cursor'] if False else tr._ev_cursor, '104')
                proc = tr._ev_proc
                self.assertIsNotNone(proc)
            finally:
                tr.stop()

            self.assertFalse(tr.has_realtime_events())
            self.assertIsNotNone(proc.poll())  # 子进程必须已被回收终止
            self.assertIsNone(tr._ev_thread)

    def test_daemon_fast_hint_scan_guards_and_no_fallback_starvation(self):
        d, tr = make_daemon(
            comms='default',
            scan_all_groups=False,
            allow_chats='g_allowed',
            fallback_poll_seconds=0.35,
            poll_seconds=0.1,
        )
        tr.add_chat('g_allowed', '白名单群', kind='group')
        tr.add_chat('g_blocked', '非白名单群', kind='group')
        tr.add_chat('dm_1', '私聊', kind='direct')

        # 为 MockTransport 挂上可控实时事件与 get_chat
        ev_wake = threading.Event()
        ev_queue = []
        ev_lock = threading.Lock()
        full_scans = []
        orig_list_chats = tr.list_chats
        orig_list_msgs = tr.list_messages
        msg_scans = []

        def spy_list_chats(limit=40):
            full_scans.append(time.monotonic())
            return orig_list_chats(limit)

        def spy_list_msgs(cid, limit=30):
            msg_scans.append(cid)
            return orig_list_msgs(cid, limit)

        def get_chat(cid):
            return tr.chats.get(cid)

        def wait_for_events(timeout):
            ev_wake.wait(timeout=timeout)
            with ev_lock:
                out = list(ev_queue)
                ev_queue.clear()
                ev_wake.clear()
            return out

        def emit_hint(cid):
            with ev_lock:
                ev_queue.append(cid)
                ev_wake.set()

        tr.list_chats = spy_list_chats
        tr.list_messages = spy_list_msgs
        tr.get_chat = get_chat
        tr.has_realtime_events = lambda: True
        tr.wait_for_events = wait_for_events
        tr.wake = ev_wake.set

        stop_ev = threading.Event()
        runner = threading.Thread(target=d.run_forever, kwargs={'stop_event': stop_ev}, daemon=True)
        runner.start()
        try:
            # 等待初始全量扫描完成
            deadline = time.monotonic() + 1.0
            while len(full_scans) < 1 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(len(full_scans), 1)

            # 1) 非白名单群、过期消息、自发消息都必须被安全守卫拦截
            tr.push_message('g_blocked', '/ai 不该响应', mine=True, msg_id='blk_1')
            emit_hint('g_blocked')
            tr.push_message('dm_1', '/ai 过期消息', mine=True, created_at=time.time() - 900, msg_id='stale_1')
            d.state.record_sent('dm_1', '/ai 自发防循环', msg_id='self_1')
            tr.push_message('dm_1', '/ai 自发防循环', mine=True, msg_id='self_1')
            emit_hint('dm_1')
            time.sleep(0.08)
            self.assertNotIn('g_blocked', msg_scans)
            self.assertEqual(tr.sent, [])

            # 2) 白名单群发 /ai -> sub-second 唤醒响应(远小于 fallback_poll_seconds)
            t0 = time.monotonic()
            tr.push_message('g_allowed', '/ai 实时唤醒测试', mine=True, msg_id='live_1')
            emit_hint('g_allowed')
            deadline = time.monotonic() + 0.5
            while len(tr.sent) < 1 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(len(tr.sent), 1)
            self.assertLess(time.monotonic() - t0, 0.5)
            self.assertEqual(tr.sent[0]['text'], '答:实时唤醒测试 -AI代发')

            # 3) 持续噪音 hint 不应饿死周期性兜底全量扫描
            noise_end = time.monotonic() + 0.55
            while time.monotonic() < noise_end:
                emit_hint('g_blocked')
                time.sleep(0.04)
            self.assertGreaterEqual(len(full_scans), 2)
        finally:
            stop_ev.set()
            ev_wake.set()
            runner.join(timeout=2.0)
            drain(d)

    def test_events_disconnect_degraded_fallback_and_reconnect_with_cursor(self):
        with tempfile.TemporaryDirectory() as td:
            log_file = Path(td) / 'calls.txt'
            # 第 1 次启动吐出 cursor=500 后立刻退出(模拟断线); 第 2 次启动检查是否携带 --after 500 并稳定存活
            script = (
                'import json, sys, time\n'
                f'log_p = {str(log_file)!r}\n'
                'with open(log_p, "a") as f:\n'
                '    f.write(" ".join(sys.argv[1:]) + "\\n")\n'
                'lines = open(log_p).read().splitlines()\n'
                'if len(lines) == 1:\n'
                '    print(json.dumps({"cursor": "500", "kind": "sync.committed", "data": {}}), flush=True)\n'
                '    sys.exit(2)\n'
                'while True:\n'
                '    time.sleep(1.0)\n'
            )
            fake_wx = self._make_fake_wx(td, script)
            cfg = load_config(
                transport='agent_wechat', data_dir=td,
                wx_bin=fake_wx, wx_events_enabled=True, wx_events_backoff_max=2.0,
            )
            tr = AgentWechatTransport(cfg)
            tr.start()
            try:
                # 首次退出后应处于降级态(has_realtime_events=False 且 reconnects >= 1)
                deadline = time.monotonic() + 5.0
                while (tr.has_realtime_events() or tr._ev_reconnects < 1) and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertFalse(tr.has_realtime_events())
                self.assertGreaterEqual(tr._ev_reconnects, 1)

                # 等待退避重连后恢复连接, 且第 2 次启动必须携带 --after 500
                deadline = time.monotonic() + 6.0
                while not tr.has_realtime_events() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(tr.has_realtime_events())
                calls = log_file.read_text().splitlines()
                self.assertGreaterEqual(len(calls), 2)
                self.assertIn('--after 500', calls[1])
            finally:
                tr.stop()

    def test_missing_wx_binary_degrades_gracefully_without_busy_loop(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = load_config(
                transport='agent_wechat', data_dir=td,
                wx_bin='/__nonexistent__/wx', wx_events_enabled=True,
            )
            tr = AgentWechatTransport(cfg)
            tr.start()
            try:
                self.assertFalse(tr.has_realtime_events())
                t0 = time.monotonic()
                chats = tr.wait_for_events(timeout=0.15)
                elapsed = time.monotonic() - t0
                self.assertEqual(chats, [])
                self.assertGreaterEqual(elapsed, 0.12)  # 无忙等
                self.assertTrue(tr._ev_last_error)
            finally:
                tr.stop()

    def test_non_push_transport_unaffected(self):
        cfg = load_config(transport='wecom_cli', agent='agy_fast')
        tr = WecomCliTransport(cfg)
        self.assertFalse(tr.has_realtime_events())
        self.assertIsNone(tr.get_chat('any_id'))
        t0 = time.monotonic()
        self.assertEqual(tr.wait_for_events(0.08), [])
        self.assertGreaterEqual(time.monotonic() - t0, 0.06)
        # wake() 应能立刻打断 wait_for_events
        tr.wake()
        t1 = time.monotonic()
        self.assertEqual(tr.wait_for_events(5.0), [])
        self.assertLess(time.monotonic() - t1, 0.5)


if __name__ == '__main__':
    unittest.main()
