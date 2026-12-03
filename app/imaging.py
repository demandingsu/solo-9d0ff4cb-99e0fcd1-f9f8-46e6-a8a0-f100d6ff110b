"""成像服务：按版次把源图旋转、按竖切线裁成页图。

页图不预生成、不落盘，全部由源图确定性渲染——只要版次 id 不变，
同一地址永远返回同一张图，且与引文像素框严格对应。
"""
from __future__ import annotations

import threading
from functools import lru_cache
from typing import List, Sequence, Tuple

from PIL import Image

from . import geometry


@lru_cache(maxsize=4)
def load_source(path: str) -> Image.Image:
    """加载源图（进程内缓存，最多保留几张轮换）。"""
    return Image.open(path).convert("RGB")


_render_lock = threading.Lock()


def render_rotated(source: Image.Image, rotation: int) -> Image.Image:
    """顺时针渲染旋转后的整图（90/180/270 用 Pillow 的转置，无损且确定）。"""
    if rotation not in geometry.ROTATIONS:
        raise ValueError(f"非法旋转角 {rotation}")
    if rotation == 0:
        return source.copy()
    method = {
        90: Image.Transpose.ROTATE_270,   # PIL 逆时针 270 == 顺时针 90
        180: Image.Transpose.ROTATE_180,
        270: Image.Transpose.ROTATE_90,   # PIL 逆时针 90 == 顺时针 270
    }[rotation]
    # transpose 本身是副本；加锁只是避免极端情况下的并发解码抖动
    with _render_lock:
        return source.transpose(method)


def page_count(width: int, cuts: Sequence[int]) -> int:
    return len(cuts) + 1


def render_page(
    source: Image.Image, rotation: int, cuts: Sequence[int], page_no: int
) -> Tuple[Image.Image, dict]:
    """渲染某版次下的某一页，返回 (页图, 页元信息)。"""
    rotated = render_rotated(source, rotation)
    width, height = rotated.size
    regions = geometry.cuts_to_regions(width, list(cuts))
    if not 0 <= page_no < len(regions):
        raise IndexError(
            f"页号 {page_no} 越界：该版次共 {len(regions)} 页（页号 0..{len(regions) - 1}）"
        )
    xs, xe = regions[page_no]
    # 半开列区间 [xs, xe) 对应闭区间像素列 xs..xe-1
    page = rotated.crop((xs, 0, xe, height))
    meta = {
        "page_no": page_no,
        "width": xe - xs,
        "height": height,
        "region": [xs, 0, xe, height],
    }
    return page, meta


def page_metas(rotation: int, cuts: Sequence[int], src_width: int, src_height: int) -> List[dict]:
    """不渲染像素，只算每页的尺寸信息（列表接口用）。"""
    width, height = geometry.rotated_size(src_width, src_height, rotation)
    regions = geometry.cuts_to_regions(width, list(cuts))
    return [
        {"page_no": i, "width": xe - xs, "height": height, "region": [xs, 0, xe, height]}
        for i, (xs, xe) in enumerate(regions)
    ]
