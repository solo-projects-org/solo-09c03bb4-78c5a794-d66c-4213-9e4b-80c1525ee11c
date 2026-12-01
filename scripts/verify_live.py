#!/usr/bin/env python3
"""收尾实测脚本：对运行中的 API 做三组关键验证。

  A. 撤单后恢复较早判定（含“迟到单按序号排序”）；
  B. 同板操作交错并发提交：最终面积必须等于独立暴力网格预言机，
     且反映所有已生效变更；
  C. 重算 A 板的同时，B 板交错报检并随时查到与预言机一致的新面积
     （跨板互不阻塞）。

仅用标准库。用法：
    python3 scripts/verify_live.py [BASE_URL]
默认 BASE_URL=http://127.0.0.1:8000，也可用环境变量 API_BASE_URL。

退出码 0 表示全部通过。
"""

from __future__ import annotations

import json
import os
import random
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE = (sys.argv[1] if len(sys.argv) > 1 else os.environ.get(
    "API_BASE_URL", "http://127.0.0.1:8000")).rstrip("/")

PASS_COUNT = 0
FAILURES: list[str] = []
PRINT_LOCK = threading.Lock()


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS_COUNT
    if cond:
        PASS_COUNT += 1
        print(f"  ✔ {name}" + (f"  [{detail}]" if detail else ""))
    else:
        FAILURES.append(f"{name} {detail}")
        print(f"  ❌ {name}  {detail}")


def call(method: str, path: str, body=None, timeout: float = 30.0):
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw}


def wait_health() -> None:
    for _ in range(120):
        try:
            st, payload = call("GET", "/health", timeout=3)
            if st == 200 and payload.get("status") == "ok":
                print(f"[health] {BASE} ok")
                return
        except OSError:
            pass
        time.sleep(0.5)
    raise SystemExit(f"服务未就绪：{BASE}")


# --------------------------------------------------------------------------- #
# 独立预言机：对每个整数毫米格 [x,x+1)×[y,y+1) 取最大序号覆盖单的结论。
# 板尺寸刻意取小（<=120），逐格暴力即可，与服务端坐标压缩实现相互独立。
# --------------------------------------------------------------------------- #

def brute_force_areas(length: int, width: int, orders: list[dict]) -> tuple[int, int, int]:
    pa = ra = ui = 0
    for x in range(length):
        for y in range(width):
            winner = None
            for o in orders:
                if (o["x1"] <= x and x + 1 <= o["x2"]
                        and o["y1"] <= y and y + 1 <= o["y2"]):
                    if winner is None or o["seq"] > winner["seq"]:
                        winner = o
            if winner is None:
                ui += 1
            elif winner["verdict"] == "pass":
                pa += 1
            else:
                ra += 1
    return pa, ra, ui


def areas_tuple(areas: dict) -> tuple[int, int, int]:
    return (areas["pass_area_mm2"], areas["repaint_area_mm2"],
            areas["uninspected_area_mm2"])


def register(plate: str, length: int, width: int) -> None:
    st, payload = call("POST", "/plates",
                       {"plate_no": plate, "length_mm": length, "width_mm": width})
    assert st == 201, f"登记 {plate} 失败: {st} {payload}"


def post_order(plate: str, order: dict):
    return call("POST", f"/plates/{plate}/inspections", order)


# --------------------------------------------------------------------------- #
# A. 撤单恢复较早判定 + 迟到按序号
# --------------------------------------------------------------------------- #

