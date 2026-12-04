"""业务路由汇总：交班专用固定路由在前，通用模块资源路由兜底。"""
from __future__ import annotations

from app.routers import handover, resource

ROUTERS = [handover, resource]
