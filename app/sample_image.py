"""内置样例扫描图：一张仿古竖排书页风格的 PNG。

启动时若数据目录内没有源图，则用 Pillow 确定性地生成一张，
不依赖任何外部下载或系统字体。图上画有：

* 顶部 “TOP” 标记和朝上的箭头——转正后应位于图的上方；
* 8 列竖排伪文字（小方块组成的“字”），模拟古籍栏线；
* 四角的角标，旋转方向一眼可辨。
"""
from __future__ import annotations

import os

from PIL import Image, ImageDraw

SAMPLE_WIDTH = 1000
SAMPLE_HEIGHT = 1400
SAMPLE_FILENAME = "sample.png"

# 仿古宣纸色 / 墨色
PAPER = (236, 224, 196)
PAPER_EDGE = (214, 198, 162)
INK = (44, 38, 32)
INK_LIGHT = (96, 84, 70)
RED = (176, 56, 48)


def _draw_glyph(draw: ImageDraw.ImageDraw, x: int, y: int, size: int, seed: int) -> None:
    """用若干小矩形拼一个“方块字”，seed 决定笔画布局（纯确定性）。"""
    cell = size // 4
    # 外框线（书口栏线风格，不是每个字都画，这里给字加个淡淡的字身框）
    pattern = [
        (0, 0), (1, 0), (2, 0), (3, 0),
        (0, 1), (2, 1),
        (0, 2), (1, 2), (2, 2),
        (0, 3), (2, 3), (3, 3),
    ]
    shifted = [( (a + seed) % 4, (b + seed * 3) % 4) for a, b in pattern]
    for gx, gy in shifted:
        x0 = x + gx * cell + 1
        y0 = y + gy * cell + 1
        draw.rectangle([x0, y0, x0 + cell - 2, y0 + cell - 2], fill=INK)


def build_sample_image() -> Image.Image:
    img = Image.new("RGB", (SAMPLE_WIDTH, SAMPLE_HEIGHT), PAPER)
    draw = ImageDraw.Draw(img)

    # 外边框（版框）
    draw.rectangle([24, 24, SAMPLE_WIDTH - 25, SAMPLE_HEIGHT - 25],
                   outline=INK, width=4)
    draw.rectangle([40, 40, SAMPLE_WIDTH - 41, SAMPLE_HEIGHT - 41],
                   outline=INK_LIGHT, width=2)

    # 顶部朝向标记：朝上箭头 + TOP 字样（用矩形拼字，避免字体依赖）
    cx = SAMPLE_WIDTH // 2
    draw.polygon([(cx, 70), (cx - 34, 130), (cx + 34, 130)], fill=RED)
    draw.rectangle([cx - 12, 130, cx + 11, 190], fill=RED)
    # 五个 7x9 点阵拼 “TOP”，简单用横/竖条示意
    _draw_top_label(draw, cx - 90, 205)

    # 四角角标，旋转方向可辨
    for (ox, oy), name in [
        ((55, 55), "TL"), ((SAMPLE_WIDTH - 115, 55), "TR"),
        ((55, SAMPLE_HEIGHT - 115), "BL"), ((SAMPLE_WIDTH - 115, SAMPLE_HEIGHT - 115), "BR"),
    ]:
        draw.rectangle([ox, oy, ox + 60, oy + 60], outline=RED, width=4)
        _draw_ascii(draw, name, ox + 12, oy + 18)

    # 8 列竖排伪文字，从右向左排列（古籍版式）
    n_cols = 8
    margin_x = 110
    gap = (SAMPLE_WIDTH - 2 * margin_x) // (n_cols - 1)
    top, bottom = 360, SAMPLE_HEIGHT - 120
    glyph_size, glyph_gap = 72, 26
    for col in range(n_cols):
        x = SAMPLE_WIDTH - margin_x - col * gap
        # 栏线
        draw.line([x - glyph_size // 2 - 14, top - 30,
                   x - glyph_size // 2 - 14, bottom + 10], fill=INK_LIGHT, width=2)
        y = top
        idx = 0
        while y + glyph_size <= bottom:
            _draw_glyph(draw, x - glyph_size // 2, y, glyph_size,
                        seed=(col * 7 + idx * 3) % 5 + 1)
            y += glyph_size + glyph_gap
            idx += 1
        # 列号（列 1 在最右）
        _draw_ascii(draw, f"C{col + 1}", x - 18, bottom + 24)

    # 纸色渐变边，模拟旧纸
    for i in range(24):
        shade = tuple(max(0, c - i // 3) for c in PAPER_EDGE)
        draw.rectangle([i, i, SAMPLE_WIDTH - 1 - i, SAMPLE_HEIGHT - 1 - i], outline=shade)
    return img


def _draw_top_label(draw: ImageDraw.ImageDraw, x: int, y: int) -> None:
    # 极简 5x7 点阵字体，仅包含需要的字符
    font = {
        "T": ["11111", "00100", "00100", "00100", "00100", "00100", "00100"],
        "O": ["01110", "10001", "10001", "10001", "10001", "10001", "01110"],
        "P": ["11110", "10001", "10001", "11110", "10000", "10000", "10000"],
    }
    _draw_bitmap(draw, "TOP", font, x, y, scale=6, fill=RED)


def _draw_ascii(draw: ImageDraw.ImageDraw, text: str, x: int, y: int) -> None:
    """3x5 迷你点阵，渲染 C0-9/T/L/R/B/P 等短标签。"""
    font = {
        "0": ["111", "101", "101", "101", "111"],
        "1": ["010", "110", "010", "010", "111"],
        "2": ["111", "001", "111", "100", "111"],
        "3": ["111", "001", "111", "001", "111"],
        "4": ["101", "101", "111", "001", "001"],
        "5": ["111", "100", "111", "001", "111"],
        "6": ["111", "100", "111", "101", "111"],
        "7": ["111", "001", "010", "010", "010"],
        "8": ["111", "101", "111", "101", "111"],
        "9": ["111", "101", "111", "001", "111"],
        "T": ["111", "010", "010", "010", "010"],
        "L": ["100", "100", "100", "100", "111"],
        "R": ["110", "101", "110", "101", "101"],
        "B": ["110", "101", "110", "101", "110"],
        "C": ["111", "100", "100", "100", "111"],
        "P": ["110", "101", "110", "100", "100"],
    }
    _draw_bitmap(draw, text, font, x, y, scale=4, fill=RED)


def _draw_bitmap(draw, text, font, x, y, scale, fill) -> None:
    for ci, ch in enumerate(text):
        pattern = font[ch]
        w = len(pattern[0])
        for ri, row in enumerate(pattern):
            for pi, bit in enumerate(row):
                if bit == "1":
                    x0 = x + (ci * (w + 1) + pi) * scale
                    y0 = y + ri * scale
                    draw.rectangle([x0, y0, x0 + scale - 1, y0 + scale - 1], fill=fill)


def ensure_sample_image(data_dir: str) -> str:
    """数据目录缺图时生成样例，返回源图路径。"""
    os.makedirs(data_dir, exist_ok=True)
    path = os.path.join(data_dir, SAMPLE_FILENAME)
    if not os.path.exists(path):
        build_sample_image().save(path, format="PNG", optimize=True)
    return path
