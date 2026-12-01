"""
motion.py —— 参数化动画面板：几何由代码保证，参数由调用方（或模型）给。

设计要点：
    * 轮子转 = 辐条角随时间线性增长；腿交替 = 相位差 + 两段 IK。
    * 主体用多边形/粗线，不用"一个椭圆"糊过去。
    * 每个场景接受 (c, t, params)，可直接塞进 anim.py / sandbox 的调用链。

坐标约定：128x64，地面线 y=60，主体实心 + thick_line(w=2~3)。
"""

from __future__ import annotations

import math
from typing import Dict, Tuple

GROUND = 60
W, H = 128, 64


# ---------------------------------------------------------------------------
# 基础件
# ---------------------------------------------------------------------------

def ground(c, scroll: float = 0.0) -> None:
    """地面线 + 向后滚动的短划（滚动本身就是"在前进"的强线索）。"""
    c.hline(0, GROUND, W, True)
    off = int(-scroll) % 20
    for x in range(-20, W + 20, 20):
        c.hline(x + off, GROUND - 2, 4, True)


def hills(c, scroll: float = 0.0, speed: float = 0.3) -> None:
    """远景山包（低矮，只当地平线上的起伏）。"""
    off = (scroll * speed) % 70
    for base in (10.0, 78.0):
        cx = int(base - off)
        c.fill_polygon([(cx - 16, GROUND - 3), (cx, GROUND - 6), (cx + 16, GROUND - 3)])


def wheel(c, cx: int, cy: int, r: int, angle: float, spokes: int = 6) -> None:
    """轮子：2px 外圈 + 6 根辐条 + 轴心。angle 随时间线性增长 = 在转。"""
    c.ring(cx, cy, r, True, 2)
    inner, outer = 0.34 * r, 0.9 * r
    for k in range(spokes):
        a = angle + k * (2 * math.pi / spokes)
        c.line(cx + int(round(inner * math.cos(a))), cy + int(round(inner * math.sin(a))),
               cx + int(round(outer * math.cos(a))), cy + int(round(outer * math.sin(a))), True)
    c.fill_rect(cx - 1, cy - 1, 2, 2, True)


def leg_ik(hip: Tuple[float, float], foot: Tuple[float, float], l1: float, l2: float,
           knee_forward: bool = True) -> Tuple[int, int]:
    """两段腿逆运动学：髋 + 脚 → 膝盖。够不着就按最大长度等比缩放。"""
    hx, hy = hip
    fx, fy = foot
    dx, dy = fx - hx, fy - hy
    d0 = math.hypot(dx, dy)
    if d0 < 1e-6:
        return int(hx), int(hy)
    d = min(max(d0, abs(l1 - l2) + 0.5), l1 + l2 - 0.5)
    a = (l1 * l1 - l2 * l2 + d * d) / (2 * d)
    h = math.sqrt(max(0.0, l1 * l1 - a * a))
    ux, uy = dx / d0, dy / d0
    px, py = hx + a * ux, hy + a * uy
    sgn = -1.0 if knee_forward else 1.0
    return int(round(px + sgn * h * (-uy))), int(round(py + sgn * h * ux))


def leg(c, hip, foot, l1: float, l2: float, knee_forward: bool = True, w: int = 2) -> None:
    """髋→膝→脚两段腿 + 蹄子。"""
    k = leg_ik(hip, foot, l1, l2, knee_forward)
    c.thick_line(int(hip[0]), int(hip[1]), k[0], k[1], w)
    c.thick_line(k[0], k[1], int(foot[0]), int(foot[1]), w)
    c.hline(int(foot[0]) - 1, int(foot[1]), 4, True)


# ---------------------------------------------------------------------------
# 场景 1：骑车的人
# ---------------------------------------------------------------------------

