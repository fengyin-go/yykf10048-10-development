"""交班授权专用路由。

- 按原批准号核对路由切换批准（换班后仍能追溯原批准者与授权链）；
- 队列管理在队列确认入口凭交班授权单核对接收资格并回写批准台账。
通用登记/列表/动作仍走统一资源路由。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel

from app.schemas import ActionResult
from app.services import SERVICES
from app.services.base import DomainError

router = APIRouter(prefix="/api", tags=["交班授权"])


class ReceivePayload(BaseModel):
    approval_no: str
    receiver: str
    receive_time: str | None = None


@router.get("/handover/approvals/{approval_no}", response_model=dict)
def get_approval(approval_no: str) -> dict[str, Any]:
    """按原批准号（AP-x）核到批准人，换班后原批准者仍可追溯。"""
    entry = SERVICES["routing_approval"].find_by_no(approval_no)
    if entry is None:
        return {"ok": False, "message": f"批准号{approval_no}不存在"}
    return {"ok": True, "entry": entry}


@router.post("/queues/{queue_id}/receive", response_model=ActionResult)
def receive_by_handover(queue_id: int, payload: ReceivePayload) -> ActionResult:
    """队列确认入口：凭交班授权单核对接收资格，接收结果回写批准台账。"""
    context = {
        "ref": payload.approval_no,
        "receiver": payload.receiver,
        "receive_time": payload.receive_time,
    }
    try:
        entry, message = SERVICES["queue"].run_action(queue_id, "队列确认", context)
    except DomainError as exc:
        return ActionResult(ok=False, message=str(exc))
    return ActionResult(ok=entry is not None, message=message, entry=entry)