def scenario_cancel_restore(stamp: str) -> None:
    print("\n=== A. 撤单后恢复较早判定 / 迟到单按序号排序 ===")
    plate = f"VERIFY-CANCEL-{stamp}"
    L, W = 1000, 500
    register(plate, L, W)
    total = L * W

    steps = [
        ({"seq": 1, "x1": 0, "y1": 0, "x2": L, "y2": W, "verdict": "pass"},
         (total, 0, 0), "seq1 整板合格"),
        ({"seq": 2, "x1": 100, "y1": 100, "x2": 400, "y2": 300, "verdict": "repaint"},
         (440_000, 60_000, 0), "seq2 返涂 300x200=60000"),
        # 迟到的 seq3（补录）覆盖左上角 200x200；与 seq2 重叠 100x100=10000
        # 被 seq3 改判合格。
        ({"seq": 3, "x1": 0, "y1": 0, "x2": 200, "y2": 200, "verdict": "pass"},
         (450_000, 50_000, 0), "迟到 seq3 按最大序号改判重叠区"),
    ]
    for order, expected, label in steps:
        st, payload = post_order(plate, order)
        got = areas_tuple(payload.get("areas", {}))
        check(f"补录 {label}", st == 201 and got == expected,
              f"http={st} got={got} expected={expected}")

    st, payload = call("POST", f"/plates/{plate}/inspections/3/cancel")
    got = areas_tuple(payload.get("areas", {}))
    check("撤 seq3 后恢复 seq2 判定",
          st == 200 and got == (440_000, 60_000, 0)
          and payload["inspection"]["status"] == "cancelled",
          f"http={st} got={got}")

    st, payload = call("DELETE", f"/plates/{plate}/inspections/2")
    got = areas_tuple(payload.get("areas", {}))
    check("撤 seq2 后恢复 seq1 整板合格",
          st == 200 and got == (total, 0, 0), f"http={st} got={got}")

    st, payload = call("POST", f"/plates/{plate}/inspections/1/cancel")
    got = areas_tuple(payload.get("areas", {}))
    check("撤 seq1 后整板回到未检",
          st == 200 and got == (0, 0, total), f"http={st} got={got}")

    st, payload = call("GET", f"/plates/{plate}/inspections?include_cancelled=false")
    check("默认/active 列表不含已撤单", st == 200 and payload == [], f"http={st} n={len(payload) if isinstance(payload, list) else '?'}")
    st, payload = call("GET", f"/plates/{plate}/inspections?include_cancelled=true")
    check("全量列表保留 3 张撤单记录", st == 200 and len(payload) == 3
          and all(o["status"] == "cancelled" for o in payload),
          f"http={st} n={len(payload) if isinstance(payload, list) else '?'}")


# --------------------------------------------------------------------------- #
# B. 同板交错并发
# --------------------------------------------------------------------------- #

def make_random_orders(seed: int, n: int, L: int, W: int) -> list[dict]:
    rnd = random.Random(seed)
    orders = []
    for seq in range(1, n + 1):
        x1 = rnd.randint(0, L - 6)
        y1 = rnd.randint(0, W - 6)
        x2 = min(L, x1 + rnd.randint(1, 45))
        y2 = min(W, y1 + rnd.randint(1, 45))
        verdict = rnd.choice(["pass", "repaint"])
        orders.append({"seq": seq, "x1": x1, "y1": y1, "x2": x2, "y2": y2,
                       "verdict": verdict})
    rnd.shuffle(orders)  # 提交顺序与序号无关，模拟交错/迟到
    return orders


def scenario_same_plate_concurrency(stamp: str) -> None:
    print("\n=== B. 同板操作交错并发提交 ===")
    plate = f"VERIFY-CONC-{stamp}"
    L, W, N = 96, 72, 24
    register(plate, L, W)
    orders = make_random_orders(20261201, N, L, W)

    errors: list[str] = []
    statuses: list[int] = []

    def worker(order: dict):
        try:
            st, payload = post_order(plate, order)
            with PRINT_LOCK:
                statuses.append(st)
            if st != 201:
                errors.append(f"seq={order['seq']} http={st} {payload}")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"seq={order['seq']} exception={exc!r}")

    started = time.time()
    with ThreadPoolExecutor(max_workers=12) as pool:
        list(pool.map(worker, orders))
    elapsed = time.time() - started
    check(f"{N} 个交错并发报检全部 201", not errors and len(statuses) == N,
          f"ok={sum(1 for s in statuses if s == 201)}/{len(statuses)} "
          f"耗时 {elapsed:.2f}s errors={errors[:2]}")

    st, areas = call("GET", f"/plates/{plate}/areas")
    st2, insp = call("GET", f"/plates/{plate}/inspections?status=active")
    check("面积查询 200 且单列表 24 张 active",
          st == 200 and st2 == 200 and isinstance(insp, list) and len(insp) == N,
          f"areas_http={st} orders={len(insp) if isinstance(insp, list) else '?'}")

    expected = brute_force_areas(L, W, insp if isinstance(insp, list) else orders)
    got = areas_tuple(areas)
    check("最终面积与独立暴力预言机完全一致（所有已生效变更均已反映）",
          got == expected, f"server={got} oracle={expected}")
    check("三块面积合计等于板面积",
          areas.get("total_area_mm2") == L * W == sum(got),
          f"total={areas.get('total_area_mm2')} triple_sum={sum(got)}")

    # 再用服务端 recalc 幂等重算，结果必须不变。
    st, recalc = call("POST", f"/plates/{plate}/recalculate")
    check("并发后显式重算结果不变", st == 200 and areas_tuple(recalc) == got,
          f"http={st} recalc={areas_tuple(recalc) if isinstance(recalc, dict) else recalc}")


