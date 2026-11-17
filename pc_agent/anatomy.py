"""解剖骨架：给模型的"半成品"辅助函数。

为什么要这个：让 27B 三值模型从零摆对"头/躯干/四条腿/尾巴"的比例，实测做不到
（它会把所有形状糊成一个椭圆）。但让它"选一个骨架 + 调 size + 加细节"是能做到的 ——
结构由代码保证，创意和细节留给模型。

所有函数都画在 (cx, cy) 附近，脚落在地面线 GROUND 上。
"""
import math

GROUND = 58


def _eye(c, x, y, r=2):
    c.circle(x, y, r, False, True)


def draw_quadruped(c, cx=64, cy=34, size=1.0, head_up=1.0, long_ears=0.0,
                   neck_len=1.0, tail_up=0.0):
    """
    四足动物（猫/狗/马/牛/虎/鼠/狐…）：躯干 + 头 + 4 条腿 + 尾巴。

    size      整体放大倍数（0.7~1.3 比较合适）
    head_up   头高出躯干的程度（1.0 正常，0.6 趴在身上）
    long_ears 长耳长度（0 = 短圆耳，1 = 兔子那种长耳）
    neck_len  脖子长度（1.0 正常，1.6 长颈鹿/马）
    tail_up   尾巴朝上翘的程度（0 = 平甩，1 = 竖起来）
    """
    s = size
    bw, bh = 20.0 * s, 11.0 * s
    cx, cy = int(cx), int(cy)

    # 腿：先画，压在躯干下面
    leg_w = max(3, int(5 * s))
    for dx in (-13, -6, 7, 14):
        x0 = cx + int(dx * s)
        c.thick_line(x0, cy + int(bh * 0.6), x0 + int(2 * s), GROUND, leg_w)

    # 躯干
    c.ellipse(cx, cy, int(bw), int(bh), True, True)

    # 尾巴
    tx = cx - int(bw + 2 * s)
    ty = cy - int(tail_up * 10 * s) - int(2 * s)
    c.thick_line(cx - int(bw * 0.7), cy - int(3 * s), tx, ty, max(3, int(4 * s)))

    # 头：先脖子再头，头要高出躯干一截（否则和躯干融成一个椭圆）
    hx = cx + int(bw * 0.95)
    hr = max(6, int(9 * s))
    hy = cy - int((bh + hr * 0.55) * head_up)
    c.thick_line(cx + int(bw * 0.5), cy - int(2 * s), hx, hy + int(hr * 0.5),
                 max(4, int(7 * s)))
    c.circle(hx, hy, hr, True, True)

    # 耳朵
    if long_ears > 0:
        for i in (0, 1):
            ex = hx + int((-3 + 6 * i) * s)
            c.thick_line(ex, hy - hr + 2, ex + int(2 * s * (1 if i else -1)),
                         hy - hr - int(12 * long_ears * s), max(3, int(4 * s)))
    else:
        c.fill_polygon([(hx - hr + 2, hy - hr + 2), (hx - hr + 5, hy - hr - int(5 * s)),
                        (hx - 1, hy - hr + 1)])
        c.fill_polygon([(hx + hr - 2, hy - hr + 2), (hx + hr - 5, hy - hr - int(5 * s)),
                        (hx + 1, hy - hr + 1)])

    # 眼睛（挖空）
    _eye(c, hx + int(2 * s), hy - int(1 * s), max(1, int(2 * s)))


def draw_biped(c, cx=64, cy=32, size=1.0, head_r=9, arms=1.0):
    """
    直立动物/人（企鹅/人/熊站立/机器人）：躯干 + 头 + 2 腿 + 2 臂。
    """
    s = size
    cx, cy = int(cx), int(cy)
    bw, bh = int(12 * s), int(16 * s)

    # 腿
    for dx in (-1, 1):
        x0 = cx + dx * int(5 * s)
        c.thick_line(x0, cy + bh - 2, x0 + dx * int(2 * s), GROUND, max(3, int(5 * s)))
    # 脚
    for dx in (-1, 1):
        x0 = cx + dx * int(7 * s)
        c.hline(x0 - 3, GROUND - 1, 7, True)

    # 躯干 + 头（头要探出躯干上沿，别埋进去）
    c.ellipse(cx, cy + int(2 * s), bw, bh, True, True)
    hr = max(6, int(head_r * s))
    hy = cy + int(2 * s) - bh - int(hr * 0.35)
    c.circle(cx, hy, hr, True, True)

    # 手臂
    if arms:
        al = int(12 * arms * s)
        c.thick_line(cx - bw + 1, cy - int(4 * s), cx - bw - al, cy + int(6 * s),
                     max(3, int(4 * s)))
        c.thick_line(cx + bw - 1, cy - int(4 * s), cx + bw + al, cy + int(6 * s),
                     max(3, int(4 * s)))

    _eye(c, cx - int(hr * 0.45), hy - int(hr * 0.2), max(1, int(2 * s)))
    _eye(c, cx + int(hr * 0.45), hy - int(hr * 0.2), max(1, int(2 * s)))


def draw_bird(c, cx=64, cy=34, size=1.0, wings=1.0):
    """鸟/鸡/鸭/企鹅（侧面）：圆身 + 头 + 喙 + 翅膀 + 两条细腿。"""
    s = size
    cx, cy = int(cx), int(cy)
    r = max(8, int(14 * s))

    for dx in (-1, 1):
        c.thick_line(cx + dx * int(3 * s), cy + r - 2,
                     cx + dx * int(4 * s), GROUND, max(2, int(3 * s)))

    c.circle(cx, cy, r, True, True)                       # 身体
    hr = max(5, int(8 * s))
    c.circle(cx + int(r * 0.75), cy - int(r * 0.7), hr, True, True)   # 头
    # 喙
    c.fill_polygon([(cx + int(r * 0.75) + hr - 1, cy - int(r * 0.7) - 1),
                    (cx + int(r * 0.75) + hr + int(6 * s), cy - int(r * 0.7) + 1),
                    (cx + int(r * 0.75) + hr - 1, cy - int(r * 0.7) + 3)])
    # 翅膀
    if wings:
        c.ellipse(cx - int(2 * s), cy + int(2 * s), int(7 * wings * s),
                  int(9 * wings * s), False, True)
    _eye(c, cx + int(r * 0.75) + int(2 * s), cy - int(r * 0.7) - int(2 * s),
         max(1, int(2 * s)))


def draw_fish(c, cx=64, cy=32, size=1.0):
    """鱼：椭圆身 + 三角尾 + 背鳍 + 眼睛。"""
    s = size
    cx, cy = int(cx), int(cy)
    rx, ry = int(14 * s), int(9 * s)
    c.ellipse(cx, cy, rx, ry, True, True)
    c.fill_polygon([(cx - rx + 1, cy), (cx - rx - int(9 * s), cy - int(7 * s)),
                    (cx - rx - int(9 * s), cy + int(7 * s))])
    c.fill_polygon([(cx - int(4 * s), cy - ry + 1), (cx + int(2 * s), cy - ry - int(6 * s)),
                    (cx + int(6 * s), cy - ry + 1)])
    _eye(c, cx + int(rx * 0.55), cy - int(2 * s), max(1, int(2 * s)))


def add_stripes(c, x0, y0, x1, y1, gap=6, width=2, on=True):
    """给身上加竖条纹（老虎/斑马）。在给定矩形范围内画。"""
    x = int(x0)
    while x <= int(x1):
        for k in range(int(width)):
            c.vline(x + k, y0, y1 - y0 + 1, on)
        x += max(2, int(gap))
