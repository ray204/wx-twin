"""零依赖 RFC6455 WebSocket 客户端(纯 Python 标准库 socket + ssl)。
供企业微信智能机器人长连接(wss://openws.work.weixin.qq.com)及本地 ws:// 模拟测试使用。"""
import base64
import hashlib
import os
import socket
import ssl
import struct
import threading
from urllib.parse import urlparse

_WS_GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'


class WebSocketError(OSError):
    """WebSocket 握手、帧解析或连接异常。"""


class SimpleWebSocket:
    """最小完整 RFC6455 客户端: 支持 wss/ws、客户端掩码帧、分片重组、Ping/Pong、Close、线程安全发送。"""

    def __init__(self, url: str, *, timeout: float = 15.0, headers: dict = None):
        self.url = url
        self.timeout = float(timeout)
        self.extra_headers = dict(headers or {})
        self._sock = None
        self._buf = bytearray()
        self._send_lock = threading.Lock()
        self.closed = True

    def connect(self):
        parsed = urlparse(self.url)
        if parsed.scheme not in ('ws', 'wss'):
            raise WebSocketError(f'不支持的 WebSocket scheme: {parsed.scheme}')
        host = parsed.hostname
        if not host:
            raise WebSocketError(f'无效的 WebSocket URL: {self.url}')
        port = parsed.port or (443 if parsed.scheme == 'wss' else 80)
        path = parsed.path or '/'
        if parsed.query:
            path += '?' + parsed.query

        raw = socket.create_connection((host, port), timeout=self.timeout)
        if parsed.scheme == 'wss':
            ctx = ssl.create_default_context()
            sock = ctx.wrap_socket(raw, server_hostname=host)
        else:
            sock = raw
        sock.settimeout(self.timeout)

        key = base64.b64encode(os.urandom(16)).decode('ascii')
        host_hdr = f'{host}:{port}' if parsed.port else host
        req_lines = [
            f'GET {path} HTTP/1.1',
            f'Host: {host_hdr}',
            'Upgrade: websocket',
            'Connection: Upgrade',
            f'Sec-WebSocket-Key: {key}',
            'Sec-WebSocket-Version: 13',
        ]
        for k, v in self.extra_headers.items():
            req_lines.append(f'{k}: {v}')
        req = ('\r\n'.join(req_lines) + '\r\n\r\n').encode('utf-8')
        sock.sendall(req)

        # 读取 HTTP 101 握手响应头(保留头后可能紧跟的首帧字节)
        buf = bytearray()
        while b'\r\n\r\n' not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                sock.close()
                raise WebSocketError('WebSocket 握手期间对端关闭连接')
            buf.extend(chunk)
            if len(buf) > 65536:
                sock.close()
                raise WebSocketError('WebSocket 握手响应头过大')

        sep = buf.index(b'\r\n\r\n')
        head_text = buf[:sep].decode('latin1')
        rest = buf[sep + 4:]
        lines = head_text.split('\r\n')
        if not lines or '101' not in lines[0]:
            sock.close()
            raise WebSocketError(f'WebSocket 握手失败: {lines[0] if lines else ""}')
        hdrs = {}
        for ln in lines[1:]:
            if ':' in ln:
                hk, _, hv = ln.partition(':')
                hdrs[hk.strip().lower()] = hv.strip()
        expected = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode('ascii')).digest()).decode('ascii')
        if hdrs.get('sec-websocket-accept') != expected:
            sock.close()
            raise WebSocketError('WebSocket Sec-WebSocket-Accept 校验失败')

        self._sock = sock
        self._buf = bytearray(rest)
        self.closed = False

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                self.closed = True
                raise WebSocketError('WebSocket 连接已关闭')
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_frame(self, opcode: int, payload: bytes):
        if self.closed or self._sock is None:
            raise WebSocketError('WebSocket 未连接')
        mask_key = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack('!H', length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack('!Q', length))
        header.extend(mask_key)
        masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
        with self._send_lock:
            self._sock.sendall(bytes(header) + masked)

    def send_text(self, text: str):
        self._send_frame(0x1, text.encode('utf-8'))

    def send_ping(self, payload: bytes = b''):
        self._send_frame(0x9, payload)

    def send_pong(self, payload: bytes = b''):
        self._send_frame(0xA, payload)

    def recv_text(self, *, timeout: float = None) -> str:
        """读取下一条完整文本消息(自动处理 Ping/Pong 与分片帧)。超时抛出 socket.timeout。"""
        if self.closed or self._sock is None:
            raise WebSocketError('WebSocket 未连接')
        if timeout is not None:
            self._sock.settimeout(timeout)
        fragments = []
        while True:
            b1, b2 = self._recv_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack('!H', self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack('!Q', self._recv_exact(8))[0]
            mask_key = self._recv_exact(4) if masked else b''
            payload = self._recv_exact(length) if length else b''
            if masked:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

            if opcode == 0x8:  # Close
                self.close()
                raise WebSocketError('服务端关闭 WebSocket 连接')
            if opcode == 0x9:  # Ping
                try:
                    self.send_pong(payload)
                except OSError:
                    pass
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode in (0x1, 0x2, 0x0):
                fragments.append(payload)
                if fin:
                    return b''.join(fragments).decode('utf-8', errors='replace')

    def close(self):
        if self._sock is not None:
            try:
                if not self.closed:
                    self._send_frame(0x8, b'')
            except OSError:
                pass
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        self.closed = True
