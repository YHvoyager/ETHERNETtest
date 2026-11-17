"""
手写素材库：为常见题材提供"画得好看"的画面。

为什么要有这个：让 27B 三值模型现写绘图代码，128x64 上只能出"方身子+圆脑袋"
的粗糙画法（实测覆盖率 4~11%、线条全是 1 像素、狗的头身甚至断开）。这些画
在这里手写一遍、逐张看过效果，命中就完全不走模型。

每个函数签名与 anim.py 一致：

    def xxx(c: Canvas, t: float, p: Dict) -> None

样式约定（和 anim.py 的老动画保持一致）：
* 128x64，地面线固定在 y=60；
* 主体用实心形状，四肢用 c.thick_line(w=3~4)；
* 动画周期取整秒，位移不小于 6 像素，肉眼能看出来。
"""

from __future__ import annotations

import math
from typing import Callable, Dict, List, Optional

from canvas import Canvas

DrawFn = Callable[[Canvas, float, Dict], None]

GROUND = 60


def _ground(c: Canvas, dashed: bool = False) -> None:
    if dashed:
        for x in range(0, 128, 6):
            c.hline(x, GROUND, 4, True)
    else:
        c.hline(0, GROUND, 128, True)


# ---------------------------------------------------------------------------
# 猫
# ---------------------------------------------------------------------------

def cat(c: Canvas, t: float, p: Dict) -> None:
    """侧身走路的猫：身体实心、四条腿摆动、尾巴甩、胡须。"""
    _ground(c)
    step = math.sin(t * 5.0)
    bob = int(round(2 * abs(math.sin(t * 5.0))))
    body_y = 38 - bob

    # 尾巴（从屁股往后上方甩）
    tx = 30
    c.thick_line(tx, body_y + 2, tx - 8, body_y - 6, 3)
    c.thick_line(tx - 8, body_y - 6, tx - 12 + int(3 * step), body_y - 16, 3)

    # 身体
    c.ellipse(58, body_y, 26, 12, True, True)
    # 后腿 / 前腿
    for i, (bx, ph) in enumerate(((42, 0.0), (48, math.pi), (74, math.pi), (80, 0.0))):
        swing = int(7 * math.sin(t * 5.0 + ph))
        c.thick_line(bx, body_y + 8, bx + swing, GROUND - 2, 4)
        c.hline(bx + swing - 2, GROUND - 2, 5, True)

    # 头
    hx, hy = 90, body_y - 10
    c.circle(hx, hy, 10, True, True)
    # 耳朵
    c.fill_polygon([(hx - 8, hy - 6), (hx - 5, hy - 18), (hx + 1, hy - 8)])
    c.fill_polygon([(hx + 3, hy - 8), (hx + 9, hy - 17), (hx + 11, hy - 5)])
    # 眼睛（挖掉 = 黑）
    c.circle(hx + 2, hy - 1, 2, False, True)
    c.circle(hx + 8, hy - 2, 2, False, True)
    # 鼻子 + 胡须
    c.set(hx + 10, hy + 3, False)
    for dy in (-1, 3):
        c.hline(hx + 11, hy + 4 + dy, 9, True)


def dog(c: Canvas, t: float, p: Dict) -> None:
    """侧身站着摇尾巴的狗：垂耳、长嘴、尾巴左右甩。"""
    _ground(c)
    wag = math.sin(t * 8.0)
    body_y = 40

    # 尾巴
    c.thick_line(28, body_y - 2, 20 + int(4 * wag), body_y - 14, 3)
    c.thick_line(20 + int(4 * wag), body_y - 14, 26 + int(6 * wag), body_y - 22, 3)

    # 身体 + 胸口
    c.ellipse(56, body_y, 26, 12, True, True)
    c.circle(78, body_y - 4, 12, True, True)
    # 四条腿
    for bx in (40, 46, 70, 76):
        c.fill_rect(bx, body_y + 8, 5, GROUND - body_y - 8, True)

    # 头 + 长嘴
    hx, hy = 92, body_y - 16
    c.circle(hx, hy, 9, True, True)
    c.fill_rect(hx + 4, hy - 2, 12, 7, True)
    c.set(hx + 16, hy, False)
    # 垂耳
    c.fill_polygon([(hx - 8, hy - 6), (hx - 2, hy - 9), (hx - 1, hy + 6), (hx - 8, hy + 2)])
    # 眼睛
    c.circle(hx + 2, hy - 2, 2, False, True)


