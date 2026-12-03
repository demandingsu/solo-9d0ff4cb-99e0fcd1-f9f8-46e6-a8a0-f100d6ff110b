"""领区 API 端到端测试（FastAPI TestClient + 真实 PNG + 多线程抢领）。

覆盖题目要求：
* 领区成功返回工单号 / 本版页图地址 / 互不重叠且恰好覆盖可领部分的页内框；
* 框内被占部分被精确切除，返回框与已领区域像素不重叠；
* 所据版次过时、框内无处可领 -> 409 退回且工单不入库、不占号；
* 每单只能完工或退回一次；完工后不再分派，退回后可再领；
* 转正/重拆后旧单仍可结单，新页按原图坐标避开已领/已核完区域；
* 多线程并发抢领同一像素集合，任何两张工单都不分到同一像素；
* 数据库重开（模拟重启）后工单仍在、状态仍可迁移。
"""
import io
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from PIL import Image

from app import allocation, geometry
from app.database import Database, WorkOrderStateError


def _png(client, url: str) -> Image.Image:
    resp = client.get(url)
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"] == "image/png"
    return Image.open(io.BytesIO(resp.content)).convert("RGB")


def _claim(client, payload: dict):
    return client.post("/api/claims", json=payload)


def _all_orders(client) -> list[dict]:
    return client.get("/api/work-orders").json()["orders"]


def _dispatched_orig_regions(client) -> list[list[int]]:
    """当前仍占用像素的工单（active+completed）的原图区域。"""
    return [
        region
        for o in _all_orders(client)
        if o["status"] in ("active", "completed")
        for region in o["orig_regions"]
    ]


def _assert_regions_pairwise_disjoint(regions) -> None:
    for i in range(len(regions)):
        for j in range(i + 1, len(regions)):
            assert allocation.intersection_area(regions[i], regions[j]) == 0, (
                f"区域重叠：{regions[i]} ∩ {regions[j]}"
            )


# ---------------------------------------------------------------- 基础领区

def test_claim_basic_returns_order_page_url_and_full_box(client):
    rev = client.get("/api/revisions").json()[0]
    assert rev["id"] == 1 and rev["rotation"] == 0 and rev["page_count"] == 2

    resp = _claim(client, {
        "revision_id": 1, "page_no": 0, "box": [120, 300, 460, 900],
        "assignee": "proofreader-zhang", "note": "第一栏",
    })
    assert resp.status_code == 201, resp.text
    order = resp.json()

    assert order["order_id"] == "WO-000001"
    assert order["work_order_id"] == "WO-000001"
    assert order["status"] == "active"
    assert order["assignee"] == "proofreader-zhang"
    assert order["revision_id"] == 1 and order["page_no"] == 0
    assert order["page_image_url"] == "http://testserver/api/revisions/1/pages/0/image"
    # 无任何占用：核发框就是提交框本身，单框
    assert order["page_boxes"] == [[120, 300, 460, 900]]
    assert order["boxes"] == order["page_boxes"]
    assert order["orig_regions"] == [[120, 300, 460, 900]]  # r1 rotation=0
    assert order["claimed_area"] == geometry.pixel_area([120, 300, 460, 900])
    assert order["complete_url"].endswith("/api/work-orders/WO-000001/complete")
    assert order["return_url"].endswith("/api/work-orders/WO-000001/return")

    # 本版页图真实可开，尺寸为页 0 的 500×1400，且核发框裁出的像素与原图一致
    img = _png(client, order["page_image_url"])
    assert img.size == (500, 1400)
    src = _png(client, "/api/source/image")
    assert img.crop((120, 300, 460, 900)).tobytes() == \
        src.crop((120, 300, 460, 900)).tobytes()

    # 工单详情与列表一致且持久可查
    detail = client.get("/api/work-orders/WO-000001")
    assert detail.status_code == 200
    assert detail.json()["order_id"] == "WO-000001"
    assert client.get("/api/work-orders").json()["count"] == 1
    assert client.get("/api/work-orders?status=active").json()["count"] == 1
    assert client.get("/api/work-orders?status=completed").json()["count"] == 0

    # 根概览带工单计数
    root = client.get("/").json()
    assert root["work_orders"]["total"] == 1
    assert root["work_orders"]["active"] == 1


