#!/usr/bin/env python
"""
compose.py —— 部件组装器：把"语义"变成"几何"。

【为什么需要它】
实测（2026-11-30）无论 27B(1.75bit) 还是 7B(Q4)，让它们直接产出几何都是灾难：
同一句"一个汉堡"，前者画三条横杠，后者把三个矩形**竖着**堆成一根白柱。
它们有语义（知道汉堡有面包和肉饼），但没有几何感（不知道谁在谁上面、占多宽）。

所以把活拆开：
    模型 -> 输出"部件清单"（JSON，无坐标，输出只有几十个 token）
    本模块 -> 按部件清单算几何（宽度、层高、圆角、暗缝），画成 128x64

这跟 anatomy.py 的思路一脉相承（模型选骨架、不摆坐标），只是从动物扩展到物件。

部件词表（`PARTS`）和组装器（`BUILDERS`）都是**可增长的**：
加一个新题材，通常是往 PARTS 里补一两个部件，而不是教模型算坐标。
"""

import canvas as _canvas

W, H = 128, 64

# 每种部件：(高度权重, 相对宽度 0~1, 形状, 顶部圆角）
# 高度权重只在 stack 里用来分配总高度，比例来自"真实物体长什么样"。
PARTS = {
    # —— 面包类 ——
    "bun_top":    {"h": 13, "w": 0.92, "shape": "dome"},
    "bun_bottom": {"h": 10, "w": 0.86, "shape": "flat"},
    "patty":      {"h": 7,  "w": 0.90, "shape": "flat"},
    "lettuce":    {"h": 4,  "w": 0.96, "shape": "wavy"},
    "cheese":     {"h": 3,  "w": 0.94, "shape": "flat"},
    "tomato":     {"h": 4,  "w": 0.88, "shape": "flat"},
    "seeds":      {"h": 0,  "w": 0.50, "shape": "decoration"},
    # —— 蛋糕类 ——
    "sponge":     {"h": 12, "w": 0.80, "shape": "flat"},
    "cream":      {"h": 4,  "w": 0.84, "shape": "wavy"},
    "icing":      {"h": 6,  "w": 0.82, "shape": "dome"},
    "berry":      {"h": 0,  "w": 0.30, "shape": "decoration"},
    "candle":     {"h": 0,  "w": 0.10, "shape": "decoration"},
    # —— 饮品类 ——
    "cup":        {"h": 26, "w": 0.62, "shape": "trapezoid"},
    "liquid":     {"h": 20, "w": 0.56, "shape": "flat"},
}


def _draw_dome(c, cx, y, w, h, on=True):
    """
    面包顶/穹顶：**半椭圆**，底边平、顶边圆。

    不能直接用 c.ellipse —— 整椭圆会向上顶出屏幕（第一版就是这样，汉堡顶成了一个大白团）。
    按行算半宽：t 从 0（顶）到 1（底），half = r * sqrt(1-(1-t)^2)。
    """
    import math
    r = w // 2
    for dy in range(h):
        t = (dy + 0.5) / max(1, h)
        half = int(r * math.sqrt(max(0.0, 1.0 - (1.0 - t) ** 2)))
        if half > 0:
            c.hline(cx - half, y + dy, 2 * half, on)


