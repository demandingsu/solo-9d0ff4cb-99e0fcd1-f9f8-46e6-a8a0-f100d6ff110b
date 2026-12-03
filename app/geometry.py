"""坐标几何：原图 / 旋转后图 / 拆页之间的像素框变换。

约定
----
* 像素框 ``box = [x0, y0, x1, y1]`` 为**半开区间**整数像素坐标
  （``[x0, x1) × [y0, y1)``，与 Pillow ``Image.crop`` 口径一致），
  满足 ``0 <= x0 < x1``、``0 <= y0 < y1``，原点在左上角。
* 旋转角 ``rotation`` 只允许 0/90/180/270，单位为度，方向为**顺时针**，
  与 PIL ``Image.rotate(-angle, expand=True)`` 的视觉结果一致。
* 所有引文最终都换算回**原图坐标**持久化，版次再怎么改，引文指向的
  物理内容不变。
"""
from __future__ import annotations

from typing import List, Sequence, Tuple

Point = Tuple[int, int]
Box = List[int]

ROTATIONS = (0, 90, 180, 270)


def rotated_size(width: int, height: int, rotation: int) -> Tuple[int, int]:
    """原图 (width, height) 顺时针旋转 rotation 后的 (宽, 高)。"""
    if rotation not in ROTATIONS:
        raise ValueError(f"rotation 必须是 90 的倍数且取模 360，收到 {rotation}")
    if rotation in (90, 270):
        return height, width
    return width, height


def rotate_point(x: int, y: int, width: int, height: int, rotation: int) -> Point:
    """原图坐标点 -> 旋转后图坐标点。"""
    if rotation == 0:
        return x, y
    if rotation == 90:
        # 左上 (0,0) -> 右上 (H-1, 0)
        return height - 1 - y, x
    if rotation == 180:
        return width - 1 - x, height - 1 - y
    # 270
    return y, width - 1 - x


def unrotate_point(x: int, y: int, width: int, height: int, rotation: int) -> Point:
    """旋转后图坐标点 -> 原图坐标点（rotate_point 的逆映射）。"""
    if rotation == 0:
        return x, y
    if rotation == 90:
        # rotate 90: (x, y) -> (H-1-y, x)，故逆映射 (x', y') -> (y', H-1-x')
        return y, height - 1 - x
    if rotation == 180:
        return width - 1 - x, height - 1 - y
    # 270: (x, y) -> (y, W-1-x)，故逆映射 (x', y') -> (W-1-y', x')
    return width - 1 - y, x


def rotate_box(box: Sequence[int], width: int, height: int, rotation: int) -> Box:
    """原图半开框 -> 旋转后图半开框（四边分别映射，保持面积）。"""
    x0, y0, x1, y1 = box
    pts = [
        rotate_point(x0, y0, width, height, rotation),
        # 排他边界点 (x1, y1) 映射后仍是排他边界
        rotate_point(x1, y1, width, height, rotation),
        rotate_point(x0, y1, width, height, rotation),
        rotate_point(x1, y0, width, height, rotation),
    ]
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return [min(xs), min(ys), max(xs), max(ys)]


def unrotate_box(box: Sequence[int], width: int, height: int, rotation: int) -> Box:
    """旋转后图半开框 -> 原图半开框。"""
    x0, y0, x1, y1 = box
    pts = [
        unrotate_point(x0, y0, width, height, rotation),
        unrotate_point(x1, y1, width, height, rotation),
        unrotate_point(x0, y1, width, height, rotation),
        unrotate_point(x1, y0, width, height, rotation),
    ]
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return [min(xs), min(ys), max(xs), max(ys)]


def cuts_to_regions(width: int, cuts: Sequence[int]) -> List[Tuple[int, int]]:
    """竖切线 -> 旋转后图上的半开像素列区间 [(xs, xe), ...]。

    切线 c 表示页面边界落在像素列 c-1 与 c 之间；无切线时整图为一页。
    """
    bounds = [0, *cuts, width]
    return [(bounds[i], bounds[i + 1]) for i in range(len(bounds) - 1)]


def intersect_box_with_region(
    box: Sequence[int], region: Tuple[int, int]
) -> Box | None:
    """半开框与某页半开列区间 [xs, xe) 求交。

    返回页内半开像素框 ``[lx0, y0, lx1, y1)``（x1/y1 为排他边界，
    可直接传入 PIL ``crop``）；不相交返回 None。
    """
    x0, y0, x1, y1 = box
    xs, xe = region
    ix0, ix1 = max(x0, xs), min(x1, xe)
    if ix0 >= ix1:
        return None
    return [ix0 - xs, y0, ix1 - xs, y1]


def pixel_area(box: Sequence[int]) -> int:
    """半开框覆盖的像素总数，与 PIL ``crop((x0,y0,x1,y1))`` 口径一致。"""
    x0, y0, x1, y1 = box
    return (x1 - x0) * (y1 - y0)


def validate_box(box: Sequence[int], width: int, height: int) -> None:
    """校验半开像素框位于给定画布内，不合法则抛 ValueError。"""
    if len(box) != 4:
        raise ValueError("box 必须是 [x0, y0, x1, y1] 四个整数")
    x0, y0, x1, y1 = box
    for v in box:
        if not isinstance(v, int) or isinstance(v, bool):
            raise ValueError("box 坐标必须是整数")
    if not (0 <= x0 < x1 <= width and 0 <= y0 < y1 <= height):
        raise ValueError(
            f"框 {box} 越界或退化；画布为 {width}x{height}，"
            "半开口径合法范围 0 <= x0 < x1 <= 宽, 0 <= y0 < y1 <= 高"
        )


def validate_cuts(cuts: Sequence[int], width: int) -> None:
    """校验竖切线：整数、严格递增、落在 (0, width) 内。"""
    for c in cuts:
        if not isinstance(c, int) or isinstance(c, bool):
            raise ValueError("切线必须是整数")
    if list(cuts) != sorted(cuts) or len(set(cuts)) != len(cuts):
        raise ValueError(f"切线必须严格递增且不重复：{list(cuts)}")
    if cuts and (min(cuts) <= 0 or max(cuts) >= width):
        raise ValueError(f"切线必须位于 (0, {width}) 之内：{list(cuts)}")
