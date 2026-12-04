"""审计日志写入辅助：跨模块事件在各自事务提交后再独立落审计，避免嵌套写事务。"""
from __future__ import annotations

from datetime import datetime

from app.store import store


def append_audit(*, event_type: str, lease_no: str, detail: str, owner: str) -> dict:
    """追加一条审计日志并返回新记录。仅在调用方事务提交之后调用。"""
    with store.edit("audit"):
        rows = store.rows("audit")
        new_id = max((int(row.get("id", 0)) for row in rows), default=0) + 1
        record = {
            "id": new_id,
            "事件时间": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "事件类型": event_type,
            "租约编号": lease_no,
            "操作详情": detail,
            "负责人": owner,
            "附注": "",
            "status": "已确认",
            "pending": False,
            "abnormal": False,
        }
        rows.append(record)
        return record
