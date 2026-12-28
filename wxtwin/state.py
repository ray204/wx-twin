"""核心持久化状态(内核层, 不含任何具体业务插件的硬编码字段):
- SQLite WAL + busy_timeout=30s + synchronous=NORMAL + 写锁退避重试(对齐 lark-twin b59bf1b);
- tasks: 任务幂等去重与状态机;
- sent_messages: 防自回账本(按 msg_id / server_id / 正文指纹三合一, 对齐 lark-twin f10f0e7);
- settings: 内核设置(如首次启动水位 start);
- plugin_kv: 通用命名空间 KV, 供各插件持久保存自己的状态(如群静默列表、会话笔记等)。"""
import functools
import json
import random
import re
import sqlite3
import threading
import time
from pathlib import Path

from .models import Message

# status: queued -> running -> replied / skipped / failed / cancelled / abandoned
SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    msg_id TEXT PRIMARY KEY, chat_id TEXT, chat_name TEXT, mode TEXT, question TEXT,
    status TEXT, reply TEXT, files TEXT, error TEXT, workdir TEXT,
    created REAL, updated REAL);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS sent_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id TEXT NOT NULL,
    msg_id TEXT DEFAULT '',
    server_id TEXT DEFAULT '',
    text_norm TEXT DEFAULT '',
    created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS plugin_kv (
    namespace TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    updated REAL NOT NULL,
    PRIMARY KEY (namespace, key));