# ---------------------------------------------------------------------------
# 人
# ---------------------------------------------------------------------------

def _person(c: Canvas, t: float, running: bool) -> None:
    """
    侧面走/跑的人。

    关键是**摆动腿要抬起来**：两脚都贴着地面时，无论怎么摆都像"站着劈叉"。
    所以后摆的那条腿把脚抬离地面、膝盖往前弯，这也是跑步姿态最像的地方。
    """
    _ground(c)
    speed = 8.0 if running else 4.5
    a = math.sin(t * speed)
    bob = int(round((2 if running else 1.5) * abs(math.sin(t * speed))))
    hip_x, hip_y = 58, 36 - bob

    lean = 4 if running else 1
    neck_x, neck_y = hip_x + lean, hip_y - 14

    # 躯干（粗线，跑步时前倾）
    c.thick_line(hip_x, hip_y, neck_x, neck_y, 6)
    # 头
    c.circle(neck_x + 3, neck_y - 8, 6, True, True)
    c.circle(neck_x + 5, neck_y - 9, 2, False, True)

    # 手臂：与同侧腿反相，肘部弯
    for sgn in (1, -1):
        sw = a * sgn
        ex = neck_x + int(9 * sw)
        ey = neck_y + 6 + int(3 * (1 - abs(sw)))
        hx2 = ex + int(5 * sw)
        hy2 = ey + 5
        c.thick_line(neck_x, neck_y + 2, ex, ey, 3)
        c.thick_line(ex, ey, hx2, hy2, 3)

    # 腿：摆动腿抬脚 + 膝盖前弯
    for sgn in (1, -1):
        sw = a * sgn
        lift = int(max(0.0, -sw) * (11 if running else 6))
        knee_x = hip_x + int(8 * sw)
        knee_y = hip_y + 8
        foot_x = hip_x + int((13 if running else 10) * sw)
        foot_y = GROUND - 2 - lift
        c.thick_line(hip_x, hip_y, knee_x, knee_y, 5)
        c.thick_line(knee_x, knee_y, foot_x, foot_y, 4)
        c.hline(foot_x - 3, foot_y, 7, True)

    if running:
        for i, y in enumerate((20, 28, 36)):
            off = int((t * 60 + i * 17) % 120)
            c.hline(120 - off, y, 12, True)


def human_walk(c: Canvas, t: float, p: Dict) -> None:
    """走路的人。"""
    _person(c, t, running=False)


def human_run(c: Canvas, t: float, p: Dict) -> None:
    """跑步的人（带速度线）。"""
    _person(c, t, running=True)


# ---------------------------------------------------------------------------
# 电风扇
# ---------------------------------------------------------------------------

def fan(c: Canvas, t: float, p: Dict) -> None:
    """落地扇：三片叶子转、网罩、底座。"""
    cx, cy, r = 64, 26, 18
    c.circle(cx, cy, r, True, False)          # 网罩
    c.ring(cx, cy, r, True, 2)                 # 加粗一圈
    ang0 = t * 4.0
    for i in range(3):
        ang = ang0 + i * 2.0 * math.pi / 3.0
        x1 = cx + int(r * 0.95 * math.cos(ang))
        y1 = cy + int(r * 0.95 * math.sin(ang))
        x2 = cx + int(r * 0.35 * math.cos(ang + 0.55))
        y2 = cy + int(r * 0.35 * math.sin(ang + 0.55))
        c.fill_polygon([
            (cx, cy),
            (x1, y1),
            (cx + int(r * 0.75 * math.cos(ang + 0.35)),
             cy + int(r * 0.75 * math.sin(ang + 0.35))),
        ])
        c.thick_line(cx, cy, x2, y2, 1)
    c.circle(cx, cy, 4, True, True)            # 轮毂

    # 支架 + 底座
    c.fill_rect(cx - 3, cy + r, 7, 12, True)
    c.fill_rect(cx - 14, cy + r + 12, 29, 4, True)
    c.hline(0, GROUND + 2, 128, True)


# ---------------------------------------------------------------------------
# 其他
# ---------------------------------------------------------------------------

