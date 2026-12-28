"""执行器 agy: 每个任务一个工作目录, 交给 agy(Antigravity CLI) 去做。
包含两档执行器:
- AgyAgent ('agy'): 主任务执行器, 支持纯 Gemini 模型降级链(WXTWIN_AGY_MODEL + WXTWIN_AGY_FALLBACK_MODELS)与文件产出。
- AgyTriageAgent ('agy_fast'): 轻量只读/群接话判定执行器, 默认使用最便宜高效的 gemini-helium-low
  (降级链 gemini-4-hydrogen-low -> 默认模型), 零文件读写与 --add-dir 开销, 输出结构化 JSON reply。

对齐 lark-twin 设计模式:
- 支持 /ai /stop 触发的 cancel_event 立即中断子进程;
- 约定: agy 把要发回会话的文件放进 <workdir>/out/, 把要发的文字写进 <workdir>/reply.txt。
"""
import json
import subprocess
from pathlib import Path

from .base import Agent, run_cancellable
from ...models import Result

TRIAGE_SCHEMA = '{"type":"object","properties":{"reply":{"type":"string"}},"required":["reply"],"additionalProperties":false}'

_RETRYABLE_MODEL_ERROR_MARKERS = (
    'invalid model selection',
    'not recognized as a known model',
    'unknown model',
    'model not found',
    'model is not available',
    'model unavailable',
    'individual quota reached',
    'quota exhausted',
    'quota exceeded',
    'insufficient_quota',
    'out of quota',
)

GUIDE = """

—— 执行约定 ——
- 你在一个专属工作目录里工作(当前目录)。要发回这个微信会话的文件(如 .pptx/.pdf/.png)放到 ./out/ 下, 文件名用对方看得懂的中文或英文名。
- 要发的文字(一两句说明即可, 有文件时简短介绍文件)写进 ./reply.txt。不要以 "/ai" 开头。
- 只做 question 里交代的事, 不要自己发消息、不要联系任何人、不要改动工作目录以外的文件。
- 可以读取 --add-dir 给的目录作为素材。对外内容不要包含公司名、内部系统/服务名、内部链接、同事姓名、真实业务数据、token/ID。
- 生成文件后自查一遍(PPT 导出预览图检查排版), 再写 reply.txt。
"""


def is_retryable_model_error(err: str) -> bool:
    low = str(err or '').lower()
    return any(m in low for m in _RETRYABLE_MODEL_ERROR_MARKERS)


def candidate_models(cfg: dict, *, model_key: str = 'agy_model', fallback_key: str = 'agy_fallback_models') -> list:
    """返回本次调用尝试的模型顺序: [主模型, *备用降级链, ''](末尾 '' 表示不传 --model 兜底默认模型)。"""
    first = str(cfg.get(model_key) or '').strip()
    extras = [m.strip() for m in str(cfg.get(fallback_key) or '').split(',') if m.strip()]
    out = []
    for m in [first, *extras]:
        if m and m not in out:
            out.append(m)
    out.append('')
    return out


def _unwrap_reply(val) -> str:
    """解包可能被模型双重 JSON 序列化的 {"reply": "..."} 字符串。"""
    s = str(val or '').strip()
    for _ in range(3):
        if not (s.startswith('{') and s.endswith('}')):
            break
        try:
            inner = json.loads(s)
        except ValueError:
            break
        if isinstance(inner, dict) and 'reply' in inner:
            s = str(inner['reply'] or '').strip()
        else:
            break
    return s


def parse_triage_output(raw: str) -> str:
    """解析 agy --output-format json --json-schema 输出中的 reply 字段。"""
    text = (raw or '').strip()
    if not text:
        return ''
    try:
        data = json.loads(text)
    except ValueError:
        return _unwrap_reply(text)
    if isinstance(data, dict):
        structured = data.get('structured_output')
        if isinstance(structured, dict) and 'reply' in structured:
            return _unwrap_reply(structured['reply'])
        if 'reply' in data:
            return _unwrap_reply(data['reply'])
        resp = data.get('response')
        if isinstance(resp, str):
            for line in reversed([ln.strip() for ln in resp.splitlines() if ln.strip()]):
                try:
                    inner = json.loads(line)
                    if isinstance(inner, dict) and 'reply' in inner:
                        return _unwrap_reply(inner['reply'])
                except ValueError:
                    continue
            return _unwrap_reply(resp)
    return _unwrap_reply(text)


