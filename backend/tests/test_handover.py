# 交班授权单与路由切换批准：授权范围、在岗归属、批准台账与队列接收
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app.services import SERVICES
from app.services.base import DomainError
from app.services.handover import split_scope


@pytest.fixture()
def isolated_db(tmp_path, monkeypatch):
    """每个用例独立 sqlite，保证从示例数据干净开始，且不重载服务单例。"""
    import app.store as store_module
    from app.seed import SEED_ROWS

    db_path = tmp_path / "handover_case.sqlite3"
    monkeypatch.setenv("WORKBENCH_DB", str(db_path))
    store_module.store.path = db_path
    from contextlib import closing
    with closing(store_module.store.connect()) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)")
        db.executemany(
            "INSERT OR IGNORE INTO modules VALUES (?,?)",
            [(name, json.dumps(rows, ensure_ascii=False)) for name, rows in SEED_ROWS.items()],
        )
    yield SimpleNamespace(SERVICES=SERVICES)


def make_handover(services, *, no="HO-100", successor="接班人周班", scope="A",
                  team="一组", status="生效中"):
    values = {
        "授权单号": no, "接班人": successor, "交班人": "值班主管郑班",
        "授权范围": scope, "在岗归属": team,
        "生效时间": "2026-01-01 08:00", "失效时间": "2026-12-31 20:00",
    }
    entry, missing = services.SERVICES["handover"].create_entry(values)
    assert not missing
    if status == "生效中":
        entry, _ = services.SERVICES["handover"].run_action(entry["id"], "授权确认", {})
    return entry


def approve(services, **overrides):
    values = {
        "请求编号": "A1", "任务类型": "A", "原队列": "Q1", "目标队列": "Q2",
        "批准人": "接班人周班", "交班授权号": "HO-100", "在岗归属": "一组",
    }
    values.update(overrides)
    return services.SERVICES["routing_approval"].create_entry(values)


class TestHandoverGrant:
    def test_scope_split(self, isolated_db):
        assert split_scope("A，B、C D") == ["A", "B", "C", "D"]

    def test_only_type_a_handed_over_approve_b_rejected(self, isolated_db):
        """只给接班人移交类型 A 的路由，越权批准 B 时被拒。"""
        make_handover(isolated_db)
        with pytest.raises(DomainError):
            approve(isolated_db, 请求编号="B1", 任务类型="B", 目标队列="Q2")
        # 类型 A 在授权范围内可正常批准。
        entry, missing = approve(isolated_db, 请求编号="A1")
        assert not missing
        assert entry["租约状态"] == "有效"
        assert entry["交班授权号"] == "HO-100"

    def test_cross_team_submission_rejected(self, isolated_db):
        """跨班组提交（在岗归属不在授权范围）须拒绝。"""
        make_handover(isolated_db)
        with pytest.raises(DomainError):
            approve(isolated_db, 请求编号="A9", 在岗归属="二组")

    def test_inactive_grant_does_not_authorize(self, isolated_db):
        """未确认/未生效的授权单不能批准。"""
        make_handover(isolated_db, no="HO-101", status="待确认")
        with pytest.raises(DomainError):
            approve(isolated_db, 交班授权号="HO-101", 请求编号="A7")

    def test_grant_number_must_match(self, isolated_db):
        make_handover(isolated_db, no="HO-100")
        make_handover(isolated_db, no="HO-200", successor="接班人周班")
        with pytest.raises(DomainError):
            approve(isolated_db, 交班授权号="HO-999", 请求编号="A6")


