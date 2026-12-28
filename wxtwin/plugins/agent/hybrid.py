"""执行器 hybrid: 群自动接话(autoreply/readonly)走 agy_fast(gemini-helium-low 轻量模型),
本人主动发的 /ai(ask) 全部走 agy(主模型降级链)。
仅在显式开启 ack_enabled 或命中长耗时/产出文件关键词时发送“收到，在做了”回执, 避免在群里为简单问答刷屏。"""
from .agy import AgyAgent, AgyTriageAgent
from .base import Agent


class HybridAgent(Agent):
    name = 'hybrid'
    description = '群接话/只读判定走 agy_fast (gemini-helium-low), 本人 /ai 全部走 agy'
    long_running = True
    config = {
        **AgyTriageAgent.config,
        **AgyAgent.config,
        'hybrid_long_words': 'ppt,幻灯片,slides,文档,报告,pdf,表格,excel,图片,海报,做个,做一份,生成,调研,排查,重构',
    }

    def __init__(self, cfg):
        super().__init__(cfg)
        self.triage, self.agy = AgyTriageAgent(cfg), AgyAgent(cfg)
        self.long_words = [w.strip().lower() for w in str(cfg.get('hybrid_long_words') or '').split(',') if w.strip()]

    def pick(self, task) -> Agent:
        if task.mode == 'ask' and not task.meta.get('readonly'):
            return self.agy
        return self.triage

    def is_long(self, task) -> bool:
        if self.pick(task) is not self.agy:
            return False
        if self.cfg.get('ack_enabled', False):
            return True
        q = (task.question or '').lower()
        return any(w in q for w in self.long_words)

    def run(self, task, workdir):
        return self.pick(task).run(task, workdir)

    def status(self, state=None) -> dict:
        return {
            'ask_agent': self.agy.name,
            'readonly_agent': self.triage.name,
            'agy_models': self.agy.status(state).get('models', []),
            'triage_models': self.triage.status(state).get('models', []),
        }