CREATE INDEX IF NOT EXISTS ix_sent_chat_created ON sent_messages (chat_id, created);
CREATE INDEX IF NOT EXISTS ix_sent_msg_id ON sent_messages (msg_id);
CREATE INDEX IF NOT EXISTS ix_sent_server_id ON sent_messages (server_id);
CREATE INDEX IF NOT EXISTS ix_tasks_chat_status ON tasks (chat_id, status);
"""

DB_LOCK_RETRIES = 4
DB_LOCK_BACKOFF = (0.15, 0.4, 0.8, 1.5)
_WS_RE = re.compile(r'\s+')


def normalize_text(text: str) -> str:
    return _WS_RE.sub(' ', (text or '').strip())


def _is_db_locked(exc: Exception) -> bool:
    msg = str(exc or '').lower()
    return any(k in msg for k in ('database is locked', 'database table is locked', 'database is busy', 'sqlite_busy'))


def retry_db_lock(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        for attempt in range(DB_LOCK_RETRIES + 1):
            try:
                return fn(*args, **kwargs)
            except sqlite3.OperationalError as exc:
                if not _is_db_locked(exc) or attempt == DB_LOCK_RETRIES:
                    raise
                delay = DB_LOCK_BACKOFF[min(attempt, len(DB_LOCK_BACKOFF) - 1)] + random.uniform(0, 0.1)
                time.sleep(delay)
    return wrapper


class State:
    def __init__(self, data_dir: str):
        self.dir = Path(data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.db = sqlite3.connect(self.dir / 'state.db', timeout=30.0, check_same_thread=False)
        self._init_db()

    @retry_db_lock
    def _init_db(self):
        with self.lock:
            self.db.execute('PRAGMA busy_timeout=30000')
            self.db.execute('PRAGMA synchronous=NORMAL')
            try:
                self.db.execute('PRAGMA journal_mode=WAL')
            except sqlite3.OperationalError:
                pass
            self.db.executescript(SCHEMA)
            self.db.execute("INSERT OR IGNORE INTO settings VALUES ('start', ?)", (str(int(time.time())),))
            self.db.commit()

    def close(self):
        with self.lock:
            self.db.close()

    @property
    def start(self) -> float:
        """第一次启动的水位时间: 比这早的消息一律不处理。"""
        return float(self.get('start') or 0)

    @retry_db_lock
    def get(self, key: str):
        with self.lock:
            row = self.db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
            return row[0] if row else None

    @retry_db_lock
    def set(self, key: str, value):
        with self.lock:
            self.db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (key, str(value)))
            self.db.commit()

    # ---- 通用插件命名空间 KV ----

    @retry_db_lock
    def plugin_get(self, namespace: str, key: str, default=None):
        with self.lock:
            row = self.db.execute(
                'SELECT value FROM plugin_kv WHERE namespace=? AND key=?',
                (namespace, str(key)),
            ).fetchone()
            if not row:
                return default
            try:
                return json.loads(row[0])
            except ValueError:
                return row[0]

    @retry_db_lock
    def plugin_set(self, namespace: str, key: str, value):
        encoded = json.dumps(value, ensure_ascii=False)
        with self.lock:
            self.db.execute(
                'INSERT OR REPLACE INTO plugin_kv (namespace, key, value, updated) VALUES (?,?,?,?)',
                (namespace, str(key), encoded, time.time()),
            )
            self.db.commit()

    @retry_db_lock
    def plugin_delete(self, namespace: str, key: str):
        with self.lock:
            self.db.execute('DELETE FROM plugin_kv WHERE namespace=? AND key=?', (namespace, str(key)))
            self.db.commit()

    @retry_db_lock
    def plugin_list(self, namespace: str) -> dict:
        with self.lock:
            rows = self.db.execute(
                'SELECT key, value FROM plugin_kv WHERE namespace=? ORDER BY key',
                (namespace,),
            ).fetchall()
        out = {}
        for k, v in rows:
            try:
                out[k] = json.loads(v)
            except ValueError:
                out[k] = v
        return out

    # ---- 内核防自回账本 ----

    @retry_db_lock
    def record_sent(self, chat_id: str, text: str = '', *, msg_id: str = '', server_id: str = '', now: float = None) -> int:
        ts = time.time() if now is None else float(now)
        with self.lock:
            cur = self.db.execute(
                'INSERT INTO sent_messages (chat_id, msg_id, server_id, text_norm, created) VALUES (?,?,?,?,?)',
                (str(chat_id), str(msg_id or ''), str(server_id or ''), normalize_text(text), ts),
            )
            row_id = int(cur.lastrowid)
            self.db.execute('DELETE FROM sent_messages WHERE created < ?', (ts - 7 * 86400,))
            self.db.commit()
            return row_id

    @retry_db_lock
    def update_sent_ids(self, row_id: int, *, msg_id: str = '', server_id: str = '', chat_id: str = '', text: str = ''):
        """发送返回后回填 msg_id / server_id 到预登记的 sent_messages 行;
        若该行已在竞态中被早到的回推 ID 占用且与权威返回 ID 不同, 额外补录一行确保两个 ID 都能命中。"""
        mid, sid = str(msg_id or ''), str(server_id or '')
        if not row_id or (not mid and not sid):
            return
        with self.lock:
            row = self.db.execute(
                'SELECT chat_id, msg_id, server_id, text_norm, created FROM sent_messages WHERE id=?',
                (int(row_id),),
            ).fetchone()
            if not row:
                return
            r_cid, r_mid, r_sid, r_norm, r_ts = row
            new_mid = r_mid or mid
            new_sid = r_sid or sid
            if new_mid != r_mid or new_sid != r_sid:
                self.db.execute(
                    'UPDATE sent_messages SET msg_id=?, server_id=? WHERE id=?',
                    (new_mid, new_sid, int(row_id)),
                )
            if (mid and r_mid and r_mid != mid) or (sid and r_sid and r_sid != sid):
                self.db.execute(
                    'INSERT INTO sent_messages (chat_id, msg_id, server_id, text_norm, created) VALUES (?,?,?,?,?)',
                    (str(chat_id or r_cid), mid, sid, normalize_text(text) if text else r_norm, r_ts),
                )
            self.db.commit()

    @retry_db_lock
    def delete_sent(self, row_id: int):
        """仅在确认消息绝对未发出时撤销预登记指纹; 超时/未知异常必须保留以防自回。"""
        if not row_id:
            return
        with self.lock:
            self.db.execute('DELETE FROM sent_messages WHERE id=?', (int(row_id),))
            self.db.commit()

    @retry_db_lock
    def is_agent_sent(self, chat_id: str, msg, *, window: float = 300.0) -> bool:
        """判断消息是否为内核自身发出的(支持标准 Message 或 dict):
        1. 按 msg_id / server_id 精确命中;
        2. 异步返回 accepted 暂无 ID 时, 按 (chat_id, 归一化正文, 时间窗) 命中并回填 ID。"""
        if isinstance(msg, Message):
            mid, sid = msg.id, msg.server_id
            cid = str(chat_id or msg.chat_id or '')
            norm = normalize_text(msg.body)
            msg_ts = msg.created_at or time.time()
        else:
            mid = str(msg.get('id') or '').strip()
            sid = str(msg.get('serverId') or '').strip()
            cid = str(chat_id or msg.get('threadId') or '').strip()
            norm = normalize_text(msg.get('body') or '')
            msg_ts = float(msg.get('created_at') or time.time())

        with self.lock:
            if mid:
                if self.db.execute('SELECT 1 FROM sent_messages WHERE msg_id=? LIMIT 1', (mid,)).fetchone():
                    return True
            if sid:
                if self.db.execute('SELECT 1 FROM sent_messages WHERE server_id=? LIMIT 1', (sid,)).fetchone():
                    return True
            if cid and norm:
                row = self.db.execute(
                    'SELECT id FROM sent_messages '
                    'WHERE chat_id=? AND text_norm=? AND created BETWEEN ? AND ? '
                    'ORDER BY created DESC LIMIT 1',
                    (cid, norm, msg_ts - window, msg_ts + window),
                ).fetchone()
                if row:
                    if mid or sid:
                        self.db.execute(
                            'UPDATE sent_messages SET msg_id=COALESCE(NULLIF(msg_id,""), ?), '
                            'server_id=COALESCE(NULLIF(server_id,""), ?) WHERE id=?',
                            (mid, sid, row[0]),
                        )
                        self.db.commit()
                    return True
        return False

    # ---- 任务状态表 ----

    @retry_db_lock
    def known(self, msg_id: str) -> bool:
        with self.lock:
            return self.db.execute('SELECT 1 FROM tasks WHERE msg_id=?', (msg_id,)).fetchone() is not None

    @retry_db_lock
    def add(self, task):
        with self.lock:
            now = time.time()
            self.db.execute(
                'INSERT OR IGNORE INTO tasks (msg_id, chat_id, chat_name, mode, question, status,'
                ' created, updated) VALUES (?,?,?,?,?,?,?,?)',
                (task.key, task.chat_id, task.chat_name, task.mode, task.question, 'queued', now, now),
            )
            self.db.commit()

    @retry_db_lock
    def mark_seen(self, msg_id: str, chat_id: str = ''):
        with self.lock:
            now = time.time()
            self.db.execute(
                "INSERT OR IGNORE INTO tasks (msg_id, chat_id, status, created, updated) VALUES (?, ?, 'ignored', ?, ?)",
                (msg_id, str(chat_id or ''), now, now),
            )
            self.db.commit()

    @retry_db_lock
    def update(self, msg_id: str, **fields):
        with self.lock:
            fields['updated'] = time.time()
            cols = ', '.join(f'{k}=?' for k in fields)
            self.db.execute(f'UPDATE tasks SET {cols} WHERE msg_id=?', (*fields.values(), msg_id))
            self.db.commit()

    @retry_db_lock
    def unfinished_rows(self) -> list:
        with self.lock:
            return self.db.execute(
                "SELECT msg_id, mode, created FROM tasks WHERE status IN ('queued','running')"
            ).fetchall()

    def unfinished(self) -> list:
        return [r[0] for r in self.unfinished_rows()]

    @retry_db_lock
    def delete_task(self, msg_id: str):
        with self.lock:
            self.db.execute('DELETE FROM tasks WHERE msg_id=?', (msg_id,))
            self.db.commit()

    @retry_db_lock
    def cancel_queued(self, chat_id: str) -> int:
        with self.lock:
            cur = self.db.execute(
                "UPDATE tasks SET status='cancelled', updated=? WHERE chat_id=? AND status='queued'",
                (time.time(), str(chat_id)),
            )
            self.db.commit()
            return cur.rowcount

    @retry_db_lock
    def recent(self, limit=20) -> list:
        with self.lock:
            return self.db.execute(
                "SELECT msg_id, chat_name, mode, question, status, reply, files, error, updated "
                "FROM tasks WHERE status != 'ignored' ORDER BY updated DESC LIMIT ?",
                (limit,),
            ).fetchall()
