"""队列管理领域服务。

队列确认入口承担切换请求的接收：值班接班人凭生效的交班授权单核对接收资格，
接收结果回写路由切换批准台账（关联原批准号），已受理的切换保留原批准者。
普通队列确认（不带批准号）仍走通用骨架。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService, DomainError
from app.services.handover import parse_moment


class QueueService(BaseModuleService):
    MODULE = "queue"
    ENTITY = "队列"
    OPERATION_TERM = "队列确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["队列名称", "最大长度", "当前积压", "消费速率", "负责人", "附注"]
    REQUIRED_FIELDS = ["队列名称", "最大长度", "当前积压"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"队列确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def run_action(self, entry_id: int, action: str, context: dict[str, Any] | None = None):
        context = context or {}
        if action == "队列确认" and str(context.get("ref") or "").strip():
            return self.receive_handover(entry_id, context)
        return super().run_action(entry_id, action, context)

    def receive_handover(self, queue_id: int, context: dict[str, Any]):
        """在队列确认入口凭交班授权单核对接收资格并回写批准台账。"""
        from app.services import SERVICES
        from app.services.audit_support import append_audit
        from app.store import store

        approval_no = str(context.get("ref", "")).strip()
        receiver = str(context.get("receiver", "")).strip()
        with store.edit(self.MODULE):
            queue = store.find(self.MODULE, queue_id)
            if queue is None:
                return None, f"{self.ENTITY} {queue_id} 不存在或已归档"
            approvals = SERVICES["routing_approval"]
            approval = approvals.find_by_no(approval_no)
            if approval is None:
                return None, f"批准号{approval_no}不存在，无法核对接收资格"
            if approval.get("目标队列") != queue.get("队列名称"):
                return None, (f"批准号{approval_no}目标队列为{approval.get('目标队列')}，"
                              f"与当前队列{queue.get('队列名称')}不符，拒绝接收")

            # 先用交班授权单核对接收资格（授权范围与在岗归属），不合格直接拒绝。
            handover = SERVICES["handover"]
            try:
                grant = handover.authorize(
                    successor=receiver,
                    task_type=str(approval.get("任务类型", "")),
                    team=str(approval.get("在岗归属") or "").strip() or None,
                    at=parse_moment(context.get("receive_time")) or None,
                )
            except DomainError as exc:
                return None, str(exc)

            if approval.get("租约状态") != "有效":
                return None, (f"批准号{approval_no}租约{approval.get('租约状态')}，"
                              "队列不能凭失效批准接收")
            if approval.get("处理状态") not in ("待接收", "执行端回绝"):
                return None, f"批准号{approval_no}处理状态为{approval.get('处理状态')}，不可重复接收"

            queue_name = queue["队列名称"]
            snapshot = {
                "approval_no": f"AP-{approval['id']}",
                "request_no": approval.get("请求编号", ""),
                "grant_no": grant.get("授权单号", ""),
                "original_approver": approval.get("原批准者", ""),
                "receiver": receiver,
            }
            queue["status"] = "已确认"
            queue["pending"] = False

        # 批准台账在 routing_approval 模块的独立事务里持久化，避免嵌套写事务。
        with store.edit("routing_approval"):
            approval = SERVICES["routing_approval"].find_by_no(snapshot["approval_no"])
            SERVICES["routing_approval"].mark_received(approval, queue_name, receiver)
        append_audit(
            event_type="队列凭授权接收切换",
            lease_no=snapshot["request_no"],
            detail=(f"批准号{snapshot['approval_no']}由{queue_name}接收，"
                    f"授权单{snapshot['grant_no']}，原批准者{snapshot['original_approver']}保留"),
            owner=receiver,
        )
        return store.find(self.MODULE, queue_id), (
            f"队列已凭授权单{snapshot['grant_no']}接收批准号{snapshot['approval_no']}，"
            f"接收结果已回写批准台账并保留原批准者{snapshot['original_approver']}")
