"""向后兼容导出: 核心模型已统一收敛到 wxtwin.models。"""
from .models import Result, Task

__all__ = ['Task', 'Result']
