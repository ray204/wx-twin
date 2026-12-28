"""执行器基类(AI 执行引擎层): 拿到标准 Task 和 workdir, 产出 Result(文字 + 文件)。"""
import json
import subprocess
import time

from ...models import Result, Task, TaskCancelled
from ..memory.base import summarize_message


class Agent:
    name = ''
    description = ''
    config = {}
    long_running = False          # True 时协议可以先回一句 ack

    def __init__(self, cfg: dict):
        self.cfg = cfg

    @classmethod
    def configure(cls, cfg: dict):
        pass

    @classmethod
    def register_cli(cls, sub):
        pass

    def is_long(self, task: Task) -> bool:
        return self.long_running

    def run(self, task: Task, workdir) -> Result:
        raise NotImplementedError

    def status(self, state=None) -> dict:
        return {}

    @staticmethod
    def payload(task: Task) -> str:
        """给模型看的任务数据: 协议与记忆拼好的 prompt + 结构化 JSON。"""
        data = {'target': summarize_message(task.message), 'previous': task.context}
        if task.question is not None:
            data['question'] = task.question
        return task.prompt + '\n\n' + json.dumps(data, ensure_ascii=False)


def run_cancellable(args, *, cwd, timeout: float, cancel_event=None, stdin_text: str = None,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) -> int:
    """运行子进程并支持 cancel_event 及时终止(用于 /ai /stop)。返回 exit code。"""
    proc = subprocess.Popen(
        args, cwd=cwd,
        stdin=subprocess.PIPE if stdin_text is not None else None,
        stdout=stdout, stderr=stderr, text=True,
    )
    if stdin_text is not None:
        try:
            proc.stdin.write(stdin_text)
            proc.stdin.close()
        except OSError:
            pass
    deadline = time.monotonic() + float(timeout)
    while True:
        rc = proc.poll()
        if rc is not None:
            return rc
        if cancel_event is not None and cancel_event.is_set():
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
            raise TaskCancelled()
        if time.monotonic() >= deadline:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
            raise subprocess.TimeoutExpired(args, timeout)
        time.sleep(0.2)