def cyclist(c, t: float, p: Dict) -> None:
    """
    侧身骑自行车：轮子转动、腿绕中轴蹬圈、地面后退。
    参数：speed 轮速(圈/秒, 默认1.1)、r 轮半径(默认8)、road 地面滚动速度。
    """
    speed = float(p.get("speed", 1.1))
    r = int(p.get("r", 8))
    scroll = float(p.get("road", speed * 55))
    ang = t * speed * 2 * math.pi

    # 背景只留地面虚线，不画山和树 —— 128x64 上它们会和车架抢像素，看着像一团
    ground(c, scroll)

    rear = (30, GROUND - 1 - r)
    front = (88, GROUND - 1 - r)
    wheel(c, rear[0], rear[1], r, ang)
    wheel(c, front[0], front[1], r, ang)

    # 车架：按真车的三角结构走线（后轴→中轴→座管→上管→头管→前叉）
    bb = ((rear[0] + front[0]) // 2, GROUND - 6)             # 中轴（五通）
    seat = (bb[0] - 6, bb[1] - 15)                           # 座管顶
    htop = (front[0] - 14, bb[1] - 16)                        # 头管上端
    c.thick_line(rear[0], rear[1], bb[0], bb[1], 1)           # 后下叉
    c.thick_line(bb[0], bb[1], seat[0], seat[1], 2)           # 座管
    c.thick_line(seat[0], seat[1], htop[0], htop[1], 2)       # 上管
    c.thick_line(htop[0], htop[1], front[0], front[1], 2)     # 前叉
    c.hline(htop[0] - 1, htop[1] - 1, 7, True)                # 车把
    c.hline(seat[0] - 3, seat[1] - 1, 6, True)                # 车座

    # 人：髋坐车上，身体前倾，手扶车把
    crank = bb
    hip = (seat[0] + 1, seat[1] - 5)
    sh = (hip[0] + 12, hip[1] - 9)
    bob = int(round(math.sin(2 * ang) * 1.0))
    hip = (hip[0], hip[1] + bob)
    sh = (sh[0], sh[1] + bob)

    c.thick_line(hip[0], hip[1], sh[0], sh[1], 3)             # 躯干
    c.thick_line(sh[0] + 1, sh[1], htop[0] + 1, htop[1] - 1, 2)  # 手臂
    head = (sh[0] + 5, sh[1] - 5)
    c.circle(head[0], head[1], 4, True, True)
    c.set(head[0] + 2, head[1] - 1, False)                    # 眼睛（挖一个小孔）

    # 近侧一条腿蹬圈（侧视远侧腿被挡住，画了反而糊成一团）
    px = crank[0] + int(round(4 * math.cos(ang)))
    py = crank[1] + int(round(4 * math.sin(ang)))
    leg(c, (hip[0] - 1, hip[1] + 3), (px, py), 9, 10, knee_forward=True, w=2)
    c.set(px, py, True)


# ---------------------------------------------------------------------------
# 场景 2：奔跑的马
# ---------------------------------------------------------------------------

_GAITS = {                      # 相位：前左、前右、后左、后右
    "walk":   (0.00, 0.50, 0.50, 0.00),
    "trot":   (0.00, 0.50, 0.50, 0.00),
    "gallop": (0.00, 0.12, 0.55, 0.67),
}


def horse(c, t: float, p: Dict) -> None:
    """
    侧身奔跑的马。参数：gait(walk/trot/gallop, 默认 gallop)、speed(周期/秒)、scale。
    """
    gait = str(p.get("gait", "gallop"))
    speed = float(p.get("speed", 1.5))
    phases = _GAITS.get(gait, _GAITS["gallop"])
    cyc = (t * speed) % 1.0
    scroll = t * speed * 70

    hills(c, scroll)
    ground(c, scroll)

    bob = int(round(1.5 * math.sin(2 * math.pi * cyc * 2)))
    by = 32 + bob
    x0, x1 = 44, 88                                  # 臀端 / 胸端
    # 躯干：长背 + 深胸 + 上翘臀
    c.fill_polygon([
        (x0 + 6, by - 9), (x1 - 4, by - 9),
        (x1 + 1, by - 3), (x1 - 1, by + 6),
        (x0 + 14, by + 8), (x0 + 3, by + 5), (x0 - 1, by - 2),
    ])
    # 脖子：从肩斜向前上方（梯形，比矩形自然）
    c.fill_polygon([(x1 - 6, by - 8), (x1 + 4, by - 17),
                    (x1 + 10, by - 15), (x1 - 1, by - 3)])
    hx, hy = x1 + 12, by - 15
    c.ellipse(hx, hy, 7, 4, True, True)              # 头
    c.thick_line(hx + 4, hy + 2, hx + 9, hy + 3, 2)  # 口鼻
    c.line(hx - 4, hy - 3, hx - 5, hy - 8, True)     # 耳朵
    c.set(hx + 1, hy - 2, False)                     # 眼睛
    for i in range(3):                               # 鬃毛
        c.line(x1 - 4 + i * 4, by - 9 - i * 2, x1 - 2 + i * 4, by - 13 - i * 2, True)

    # 尾巴：三节下垂甩动
    tx, ty = x0 + 2, by - 6
    for i in range(3):
        wx = tx - 3
        wy = ty + 3 + int(round(1.5 * math.sin(2 * math.pi * cyc + i * 0.9)))
        c.thick_line(tx, ty, wx, wy, 2)
        tx, ty = wx, wy

    # 四条腿：脚走椭圆轨迹，抬腿离地；前腿膝向前、后腿膝向后
    hips = [(x1 - 6, by + 5), (x1 - 13, by + 5),
            (x0 + 12, by + 5), (x0 + 5, by + 5)]
    knee_fwd = [True, True, False, False]
    for i, (hx_, hy_) in enumerate(hips):
        a = 2 * math.pi * (cyc + phases[i])
        foot = (hx_ + int(round(8 * math.cos(a))), GROUND - 2 - int(round(7 * max(0.0, math.sin(a)))))
        leg(c, (hx_, hy_), foot, 10, 12, knee_forward=knee_fwd[i], w=2)
        if foot[1] > GROUND - 4:                      # 落地扬尘
            c.set(foot[0] - 3, GROUND - 2, True)
            c.set(foot[0] + 3, GROUND - 3, True)


# ---------------------------------------------------------------------------
# 场景 3：眼睛（眨眼 / 竖瞳），给"只画眼睛"的题材兜底
# ---------------------------------------------------------------------------

def blinking_eyes(c, t: float, p: Dict) -> None:
    c.clear(False)
    cyc = (t * 0.5) % 1.0
    for cx in (44, 84):
        if cyc > 0.86:                                 # 闭眼：一条弧线
            c.thick_line(cx - 9, 33, cx, 36, 2)
            c.thick_line(cx, 36, cx + 9, 33, 2)
            continue
        c.ellipse(cx, 32, 10, 8, True, True)
        if cx < 64:
            c.ellipse(cx, 32, 3, 5, False, True)       # 猫：竖瞳
        else:
            c.ellipse(cx, 32, 5, 5, False, True)       # 圆瞳
        c.fill_rect(cx - 5, 28, 2, 2, True)            # 高光


SCENES = {"cyclist": cyclist, "horse": horse, "blinking_eyes": blinking_eyes}


def draw(name: str, c, t: float, p: Dict) -> None:
    SCENES[name](c, t, p or {})