# --------------------------------------------------------------------------- #
# C. 重算 A 板时 B 板并发报检并随时查到新面积
# --------------------------------------------------------------------------- #

def scenario_cross_plate(stamp: str) -> None:
    print("\n=== C. 重算 A 板期间，B 板交错报检并查到新面积 ===")
    plate_a = f"VERIFY-RECALC-A-{stamp}"
    plate_b = f"VERIFY-CROSS-B-{stamp}"
    L = W = 100
    register(plate_a, L, W)
    register(plate_b, L, W)
    st, _ = post_order(plate_a, {"seq": 1, "x1": 0, "y1": 0, "x2": L, "y2": W,
                                 "verdict": "pass"})
    check("A 板预置整板合格单", st == 201, f"http={st}")

    b_orders = make_random_orders(424242, 12, L, W)
    posted: list[dict] = []
    seen_mismatch: list[str] = []
    recalc_errors: list[str] = []
    stop = threading.Event()
    recalc_count = 0
    count_lock = threading.Lock()

    def recalc_loop():
        nonlocal recalc_count
        while not stop.is_set():
            try:
                st, _ = call("POST", f"/plates/{plate_a}/recalculate", timeout=30)
                if st != 200:
                    recalc_errors.append(f"recalc A http={st}")
                with count_lock:
                    recalc_count += 1
            except Exception as exc:  # noqa: BLE001
                recalc_errors.append(repr(exc))

    thread = threading.Thread(target=recalc_loop, daemon=True)
    thread.start()
    try:
        for i, order in enumerate(b_orders, start=1):
            st, payload = post_order(plate_b, order)
            if st != 201:
                check(f"B 板第 {i} 张报检成功", False, f"http={st} {payload}")
                continue
            posted.append(order)
            st, areas = call("GET", f"/plates/{plate_b}/areas")
            expected = brute_force_areas(L, W, posted)
            got = areas_tuple(areas) if isinstance(areas, dict) else None
            if st != 200 or got != expected:
                seen_mismatch.append(
                    f"after seq={order['seq']} http={st} got={got} expected={expected}")
    finally:
        stop.set()
        thread.join(timeout=10)

    check("A 板重算循环持续成功（跨板写竞争未造成失败）",
          not recalc_errors and recalc_count > 0,
          f"recalcs={recalc_count} errors={recalc_errors[:2]}")
    check("B 板每张单提交后立即读到与预言机一致的新面积",
          not seen_mismatch and len(posted) == len(b_orders),
          f"posted={len(posted)}/{len(b_orders)} mismatches={seen_mismatch[:2]}")

    st, areas_b = call("GET", f"/plates/{plate_b}/areas")
    st_a, areas_a = call("GET", f"/plates/{plate_a}/areas")
    check("结束后 B 板终态正确", st == 200 and areas_tuple(areas_b) ==
          brute_force_areas(L, W, b_orders), f"http={st}")
    check("A 板面积始终为整板合格，未被 B 板操作影响",
          st_a == 200 and areas_tuple(areas_a) == (L * W, 0, 0),
          f"http={st_a} got={areas_tuple(areas_a) if isinstance(areas_a, dict) else areas_a}")


def main() -> int:
    wait_health()
    stamp = f"{time.strftime('%H%M%S')}-{os.getpid()}"
    scenario_cancel_restore(stamp)
    scenario_same_plate_concurrency(stamp)
    scenario_cross_plate(stamp)

    print("\n" + "=" * 78)
    print(f"通过断言 {PASS_COUNT} 条；失败 {len(FAILURES)} 条。")
    if FAILURES:
        print("失败明细：")
        for item in FAILURES:
            print(" -", item)
        return 1
    print("🎉 全部实测通过：撤单恢复、迟到序号排序、同板交错并发、跨板并发均符合预期。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