def heart(c: Canvas, t: float, p: Dict) -> None:
    """心跳：一个实心爱心按节拍缩放。"""
    beat = 0.85 + 0.2 * max(0.0, math.sin(t * 6.0))
    cx, cy = 64, 26
    r = int(13 * beat)
    off = int(r * 0.55)
    # 两个圆瓣 + 下三角 = 标准爱心，比逐行算术好维护得多
    c.circle(cx - off, cy, r, True, True)
    c.circle(cx + off, cy, r, True, True)
    c.fill_polygon([
        (cx - off - r, cy + 2),
        (cx + off + r, cy + 2),
        (cx, cy + r + int(r * 1.05)),
    ])


def fish(c: Canvas, t: float, p: Dict) -> None:
    """游动的鱼：身体摆动、尾巴扇、气泡上浮。"""
    cx = 64 + int(18 * math.sin(t * 0.9))
    cy = 32 + int(5 * math.sin(t * 1.7))
    wig = math.sin(t * 4.0)

    # 尾巴
    c.fill_polygon([
        (cx - 20, cy),
        (cx - 34, cy - 10 + int(4 * wig)),
        (cx - 34, cy + 10 + int(4 * wig)),
    ])
    # 身体
    c.ellipse(cx, cy, 22, 13, True, True)
    # 背鳍 / 腹鳍
    c.fill_polygon([(cx - 4, cy - 12), (cx + 2, cy - 20), (cx + 10, cy - 11)])
    c.fill_polygon([(cx - 2, cy + 12), (cx + 4, cy + 19), (cx + 11, cy + 12)])
    # 眼睛（挖掉）
    c.circle(cx + 12, cy - 3, 2, False, True)
    # 气泡
    for i in range(3):
        by = 12 + int((t * 14 + i * 20) % 40)
        c.circle(cx + 26 + i * 5, by, 2, True, False)


def house(c: Canvas, t: float, p: Dict) -> None:
    """小房子：屋顶、门、窗、烟囱冒烟。"""
    _ground(c)
    # 墙
    c.fill_rect(30, 30, 68, 30, True)
    # 门（挖掉）
    c.fill_rect(54, 42, 16, 18, False)
    # 窗（挖空即可，别在里面再描十字 —— 挖空的坑里画不出来东西）
    for wx in (38, 76):
        c.fill_rect(wx, 38, 14, 10, False)
    # 屋顶
    c.fill_polygon([(22, 32), (64, 6), (106, 32)])
    # 烟囱
    c.fill_rect(84, 10, 9, 12, True)
    # 烟
    for i in range(2):
        yy = 4 - int((t * 6 + i * 6) % 10)
        c.circle(88 + int(3 * math.sin(t * 2 + i)), yy, 2 + i, True, False)


SPRITES: Dict[str, DrawFn] = {
    "cat": cat,
    "dog": dog,
    "human_walk": human_walk,
    "human_run": human_run,
    "fan": fan,
    "heart": heart,
    "fish": fish,
    "house": house,
}

#: 中文（以及常见说法）到素材名的映射。命中就走素材，不走模型。
ALIASES: Dict[str, str] = {
    "猫": "cat", "猫咪": "cat", "小猫": "cat", "cat": "cat",
    "狗": "dog", "小狗": "dog", "狗狗": "dog", "dog": "dog",
    "走路的人": "human_walk", "行人": "human_walk", "散步": "human_walk",
    "人走路": "human_walk", "走着": "human_walk",
    "跑步的人": "human_run", "跑步": "human_run", "奔跑": "human_run",
    "人在跑": "human_run", "赛跑": "human_run",
    "电风扇": "fan", "风扇": "fan", "fan": "fan",
    "爱心": "heart", "心形": "heart", "heart": "heart",
    "鱼": "fish", "小鱼": "fish", "fish": "fish",
    "房子": "house", "小屋": "house", "house": "house",
}


def find(description: str) -> Optional[str]:
    """
    在描述里找素材。**长别名优先**，否则「猫在跑」会先命中「猫」而不是更具体的。

    只做子串匹配：素材库是"常见题材兜底"，宁可少命中一次让模型去画，
    也不要因为误命中把用户要的东西画错。
    """
    low = description.lower()
    best: Optional[str] = None
    best_len = 0
    for alias, name in ALIASES.items():
        if alias in low and len(alias) > best_len:
            best, best_len = name, len(alias)
    return best


def render_frame(name: str, t: float, params: Optional[Dict] = None) -> bytes:
    c = Canvas()
    SPRITES[name](c, t, params or {})
    return c.pack()