class AgyAgent(Agent):
    name = 'agy'
    description = 'agy 在专属工作目录里执行任务, 支持 Gemini 模型降级链与文件产出'
    long_running = True
    config = {
        'agy_bin': str(Path.home() / '.local/bin/agy'),
        'agy_model': 'gemini-4-neon-high',
        'agy_fallback_models': 'gemini-4-neon-medium,gemini-4-carbon-high,gemini-helium-medium,gemini-helium-low,gemini-4-hydrogen-medium,gemini-4-hydrogen-low',
        'agy_timeout_min': 40,
        'agy_add_dirs': '',
        'agy_effort': 'high',
    }

    def _build_args(self, prompt: str, model: str) -> list:
        args = [
            self.cfg['agy_bin'], '-p', prompt,
            '--mode', 'accept-edits', '--sandbox',
            '--print-timeout', f'{int(self.cfg["agy_timeout_min"])}m',
        ]
        if model:
            args += ['--model', model]
        elif self.cfg.get('agy_effort'):
            args += ['--effort', self.cfg['agy_effort']]
        for d in str(self.cfg['agy_add_dirs']).split(','):
            if d.strip():
                args += ['--add-dir', d.strip()]
        return args

    def run(self, task, workdir):
        (workdir / 'out').mkdir(exist_ok=True)
        prompt = self.payload(task) + GUIDE
        (workdir / 'prompt.md').write_text(prompt)
        cancel_ev = task.meta.get('cancel_event')
        timeout = int(self.cfg['agy_timeout_min']) * 60 + 120
        models = candidate_models(self.cfg)
        log_path = workdir / 'agy.log'
        last_rc = 0
        for idx, model in enumerate(models):
            args = self._build_args(prompt, model)
            mode = 'a' if idx > 0 else 'w'
            with open(log_path, mode) as log:
                if idx > 0:
                    log.write(f'\n--- fallback to model={model or "(default)"} ---\n')
                    log.flush()
                last_rc = run_cancellable(args, cwd=workdir, timeout=timeout, cancel_event=cancel_ev,
                                          stdout=log, stderr=subprocess.STDOUT)
            if last_rc == 0:
                break
            err_tail = log_path.read_text(errors='replace')[-4000:] if log_path.exists() else ''
            if idx + 1 < len(models) and is_retryable_model_error(err_tail):
                continue
            raise subprocess.CalledProcessError(last_rc, args)
        reply = workdir / 'reply.txt'
        files = sorted(str(p) for p in (workdir / 'out').iterdir() if p.is_file() and not p.name.startswith('.'))
        return Result(text=reply.read_text().strip() if reply.exists() else '', files=files)

    def status(self, state=None) -> dict:
        return {'models': [m or '(default)' for m in candidate_models(self.cfg)]}


class AgyTriageAgent(Agent):
    """轻量只读/群接话判定执行器: 使用 agy 最便宜快速的 Gemini 模型(默认 gemini-helium-low)。"""
    name = 'agy_fast'
    description = 'agy 轻量只读/群接话判定(默认 gemini-helium-low, 降级 gemini-4-hydrogen-low)'
    long_running = False
    config = {
        'agy_bin': str(Path.home() / '.local/bin/agy'),
        'agy_triage_model': 'gemini-helium-low',
        'agy_triage_fallback_models': 'gemini-4-hydrogen-low',
        'agy_triage_timeout': 120,
    }

    def _build_args(self, prompt: str, model: str) -> list:
        args = [
            self.cfg['agy_bin'], '-p', prompt,
            '--output-format', 'json',
            '--json-schema', TRIAGE_SCHEMA,
            '--disable-slash-commands',
            '--mode', 'accept-edits',
            '--sandbox',
            '--print-timeout', f'{int(self.cfg["agy_triage_timeout"])}s',
        ]
        if model:
            args += ['--model', model]
        return args

    def run(self, task, workdir):
        prompt = self.payload(task) + '\n\n只输出回复正文到 reply，不要以 /ai 开头。'
        cancel_ev = task.meta.get('cancel_event')
        timeout = int(self.cfg['agy_triage_timeout']) + 30
        models = candidate_models(
            self.cfg,
            model_key='agy_triage_model',
            fallback_key='agy_triage_fallback_models',
        )
        out_path = workdir / 'triage.json'
        err_path = workdir / 'triage.err'
        last_rc = 0
        for idx, model in enumerate(models):
            args = self._build_args(prompt, model)
            err_mode = 'a' if idx > 0 else 'w'
            with open(out_path, 'w') as out_f, open(err_path, err_mode) as err_f:
                if idx > 0:
                    err_f.write(f'\n--- fallback to model={model or "(default)"} ---\n')
                    err_f.flush()
                last_rc = run_cancellable(
                    args, cwd=workdir, timeout=timeout, cancel_event=cancel_ev,
                    stdout=out_f, stderr=err_f,
                )
            if last_rc == 0:
                raw = out_path.read_text(errors='replace') if out_path.exists() else ''
                return Result(text=parse_triage_output(raw))
            err_tail = (
                (err_path.read_text(errors='replace')[-2000:] if err_path.exists() else '')
                + '\n'
                + (out_path.read_text(errors='replace')[-2000:] if out_path.exists() else '')
            )
            if idx + 1 < len(models) and is_retryable_model_error(err_tail):
                continue
            raise subprocess.CalledProcessError(last_rc, args)
        return Result(text='')

    def status(self, state=None) -> dict:
        return {
            'models': [
                m or '(default)'
                for m in candidate_models(
                    self.cfg,
                    model_key='agy_triage_model',
                    fallback_key='agy_triage_fallback_models',
                )
            ],
        }
