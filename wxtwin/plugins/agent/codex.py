"""执行器 codex: 只读问答/群接话判定, 只回文字。支持 cancel_event 中断。"""
import json
import subprocess

from .base import Agent, run_cancellable
from ...models import Result

SCHEMA = '{"type":"object","properties":{"reply":{"type":"string"}},"required":["reply"],"additionalProperties":false}'


class CodexAgent(Agent):
    name = 'codex'
    description = 'codex exec 只读问答/群接话, 只回文字'
    config = {'codex_bin': '/opt/homebrew/bin/codex', 'codex_timeout': 180}

    def run(self, task, workdir):
        (workdir / 'schema.json').write_text(SCHEMA)
        out = workdir / 'result.json'
        search = 'live' if task.mode == 'ask' else 'disabled'
        args = [
            self.cfg['codex_bin'], 'exec', '--ignore-user-config',
            '--disable', 'apps', '--disable', 'plugins', '--disable', 'hooks',
            '--disable', 'shell_tool', '--disable', 'multi_agent',
            '-c', f'web_search="{search}"', '--ephemeral', '--skip-git-repo-check',
            '-s', 'read-only', '--output-schema', str(workdir / 'schema.json'),
            '-o', str(out), '-',
        ]
        rc = run_cancellable(
            args, cwd=workdir, timeout=int(self.cfg['codex_timeout']),
            cancel_event=task.meta.get('cancel_event'),
            stdin_text=self.payload(task) + '\n\n只输出回复正文到 reply，不要以 /ai 开头。',
        )
        if rc != 0:
            raise subprocess.CalledProcessError(rc, args)
        return Result(text=json.loads(out.read_text())['reply'])