def test_singular_claim_path_alias_and_openapi(client):
    # 单数路径 /api/claim 与 /api/claims 行为一致
    resp = client.post("/api/claim", json={
        "revision_id": 1, "page_no": 0, "box": [10, 10, 80, 80],
    })
    assert resp.status_code == 201, resp.text
    assert resp.json()["order_id"] == "WO-000001"
    spec = client.get("/openapi.json").json()
    assert "/api/claims" in spec["paths"]
    assert "/api/claim" in spec["paths"]
    assert "/api/work-orders/{order_id}/complete" in spec["paths"]
    assert "/api/work-orders/{order_id}/return" in spec["paths"]


def test_claim_accepts_multiple_overlapping_boxes_as_union(client):
    resp = _claim(client, {
        "revision_id": 1, "page_no": 0,
        "boxes": [[0, 0, 100, 100], [50, 50, 150, 150]],
    })
    assert resp.status_code == 201, resp.text
    order = resp.json()
    # 两个重叠框并集被归一为互不重叠条带；总面积 = 并集面积 17500
    assert allocation.rects_disjoint(order["page_boxes"])
    assert sum(geometry.pixel_area(b) for b in order["page_boxes"]) == 17500
    assert order["claimed_area"] == 17500


def test_claim_accepts_flat_box_inside_boxes_key(client):
    # 容错：boxes 直接放一个扁平四元框 [x0,y0,x1,y1] 也能领
    resp = _claim(client, {"revision_id": 1, "page_no": 0, "boxes": [10, 20, 110, 120]})
    assert resp.status_code == 201, resp.text
    order = resp.json()
    assert order["page_boxes"] == [[10, 20, 110, 120]]
    assert order["request_boxes"] == [[10, 20, 110, 120]]


def test_claim_carves_existing_region_into_disjoint_exact_pieces(client):
    # 第一单：页 0 框 A = [100,200,400,800)
    a = _claim(client, {"revision_id": 1, "page_no": 0, "box": [100, 200, 400, 800]})
    assert a.status_code == 201, a.text
    wo1 = a.json()

    # 第二单请求 R = [300,300,500,900)，与 A 交 [300,300,400,800)
    resp = _claim(client, {"revision_id": 1, "page_no": 0, "box": [300, 300, 500, 900]})
    assert resp.status_code == 201, resp.text
    wo2 = resp.json()

    # 差集分解（右片 + 下片），数值为半开口径精确结果
    assert wo2["page_boxes"] == [
        [400, 300, 500, 900],  # 右：(400..500] × 全 y
        [300, 800, 400, 900],  # 下：交集 x 范围内 (800..900]
    ]
    assert allocation.rects_disjoint(wo2["page_boxes"])
    # 恰好覆盖可领部分：面积 = 请求面积 - 与 WO-1 的交集面积
    expected_area = geometry.pixel_area([300, 300, 500, 900]) \
        - allocation.intersection_area([300, 300, 500, 900], wo1["orig_regions"][0])
    assert wo2["claimed_area"] == expected_area == 70000
    # 两张工单的原图区域像素级互不重叠（边界相接不算重叠）
    _assert_regions_pairwise_disjoint(_dispatched_orig_regions(client))


def test_claim_fully_blocked_returns_409_and_does_not_create_order(client):
    _claim(client, {"revision_id": 1, "page_no": 0, "box": [100, 100, 300, 300]})

    # 完全落在已领区域内 -> 409 nothing_claimable
    resp = _claim(client, {"revision_id": 1, "page_no": 0, "box": [120, 120, 280, 280]})
    assert resp.status_code == 409
    body = resp.json()
    assert body["detail"]["code"] == "nothing_claimable"
    assert body["error"]["code"] == "nothing_claimable"
    assert body["occupied_by"][0]["order_id"] == "WO-000001"

    # 工单仍只有 1 张：退回的领区不入库、不占号
    assert len(_all_orders(client)) == 1

    # 再领一块空闲区域，工单号应仍是 WO-000002（被拒请求没有消耗 seq）
    ok = _claim(client, {"revision_id": 1, "page_no": 1, "box": [10, 10, 100, 100]})
    assert ok.status_code == 201, ok.text
    assert ok.json()["order_id"] == "WO-000002"


