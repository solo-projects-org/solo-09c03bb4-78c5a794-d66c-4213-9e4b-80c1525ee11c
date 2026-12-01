"""HTTP 接口测试：登记 / 补录 / 撤单 / 查询 / 错误路径 / 事务回滚。"""

from __future__ import annotations

import pytest

from app import accounting

PLATE = "P-TEST-001"
L, W = 1200, 600
TOTAL = L * W


def register_plate(client, plate=PLATE, length=L, width=W):
    return client.post("/plates", json={
        "plate_no": plate, "length_mm": length, "width_mm": width,
    })


def test_health_and_root(client):
    r = client.get("/health")
    assert r.status_code == 200 and r.json()["status"] == "ok"
    r = client.get("/")
    assert r.status_code == 200 and r.json()["service"] == "coating-accounting-api"
    # /api 前缀别名可用
    assert client.get("/api/health").status_code == 200


def test_register_plate_initial_uninspected(client):
    r = register_plate(client)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["plate_no"] == PLATE
    assert body["areas"]["uninspected_area_mm2"] == TOTAL
    assert body["areas"]["pass_area_mm2"] == 0
    assert body["areas"]["repaint_area_mm2"] == 0
    assert body["areas"]["total_area_mm2"] == TOTAL

    r2 = client.get(f"/plates/{PLATE}/areas")
    assert r2.status_code == 200
    assert r2.json()["uninspected_area_mm2"] == TOTAL

    # 列表与详情
    assert client.get("/plates").json()[0]["plate_no"] == PLATE
    assert client.get(f"/plates/{PLATE}").status_code == 200


def test_duplicate_plate_conflict(client):
    assert register_plate(client).status_code == 201
    r = register_plate(client)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "plate_already_exists"
    assert r.json()["detail"]


def test_full_flow_priority_and_cancel_restore(client):
    register_plate(client)

    r = client.post(f"/plates/{PLATE}/inspections", json={
        "seq": 1, "x1": 0, "y1": 0, "x2": L, "y2": W, "verdict": "pass",
    })
    assert r.status_code == 201, r.text
    assert r.json()["areas"]["pass_area_mm2"] == TOTAL

    r = client.post(f"/plates/{PLATE}/inspections", json={
        "seq": 2, "x1": 100, "y1": 100, "x2": 400, "y2": 300, "verdict": "repaint",
    })
    assert r.status_code == 201, r.text
    areas = r.json()["areas"]
    assert areas["repaint_area_mm2"] == 60_000
    assert areas["pass_area_mm2"] == TOTAL - 60_000

    # 迟到的高序号单
    r = client.post(f"/plates/{PLATE}/inspections", json={
        "seq": 3, "x1": 0, "y1": 0, "x2": 200, "y2": 200, "verdict": "pass",
    })
    areas = r.json()["areas"]
    assert (areas["pass_area_mm2"], areas["repaint_area_mm2"]) == (670_000, 50_000)

    # 撤序号 3 -> 恢复序号 2
    r = client.post(f"/plates/{PLATE}/inspections/3/cancel")
    assert r.status_code == 200
    body = r.json()
    assert body["inspection"]["status"] == "cancelled"
    assert body["changed"] is True
    assert (body["areas"]["pass_area_mm2"],
            body["areas"]["repaint_area_mm2"]) == (660_000, 60_000)

    # DELETE 别名撤序号 2 -> 恢复序号 1
    r = client.delete(f"/plates/{PLATE}/inspections/2")
    assert r.status_code == 200
    assert r.json()["areas"]["pass_area_mm2"] == TOTAL

    # 重复撤单幂等
    r = client.post(f"/plates/{PLATE}/inspections/2/cancel")
    assert r.status_code == 200 and r.json()["changed"] is False

    # 撤不存在的序号 -> 404
    r = client.post(f"/plates/{PLATE}/inspections/999/cancel")
    assert r.status_code == 404


def test_duplicate_seq_conflict_and_no_reuse_after_cancel(client):
    register_plate(client)
    payload = {"seq": 7, "x1": 0, "y1": 0, "x2": 10, "y2": 10, "verdict": "pass"}
    assert client.post(f"/plates/{PLATE}/inspections", json=payload).status_code == 201
    assert client.post(f"/plates/{PLATE}/inspections", json=payload).status_code == 409
    assert client.post(f"/plates/{PLATE}/inspections/7/cancel").status_code == 200
    # 序号即使撤单也不可复用
    assert client.post(f"/plates/{PLATE}/inspections", json=payload).status_code == 409


