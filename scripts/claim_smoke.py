#!/usr/bin/env python3
"""领区功能真实 HTTP 冒烟与并发抢领自测（对着正在运行的 uvicorn 执行）。

用法：
    python -I scripts/claim_smoke.py --base-url http://127.0.0.1:8011

覆盖：
  1. 基础领区返回工单号/本版页图地址/页内框，页图真实可开且像素相符；
  2. 重叠框被精确切除，返回框互不重叠、面积恰好等于可领部分；
  3. 框内无处可领 -> 409 nothing_claimable 且工单不入库；
  4. 所据版次过时 -> 409 stale_revision；
  5. 转正 90° 重拆后，旧单仍可完工/退回（含重拆后退单），退回后区域可再领；
  6. 16 线程同框抢领：恰有一单赢整框，其余 409；
  7. 24 任务混合重叠抢领：所有已发工单原图区域两两无同一像素。

退出码 0 表示全部断言通过。
"""
from __future__ import annotations

import argparse
import io
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

# 脚本位于 <repo>/scripts/，把仓库根加入 sys.path 以复用 app 的纯几何/集合函数
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx
from PIL import Image

from app import allocation, geometry  # 仅用纯函数做独立复核（脚本从仓库根运行）


class Report:
    def __init__(self, base_url: str):
        self.c = httpx.Client(base_url=base_url, timeout=30.0)
        self.passed = 0
        self.failures: list[str] = []

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        if ok:
            self.passed += 1
            print(f"  PASS  {name}")
        else:
            self.failures.append(f"{name} :: {detail}")
            print(f"  FAIL  {name} :: {detail}")

    def expect_status(self, name: str, resp: httpx.Response, code: int) -> dict:
        ok = resp.status_code == code
        self.check(f"{name} (HTTP {resp.status_code}, 期望 {code})", ok, resp.text[:300])
        if not ok and resp.headers.get("content-type", "").startswith("application/json"):
            try:
                return resp.json()
            except Exception:
                return {}
        return resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}

    def get_png(self, url: str) -> Image.Image:
        r = self.c.get(url)
        assert r.status_code == 200, r.text
        assert r.headers["content-type"] == "image/png"
        return Image.open(io.BytesIO(r.content)).convert("RGB")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:8000")
    args = ap.parse_args()
    rep = Report(args.base_url)
    c = rep.c

    print(f"== 领区 HTTP 冒烟 @ {args.base_url} ==")

    # 0. 概览与初始版次
    root = rep.expect_status("GET /", c.get("/"), 200)
    rep.check("源图 1000x1400", root.get("source_image", {}).get("width") == 1000
              and root["source_image"]["height"] == 1400, str(root.get("source_image")))
    revs = rep.expect_status("GET /api/revisions", c.get("/api/revisions"), 200)
    r1 = revs[0]
    rep.check("首启播种 r1（rotation=0, 2 页）",
              r1["id"] == 1 and r1["rotation"] == 0 and r1["page_count"] == 2, str(r1))

    # 1. 基础领区（r1 第 0 页）：WO-1 = A=[100,200,400,800)
    r = c.post("/api/claims", json={
        "revision_id": 1, "page_no": 0, "box": [100, 200, 400, 800],
        "assignee": "smoke-甲", "note": "冒烟首单",
    })
    wo1 = rep.expect_status("POST /api/claims 基础领区 -> 201", r, 201)
    rep.check("工单号 WO-000001", wo1.get("order_id") == "WO-000001", str(wo1)[:300])
    rep.check("状态 active", wo1.get("status") == "active")
    rep.check("本版页图地址指向 r1 p0",
              wo1.get("page_image_url", "").endswith("/api/revisions/1/pages/0/image"),
              wo1.get("page_image_url"))
    rep.check("单框原样核发", wo1.get("page_boxes") == [[100, 200, 400, 800]], str(wo1.get("page_boxes")))
    rep.check("原图区域同框（r1 无旋转）", wo1.get("orig_regions") == [[100, 200, 400, 800]])
    img = rep.get_png(wo1["page_image_url"])
    rep.check("页图尺寸 500x1400", img.size == (500, 1400), str(img.size))
    src = rep.get_png("/api/source/image")
    rep.check("页图框内像素与源图逐字节一致",
              img.crop((100, 200, 400, 800)).tobytes() == src.crop((100, 200, 400, 800)).tobytes())

    # 2. 第二单（r1 第 1 页），稍后用于“重拆后退单”
    r = c.post("/api/claims", json={"revision_id": 1, "page_no": 1,
                                    "box": [100, 200, 400, 1000], "assignee": "smoke-乙"})
    wo2 = rep.expect_status("第二单（r1 p1）-> 201", r, 201)
    rep.check("第二单工单号 WO-000002", wo2.get("order_id") == "WO-000002", str(wo2)[:200])
    rep.check("p1 页内框映射原图 [600,200,900,1000]",
              wo2.get("orig_regions") == [[600, 200, 900, 1000]], str(wo2.get("orig_regions")))

    # 3. 重叠领区：R=[300,300,500,900) 与 WO-1 A=[100,200,400,800) 交 [300,300,400,800)
    r = c.post("/api/claims", json={"revision_id": 1, "page_no": 0, "box": [300, 300, 500, 900]})
    wo3 = rep.expect_status("重叠框领区 -> 201（切割）", r, 201)
    expected_carve = [[400, 300, 500, 900], [300, 800, 400, 900]]
    rep.check("切割后页内框数值精确", wo3.get("page_boxes") == expected_carve,
              f"got {wo3.get('page_boxes')}")
    rep.check("返回框互不重叠", allocation.rects_disjoint(wo3.get("page_boxes", [])))
    exp_area = geometry.pixel_area([300, 300, 500, 900]) - \
        allocation.intersection_area([300, 300, 500, 900], wo1["orig_regions"][0])
    rep.check("核发面积恰好=可领部分 70000",
              wo3.get("claimed_area") == exp_area == 70000,
              f"{wo3.get('claimed_area')} vs {exp_area}")

    # 4. 探针框完全落在 WO-1 内（且不碰 WO-3 两片）-> 409，工单不入库
    r = c.post("/api/claims", json={"revision_id": 1, "page_no": 0, "box": [150, 350, 350, 750]})
    body = rep.expect_status("框内无处可领 -> 409", r, 409)
    rep.check("错误码 nothing_claimable", body.get("detail", {}).get("code") == "nothing_claimable", str(body)[:200])
    orders = c.get("/api/work-orders").json()["orders"]
    rep.check("退回未入库：仍为 3 张工单", len(orders) == 3, f"count={len(orders)}")

    # 5. 馆员转正 90° + 重拆 r2（现行版次切换）
    r = c.post("/api/librarian/revisions", json={
        "base_revision_id": 1, "rotation": 90, "cuts": [466, 932], "note": "冒烟：转正 90 重拆"})
    r2 = rep.expect_status("创建 r2（90°, [466,932]）-> 201", r, 201)
    rep.check("r2 旋转后 1400x1000、3 页",
              r2.get("rotated_width") == 1400 and r2.get("rotated_height") == 1000
              and r2.get("page_count") == 3, str(r2)[:200])

    # 6. 旧版次领区被拒（所据版次过时）
    r = c.post("/api/claims", json={"revision_id": 1, "page_no": 0, "box": [10, 10, 100, 100]})
    body = rep.expect_status("按旧版次 r1 领区 -> 409 stale_revision", r, 409)
    rep.check("错误码 stale_revision 且告知现行 r2",
              body.get("detail", {}).get("code") == "stale_revision"
              and body.get("current_revision_id") == 2, str(body)[:200])

    # 7. 并发抢领 A：16 线程同框（r2 第 0 页内一块与所有旧占用投影都不相交的区域），
    #    恰一赢家拿整框。旧单 WO-2 旋入 r2 p0 的投影在 x[399,466)×y[600,900)，
    #    WO-1/WO-3 的投影均在 x>=499 的页 1/2，故选 [50,100,300,500)。
    race_box = [50, 100, 300, 500]
    n = 16
    barrier = threading.Barrier(n)

    def race_same(_i: int) -> httpx.Response:
        barrier.wait()
        return c.post("/api/claims", json={"revision_id": 2, "page_no": 0, "box": race_box,
                                           "assignee": f"race-{_i}"})

    with ThreadPoolExecutor(max_workers=n) as pool:
        race_responses = list(pool.map(race_same, range(n)))
    wins = [r for r in race_responses if r.status_code == 201]
    conflicts = [r for r in race_responses if r.status_code == 409]
    rep.check("同框并发：恰 1 单成功", len(wins) == 1,
             f"statuses={[r.status_code for r in race_responses]}")
    if len(wins) == 1:
        w = wins[0].json()
        rep.check("唯一赢家领到整框", w.get("page_boxes") == [race_box], str(w.get("page_boxes")))
        rep.check("其余 15 单均 nothing_claimable",
                  all(r.json().get("detail", {}).get("code") == "nothing_claimable" for r in conflicts))

    # 8. 并发抢领 B：24 任务、6 个彼此重叠的框（r2 第 1 页宽 466、高 1000）
    shapes = [
        [20, 80, 440, 300],
        [60, 150, 466, 420],
        [120, 250, 430, 650],
        [0, 400, 300, 850],
        [150, 550, 466, 950],
        [40, 700, 380, 990],
    ]
    m = 24
    barrier2 = threading.Barrier(m)

    def race_mixed(i: int) -> httpx.Response:
        barrier2.wait()
        return c.post("/api/claims", json={"revision_id": 2, "page_no": 1,
                                          "box": shapes[i % len(shapes)],
                                          "assignee": f"mixed-{i % 5}"})

    with ThreadPoolExecutor(max_workers=m) as pool:
        mixed_responses = list(pool.map(race_mixed, range(m)))
    rep.check("混合并发无 5xx/400",
              all(r.status_code in (201, 409) for r in mixed_responses),
              str([r.status_code for r in mixed_responses]))

    # 全局像素互斥核验：拉取全部工单，active+completed 的原图区域两两不相交
    all_orders = c.get("/api/work-orders").json()["orders"]
    live_regions = [reg for o in all_orders if o["status"] in ("active", "completed")
                    for reg in o["orig_regions"]]
    overlap_pairs = []
    for i in range(len(live_regions)):
        for j in range(i + 1, len(live_regions)):
            area = allocation.intersection_area(live_regions[i], live_regions[j])
            if area > 0:
                overlap_pairs.append((live_regions[i], live_regions[j], area))
    rep.check(f"全部在派工单原图区域两两无同一像素（{len(live_regions)} 片）",
              not overlap_pairs, f"重叠对={overlap_pairs[:3]}")

    # 9. 重拆后退单：旧单 WO-000002（r1 上领取）在 r2 生效后退回
    r = c.post(f"/api/work-orders/{wo2['order_id']}/return",
               json={"note": "冒烟：重拆后核对发现框选偏差，退回"})
    body = rep.expect_status("重拆后退回旧单 WO-000002 -> 200", r, 200)
    rep.check("工单状态 returned", body.get("status") == "returned")
    rep.check("退回时间戳已写", bool(body.get("returned_at")))
    rep.check("重复退回 -> 409", c.post(f"/api/work-orders/{wo2['order_id']}/return").status_code == 409)
    rep.check("退回后完工 -> 409", c.post(f"/api/work-orders/{wo2['order_id']}/complete").status_code == 409)

    # 10. 旧单 WO-000001 完工；重复完工 409；完工后区域仍占
    r = c.post(f"/api/work-orders/{wo1['order_id']}/complete", json={"note": "冒烟核完"})
    body = rep.expect_status("旧单 WO-000001 完工 -> 200", r, 200)
    rep.check("工单状态 completed", body.get("status") == "completed")
    rep.check("重复完工 -> 409", c.post(f"/api/work-orders/{wo1['order_id']}/complete").status_code == 409)

    # 11. WO-2 退回的区域在现行 r2 第 1 页的投影片 [0,600,466,900) 可整框再领
    r = c.post("/api/claims", json={"revision_id": 2, "page_no": 1, "box": [0, 600, 466, 900],
                                   "assignee": "smoke-丙-重领"})
    wo_re = rep.expect_status("退回区域在新页按原图避让后再领 -> 201", r, 201)
    rep.check("再领整框核发", wo_re.get("page_boxes") == [[0, 600, 466, 900]],
              str(wo_re.get("page_boxes")))
    rep.check("再领工单为 active", wo_re.get("status") == "active")

    # 12. 占用投影接口与 /docs、openapi
    occ = rep.expect_status("GET r2 p1 occupancy", c.get("/api/revisions/2/pages/1/occupancy"), 200)
    rep.check("occupancy 返回互不重叠框", allocation.rects_disjoint(occ.get("occupied_boxes", [])))
    rep.check("/docs 200", c.get("/docs").status_code == 200)
    spec = c.get("/openapi.json")
    rep.check("/openapi.json 200 且含 /api/claims",
              spec.status_code == 200 and "/api/claims" in spec.json()["paths"])

    # 汇总
    print(f"\n== 冒烟结果：{rep.passed} 项通过，{len(rep.failures)} 项失败 ==")
    if rep.failures:
        for f in rep.failures:
            print("  -", f)
        return 1
    print("SMOKE RESULT: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