def test_stale_revision_claim_rejected_409_and_not_stored(client):
    r1 = client.get("/api/revisions").json()[0]
    r2 = client.post("/api/librarian/revisions", json={
        "base_revision_id": r1["id"], "rotation": 0, "cuts": [250, 750],
    }).json()
    assert r2["id"] == 2

    # 仍按旧版次 r1 领区 -> 409 stale_revision
    resp = _claim(client, {"revision_id": r1["id"], "page_no": 0, "box": [10, 10, 100, 100]})
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "stale_revision"
    assert resp.json()["current_revision_id"] == r2["id"]

    # 工单不入库
    assert _all_orders(client) == []

    # 按现行 r2 提交（r2 页 0 宽 250）成功
    ok = _claim(client, {"revision_id": r2["id"], "page_no": 0, "box": [10, 10, 200, 100]})
    assert ok.status_code == 201, ok.text


def test_claim_request_validation(client):
    # 版次不存在 -> 404
    assert _claim(client, {"revision_id": 999, "page_no": 0, "box": [1, 1, 2, 2]}).status_code == 404
    # 页号越界 -> 400（r1 两页）
    r = _claim(client, {"revision_id": 1, "page_no": 9, "box": [1, 1, 2, 2]})
    assert r.status_code == 400
    # 框越界/退化 -> 400（页 0 宽 500、高 1400）
    assert _claim(client, {"revision_id": 1, "page_no": 0, "box": [10, 10, 501, 20]}).status_code == 400
    assert _claim(client, {"revision_id": 1, "page_no": 0, "box": [10, 10, 10, 20]}).status_code == 400
    assert _claim(client, {"revision_id": 1, "page_no": 0, "box": [-1, 10, 20, 20]}).status_code == 400
    # 既无 box 也无 boxes -> 422
    assert _claim(client, {"revision_id": 1, "page_no": 0}).status_code == 422


# ---------------------------------------------------------------- 工单状态机

