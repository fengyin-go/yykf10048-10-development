"""交班授权单领域服务。

授权单记录路由规则交班后的批准权限范围（授权范围=可批准的任务类型）、
接班人的在岗归属（班组）以及生效时段。队列管理在队列确认入口凭授权单
核对接班人的接收资格，路由切换批准在登记时凭授权单限制越权批准。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.services.base import BaseModuleService, DomainError


def parse_moment(value: Any) -> datetime | None:
    """兼容「YYYY-MM-DD」与「YYYY-MM-DD HH:MM」两种录入格式。"""
    text = str(value or "").strip()
    if not text:
        return None
    for pattern in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, pattern)
        except ValueError:
            continue
    return None


def split_scope(value: Any) -> list[str]:
    """授权范围支持逗号/顿号/空白分隔多个任务类型。"""
    return [part.strip() for part in str(value or "").replace("，", ",").replace("、", ",")
            .replace(" ", ",").split(",") if part.strip()]


class HandoverService(BaseModuleService):
    MODULE = "handover"
    ENTITY = "交班授权单"
    OPERATION_TERM = "授权确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["授权单号", "接班人", "交班人", "授权范围", "在岗归属", "生效时间", "失效时间", "附注"]
    REQUIRED_FIELDS = ["授权单号", "接班人", "授权范围", "在岗归属", "生效时间"]
    STATUS_ORDER = ["草稿", "待确认", "生效中", "已失效"]
    ACTION_RULES = {"授权确认": "生效中", "提交确认": "待确认", "授权终止": "已失效"}
    NEGATIVE_ACTIONS = ["授权终止"]

    def after_create(self, entry: dict[str, Any]) -> None:
        # 授权单登记即进入待确认，授权确认动作后才对接收资格生效。
        entry["status"] = "待确认"

    def active_grants(self, successor: str, task_type: str, team: str | None = None,
                      at: datetime | None = None) -> list[dict[str, Any]]:
        """返回接班人当前生效、且覆盖该任务类型与在岗归属的授权单。"""
        moment = at or datetime.now()
        grants: list[dict[str, Any]] = []
        for row in self._all():
            if row.get("status") != "生效中" or row.get("接班人") != successor:
                continue
            if task_type not in split_scope(row.get("授权范围")):
                continue
            start = parse_moment(row.get("生效时间"))
            end = parse_moment(row.get("失效时间"))
            if start and moment < start:
                continue
            if end and moment > end:
                continue
            if team is not None and str(row.get("在岗归属", "")).strip() != str(team).strip():
                continue
            grants.append(row)
        return grants

    def authorize(self, *, successor: str, task_type: str, team: str | None = None,
                  at: datetime | None = None) -> dict[str, Any]:
        """核对接收/批准资格，返回命中的授权单；越权一律抛 DomainError。"""
        grants = self.active_grants(successor, task_type, team=team, at=at)
        if not grants:
            if team is not None and any(
                row.get("status") == "生效中" and row.get("接班人") == successor
                and task_type in split_scope(row.get("授权范围"))
                for row in self._all()
            ):
                raise DomainError(
                    f"接班人{successor}的在岗归属不是{team}，跨班组提交不在授权范围，已拒绝")
            raise DomainError(
                f"接班人{successor}没有任务类型{task_type}的生效交班授权，无权批准本次切换")
        return grants[0]

    def _all(self) -> list[dict[str, Any]]:
        from app.store import store
        return store.rows(self.MODULE)
