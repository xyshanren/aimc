"""多模态题目图片生成 — 纯 Python PNG 编码, 零依赖 (不引 PIL)

需求: 题库图片构造器要在 runner 侧实时生成并内嵌 base64 data URI。
用 zlib + struct 手写最小 PNG (8-bit RGB, 无滤波), 足够覆盖 P1 的
纯色 / 四象限两类题目; 后续要"图里带文字"再评估是否引入 Pillow
(会新增运行时依赖, 须走依赖评审)。

颜色表 (标准色, 便于模型按色名作答):
    red=红 green=绿 blue=蓝 yellow=黄
"""

from __future__ import annotations

import base64
import struct
import zlib

COLORS: dict[str, tuple[int, int, int]] = {
    "red": (255, 0, 0),
    "green": (0, 128, 0),
    "blue": (0, 0, 255),
    "yellow": (255, 255, 0),
}

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _chunk(chunk_type: bytes, data: bytes) -> bytes:
    return (struct.pack(">I", len(data)) + chunk_type + data
            + struct.pack(">I", zlib.crc32(chunk_type + data) & 0xFFFFFFFF))


def _encode_png(width: int, height: int, pixels: bytes) -> bytes:
    """pixels: 裸 RGB 字节流 (width*height*3), 无滤波行."""
    raw = b"".join(b"\x00" + pixels[y * width * 3:(y + 1) * width * 3]
                   for y in range(height))
    ihdr = _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
    idat = _chunk(b"IDAT", zlib.compress(raw, 9))
    iend = _chunk(b"IEND", b"")
    return _PNG_SIGNATURE + ihdr + idat + iend


def _solid_png(color: tuple[int, int, int], size: int = 64) -> bytes:
    row = bytes(color) * size
    return _encode_png(size, size, row * size)


def _quadrant_png(colors: list[tuple[int, int, int]], size: int = 128) -> bytes:
    """2x2 象限图: colors[0]=左上, colors[1]=右上, colors[2]=左下, colors[3]=右下."""
    if len(colors) != 4:
        raise ValueError("quadrant 需要恰好 4 个颜色")
    half = size // 2
    rows: list[bytes] = []
    left = bytes(colors[0]) * half + bytes(colors[1]) * half
    right = bytes(colors[2]) * half + bytes(colors[3]) * half
    for _ in range(half):
        rows.append(left)
    for _ in range(size - half):
        rows.append(right)
    return _encode_png(size, size, b"".join(rows))


def _grid_png(cells: list[list[str]], size: int = 256) -> bytes:
    """N×M 网格图: cells[i][j] 是颜色名 (或 None=白底)。

    V6.23f (2026-12-05): 视觉题升级 — 纯色/象限题 flash 也能满分, 需"数形状/
    读布局"这类需要视觉理解深度的题。网格图要求模型定位+计数, 小模型易错。
    """
    rows_n = len(cells)
    cols_n = len(cells[0]) if rows_n else 0
    if rows_n == 0 or cols_n == 0:
        raise ValueError("grid 需要非空二维数组")
    cell_h = size // rows_n
    cell_w = size // cols_n
    white = (255, 255, 255)
    out_rows: list[bytes] = []
    for i in range(rows_n):
        row_bytes = b""
        for j in range(cols_n):
            cname = cells[i][j]
            color = COLORS[cname] if cname else white
            row_bytes += bytes(color) * cell_w
        for _ in range(cell_h):
            out_rows.append(row_bytes)
    return _encode_png(cols_n * cell_w, rows_n * cell_h, b"".join(out_rows))


def build_image(spec: dict, size: int = 128) -> str:
    """按题库 image 构造器生成 base64 data URI (PNG)。

    spec:
      {"type": "solid", "color": "red"}
      {"type": "quadrant", "colors": ["red", "green", "blue", "yellow"]}
      {"type": "grid", "cells": [["red", null], [null, "blue"]]}  # V6.23f
    """
    kind = spec["type"]
    if kind == "solid":
        color = COLORS[spec["color"]]
        png = _solid_png(color, size=size)
    elif kind == "quadrant":
        colors = [COLORS[c] for c in spec["colors"]]
        png = _quadrant_png(colors, size=size)
    elif kind == "grid":
        png = _grid_png(spec["cells"], size=max(size, 256))
    else:
        raise ValueError(f"未知图片构造器: {kind}")
    b64 = base64.b64encode(png).decode("ascii")
    return f"data:image/png;base64,{b64}"