def test_complete_and_return_each_once(client):
    wo1 = _claim(client, {"revision_id": 1, "page_no": 0, "box": [10, 10, 100, 100]}).json()
    wo2 = _claim(client, {"revision_id": 1, "page_no": 1, "box": [10, 10, 100, 100]}).json()

    # 完工 WO-1
    r = client.post(f"/api/work-orders/{wo1['order_id']}/complete", json={"note": "核完"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "completed"
    assert r.json()["completed_at"] is not None
    assert r.json()["close_note"] == "核完"
    # 重复完工 -> 409
    again = client.post(f"/api/work-orders/{wo1['order_id']}/complete")
    assert again.status_code == 409
    assert again.json()["detail"]["code"] == "order_already_closed"
    # 完工后不能再退回
    assert client.post(f"/api/work-orders/{wo1['order_id']}/return").status_code == 409

    # 退回 WO-2（无请求体也允许）
    r = client.post(f"/api/work-orders/{wo2['order_id']}/return")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "returned"
    assert r.json()["returned_at"] is not None
    # 重复退回 / 退回后完工 -> 409
    assert client.post(f"/api/work-orders/{wo2['order_id']}/return").status_code == 409
    assert client.post(f"/api/work-orders/{wo2['order_id']}/complete").status_code == 409

    # 不存在的工单 -> 404
    assert client.post("/api/work-orders/WO-999999/complete").status_code == 404
    assert client.get("/api/work-orders/WO-999999").status_code == 404

    # 列表过滤
    assert client.get("/api/work-orders?status=completed").json()["count"] == 1
    assert client.get("/api/work-orders?status=returned").json()["count"] == 1
    assert client.get("/api/work-orders?status=active").json()["count"] == 0
    assert client.get("/api/work-orders?status=bogus").status_code == 400


def test_completed_region_stays_blocked_returned_region_reclaimable(client):
    # A 领取后完工：区域永久不再分派
    a = _claim(client, {"revision_id": 1, "page_no": 0, "box": [100, 100, 300, 300]}).json()
    assert client.post(f"/api/work-orders/{a['order_id']}/complete").status_code == 200

    # B 申请与 A 重叠的框，只能领到 A 之外的部分
    b = _claim(client, {"revision_id": 1, "page_no": 0, "box": [150, 150, 350, 350]})
    assert b.status_code == 201, b.text
    wo_b = b.json()
    for region in wo_b["orig_regions"]:
        assert allocation.intersection_area(region, a["orig_regions"][0]) == 0
    # 整框压在已核完区域上 -> 无处可领
    blocked = _claim(client, {"revision_id": 1, "page_no": 0, "box": [120, 120, 280, 280]})
    assert blocked.status_code == 409
    assert blocked.json()["detail"]["code"] == "nothing_claimable"

    # D 领取另一块后退回：像素释放，同框可被再次领取且整框核发
    d = _claim(client, {"revision_id": 1, "page_no": 1, "box": [200, 200, 400, 500]})
    assert d.status_code == 201
    wo_d = d.json()
    assert client.post(f"/api/work-orders/{wo_d['order_id']}/return").status_code == 200
    reclaimed = _claim(client, {"revision_id": 1, "page_no": 1, "box": [200, 200, 400, 500]})
    assert reclaimed.status_code == 201, reclaimed.text
    wo_e = reclaimed.json()
    assert wo_e["order_id"] == "WO-000004"  # WO-1 A, WO-2 B, WO-3 D
    assert wo_e["page_boxes"] == [[200, 200, 400, 500]]
    # r1 第 1 页区域起点 x=500：页内 [200,400) -> 原图 [700,900)
    assert wo_e["orig_regions"] == [[700, 200, 900, 500]]


# ---------------------------------------------------------------- 转正/重拆后

def test_old_orders_close_after_rotation_resplit_and_new_claims_avoid(client):
    r1 = client.get("/api/revisions").json()[0]

    # 两张旧版次 r1 上的工单（不同区域、不同页）
    wo_c = _claim(client, {"revision_id": 1, "page_no": 0, "box": [120, 300, 360, 720],
                          "assignee": "校对甲"}).json()   # WO-000001，原图框同
    wo_r = _claim(client, {"revision_id": 1, "page_no": 1, "box": [100, 200, 400, 1000],
                          "assignee": "校对乙"}).json()  # WO-000002，原图 [600,200,900,1000]

    # 馆员转正 90° 并重拆：旋转后 1400×1000，切线 [466,932] 三页
    r2 = client.post("/api/librarian/revisions", json={
        "base_revision_id": r1["id"], "rotation": 90, "cuts": [466, 932],
        "note": "转正 90° 后重拆",
    }).json()
    assert (r2["rotated_width"], r2["rotated_height"]) == (1400, 1000)

    # 旧单不依赖新版次即可结单：一张完工、一张退回（题目要求的“重拆后退单”）
    assert client.post(f"/api/work-orders/{wo_c['order_id']}/complete").status_code == 200
    ret = client.post(f"/api/work-orders/{wo_r['order_id']}/return", json={"note": "框选有误，退回重领"})
    assert ret.status_code == 200, ret.text
    assert ret.json()["status"] == "returned"
    assert client.post(f"/api/work-orders/{wo_c['order_id']}/complete").status_code == 409
    assert client.post(f"/api/work-orders/{wo_r['order_id']}/return").status_code == 409

    # 旧单保存的本版（r1）页图地址仍永久可开，且与工单框相符
    old_img = _png(client, wo_c["page_image_url"])
    assert old_img.size == (500, 1400)
    src = _png(client, "/api/source/image")
    assert old_img.crop(tuple(wo_c["page_boxes"][0])).tobytes() == \
        src.crop((120, 300, 360, 720)).tobytes()

    # 占用投影：r2 第 1 页只应有 WO-C（已完工）切进来的一片；WO-R 已退回不占位
    occ_p1 = client.get(f"/api/revisions/2/pages/1/occupancy").json()
    assert occ_p1["occupied_boxes"] == [[213, 120, 466, 360]]
    assert {o["order_id"] for o in occ_p1["occupied_by"]} == {"WO-000001"}
    occ_p2 = client.get(f"/api/revisions/2/pages/2/occupancy").json()
    assert occ_p2["occupied_boxes"] == [[0, 120, 167, 360]]
    occ_p0 = client.get(f"/api/revisions/2/pages/0/occupancy").json()
    assert occ_p0["occupied_boxes"] == []

    # 新页领区：在 r2 第 1 页申请与 WO-C 投影重叠的框
    # 请求（页内）[200,100,466,400) -> 整图 [666,100,932,400)
    claim3 = _claim(client, {"revision_id": 2, "page_no": 1, "box": [200, 100, 466, 400],
                             "assignee": "校对丙"})
    assert claim3.status_code == 201, claim3.text
    wo3 = claim3.json()
    assert wo3["order_id"] == "WO-000003"
    assert wo3["page_image_url"] == "http://testserver/api/revisions/2/pages/1/image"
    # 精确切除 WO-C 映射块 [679,120,1099,360) 后的三片
    assert wo3["page_boxes"] == [
        [200, 100, 213, 400],
        [213, 100, 466, 120],
        [213, 360, 466, 400],
    ]
    assert allocation.rects_disjoint(wo3["page_boxes"])
    assert wo3["claimed_area"] == 19080

    # 像素核验：r2 旋转整图逆旋转回原图方向后，按每个核发的原图区域裁切，
    # 与直接从源图同区域裁切的像素逐字节相同（几何映射与成像口径一致）
    pages_meta = {p["page_no"]: p for p in client.get("/api/revisions/2/pages").json()["pages"]}
    xs = pages_meta[1]["region"][0]
    rot_whole = _png(client, "/api/revisions/2/rotated-image")
    whole_back = rot_whole.transpose(Image.Transpose.ROTATE_90)
    for page_box, orig_region in zip(wo3["page_boxes"], wo3["orig_regions"]):
        rotated_box = [xs + page_box[0], page_box[1], xs + page_box[2], page_box[3]]
        assert geometry.unrotate_box(rotated_box, 1000, 1400, 90) == orig_region
        assert whole_back.crop(tuple(orig_region)).tobytes() == \
            src.crop(tuple(orig_region)).tobytes()

    # 再领 WO-R 退回后释放的区域在 r2 第 1 页的投影片：应整框核发
    claim4 = _claim(client, {"revision_id": 2, "page_no": 1, "box": [0, 600, 466, 900]})
    assert claim4.status_code == 201, claim4.text
    wo4 = claim4.json()
    assert wo4["order_id"] == "WO-000004"
    assert wo4["page_boxes"] == [[0, 600, 466, 900]]

    # 所有仍占用（active+completed）工单的原图区域两两无正面积交集
    _assert_regions_pairwise_disjoint(_dispatched_orig_regions(client))

    # 再做一次纯 0° 重拆 r3（基于现行 r2），旧单 WO-000003 仍可完工结单
    r3 = client.post("/api/librarian/revisions", json={
        "base_revision_id": r2["id"], "rotation": 0, "cuts": [300, 700], "note": "转回正向再拆",
    })
    assert r3.status_code == 201, r3.text
    close3 = client.post("/api/work-orders/WO-000003/complete", json={"note": "校对丙核完"})
    assert close3.status_code == 200
    assert close3.json()["status"] == "completed"
    # 现行版次已是 r3，但旧单结单不受影响；r3 占用投影仍避开已完工的 WO-000001/3
    assert client.get("/").json()["latest_revision_id"] == r3.json()["id"]


# ---------------------------------------------------------------- 并发抢领

def test_concurrent_identical_boxes_exactly_one_wins_full(client):
    rev_id = 1
    box = [80, 200, 420, 1200]  # r1 第 0 页内
    n = 16
    barrier = threading.Barrier(n)

    def fire(_):
        barrier.wait()  # 尽量同时发出，制造真实抢领
        return _claim(client, {"revision_id": rev_id, "page_no": 0, "box": box})

    with ThreadPoolExecutor(max_workers=n) as pool:
        responses = list(pool.map(fire, range(n)))

    wins = [r for r in responses if r.status_code == 201]
    conflicts = [r for r in responses if r.status_code == 409]
    assert len(wins) == 1, [r.status_code for r in responses]
    assert len(conflicts) == n - 1
    winner = wins[0].json()
    # 唯一赢家领走整个框（锁内串行化，第一个生效者拿到全部可领像素）
    assert winner["page_boxes"] == [box]
    assert winner["orig_regions"] == [box]
    assert all(r.json()["detail"]["code"] == "nothing_claimable" for r in conflicts)
    assert len(_all_orders(client)) == 1


def test_concurrent_overlapping_claims_never_share_pixels(client):
    # 一组彼此重叠的框（都在 r1 第 0 页 500×1400 内），多线程重复抢领
    shapes = [
        [60, 100, 460, 500],
        [100, 200, 500, 700],
        [200, 300, 480, 900],
        [40, 600, 440, 1100],
        [150, 800, 470, 1300],
        [0, 400, 260, 1200],
    ]
    n_tasks = 24
    barrier = threading.Barrier(n_tasks)

    def fire(i):
        barrier.wait()
        box = shapes[i % len(shapes)]
        return _claim(client, {
            "revision_id": 1, "page_no": 0, "box": box,
            "assignee": f"proofreader-{i % 4}",
        })

    with ThreadPoolExecutor(max_workers=n_tasks) as pool:
        responses = list(pool.map(fire, range(n_tasks)))

    wins = [r.json() for r in responses if r.status_code == 201]
    rejected = [r for r in responses if r.status_code == 409]
    # 其余请求要么因被占而退回，不应出现 5xx/400
    assert all(r.status_code in (201, 409) for r in responses)
    assert len(wins) == len(_all_orders(client))

    # 核心承诺：所有已发工单（含 active）的原图区域两两无同一像素
    regions = [r for o in wins for r in o["orig_regions"]]
    _assert_regions_pairwise_disjoint(regions)

    # 每张工单的核发框都是其请求框并集的子集（差集只减不增）
    for order, resp in zip(wins, [r for r in responses if r.status_code == 201]):
        requested_union = allocation.union_rects(order["request_boxes"])
        for page_box in order["page_boxes"]:
            assert allocation.covered_area_against(page_box, requested_union) == \
                geometry.pixel_area(page_box)

    # 所有成功核发面积之和不超过所有请求框并集面积（按任务去重形状的并集上界）
    requested_union = allocation.union_rects(shapes)
    assert sum(o["claimed_area"] for o in wins) <= allocation.union_area(requested_union)

    # 被拒的都是“无处可领”，且失败请求没有产生工单
    assert all(r.json()["detail"]["code"] == "nothing_claimable" for r in rejected)


# ---------------------------------------------------------------- 重启持久化

def test_work_orders_survive_database_reopen(client):
    main = client.app_module
    db_path = main.DB_PATH
    assert db_path

    order = _claim(client, {"revision_id": 1, "page_no": 0, "box": [50, 50, 200, 200]}).json()
    assert client.post(f"/api/work-orders/{order['order_id']}/complete").status_code == 200

    # 用全新 Database 实例打开同一 SQLite 文件，等价于进程重启后读库
    reopened = Database(db_path)
    try:
        loaded = reopened.get_work_order_by_id(order["order_id"])
        assert loaded is not None
        assert loaded["status"] == "completed"
        assert loaded["page_boxes"] == [[50, 50, 200, 200]]
        assert loaded["orig_regions"] == [[50, 50, 200, 200]]
        assert reopened.work_order_counts()["completed"] == 1

        # 重启后仍可对遗留 active 工单做状态迁移
        active = _claim(client, {"revision_id": 1, "page_no": 1, "box": [10, 10, 80, 80]}).json()
        migrated = reopened.transition_work_order(active["order_id"], "returned", "重启后退回")
        assert migrated["status"] == "returned"
        with pytest.raises(WorkOrderStateError):
            reopened.transition_work_order(active["order_id"], "completed")
    finally:
        pass
