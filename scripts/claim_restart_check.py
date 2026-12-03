#!/usr/bin/env python3
"""重启持久性自测：phase=seed 造工单，phase=verify 在服务重启后核验并结单/再领。

用法（由 scripts/run_live_checks.sh 编排，也可手动）：
    python -I scripts/claim_restart_check.py --base-url http://127.0.0.1:8012 --phase seed
    # 重启 uvicorn（同一 DATA_DIR/DB_PATH）
    python -I scripts/claim_restart_check.py --base-url http://127.0.0.1:8012 --phase verify
"""
from __future__ import annotations

import argparse
import sys

import httpx


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:8000")
    ap.add_argument("--phase", choices=["seed", "verify"], required=True)
    args = ap.parse_args()

    c = httpx.Client(base_url=args.base_url, timeout=30.0)
    failures: list[str] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f" :: {detail}" if detail and not ok else ""))
        if not ok:
            failures.append(name)

    if args.phase == "seed":
        # 一张保持 active 的工单 + 一张已完工的工单，重启后都应原样存在
        r1 = c.post("/api/claims", json={"revision_id": 1, "page_no": 0,
                                         "box": [100, 100, 300, 300], "assignee": "restart-a"})
        check("seed 领 active 单 201", r1.status_code == 201, r1.text[:300])
        active = r1.json().get("order_id")
        r2 = c.post("/api/claims", json={"revision_id": 1, "page_no": 0,
                                         "box": [400, 400, 480, 900], "assignee": "restart-b"})
        check("seed 领将完工单 201", r2.status_code == 201, r2.text[:300])
        done = r2.json().get("order_id")
        rc = c.post(f"/api/work-orders/{done}/complete", json={"note": "重启前完工"})
        check("seed 完工第二单 200", rc.status_code == 200, rc.text[:300])
        print(f"RESTART_SEED active={active} completed={done}")
        return 1 if failures else 0

    # verify：服务已用同一 SQLite 文件重启
    root = c.get("/")
    check("重启后 GET / 200", root.status_code == 200, root.text[:200])
    counts = root.json().get("work_orders", {})
    print(f"RESTART_VERIFY counts={counts}")
    check("重启后工单计数仍在（total>=2）", counts.get("total", 0) >= 2, str(counts))
    check("重启后仍有 completed 工单", counts.get("completed", 0) >= 1, str(counts))
    check("重启后仍有 active 工单", counts.get("active", 0) >= 1, str(counts))

    orders = c.get("/api/work-orders").json()["orders"]
    active_orders = [o for o in orders if o["status"] == "active"]
    check("工单列表可查且含核发框/原图区域",
          all(o.get("page_boxes") and o.get("orig_regions") for o in orders),
          str(orders)[:300])

    # 重启后对遗留 active 工单逐张完工：结单能力恢复
    for o in active_orders:
        r = c.post(f"/api/work-orders/{o['order_id']}/complete", json={"note": "重启后完工"})
        check(f"重启后完工 {o['order_id']} -> 200", r.status_code == 200, r.text[:200])
        r2 = c.post(f"/api/work-orders/{o['order_id']}/complete")
        check(f"重复完工 {o['order_id']} -> 409", r2.status_code == 409, str(r2.status_code))

    # 重启后仍能领新区
    r = c.post("/api/claims", json={"revision_id": 1, "page_no": 1,
                                   "box": [10, 10, 120, 120], "assignee": "restart-after"})
    check("重启后新领区 -> 201", r.status_code == 201, r.text[:300])
    if r.status_code == 201:
        new_id = r.json()["order_id"]
        rr = c.post(f"/api/work-orders/{new_id}/return", json={"note": "重启后退回"})
        check("重启后退回新单 -> 200", rr.status_code == 200, rr.text[:200])

    print("RESTART RESULT:", "PASS" if not failures else f"FAIL {failures}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
