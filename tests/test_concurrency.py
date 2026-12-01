"""并发与原子性测试。

* 服务层：多线程对同一板交错提交，SQLite BEGIN IMMEDIATE 串行化，
  最终面积必须等于全部已提交单的独立预言机结果。
* HTTP 层：在后台线程启动真实 uvicorn（随机端口），用 httpx 并发打接口，
  覆盖 FastAPI 线程池 + 每请求连接的完整链路。
"""

from __future__ import annotations

import os
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from app import service
from app.accounting import InspectionAreaInput, Rectangle, compute_areas


def _random_orders(seed: int, n: int, length: int, width: int):
    rnd = random.Random(seed)
    orders = []
    for seq in range(1, n + 1):
        x1 = rnd.randint(0, length - 8)
        y1 = rnd.randint(0, width - 8)
        x2 = min(length, x1 + rnd.randint(1, 50))
        y2 = min(width, y1 + rnd.randint(1, 50))
        orders.append({
            "seq": seq, "x1": x1, "y1": y1, "x2": x2, "y2": y2,
            "verdict": rnd.choice(["pass", "repaint"]),
        })
    rnd.shuffle(orders)
    return orders


def _oracle(length, width, orders):
    inputs = [
        InspectionAreaInput(o["seq"], Rectangle(o["x1"], o["y1"], o["x2"], o["y2"]),
                           o["verdict"])
        for o in orders
    ]
    bd = compute_areas(length, width, inputs)
    return bd.pass_area_mm2, bd.repaint_area_mm2, bd.uninspected_area_mm2


def test_same_plate_interleaved_service_commits_all_reflected(db_path):
    plate = "P-CONC-SVC"
    length, width, n = 120, 90, 32
    service.register_plate(plate, length, width, db_path=db_path)
    orders = _random_orders(777, n, length, width)

    barrier = threading.Barrier(n)

    def submit(order):
        barrier.wait(timeout=10)  # 尽量让所有请求同时进入，制造交错
        return service.add_inspection(plate, order, db_path=db_path)

    with ThreadPoolExecutor(max_workers=n) as pool:
        results = list(pool.map(submit, orders))

    assert all(r["areas"] is not None for r in results)
    snap = service.get_plate(plate, db_path=db_path)
    active = service.list_inspections(plate, include_cancelled=False, db_path=db_path)
    assert len(active) == n
    got = (snap["areas"]["pass_area_mm2"], snap["areas"]["repaint_area_mm2"],
           snap["areas"]["uninspected_area_mm2"])
    expected = _oracle(length, width, active)
    assert got == expected
    assert sum(got) == length * width


def test_cross_plate_writes_do_not_corrupt_each_other(db_path):
    a, b = "P-A", "P-B"
    service.register_plate(a, 100, 100, db_path=db_path)
    service.register_plate(b, 100, 100, db_path=db_path)
    orders_a = _random_orders(1, 10, 100, 100)
    orders_b = _random_orders(2, 10, 100, 100)

    def work(plate, orders):
        for o in orders:
            service.add_inspection(plate, o, db_path=db_path)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(work, a, orders_a)
        f2 = pool.submit(work, b, orders_b)
        f1.result(timeout=30)
        f2.result(timeout=30)

    for plate, orders in ((a, orders_a), (b, orders_b)):
        snap = service.get_plate(plate, db_path=db_path)
        active = service.list_inspections(plate, db_path=db_path)
        got = (snap["areas"]["pass_area_mm2"], snap["areas"]["repaint_area_mm2"],
               snap["areas"]["uninspected_area_mm2"])
        assert got == _oracle(100, 100, active)
        assert got == _oracle(100, 100, orders)