class TestApprovalLedger:
    def test_predecessor_completed_switch_keeps_original_approver(self, isolated_db):
        """前任办结的切换在换班后仍能按原号核到批准人。"""
        services = isolated_db
        seed = services.SERVICES["routing_approval"].find_by_no("AP-1")
        assert seed is not None
        assert seed["原批准者"] == "值班主管郑班"
        assert seed["处理状态"] == "队列已接收"

    def test_accepted_switch_keeps_original_approver_and_blocks_reroute(self, isolated_db):
        """已受理的切换必须保留原批准者，且不能再改派。"""
        services = isolated_db
        make_handover(services)
        entry, _ = approve(services, 请求编号="A2")
        queue, _ = services.SERVICES["queue"].create_entry(
            {"队列名称": "Q2", "最大长度": "100", "当前积压": "0"})
        _, message = services.SERVICES["queue"].run_action(
            queue["id"], "队列确认", {"ref": f"AP-{entry['id']}", "receiver": "接班人周班"})
        assert "回写批准台账" in message
        stored = services.SERVICES["routing_approval"].find_by_no(f"AP-{entry['id']}")
        assert stored["处理状态"] == "队列已接收"
        assert stored["原批准者"] == "接班人周班"
        assert stored["接收队列"] == "Q2"
        with pytest.raises(DomainError):
            approve(services, 请求编号="A2", 目标队列="Q3")

    def test_late_duplicate_reply_no_new_valid_lease_but_new_request_ok(self, isolated_db):
        """A1 已开工未回包，改到 Q3 的同号重送不得再给有效租约；新的 A2 正常登记。"""
        services = isolated_db
        make_handover(services)
        first, _ = approve(services, 请求编号="A1", 目标队列="Q2")
        assert first["租约状态"] == "有效"
        with pytest.raises(DomainError):
            approve(services, 请求编号="A1", 目标队列="Q3")
        # 原批准未受影响。
        assert services.SERVICES["routing_approval"].find_by_no(
            f"AP-{first['id']}")["租约状态"] == "有效"
        second, _ = approve(services, 请求编号="A2", 目标队列="Q2")
        assert second["租约状态"] == "有效"

    def test_reject_then_reroute_with_new_authorization(self, isolated_db):
        """旧班预签 A1 被执行端回绝后，新任凭原回绝纠正去向，旧批准不能夺回。"""
        services = isolated_db
        make_handover(services)
        # 前任预签 A1 -> Q2（无授权单，主管直接批准）。
        old, _ = approve(services, 请求编号="A1", 批准人="值班主管郑班", 交班授权号="")
        rejected, message = services.SERVICES["routing_approval"].run_action(
            old["id"], "执行回绝", {})
        assert "回绝" in message
        assert rejected["租约状态"] == "失效"
        assert rejected["处理状态"] == "执行端回绝"
        # 新任凭同一请求与新授权改到 Q3，拿到有效租约并关联原批准号。
        new, _ = approve(services, 请求编号="A1", 目标队列="Q3")
        assert new["租约状态"] == "有效"
        assert new["关联批准号"] == f"AP-{old['id']}"
        assert new["原批准者"] == "接班人周班"

    def test_a3_delivered_after_confirmation_cannot_be_taken_back(self, isolated_db):
        """Q2 确认未接 A3 后，接班人凭同一请求与新授权交 Q3，重送旧批准夺不回 A3。"""
        services = isolated_db
        make_handover(services)
        q2, _ = services.SERVICES["queue"].create_entry(
            {"队列名称": "Q2", "最大长度": "100", "当前积压": "0"})
        q3, _ = services.SERVICES["queue"].create_entry(
            {"队列名称": "Q3", "最大长度": "100", "当前积压": "0"})
        first, _ = approve(services, 请求编号="A3", 目标队列="Q2")
        services.SERVICES["routing_approval"].run_action(first["id"], "执行回绝", {})
        second, _ = approve(services, 请求编号="A3", 目标队列="Q3")
        assert second["租约状态"] == "有效"
        _, message = services.SERVICES["queue"].run_action(
            q3["id"], "队列确认",
            {"ref": f"AP-{second['id']}", "receiver": "接班人周班"})
        assert "授权单" in message and "回写批准台账" in message
        # 旧批准（Q2）仍失效，重送同号不会夺回 A3。
        assert services.SERVICES["routing_approval"].find_by_no(
            f"AP-{first['id']}")["租约状态"] == "失效"
        with pytest.raises(DomainError):
            approve(services, 请求编号="A3", 目标队列="Q2")

    def test_delivered_request_still_follows_original_approval(self, isolated_db):
        """已被前任实际交付的请求仍按其批准办理，重送拒绝。"""
        services = isolated_db
        make_handover(services)
        delivered, _ = approve(
            services, 请求编号="D1", 批准人="值班主管郑班", 交班授权号="")
        services.SERVICES["routing_approval"].run_action(
            delivered["id"], "标记已交付", {})
        with pytest.raises(DomainError):
            approve(services, 请求编号="D1", 目标队列="Q3")


class TestQueueReceive:
    def test_receive_requires_active_grant(self, isolated_db):
        services = isolated_db
        make_handover(services)
        queue, _ = services.SERVICES["queue"].create_entry(
            {"队列名称": "Q2", "最大长度": "100", "当前积压": "0"})
        entry, _ = approve(services, 请求编号="A4")
        result, message = services.SERVICES["queue"].run_action(
            queue["id"], "队列确认", {"ref": f"AP-{entry['id']}", "receiver": "无关人员冯班"})
        assert result is None
        assert "生效交班授权" in message

    def test_receive_writes_back_ledger_and_audit(self, isolated_db):
        """接收结果回写批准台账、关联原批准号，并留审计。"""
        services = isolated_db
        make_handover(services)
        queue, _ = services.SERVICES["queue"].create_entry(
            {"队列名称": "Q2", "最大长度": "100", "当前积压": "0"})
        entry, _ = approve(services, 请求编号="A5")
        before_audit = len(services.SERVICES["audit"].list_entries(size=1000)[0])
        _, message = services.SERVICES["queue"].run_action(
            queue["id"], "队列确认", {"ref": f"AP-{entry['id']}", "receiver": "接班人周班"})
        assert "回写批准台账" in message
        ledger = services.SERVICES["routing_approval"].find_by_no(f"AP-{entry['id']}")
        assert ledger["接收人"] == "接班人周班"
        assert ledger["接收队列"] == "Q2"
        after_audit = services.SERVICES["audit"].list_entries(size=1000)[0]
        assert any(row["事件类型"] == "队列凭授权接收切换" for row in after_audit)
        assert len(after_audit) == before_audit + 1

    def test_receive_rejects_queue_mismatch_and_unknown_approval(self, isolated_db):
        services = isolated_db
        make_handover(services)
        q3, _ = services.SERVICES["queue"].create_entry(
            {"队列名称": "Q3", "最大长度": "100", "当前积压": "0"})
        entry, _ = approve(services, 请求编号="A8", 目标队列="Q2")
        _, mismatch = services.SERVICES["queue"].run_action(
            q3["id"], "队列确认", {"ref": f"AP-{entry['id']}", "receiver": "接班人周班"})
        assert "不符" in mismatch
        _, unknown = services.SERVICES["queue"].run_action(
            q3["id"], "队列确认", {"ref": "AP-99999", "receiver": "接班人周班"})
        assert "不存在" in unknown


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
