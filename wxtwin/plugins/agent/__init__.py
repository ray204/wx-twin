"""执行器: WXTWIN_AGENT=<名字> 或 wxtwin --agent <名字>。新增执行器: 继承 base.Agent 并登记到 REGISTRY。"""
from .base import Agent

REGISTRY = {
    'agy': 'wxtwin.plugins.agent.agy:AgyAgent',
    'agy_fast': 'wxtwin.plugins.agent.agy:AgyTriageAgent',
    'hybrid': 'wxtwin.plugins.agent.hybrid:HybridAgent',
    'codex': 'wxtwin.plugins.agent.codex:CodexAgent',
}