def test_validation_errors_do_not_mutate(client):
    register_plate(client)
    before = client.get(f"/plates/{PLATE}/areas").json()

    # 越界
    r = client.post(f"/plates/{PLATE}/inspections", json={
        "seq": 1, "x1": 0, "y1": 0, "x2": L + 1, "y2": 10, "verdict": "pass"})
    assert r.status_code == 422
    # 退化矩形
    r = client.post(f"/plates/{PLATE}/inspections", json={
        "seq": 2, "x1": 5, "y1": 0, "x2": 5, "y2": 10, "verdict": "pass"})
    assert r.status_code == 422
    # 非法结论
    r = client.post(f"/plates/{PLATE}/inspections", json={
        "seq": 3, "x1": 0, "y1": 0, "x2": 10, "y2": 10, "verdict": "maybe"})
    assert r.status_code == 422
    # 未知板
    assert client.get("/plates/NOPE/areas").status_code == 404
    assert client.post("/plates/NOPE/inspections", json={
        "seq": 1, "x1": 0, "y1": 0, "x2": 1, "y2": 1, "verdict": "pass"}).status_code == 404

    after = client.get(f"/plates/{PLATE}/areas").json()
    assert after == before
    assert client.get(f"/plates/{PLATE}/inspections").json() == []


def test_chinese_and_alias_payloads(client):
    r = client.post("/plates", json={"板号": "P-中文", "长度": 10, "宽度": 20})
    assert r.status_code == 201, r.text
    r = client.post("/plates/P-中文/inspections", json={
        "序号": 1,
        "矩形": {"x": 0, "y": 0, "width": 10, "height": 20},
        "结论": "返涂",
    })
    assert r.status_code == 201, r.text
    areas = r.json()["areas"]
    assert areas["repaint_area_mm2"] == 200
    assert areas["uninspected_area_mm2"] == 0

    # 英文别名 + 嵌套 range
    r = client.post("/plates/P-中文/inspections", json={
        "sequence": 2,
        "range": {"x_min": 0, "y_min": 0, "x_max": 5, "y_max": 5},
        "conclusion": "合格",
    })
    assert r.status_code == 201, r.text
    areas = r.json()["areas"]
    # seq2 小方块合格，覆盖在 seq1 返涂之上 25 mm²
    assert areas["pass_area_mm2"] == 25
    assert areas["repaint_area_mm2"] == 175


def test_mutation_responses_flatten_area_fields(client):
    register_plate(client)
    r = client.post(f"/plates/{PLATE}/inspections", json={
        "seq": 1, "x1": 0, "y1": 0, "x2": 100, "y2": 100, "verdict": "repaint"})
    assert r.status_code == 201, r.text
    body = r.json()
    # 嵌套 areas 规范提供
    assert body["areas"]["repaint_area_mm2"] == 10_000
    # 顶层平铺同样可取（兼容直接读字段的核对脚本）
    assert body["repaint_area_mm2"] == 10_000
    assert body["pass_area_mm2"] == 0
    assert body["uninspected_area_mm2"] == TOTAL - 10_000
    assert body["inspection"]["seq"] == 1

    r = client.post("/plates", json={"plate_no": "P-FLAT", "length_mm": 10, "width_mm": 10})
    assert r.status_code == 201
    assert r.json()["uninspected_area_mm2"] == 100


def test_recalculate_endpoint(client):
    register_plate(client)
    client.post(f"/plates/{PLATE}/inspections", json={
        "seq": 1, "x1": 0, "y1": 0, "x2": 100, "y2": 100, "verdict": "repaint"})
    r = client.post(f"/plates/{PLATE}/recalculate")
    assert r.status_code == 200
    assert r.json()["repaint_area_mm2"] == 10_000
    assert r.json()["uninspected_area_mm2"] == TOTAL - 10_000


def test_accounting_failure_rolls_back_everything(client):
    """核算抛错时：检验单插入与面积更新一起回滚，沿用原数据。"""
    from unittest.mock import patch

    register_plate(client)
    original = client.get(f"/plates/{PLATE}/areas").json()

    def boom(*args, **kwargs):
        raise accounting.AccountingError("注入的核算故障")

    # 补录路径：核算失败 -> 500，事务回滚。
    with patch.object(accounting, "compute_areas", side_effect=boom):
        r = client.post(f"/plates/{PLATE}/inspections", json={
            "seq": 1, "x1": 0, "y1": 0, "x2": 100, "y2": 100, "verdict": "repaint"})
    assert r.status_code == 500
    assert r.json()["error"]["code"] == "accounting_failed"

    # 面积沿用登记时的原数据
    assert client.get(f"/plates/{PLATE}/areas").json() == original
    # 检验单也没有留下
    assert client.get(f"/plates/{PLATE}/inspections").json() == []

    # 恢复正常后先插一张单
    r = client.post(f"/plates/{PLATE}/inspections", json={
        "seq": 1, "x1": 0, "y1": 0, "x2": 100, "y2": 100, "verdict": "repaint"})
    assert r.status_code == 201, r.text

    # 撤单路径核算失败同样回滚：撤单未生效，面积仍是 10000 返涂。
    with patch.object(accounting, "compute_areas", side_effect=boom):
        r = client.post(f"/plates/{PLATE}/inspections/1/cancel")
    assert r.status_code == 500
    areas = client.get(f"/plates/{PLATE}/areas").json()
    assert areas["repaint_area_mm2"] == 10_000
    insp = client.get(f"/plates/{PLATE}/inspections?status=active").json()
    assert len(insp) == 1 and insp[0]["status"] == "active"
