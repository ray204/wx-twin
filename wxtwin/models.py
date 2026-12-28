"""核心强类型领域模型: 隔离底层传输协议(如 agent-wechat JSON)与上层内核/插件。
所有跨层数据传递只认这里的 dataclass, 不在 daemon 或插件里直接解析原始传输 JSON。"""
from dataclasses import dataclass, field
from typing import Any, Optional


class TaskCancelled(Exception):
    """任务在排队或执行期间被取消(如 /ai /stop)。"""


@dataclass
class Quote:
    sender_id: str = ''
    sender_name: str = ''
    direction: str = ''          # outgoing / incoming
    text: str = ''
    msg_id: str = ''
    server_id: str = ''


@dataclass
class Mentions:
    self_mentioned: bool = False
    all_mentioned: bool = False
    user_ids: tuple = ()


@dataclass
class Message:
    id: str
    chat_id: str
    created_at: float            # Unix timestamp (seconds)
    direction: str               # outgoing / incoming
    sender_id: str = ''
    sender_name: str = ''
    msg_type: int = 1            # 1=text, 49=app/link/quote, 3=image, ...
    body: str = ''
    server_id: str = ''
    quote: Optional[Quote] = None
    mentions: Mentions = field(default_factory=Mentions)
    raw: dict = field(default_factory=dict, repr=False)


@dataclass
class Chat:
    id: str
    name: str
    kind: str = ''               # direct / group / system
    category: str = ''           # personal / group / system / business
    last_msg_id: str = ''
    last_msg_ts: float = 0.0
    raw: dict = field(default_factory=dict, repr=False)


@dataclass
class SendResult:
    state: str                   # accepted / sent / delivered / succeeded
    msg_id: str = ''
    server_id: str = ''
    raw: dict = field(default_factory=dict, repr=False)


@dataclass
class ReplyOptions:
    quote_msg_id: str = ''
    quote_server_id: str = ''
    reply_to_msg_id: str = ''    # 关联触发消息(供企业微信长连接 aibot_respond_msg 路由 req_id)
    stream_id: str = ''          # 流式气泡 ID(ack 用 is_final=False, 最终回复用同一 ID + is_final=True)
    is_final: bool = True


@dataclass
class Task:
    chat_id: str
    chat_name: str
    chat_kind: str               # direct / group / system
    message: Message             # 触发这次任务的标准消息对象
    question: Optional[str] = None   # 本人指令正文; None 表示非指令(如群旁听接话)
    mode: str = 'ask'            # 由 Comms 插件语义决定(ask / autoreply / ...)
    prompt: str = ''             # 协议拼装好的任务说明
    context: list = field(default_factory=list)   # Memory 插件生成的上下文列表
    meta: dict = field(default_factory=dict)      # 插件/内核约定附加数据

    @property
    def key(self) -> str:
        return self.message.id


@dataclass
class Result:
    text: str = ''
    files: list = field(default_factory=list)     # 要发回会话的本地文件绝对路径
    meta: dict = field(default_factory=dict)


@dataclass
class RouteDecision:
    """Comms.route() 的标准返回: 决定一条入站消息跳过、执行控制命令还是创建任务。"""
    action: str                  # 'ignore' | 'command' | 'task'
    reason: str = ''
    command: str = ''
    command_args: str = ''
    task: Optional[Task] = None


@dataclass
class CommandResult:
    """Comms.handle_command() 的返回: 是否已完结(无需再进执行器)及回执文字。"""
    handled: bool = True
    reply: str = ''
    continue_question: str = ''
    meta: dict = field(default_factory=dict)


@dataclass
class PluginContext:
    """内核传给插件钩子的受控上下文门面, 避免插件直接碰 Daemon 内部锁和实现细节。"""
    cfg: dict
    state: Any
    transport: Any
    comms: Any = None
    memory: Any = None
    agent: Any = None
    # 控制回调(由 Daemon 注入)
    cancel_chat: Any = None      # fn(chat_id) -> (stopped_active: bool, cancelled_queued: int)
    is_agent_message: Any = None # fn(chat_id, msg) -> bool