def _draw_flat(c, cx, y, w, h, on=True):
    c.fill_rect(cx - w // 2, y, w, h, on)


def _draw_wavy(c, cx, y, w, h, on=True):
    """波浪边（生菜/奶油）：一排小半圆。"""
    n = max(3, w // 7)
    step = w // n
    for i in range(n):
        x = cx - w // 2 + i * step + step // 2
        c.circle(x, y + h // 2, max(1, step // 2), on, True)


def _draw_trapezoid(c, cx, y, w, h, on=True):
    """上宽下窄（杯子）。"""
    c.fill_polygon([(cx - w // 2, y), (cx + w // 2, y),
                    (cx + w // 2 - 6, y + h), (cx - w // 2 + 6, y + h)], on)


_SHAPES = {"dome": _draw_dome, "flat": _draw_flat,
           "wavy": _draw_wavy, "trapezoid": _draw_trapezoid}


def build_stack(spec, c=None):
    """
    分层堆叠：汉堡、蛋糕、三明治、饮品都归这一类。

    spec = {"builder":"stack", "layers":["bun_top","patty","lettuce","bun_bottom"],
            "decor":["seeds"]}

    几何规则（这些才是"像不像"的关键，绝不交给模型算）：
      * 总高度 = 各层高度权重之和，整体在屏内垂直居中
      * 每层宽 = PARTS 里的相对宽度 × 94 像素（留 17 像素边）
      * 层与层之间留 1 像素暗缝 —— 否则实心块糊成一坨
    """
    c = c or _canvas.new()
    # ⚠ 清单约定是「从下往上」（底层在前），而画布是从上往下画，所以这里要反序。
    #   第一版忘了反，汉堡的面包顶被画到了最底下 —— 模型没画错，是渲染器读反了。
    names = [n for n in spec.get("layers", []) if n in PARTS and PARTS[n]["h"] > 0]
    names.reverse()
    if not names:
        return c

    total_h = sum(PARTS[n]["h"] for n in names)
    # 填满约 54 像素（上下各留 5 像素），但不许放大超过 2.2 倍，否则层高会肥得离谱
    scale = min(2.2, 54.0 / max(1, total_h))
    heights = [max(2, int(PARTS[n]["h"] * scale)) for n in names]
    total_h = sum(heights)

    y = (H - total_h) // 2
    for name, h in zip(names, heights):
        part = PARTS[name]
        w = int(94 * part["w"])
        drawer = _SHAPES.get(part["shape"], _draw_flat)
        drawer(c, W // 2, y, w, h, True)
        y += h
        c.hline(W // 2 - w // 2, y, w, False)   # 1px 暗缝，分开相邻层
        y += 1

    # 装饰：芝麻撒在顶层表面
    for d in spec.get("decor", []):
        if d == "seeds":
            top = heights[0]
            for i, dx in enumerate((-18, -6, 6, 18)):
                c.set(W // 2 + dx, (H - total_h) // 2 + 3 + (i % 2), False)
        elif d == "berry":
            c.circle(W // 2, (H - total_h) // 2 - 3, 3, True, True)
        elif d == "candle":
            c.fill_rect(W // 2 - 1, (H - total_h) // 2 - 12, 2, 12, True)
            c.circle(W // 2, (H - total_h) // 2 - 14, 2, True, True)
    return c


def build_side(spec, c=None):
    """侧视图：车身、机身、动物躯干（一个主体 + 若干附属）。"""
    c = c or _canvas.new()
    body = spec.get("body", {})
    bw, bh = int(body.get("w", 60)), int(body.get("h", 18))
    c.ellipse(W // 2, 34, bw // 2, bh // 2, True, True)
    for extra in spec.get("extra", []):
        kind = extra.get("kind")
        if kind == "wing":
            c.fill_polygon([(W // 2 - 4, 32), (W // 2 + 16, 40), (W // 2 - 4, 42)], True)
        elif kind == "tail":
            c.fill_polygon([(W // 2 - bw // 2 + 2, 30), (W // 2 - bw // 2 - 10, 22),
                            (W // 2 - bw // 2 - 8, 32)], True)
        elif kind == "wheel":
            for dx in (-bw // 3, bw // 3):
                c.circle(W // 2 + dx, 48, 7, True, False, thickness=2)
        elif kind == "cockpit":
            c.circle(W // 2 + bw // 4, 30, 5, True, True)
    return c


BUILDERS = {"stack": build_stack, "side": build_side}


def render(spec):
    """spec -> 1024 字节帧。"""
    builder = BUILDERS.get(spec.get("builder", "stack"))
    if builder is None:
        raise ValueError("不认识的组装器：%s" % spec.get("builder"))
    return builder(spec).pack()
