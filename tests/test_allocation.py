"""领区矩形集合运算的单元测试：差集分解、并集归一、相邻合并与覆盖恒等。"""
import pytest

from app import allocation, geometry


def area(b):
    return geometry.pixel_area(b)


def test_subtract_no_overlap_returns_original():
    a = [10, 10, 100, 100]
    b = [200, 200, 300, 300]
    pieces = allocation.subtract_rect(a, b)
    assert pieces == [a]


def test_subtract_contains_blocker_produces_four_pieces_exact():
    a = [0, 0, 100, 100]
    b = [20, 20, 80, 80]  # 完全位于 a 内部
    pieces = allocation.subtract_rect(a, b)
    assert len(pieces) == 4
    assert allocation.rects_disjoint(pieces)
    assert sum(area(p) for p in pieces) == area(a) - area(b)
    # 四块分别是左/右/上/下（半开口径，边界坐标与差集分解一致）
    assert [0, 0, 20, 100] in pieces  # 左
    assert [80, 0, 100, 100] in pieces  # 右
    assert [20, 0, 80, 20] in pieces  # 上
    assert [20, 80, 80, 100] in pieces  # 下
    # 与 blocker 的交集面积为 0
    assert all(allocation.intersection_area(p, b) == 0 for p in pieces)


def test_subtract_partial_overlap_area_identity():
    a = [10, 20, 110, 220]   # 100x200
    b = [60, 100, 160, 300]  # 右下相交
    pieces = allocation.subtract_rect(a, b)
    assert allocation.rects_disjoint(pieces)
    assert sum(area(p) for p in pieces) == area(a) - allocation.intersection_area(a, b)
    assert all(allocation.intersection_area(p, b) == 0 for p in pieces)


def test_union_rects_overlapping_inputs_disjoint_and_exact():
    rects = [
        [0, 0, 100, 100],
        [50, 50, 150, 150],
        [120, 0, 160, 80],  # 与第二个在 x=120..150,y=50..80 相交
    ]
    union = allocation.union_rects(rects)
    assert allocation.rects_disjoint(union)
    expected_union_area = (
        area(rects[0]) + area(rects[1]) + area(rects[2])
        - allocation.intersection_area(rects[0], rects[1])
        - allocation.intersection_area(rects[1], rects[2])
        # rects[0] 与 rects[2] 不相交（x 区间 [0,100) vs [120,160)）
    )
    assert allocation.union_area(union) == expected_union_area
    # 并集里每一点都来自某个输入框：抽查角点/内点
    for r in union:
        assert any(allocation.intersect_rect(r, q) is not None for q in rects)


def test_union_rects_empty():
    assert allocation.union_rects([]) == []
    assert allocation.union_rects([[0, 0, 0, 10], [1, 1, 1, 2]]) == []


def test_merge_edge_adjacent_combines_strips():
    pieces = [[0, 0, 50, 100], [50, 0, 100, 100], [0, 100, 100, 200]]
    merged = allocation.merge_edge_adjacent(pieces)
    assert merged == [[0, 0, 100, 200]]
    assert allocation.union_area(merged) == 20000


def test_merge_does_not_merge_diagonal_or_gapped():
    assert allocation.merge_edge_adjacent([[0, 0, 10, 10], [10, 10, 20, 20]]) == \
        [[0, 0, 10, 10], [10, 10, 20, 20]]
    assert allocation.merge_edge_adjacent([[0, 0, 10, 10], [12, 0, 22, 10]]) == \
        [[0, 0, 10, 10], [12, 0, 22, 10]]


def test_difference_carves_multiple_blockers_exact_cover():
    # 请求一个大框，内部有两个互不相交的占用框
    request = [[0, 0, 1000, 1400]]
    blocked = [
        [100, 100, 300, 400],
        [600, 800, 900, 1200],
    ]
    grant = allocation.difference(request, blocked)
    assert allocation.rects_disjoint(grant)
    assert allocation.union_area(grant) == area(request[0]) - sum(area(b) for b in blocked)
    for b in blocked:
        assert all(allocation.intersection_area(g, b) == 0 for g in grant)
    # 可领部分与“请求减去占用”逐格一致：用坐标网格抽样核验覆盖
    # （每片 grant 都在 request 内）
    for g in grant:
        assert allocation.intersect_rect(g, request[0]) == g


def test_difference_overlapping_request_boxes_normalized():
    # 两个重叠请求框 + 一个跨交集的占用框
    request = [[0, 0, 100, 100], [50, 50, 150, 150]]
    blocked = [[40, 40, 110, 110]]
    grant = allocation.difference(request, blocked)
    assert allocation.rects_disjoint(grant)
    req_union_area = allocation.union_area(allocation.union_rects(request))
    blocked_in_union = sum(
        allocation.intersection_area(b, u)
        for b in [blocked[0]]
        for u in allocation.union_rects(request)
    )
    assert allocation.union_area(grant) == req_union_area - blocked_in_union
    for g in grant:
        assert allocation.intersection_area(g, blocked[0]) == 0


@pytest.mark.parametrize("seed", range(20))
def test_difference_invariants_random_rects(seed):
    """随机矩形压力：差集结果始终互不重叠、面积恒等、与占用零交集。"""
    import random

    rng = random.Random(seed)

    def rand_box(max_v=500):
        x0 = rng.randint(0, max_v - 20)
        y0 = rng.randint(0, max_v - 20)
        x1 = rng.randint(x0 + 1, max_v)
        y1 = rng.randint(y0 + 1, max_v)
        return [x0, y0, x1, y1]

    request = [rand_box() for _ in range(rng.randint(1, 4))]
    blocked = [rand_box() for _ in range(rng.randint(0, 6))]
    grant = allocation.difference(request, blocked)

    assert allocation.rects_disjoint(grant)
    # 用坐标压缩网格独立计算 R \\ B 的精确面积（不依赖被测的差集实现）
    xs = sorted({v for r in request + blocked for v in (r[0], r[2])})
    ys = sorted({v for r in request + blocked for v in (r[1], r[3])})
    exact = 0
    for xa, xb in zip(xs, xs[1:]):
        for ya, yb in zip(ys, ys[1:]):
            cx, cy = (xa + xb) / 2, (ya + yb) / 2
            in_req = any(r[0] <= cx < r[2] and r[1] <= cy < r[3] for r in request)
            in_blk = any(b[0] <= cx < b[2] and b[1] <= cy < b[3] for b in blocked)
            if in_req and not in_blk:
                exact += (xb - xa) * (yb - ya)
    assert allocation.union_area(grant) == exact
    for b in blocked:
        assert all(allocation.intersection_area(g, b) == 0 for g in grant)
