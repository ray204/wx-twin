"""传输协议基类(底层通道适配层): 屏蔽个人微信、企业微信、模拟通道的协议差异, 对内核只暴露标准模型。"""
import threading

from ...models import Chat, Message, ReplyOptions, SendResult


class Transport:
    name = ''
    description = ''
    platform = 'generic'         # 'wechat' | 'wecom' | 'mock'
    identity_mode = 'personal'   # 'personal'(个人号代发) | 'bot'(官方机器人/企业微信应用)
    config = {}

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self._stop_event = threading.Event()

    @classmethod
    def configure(cls, cfg: dict):
        pass

    @classmethod
    def register_cli(cls, sub):
        pass

    def start(self):
        """长连接类传输(如企微 WebSocket)在此启动后台收包/心跳线程; 轮询类默认空操作。"""
        pass

    def stop(self):
        """释放底层长连接或后台线程。"""
        self._stop_event.set()

    def wake(self):
        """信号安全地唤醒 wait_for_events(供 SIGINT/SIGTERM 退出使用)。"""
        ev = getattr(self, '_stop_event', None)
        if ev is not None:
            ev.set()

    def has_realtime_events(self) -> bool:
        """当前实时事件流是否已连接且健康; False 时内核自动降级回 poll_seconds 轮询。"""
        return False

    def wait_for_events(self, timeout: float) -> list:
        """等待新消息实时事件(最多 timeout 秒), 返回去重后的 hint chat_id 列表; 超时或无推送返回 []。"""
        ev = getattr(self, '_stop_event', None)
        delay = max(0.0, float(timeout))
        if ev is not None:
            ev.wait(timeout=delay)
        else:
            import time
            time.sleep(delay)
        return []

    def get_chat(self, chat_id: str):
        """按 chat_id 查询单个会话元数据(供实时事件快速扫描); 不支持时返回 None 由内核回退 list_chats。"""
        return None

    def list_chats(self, limit: int = 40) -> list:
        """返回 list[Chat]。"""
        raise NotImplementedError

    def list_messages(self, chat_id: str, limit: int = 30) -> list:
        """返回按时间正序排列的 list[Message]。"""
        raise NotImplementedError

    def send(self, chat_id: str, *, text: str = None, file: str = None, key: str,
             options: ReplyOptions = None) -> SendResult:
        raise NotImplementedError

    def ensure_connected(self) -> tuple:
        """检查底层通道连通性并在掉线时尝试重连。返回 (online: bool, detail: str)。"""
        return True, 'online'

    def login(self, state=None, **kwargs) -> dict:
        """交互式登录(扫码/鉴权)并自动保存会话凭证到 state.plugin_kv, 免手填配置。"""
        ok, detail = self.ensure_connected()
        return {'ok': ok, 'detail': detail}

    def member_name(self, chat_id: str, sender_id: str) -> str:
        return sender_id

    def status(self, state=None) -> dict:
        return {'platform': self.platform, 'identity_mode': self.identity_mode}
