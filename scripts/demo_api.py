#!/usr/bin/env python3
"""端到端可试跑演示：钢板涂层复检核算 API。

只用 Python 标准库，两种跑法：

  1) 本机已启动服务（uvicorn app.main:app --port 8000）：
       python3 scripts/demo_api.py
  2) Docker Compose 一键演示（服务在 compose 网络内）：
       docker compose run --rm demo

可用环境变量 API_BASE_URL 覆盖服务地址。脚本会创建带时间戳的唯一板号，
因此可以反复运行；每一步都带断言，失败时退出码非 0。
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE = os.environ.get("API_BASE_URL", "http://127.0.0.1:8000").rstrip("/")


def call(method: str, path: str, body=None):
    url = BASE + path
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"raw": raw}
        return exc.code, payload


def wait_for_health(timeout_s: float = 60.0) -> None:
    deadline = time.time() + timeout_s
    last = None
    while time.time() < deadline:
        try:
            status, payload = call("GET", "/health")
            if status == 200 and payload.get("status") == "ok":
                print(f"[ready] {BASE} /health -> {payload}")
                return
            last = (status, payload)
        except OSError as exc:
            last = exc
        time.sleep(0.5)
    raise SystemExit(f"服务在 {timeout_s}s 内未就绪：{last!r}")


def show(title: str, method: str, path: str, body=None, status=None, payload=None) -> None:
    print("\n" + "=" * 78)
    print(f"▶ {title}")
    req_line = f"  {method} {BASE}{path}"
    if body is not None:
        req_line += "\n  body: " + json.dumps(body, ensure_ascii=False)
    print(req_line)
    if status is not None:
        print(f"  <- HTTP {status}")
    if payload is not None:
        print("  resp: " + json.dumps(payload, ensure_ascii=False, indent=2))


def expect(cond: bool, message: str) -> None:
    if not cond:
        print(f"\n❌ 断言失败：{message}")
        sys.exit(1)
    print(f"  ✔ {message}")


def area_triple(areas: dict) -> tuple[int, int, int]:
    return (
        areas["pass_area_mm2"],
        areas["repaint_area_mm2"],
        areas["uninspected_area_mm2"],
    )


def main() -> int:
    wait_for_health()
    stamp = time.strftime("%Y%m%d%H%M%S")
    plate = f"P-DEMO-{stamp}"
    L, W = 1200, 600
    total = L * W

    # 1) 登记钢板 ---------------------------------------------------------
    body = {"plate_no": plate, "length_mm": L, "width_mm": W}
    status, payload = call("POST", "/plates", body)
    show("登记钢板 1200×600 mm", "POST", "/plates", body, status, payload)
    expect(status == 201, f"登记返回 201（实际 {status}）")
    expect(area_triple(payload["areas"]) == (0, 0, total),
           f"新板初始面积全部未检 {total} mm²（实际 {area_triple(payload['areas'])}）")

    # 2) 序号 1：整板合格 --------------------------------------------------
    order1 = {"seq": 1, "x1": 0, "y1": 0, "x2": L, "y2": W, "verdict": "pass",
              "note": "整板初检合格"}
    status, payload = call("POST", f"/plates/{plate}/inspections", order1)
    show("补录序号1：整板合格", "POST", f"/plates/{plate}/inspections", order1, status, payload)
    expect(status == 201, f"补录返回 201（实际 {status}）")
    expect(area_triple(payload["areas"]) == (total, 0, 0),
           "整板判合格后 pass=720000")

    # 3) 序号 2：局部返涂矩形 [100,100]-[400,300]，面积 300x200=60000 ------
    order2 = {"seq": 2, "x1": 100, "y1": 100, "x2": 400, "y2": 300,
              "verdict": "repaint", "note": "涂层划伤返涂区"}
    status, payload = call("POST", f"/plates/{plate}/inspections", order2)
    show("补录序号2：局部返涂（60000 mm²）",
         "POST", f"/plates/{plate}/inspections", order2, status, payload)
    expect(status == 201, f"补录返回 201（实际 {status}）")
    expect(area_triple(payload["areas"]) == (660_000, 60_000, 0),
           "序号2 覆盖区按最大序号判返涂：pass=660000 repaint=60000")

    # 4) 迟到的序号 3：[0,0]-[200,200] 判合格，与序号2重叠 10000 mm² -------
    #    核算只认序号大小，与到达先后无关；重叠 100×100 那块由序号3改判合格。
    order3 = {"seq": 3, "x1": 0, "y1": 0, "x2": 200, "y2": 200, "verdict": "pass",
              "note": "迟到的高序号复检单"}
    status, payload = call("POST", f"/plates/{plate}/inspections", order3)
    show("迟到补录序号3：左上角 200×200 合格（重叠处按序号3）",
         "POST", f"/plates/{plate}/inspections", order3, status, payload)
    expect(status == 201, f"补录返回 201（实际 {status}）")
    expect(area_triple(payload["areas"]) == (670_000, 50_000, 0),
           "迟到高序号单按序号生效：repaint 降到 50000，pass=670000")

    # 5) 按板号读取已核算面积 ---------------------------------------------
    status, payload = call("GET", f"/plates/{plate}/areas")
    show("按板号读取核算面积", "GET", f"/plates/{plate}/areas", status=status, payload=payload)
    expect(status == 200, f"查询面积返回 200（实际 {status}）")
    expect(area_triple(payload) == (670_000, 50_000, 0), "GET areas 与提交响应一致")
    expect(payload["total_area_mm2"] == total, "三块面积合计 = 板面积")

    # 6) 撤单序号 3 -> 恢复序号 2 的较早判定 -------------------------------
    status, payload = call("POST", f"/plates/{plate}/inspections/3/cancel")
    show("撤单序号3：重叠区恢复序号2的返涂判定",
         "POST", f"/plates/{plate}/inspections/3/cancel", status=status, payload=payload)
    expect(status == 200, f"撤单返回 200（实际 {status}）")
    expect(payload["inspection"]["status"] == "cancelled", "序号3 状态为 cancelled")
    expect(area_triple(payload["areas"]) == (660_000, 60_000, 0),
           "撤单后恢复较早判定：pass=660000 repaint=60000")

    # 7) 再撤序号 2 -> 恢复序号 1 的整板合格 -------------------------------
    status, payload = call("DELETE", f"/plates/{plate}/inspections/2")
    show("DELETE 撤单序号2（等价 cancel）：恢复序号1整板合格",
         "DELETE", f"/plates/{plate}/inspections/2", status=status, payload=payload)
    expect(status == 200, f"DELETE 撤单返回 200（实际 {status}）")
    expect(area_triple(payload["areas"]) == (total, 0, 0),
           "撤掉返涂单后恢复较早的整板合格判定：pass=720000")

    # 8) 重复撤单幂等 -------------------------------------------------------
    status, payload = call("POST", f"/plates/{plate}/inspections/2/cancel")
    show("重复撤单（幂等）", "POST", f"/plates/{plate}/inspections/2/cancel",
         status=status, payload=payload)
    expect(status == 200 and payload.get("changed") is False,
           "重复撤单返回 200 且 changed=false")

    # 9) 别名 / 中文结论 / 嵌套矩形也能解析 ---------------------------------
    alias_plate = f"P-ALIAS-{stamp}"
    status, _ = call("POST", "/plates", {"板号": alias_plate, "长度": 10, "宽度": 10})
    expect(status == 201, f"中文别名登记钢板返回 201（实际 {status}）")
    alias_order = {
        "序号": 1,
        "矩形": {"x": 0, "y": 0, "width": 10, "height": 10},
        "结论": "返涂",
        "备注": "中文/嵌套别名试跑",
    }
    status, payload = call("POST", f"/plates/{alias_plate}/inspections", alias_order)
    show("中文字段 + 嵌套矩形 + 中文结论",
         "POST", f"/plates/{alias_plate}/inspections", alias_order, status, payload)
    expect(status == 201, f"别名补录返回 201（实际 {status}：{payload}）")
    expect(area_triple(payload["areas"]) == (0, 100, 0),
           "别名解析正确：10×10 全部返涂 = 100 mm²")

    # 10) 错误路径：重复序号 / 矩形越界 / 未知板 -----------------------------
    status, payload = call("POST", f"/plates/{plate}/inspections", order1)
    show("重复序号 -> 409", "POST", ".../inspections", order1, status, payload)
    expect(status == 409, f"板内重复序号返回 409（实际 {status}）")

    bad = {"seq": 99, "x1": 0, "y1": 0, "x2": L + 1, "y2": 10, "verdict": "pass"}
    status, payload = call("POST", f"/plates/{plate}/inspections", bad)
    show("矩形超出板界 -> 422 且面积不变", "POST", ".../inspections", bad, status, payload)
    expect(status == 422, f"越界矩形返回 422（实际 {status}）")
    status, payload = call("GET", f"/plates/{plate}/areas")
    expect(area_triple(payload) == (total, 0, 0), "失败请求未污染已核算面积（事务回滚）")

    status, payload = call("GET", "/plates/NO-SUCH-PLATE/areas")
    show("未知板号 -> 404", "GET", "/plates/NO-SUCH-PLATE/areas",
         status=status, payload=payload)
    expect(status == 404, f"未知板返回 404（实际 {status}）")

    print("\n" + "=" * 78)
    print(f"🎉 演示全部断言通过。主试跑板号：{plate}（数据保留在服务的 DB 中）")
    print(f"   可打开 {BASE}/docs 查看交互式文档，或用 scripts/demo.sh 复跑 curl 流程。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
