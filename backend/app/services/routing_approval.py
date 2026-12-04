"""路由切换批准领域服务（批准台账）。

每条记录是一次「任务请求从原队列切换到目标队列」的批准，批准号即记录 id。
台账负责：
- 登记批准时凭交班授权单限制授权范围与在岗归属，跨班组/越权批准拒绝；
- 同一请求编号只允许持有一份有效租约，迟到的同号重送不再发放有效租约；
- 执行端回绝接单后租约失效，新授权可凭同一请求重派，旧批准无法夺回；
- 已受理（队列已接收）的切换永久保留原批准者，不允许再改派；
- 前任已实际交付的请求仍按其批准办理，重送只登记为失效重放。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.services.base import BaseModuleService, DomainError
from app.services.handover import parse_moment


class RoutingApprovalService(BaseModuleService):
    MODULE = "routing_approval"
    ENTITY = "路由切换批准"
    OPERATION_TERM = "批准核对"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "请求编号", "任务类型", "原队列", "目标队列", "批准人",
        "原批准者", "交班授权号", "在岗归属", "租约状态", "处理状态", "附注",
    ]
    REQUIRED_FIELDS = ["请求编号", "任务类型", "原队列", "目标队列", "批准人"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    # 工作台通用动作保留台账生命周期，领域动作在 _run_action 里单独处理。
    ACTION_RULES = {"台账确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录", "执行回绝"]

    # --- 登记 -------------------------------------------------------------
    def create_entry(self, values: dict[str, Any]):
        from app.store import store
        with store.edit(self.MODULE):
            result = self._create_entry(values)
        entry, missing, audit = result
        if audit:
            self._audit(**audit)
        return entry, missing

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str], dict | None]:
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, missing, None
        try:
            entry = self._issue_approval(values)
        except DomainError:
            raise
        except Exception as exc:  # 防御式：录入格式异常也回给工作台而不是 500
            raise DomainError(f"批准登记失败：{exc}") from exc
        self._rows().append(entry)
        audit = {
            "event": "路由切换批准登记",
            "ref": str(entry["请求编号"]),
            "detail": (f"批准号AP-{entry['id']} {entry['任务类型']} "
                       f"{entry['原队列']}->{entry['目标队列']} 租约{entry['租约状态']}"),
            "owner": entry["批准人"],
        }
        return entry, [], audit

    def _issue_approval(self, values: dict[str, Any]) -> dict[str, Any]:
        """核心：按授权单与历史批准决定本次重送能否拿到有效租约。"""
        from app.services import SERVICES
        request_no = str(values.get("请求编号", "")).strip()
        task_type = str(values.get("任务类型", "")).strip()
        approver = str(values.get("批准人", "")).strip()
        grant_no = str(values.get("交班授权号", "")).strip()
        team = str(values.get("在岗归属", "")).strip() or None
        prior = [row for row in self._rows() if str(row.get("请求编号")) == request_no]

        # 1. 前任已实际交付的请求仍按其批准办理：只登记失效重放，不抢原批准。
        delivered = next((row for row in prior if row.get("处理状态") == "已实际交付"), None)
        if delivered is not None:
            raise DomainError(
                f"请求{request_no}已按批准号AP-{delivered['id']}实际交付，仍按原批准办理，重送不再发租约")

        # 2. 已受理（队列已接收）的切换保留原批准者，不允许再改派。
        accepted = next((row for row in prior if row.get("处理状态") == "队列已接收"), None)
        if accepted is not None:
            raise DomainError(
                f"请求{request_no}的切换已由批准号AP-{accepted['id']}受理，"
                f"原批准者{accepted.get('原批准者')}保留，不得再次改派")

        # 3. 同一请求仍持有有效租约时，同号重送不得再给有效租约。
        leased = next((row for row in prior if row.get("租约状态") == "有效"), None)
        if leased is not None:
            raise DomainError(
                f"请求{request_no}在批准号AP-{leased['id']}仍持有有效租约，"
                f"同号重送不得再发有效租约")

        # 4. 接班人凭交班授权单批准：核对授权范围与在岗归属，越权/跨班组拒绝。
        grant_ref = ""
        if grant_no:
            handover = SERVICES["handover"]
            moment = parse_moment(values.get("批准时间")) or datetime.now()
            named = next((row for row in handover._all()
                          if str(row.get("授权单号")) == grant_no), None)
            if named is None:
                raise DomainError(f"交班授权单{grant_no}不存在，已拒绝")
            # 显式指定授权单号时，核对该授权单本身生效、归属正确且覆盖本次任务类型。
            if named not in handover.active_grants(approver, task_type, team=team, at=moment):
                # 进一步区分：是范围/班组越权，还是授权单本身未生效。
                handover.authorize(successor=approver, task_type=task_type, team=team, at=moment)
                raise DomainError(
                    f"交班授权单{grant_no}未生效或不覆盖任务类型{task_type}，已拒绝")
            grant_ref = grant_no

        latest = max(prior, key=lambda row: int(row.get("id", 0)), default=None)
        # 执行端回绝后可凭同一请求与新授权纠正去向：新批准拿有效租约并接续原批准链。
        lease_active = latest is None or latest.get("租约状态") == "失效"
        now = str(values.get("批准时间") or datetime.now().strftime("%Y-%m-%d %H:%M"))
        entry = {
            "id": max((int(row.get("id", 0)) for row in self._rows()), default=0) + 1,
            "请求编号": request_no,
            "任务类型": task_type,
            "原队列": str(values.get("原队列", "")).strip(),
            "目标队列": str(values.get("目标队列", "")).strip(),
            "批准人": approver,
            "原批准者": approver,
            "交班授权号": grant_ref,
            "在岗归属": str(values.get("在岗归属", "")).strip(),
            "批准时间": now,
            "租约状态": "有效" if lease_active else "失效",
            "处理状态": "待接收",
            "关联批准号": f"AP-{latest['id']}" if latest is not None else "",
            "接收队列": "",
            "接收人": "",
            "接收时间": "",
            "status": "待确认",
            "pending": True,
            "abnormal": not lease_active,
            "附注": str(values.get("附注", "")).strip(),
        }
        return entry

    # --- 领域动作 ---------------------------------------------------------
    def run_action(self, entry_id: int, action: str, context: dict[str, Any] | None = None):
        from app.store import store
        with store.edit(self.MODULE):
            result = self._run_action(entry_id, action, context or {})
        entry, message, audit = result
        if audit:
            self._audit(**audit)
        return entry, message

    def _run_action(self, entry_id: int, action: str, context: dict[str, Any] | None = None):
        entry = self._find(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档", None

        if action == "执行回绝":
            if entry.get("租约状态") != "有效":
                return None, f"批准号AP-{entry_id}当前租约为{entry.get('租约状态')}，无需回绝", None
            entry["租约状态"] = "失效"
            entry["处理状态"] = "执行端回绝"
            entry["abnormal"] = True
            audit = {
                "event": "执行端回绝接单",
                "ref": str(entry["请求编号"]),
                "detail": f"批准号AP-{entry_id}租约失效，可凭原回绝纠正去向",
                "owner": entry.get("批准人", ""),
            }
            return entry, f"批准号AP-{entry_id}已登记执行回绝，租约失效", audit

        if action == "标记已交付":
            if entry.get("租约状态") != "有效":
                return None, f"批准号AP-{entry_id}租约{entry.get('租约状态')}，不能标记交付", None
            entry["租约状态"] = "失效"
            entry["处理状态"] = "已实际交付"
            entry["status"] = "已确认"
            entry["pending"] = False
            audit = {
                "event": "前任实际交付",
                "ref": str(entry["请求编号"]),
                "detail": f"批准号AP-{entry_id}已实际交付，后续仍按该批准办理",
                "owner": entry.get("批准人", ""),
            }
            return entry, f"批准号AP-{entry_id}已标记实际交付", audit

        base_entry, message = super()._run_action(entry_id, action, context)
        return base_entry, message, None

    # --- 查询与辅助 -------------------------------------------------------
    def find_by_no(self, approval_no: str) -> dict[str, Any] | None:
        """按原批准号 AP-x 核到批准记录（换班后仍可追溯原批准者）。"""
        text = str(approval_no or "").strip()
        if text.upper().startswith("AP-"):
            text = text[3:]
        if not text.isdigit():
            return None
        return self._find(int(text))

    def mark_received(self, entry: dict[str, Any], queue_name: str, receiver: str) -> None:
        """队列确认入口核对通过后的回写：接收结果回写批准台账并保留原批准者。"""
        entry["处理状态"] = "队列已接收"
        entry["租约状态"] = "失效"
        entry["接收队列"] = queue_name
        entry["接收人"] = receiver
        entry["接收时间"] = datetime.now().strftime("%Y-%m-%d %H:%M")
        entry["status"] = "已确认"
        entry["pending"] = False

    def _rows(self) -> list[dict[str, Any]]:
        from app.store import store
        return store.rows(self.MODULE)

    def _find(self, entry_id: int) -> dict[str, Any] | None:
        return next((row for row in self._rows() if row["id"] == entry_id), None)

    @staticmethod
    def _audit(*, event: str, ref: str, detail: str, owner: str) -> None:
        from app.services.audit_support import append_audit
        append_audit(event_type=event, lease_no=ref, detail=detail, owner=owner)