@pytest.fixture(scope="module")
def live_base(tmp_path_factory):
    """后台线程启动真实 uvicorn，返回 base URL；整个模块共享一个端口。"""
    db_file = tmp_path_factory.mktemp("live") / "live.db"
    old_env = os.environ.get("DB_PATH")
    os.environ["DB_PATH"] = str(db_file)

    import uvicorn

    from app.main import app

    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="uvicorn-live", daemon=True)
    thread.start()
    try:
        deadline = time.time() + 30
        while not server.started and time.time() < deadline:
            time.sleep(0.02)
        assert server.started, "uvicorn 未能启动"
        port = server.servers[0].sockets[0].getsockname()[1]
        base = f"http://127.0.0.1:{port}"

        # 等 /health 真正可服务
        with httpx.Client(base_url=base, timeout=10) as probe:
            for _ in range(100):
                try:
                    if probe.get("/health").status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.05)
        yield base
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        if old_env is None:
            os.environ.pop("DB_PATH", None)
        else:
            os.environ["DB_PATH"] = old_env


def test_http_interleaved_same_plate(live_base):
    plate = "P-HTTP-CONC"
    length, width, n = 80, 60, 20
    with httpx.Client(base_url=live_base, timeout=30) as client:
        r = client.post("/plates", json={"plate_no": plate,
                                         "length_mm": length, "width_mm": width})
        assert r.status_code == 201, r.text
        orders = _random_orders(2024, n, length, width)
        errors: list[str] = []

        def submit(order):
            try:
                with httpx.Client(base_url=live_base, timeout=30) as c:
                    resp = c.post(f"/plates/{plate}/inspections", json=order)
                if resp.status_code != 201:
                    errors.append(f"seq={order['seq']} {resp.status_code} {resp.text}")
            except Exception as exc:  # noqa: BLE001
                errors.append(repr(exc))

        with ThreadPoolExecutor(max_workers=10) as pool:
            list(pool.map(submit, orders))
        assert not errors, errors[:3]

        areas = client.get(f"/plates/{plate}/areas").json()
        insp = client.get(f"/plates/{plate}/inspections").json()
        assert len(insp) == n
        got = (areas["pass_area_mm2"], areas["repaint_area_mm2"],
               areas["uninspected_area_mm2"])
        assert got == _oracle(length, width, insp)
        assert sum(got) == length * width


def test_http_cross_plate_recalc_while_posting(live_base):
    plate_a = "P-HTTP-RECALC"
    plate_b = "P-HTTP-B"
    with httpx.Client(base_url=live_base, timeout=30) as client:
        for plate in (plate_a, plate_b):
            r = client.post("/plates", json={"plate_no": plate, "length_mm": 100,
                                             "width_mm": 100})
            assert r.status_code == 201, r.text
        r = client.post(f"/plates/{plate_a}/inspections", json={
            "seq": 1, "x1": 0, "y1": 0, "x2": 100, "y2": 100, "verdict": "pass"})
        assert r.status_code == 201

        stop = threading.Event()
        recalc_failures: list[str] = []

        def recalc_loop():
            with httpx.Client(base_url=live_base, timeout=30) as c:
                while not stop.is_set():
                    try:
                        resp = c.post(f"/plates/{plate_a}/recalculate")
                        if resp.status_code != 200:
                            recalc_failures.append(str(resp.status_code))
                    except Exception as exc:  # noqa: BLE001
                        recalc_failures.append(repr(exc))

        t = threading.Thread(target=recalc_loop, daemon=True)
        t.start()
        try:
            orders_b = _random_orders(99, 10, 100, 100)
            posted = []
            for order in orders_b:
                r = client.post(f"/plates/{plate_b}/inspections", json=order)
                assert r.status_code == 201, r.text
                posted.append(order)
                areas = client.get(f"/plates/{plate_b}/areas").json()
                got = (areas["pass_area_mm2"], areas["repaint_area_mm2"],
                       areas["uninspected_area_mm2"])
                assert got == _oracle(100, 100, posted)
        finally:
            stop.set()
            t.join(timeout=10)

        assert not recalc_failures
        areas_a = client.get(f"/plates/{plate_a}/areas").json()
        assert (areas_a["pass_area_mm2"], areas_a["repaint_area_mm2"]) == (10_000, 0)
