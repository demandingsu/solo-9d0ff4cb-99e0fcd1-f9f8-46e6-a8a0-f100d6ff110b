"""页内像素框的集合运算：并集、差集、相邻合并与互不重叠校验。

所有框均为半开整数像素框 ``[x0, y0, x1, y1)``（与 ``app.geometry`` 同口径，
与 Pillow ``Image.crop`` 一致）。领区时需要做的事：

* 读者一次提交的多个框按**并集**视为想领的区域（输入框彼此重叠也无妨）；
* 已领（active）与已核完（completed）的区域构成“占用集”，占用信息持久化在
  **原图坐标**，进入某版次时先旋转映射到该版次的旋转整图坐标系；
* 可领部分 = 请求并集 − 占用并集，用轴对齐矩形差集切成若干**互不重叠**的
  矩形，再平移回页内坐标返回。

本模块全部是无副作用的纯函数，便于单测与并发场景的像素级核验。
"""
from __future__ import annotations

from typing import Iterable, List, Sequence

from .geometry import pixel_area

Box = List[int]


def intersect_rect(a: Sequence[int], b: Sequence[int]) -> Box | None:
    """两个半开框的交集；不相交（或仅边界相接）返回 None。"""
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    x0, y0 = max(ax0, bx0), max(ay0, by0)
    x1, y1 = min(ax1, bx1), min(ay1, by1)
    if x0 >= x1 or y0 >= y1:
        return None
    return [x0, y0, x1, y1]


def intersection_area(a: Sequence[int], b: Sequence[int]) -> int:
    """两框交集的像素数（边界相接为 0）。"""
    hit = intersect_rect(a, b)
    return pixel_area(hit) if hit else 0


def subtract_rect(a: Sequence[int], b: Sequence[int]) -> List[Box]:
    """返回半开框 ``a - b`` 的互不重叠矩形分解（最多 4 片：左/右/上/下）。

    分解口径：先求交集 ``o``，左片、右片横跨 ``a`` 的整个 y 范围，
    上片、下片只跨交集的 x 范围，因此各片无缝无叠且面积和恒等于
    ``area(a) - area(a∩b)``。``b`` 与 ``a`` 不相交时原样返回 ``[a]``。
    """
    ax0, ay0, ax1, ay1 = a
    ox0, oy0, ox1, oy1 = (
        max(ax0, b[0]),
        max(ay0, b[1]),
        min(ax1, b[2]),
        min(ay1, b[3]),
    )
    if ox0 >= ox1 or oy0 >= oy1:
        return [list(a)]
    pieces: List[Box] = []
    if ax0 < ox0:  # 左：[ax0, ox0) × 全高
        pieces.append([ax0, ay0, ox0, ay1])
    if ox1 < ax1:  # 右：[ox1, ax1) × 全高
        pieces.append([ox1, ay0, ax1, ay1])
    if ay0 < oy0:  # 上：交集 x 范围内的 [ay0, oy0)
        pieces.append([ox0, ay0, ox1, oy0])
    if oy1 < ay1:  # 下：交集 x 范围内的 [oy1, ay1)
        pieces.append([ox0, oy1, ox1, ay1])
    return pieces


