#!/usr/bin/env python3
"""读写交错一致性实测（对运行中的 API）。

验证本次修复的核心承诺：``GET /plates`` 与 ``GET /plates/{plate_no}``
响应中，每块板的总单数、有效单数与三类面积始终来自**同一已提交状态**。

做法：
  * 后台 8 个读线程持续拉 ``GET /plates`` 与单板详情，逐条校验
    - ``inspection_count == total_order_count``（新汇总列）
    - ``active_inspection_count == active_order_count``（旧实现这里会在
      “先读面积汇总行、后做 COUNT”的交错下出现不一致）
    - 三块面积之和 == 板面积、总单数 >= 有效单数；
  * 同时并发补单（24+12 张，Barrier 齐发）与撤单（20 张，各一次）；
  * 结束后用独立暴力网格预言机对终态面积对拍，并核对计数与单据列表。

仅用标准库。用法：
    python3 scripts/verify_consistency.py [BASE_URL]
默认 http://127.0.0.1:8000，也可用 API_BASE_URL。退出码 0 表示无混合快照。
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE = (sys.argv[1] if len(sys.argv) > 1 else os.environ.get(
    "API_BASE_URL", "http://127.0.0.1:8000")).rstrip("/")

FAILURES: list[str] = []
PRINT_LOCK = threading.Lock()
READS = 0
READS_LOCK = threading.Lock()


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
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


def brute_force_areas(length: int, width: int, orders: list[dict]):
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


def assert_snapshot(item: dict, label: str) -> None:
    """校验一个板快照内部的同状态不变量；违规写入全局 FAILURES。"""
    pn = item.get("plate_no", "?")
    try:
        ic = item["inspection_count"]
        ac = item["active_inspection_count"]
        a_tot = item.get("total_order_count")
        a_act = item.get("active_order_count")
        pa, ra, ui = item["pass_area_mm2"], item["repaint_area_mm2"], item["uninspected_area_mm2"]
        L, W = item["length_mm"], item["width_mm"]
    except KeyError as exc:
        FAILURES.append(f"{label} {pn} 缺字段 {exc}")
        return

    if a_tot is not None and ic != a_tot:
        FAILURES.append(
            f"混合快照[{label}/{pn}] 顶层总单数={ic} 与汇总 total_order_count={a_tot} 不一致")
    if ac != a_act:
        FAILURES.append(
            f"混合快照[{label}/{pn}] 顶层有效单数={ac} 与汇总 active_order_count={a_act} 不一致")
    if ic < ac:
        FAILURES.append(f"计数倒挂[{label}/{pn}] total={ic} active={ac}")
    if pa + ra + ui != L * W:
        FAILURES.append(
            f"面积不平[{label}/{pn}] triple={pa + ra + ui} != {L * W}")
    if item.get("total_area_mm2") != L * W:
        FAILURES.append(f"total_area_mm2[{label}/{pn}]={item.get('total_area_mm2')}")


def reader_loop(stop: threading.Event, plate: str) -> None:
    global READS
    while not stop.is_set():
        try:
            st, plates = call("GET", "/plates", timeout=15)
            if st == 200 and isinstance(plates, list):
                for item in plates:
                    assert_snapshot(item, "GET /plates")
            else:
                FAILURES.append(f"GET /plates http={st}")
            st, detail = call("GET", f"/plates/{plate}", timeout=15)
            if st == 200 and isinstance(detail, dict):
                assert_snapshot(detail, "GET detail")
            else:
                FAILURES.append(f"GET detail http={st} {detail}")
        except Exception as exc:  # noqa: BLE001
            FAILURES.append(f"reader exception {type(exc).__name__}: {exc!r}")
        with READS_LOCK:
            READS += 1


def main() -> int:
    wait_health()
    stamp = f"{time.strftime('%H%M%S')}-{os.getpid()}"
    plate = f"CONS-{stamp}"
    count_plate = f"CONS-CNT-{stamp}"
    L, W = 120, 90
    total = L * W

    st, payload = call("POST", "/plates", {"plate_no": plate, "length_mm": L, "width_mm": W})
    assert st == 201, f"登记 {plate} 失败: {st} {payload}"
    st, payload = call("POST", "/plates", {"plate_no": count_plate, "length_mm": 100, "width_mm": 100})
    assert st == 201, f"登记 {count_plate} 失败: {st} {payload}"

    # ---- 计数语义小链：总单数含已撤；重复撤单不多扣有效数 ------------------
    print("\n=== 0. 计数语义：总单数含已撤 / 重复撤单幂等 ===")
    call("POST", f"/plates/{count_plate}/inspections",
         {"seq": 1, "x1": 0, "y1": 0, "x2": 100, "y2": 100, "verdict": "pass"})
    call("POST", f"/plates/{count_plate}/inspections",
         {"seq": 2, "x1": 0, "y1": 0, "x2": 40, "y2": 40, "verdict": "repaint"})
    st, p = call("POST", f"/plates/{count_plate}/inspections/2/cancel")
    tot = p.get("areas", {}).get("total_order_count")
    act = p.get("areas", {}).get("active_order_count")
    check("首次撤 seq2 changed=true 且有效=1/总=2",
          st == 200 and p.get("changed") is True
          and act == 1 and (tot == 2 or tot is None),
          f"http={st} changed={p.get('changed')} counts={tot}/{act}")
    st, p2 = call("POST", f"/plates/{count_plate}/inspections/2/cancel")
    tot2 = p2.get("areas", {}).get("total_order_count")
    act2 = p2.get("areas", {}).get("active_order_count")
    check("重复撤 seq2 changed=false 且计数不重复扣减",
          st == 200 and p2.get("changed") is False
          and act2 == 1 and (tot2 == 2 or tot2 is None),
          f"http={st} changed={p2.get('changed')} counts={tot2}/{act2}")
    st, detail = call("GET", f"/plates/{count_plate}")
    check("详情：总单数=2（含撤单）、有效=1、返涂=0、合格=10000",
          st == 200 and detail["inspection_count"] == 2
          and detail["active_inspection_count"] == 1
          and detail["repaint_area_mm2"] == 0
          and detail["pass_area_mm2"] == 10000,
          f"http={st} counts={detail.get('inspection_count')}/"
          f"{detail.get('active_inspection_count')} "
          f"areas=({detail.get('pass_area_mm2')},"
          f"{detail.get('repaint_area_mm2')},{detail.get('uninspected_area_mm2')})")

    # ---- 主压力：预载 8 单 ------------------------------------------------
    print(f"\n=== 1. 读写交错一致性压力（板 {plate} {L}x{W}）===")
    preloaded = [
        {"seq": 1, "x1": 0, "y1": 0, "x2": L, "y2": W, "verdict": "pass"},
        {"seq": 2, "x1": 10, "y1": 10, "x2": 50, "y2": 50, "verdict": "repaint"},
        {"seq": 3, "x1": 20, "y1": 20, "x2": 80, "y2": 70, "verdict": "pass"},
        {"seq": 4, "x1": 0, "y1": 0, "x2": 30, "y2": 30, "verdict": "repaint"},
        {"seq": 5, "x1": 60, "y1": 0, "x2": L, "y2": 40, "verdict": "repaint"},
        {"seq": 6, "x1": 0, "y1": 60, "x2": 40, "y2": W, "verdict": "pass"},
        {"seq": 7, "x1": 70, "y1": 50, "x2": 110, "y2": 85, "verdict": "repaint"},
        {"seq": 8, "x1": 40, "y1": 30, "x2": 90, "y2": 60, "verdict": "pass"},
    ]
    for o in preloaded:
        st, p = call("POST", f"/plates/{plate}/inspections", o)
        if st != 201:
            check(f"预载 seq{o['seq']}", False, f"http={st} {p}")

    stop = threading.Event()
    readers = [threading.Thread(target=reader_loop, args=(stop, plate), daemon=True)
               for _ in range(8)]
    for t in readers:
        t.start()

    writer_errors: list[str] = []

    def post(order: dict):
        try:
            st, p = call("POST", f"/plates/{plate}/inspections", order)
            if st != 201:
                writer_errors.append(f"add seq={order['seq']} http={st} {p}")
        except Exception as exc:  # noqa: BLE001
            writer_errors.append(f"add seq={order['seq']} {exc!r}")

    def cancel(seq: int):
        try:
            st, p = call("POST", f"/plates/{plate}/inspections/{seq}/cancel")
            if st != 200:
                writer_errors.append(f"cancel seq={seq} http={st} {p}")
        except Exception as exc:  # noqa: BLE001
            writer_errors.append(f"cancel seq={seq} {exc!r}")

    try:
        batch_a = [
            {"seq": 100 + i,
             "x1": (i * 7) % 100, "y1": (i * 5) % 70,
             "x2": min(L, ((i * 7) % 100) + 12),
             "y2": min(W, ((i * 5) % 70) + 10),
             "verdict": "repaint" if i % 2 else "pass"}
            for i in range(24)
        ]
        barrier = threading.Barrier(len(batch_a))

        def post_barrier(order: dict):
            barrier.wait(timeout=20)
            post(order)

        with ThreadPoolExecutor(max_workers=len(batch_a)) as pool:
            list(pool.map(post_barrier, batch_a))

        cancel_seqs = list(range(1, 9)) + [100 + i for i in range(12)]
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(cancel, cancel_seqs))

        batch_b = [
            {"seq": 200 + i,
             "x1": (i * 11) % 100, "y1": (i * 3) % 70,
             "x2": min(L, ((i * 11) % 100) + 8),
             "y2": min(W, ((i * 3) % 70) + 8),
             "verdict": "pass" if i % 3 else "repaint"}
            for i in range(12)
        ]
        with ThreadPoolExecutor(max_workers=len(batch_b)) as pool:
            list(pool.map(post, batch_b))
    finally:
        stop.set()
        for t in readers:
            t.join(timeout=15)

    with READS_LOCK:
        reads = READS
    check(f"写交错期间读线程完成 {reads} 轮 GET /plates+详情（>100）", reads > 100,
          f"reads={reads}")
    check("全部并发补单/撤单请求成功", not writer_errors, f"errors={writer_errors[:3]}")
    check("整个读写交错过程未出现混合快照/计数不一致/面积不平",
          not FAILURES, f"violations={len(FAILURES)} {FAILURES[:3]}")

    # ---- 终态对拍 ----------------------------------------------------------
    print("\n=== 2. 终态计数与暴力预言机对拍 ===")
    st, detail = call("GET", f"/plates/{plate}")
    st2, insp = call("GET", f"/plates/{plate}/inspections?status=active")
    st3, all_insp = call("GET", f"/plates/{plate}/inspections?include_cancelled=true")
    expected = brute_force_areas(L, W, insp if isinstance(insp, list) else [])
    got = (detail["pass_area_mm2"], detail["repaint_area_mm2"],
           detail["uninspected_area_mm2"])
    check("详情三块面积 == 独立逐格暴力预言机", got == expected,
          f"server={got} oracle={expected}")
    check("总单数=44（8 预载+24+12）且含 20 张已撤",
          st == 200 and detail["inspection_count"] == 44
          and len(all_insp) == 44
          and sum(1 for o in all_insp if o["status"] == "cancelled") == 20,
          f"count={detail.get('inspection_count')} list={len(all_insp) if isinstance(all_insp, list) else '?'}")
    check("有效单数=24 且与 active 列表长度一致",
          detail["active_inspection_count"] == 24
          and st2 == 200 and len(insp) == 24,
          f"active={detail.get('active_inspection_count')} list={len(insp) if isinstance(insp, list) else '?'}")
    if "total_order_count" in detail:
        check("详情计数与 areas 汇总列完全同源",
              detail["inspection_count"] == detail["total_order_count"]
              and detail["active_inspection_count"] == detail["active_order_count"])
    else:
        check("详情有效计数与 areas.active_order_count 同源（旧版字段）",
              detail["active_inspection_count"] == detail["active_order_count"])

    print("\n" + "=" * 78)
    print(f"一致性实测完成；违规 {len(FAILURES)} 条；读轮次 {reads}。")
    if FAILURES:
        print("失败明细：")
        for item in FAILURES[:20]:
            print(" -", item)
        return 1
    print("🎉 读写交错下 GET /plates 与详情的计数/面积始终取自同一已提交状态。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
