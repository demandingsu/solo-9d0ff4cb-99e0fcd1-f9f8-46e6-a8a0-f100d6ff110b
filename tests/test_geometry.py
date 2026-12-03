"""几何变换单元测试：旋转互逆、拆页平铺、框映射。"""
import pytest

from app import geometry

W, H = 1000, 1400


@pytest.mark.parametrize("rot", [0, 90, 180, 270])
def test_rotate_unrotate_point_roundtrip(rot):
    for x, y in [(0, 0), (W - 1, 0), (0, H - 1), (W - 1, H - 1), (333, 777), (500, 1)]:
        rx, ry = geometry.rotate_point(x, y, W, H, rot)
        bx, by = geometry.unrotate_point(rx, ry, W, H, rot)
        assert (bx, by) == (x, y)


def test_rotated_size():
    assert geometry.rotated_size(W, H, 0) == (W, H)
    assert geometry.rotated_size(W, H, 90) == (H, W)
    assert geometry.rotated_size(W, H, 180) == (W, H)
    assert geometry.rotated_size(W, H, 270) == (H, W)


def test_rotate_90_corners():
    # 顺时针 90°：原图左上 -> 旋转后右上；原图右下 -> 旋转后左下
    assert geometry.rotate_point(0, 0, W, H, 90) == (H - 1, 0)
    assert geometry.rotate_point(W - 1, H - 1, W, H, 90) == (0, W - 1)


@pytest.mark.parametrize("rot", [0, 90, 180, 270])
def test_rotate_box_roundtrip(rot):
    box = [120, 200, 360, 520]
    rw, rh = geometry.rotated_size(W, H, rot)
    rbox = geometry.rotate_box(box, W, H, rot)
    geometry.validate_box(rbox, rw, rh)
    back = geometry.unrotate_box(rbox, W, H, rot)
    assert back == box
    # 旋转不改变像素面积
    assert geometry.pixel_area(rbox) == geometry.pixel_area(box)


def test_cuts_to_regions_tiling():
    cuts = [300, 700]
    regions = geometry.cuts_to_regions(1000, cuts)
    assert regions == [(0, 300), (300, 700), (700, 1000)]
    # 区间首尾相接、无缝无叠
    flat = [v for r in regions for v in r]
    assert flat[0] == 0 and flat[-1] == 1000
    for a, b in zip(flat[1::2], flat[2::2]):
        assert a == b


def test_intersect_box_spanning_two_regions_covers_exactly():
    # 框横跨 300 这条切线，落在前两页
    box = [200, 100, 450, 900]
    regions = geometry.cuts_to_regions(1000, [300, 700])
    hits = []
    for page_no, region in enumerate(regions):
        hit = geometry.intersect_box_with_region(box, region)
        if hit:
            hits.append((page_no, hit))
    assert [p for p, _ in hits] == [0, 1]
    # 页内框坐标正确（半开口径：框右端 x1=300 与切线对齐，不含第 300 列）
    assert hits[0][1] == [200, 100, 300, 900]
    assert hits[1][1] == [0, 100, 150, 900]
    # 各页面积之和恰好等于原框面积
    total = sum(geometry.pixel_area(b) for _, b in hits)
    assert total == geometry.pixel_area(box)


def test_validate_box_rules():
    geometry.validate_box([0, 0, 1, 1], W, H)
    geometry.validate_box([W - 1, H - 1, W, H], W, H)
    for bad in [[0, 0, 0, 10], [-1, 0, 10, 10], [0, 0, W + 1, 10], [5, 5, 3, 9]]:
        with pytest.raises(ValueError):
            geometry.validate_box(bad, W, H)


def test_validate_cuts_rules():
    geometry.validate_cuts([1, 500, 999], 1000)
    geometry.validate_cuts([], 1000)
    for bad in [[0], [1000], [500, 500], [600, 400]]:
        with pytest.raises(ValueError):
            geometry.validate_cuts(bad, 1000)