def union_rects(rects: Iterable[Sequence[int]]) -> List[Box]:
    """把若干（可能重叠的）框求并集，输出互不重叠的水平条带分解。

    用所有 y 边做坐标压缩：每个相邻 y 边之间的水平条带内，各框的 x 覆盖
    区间不变，合并相交/相接的 x 区间即可；最后把 x 区间完全相同的相邻
    条带纵向合并，减少碎片数量。
    """
    rects = [list(r) for r in rects if pixel_area(r) > 0]
    if not rects:
        return []

    y_edges = sorted({y for r in rects for y in (r[1], r[3])})
    bands: List[Box] = []
    for ya, yb in zip(y_edges, y_edges[1:]):
        intervals = sorted(
            (r[0], r[2]) for r in rects if r[1] <= ya and r[3] >= yb
        )
        merged_x: List[List[int]] = []
        for x0, x1 in intervals:
            if x0 >= x1:
                continue
            if not merged_x or x0 > merged_x[-1][1]:
                merged_x.append([x0, x1])
            else:
                merged_x[-1][1] = max(merged_x[-1][1], x1)
        for x0, x1 in merged_x:
            bands.append([x0, ya, x1, yb])

    # 纵向合并：x 区间相同且 y 首尾相接的条带合成一个整框
    bands.sort(key=lambda r: (r[1], r[0], r[2]))
    merged: List[Box] = []
    for band in bands:
        if merged:
            last = merged[-1]
            if (
                last[0] == band[0]
                and last[2] == band[2]
                and last[3] == band[1]
            ):
                last[3] = band[3]
                continue
        merged.append(list(band))
    return merged


def _edge_merge(a: Sequence[int], b: Sequence[int]) -> Box | None:
    """若两框边相邻且并集仍是一个矩形（共享整条边、另一维跨度相同），合并。"""
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    # 左右相邻，y 跨度完全一致
    if ay0 == by0 and ay1 == by1:
        if ax1 == bx0:
            return [min(ax0, bx0), ay0, max(ax1, bx1), ay1]
        if bx1 == ax0:
            return [min(ax0, bx0), ay0, max(ax1, bx1), ay1]
    # 上下相邻，x 跨度完全一致
    if ax0 == bx0 and ax1 == bx1:
        if ay1 == by0:
            return [ax0, min(ay0, by0), ax1, max(ay1, by1)]
        if by1 == ay0:
            return [ax0, min(ay0, by0), ax1, max(ay1, by1)]
    return None


def merge_edge_adjacent(rects: Iterable[Sequence[int]]) -> List[Box]:
    """反复合并边相邻的框，直到没有可合并项（不改变覆盖面积与精确范围）。"""
    rects = [list(r) for r in rects if pixel_area(r) > 0]
    while True:
        merged_index: tuple[int, Box] | None = None
        for i in range(len(rects)):
            for j in range(i + 1, len(rects)):
                merged = _edge_merge(rects[i], rects[j])
                if merged is not None:
                    merged_index = (j, merged)
                    rects[i] = merged
                    break
            if merged_index is not None:
                break
        if merged_index is None:
            return rects
        j, _ = merged_index
        del rects[j]


def difference(request_rects: Iterable[Sequence[int]],
               blocked_rects: Iterable[Sequence[int]]) -> List[Box]:
    """请求并集减去占用并集，返回互不重叠、恰好覆盖可领部分的框列表。

    先把请求框归一为互不重叠的并集分解，再逐个占用框做矩形差集；
    差集分解天然保持各片互不重叠，最后做一次边相邻合并让输出更整齐。
    """
    pieces = union_rects(request_rects)
    for blocked in blocked_rects:
        if pixel_area(blocked) <= 0:
            continue
        carved: List[Box] = []
        for piece in pieces:
            carved.extend(subtract_rect(piece, blocked))
        pieces = carved
    return merge_edge_adjacent(pieces)


def rects_disjoint(rects: Iterable[Sequence[int]]) -> bool:
    """任意两框（含列表内部）都没有正面积交集即视为互不重叠。"""
    rects = list(rects)
    for i in range(len(rects)):
        for j in range(i + 1, len(rects)):
            if intersection_area(rects[i], rects[j]) > 0:
                return False
    return True


def union_area(rects: Iterable[Sequence[int]]) -> int:
    """互不重叠框列表的面积和（调用方需先保证 disjoint；这里按片求和）。"""
    return sum(pixel_area(r) for r in rects)


def covered_area_against(target: Sequence[int], rects: Iterable[Sequence[int]]) -> int:
    """若干框与目标框的交集面积之和（用于核验“恰好覆盖”）。"""
    return sum(intersection_area(target, r) for r in rects)
