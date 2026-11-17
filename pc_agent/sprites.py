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
import re
from typing import Callable, Dict, List, Optional

from canvas import Canvas
from icon_bitmaps import ICONS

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


def cat_fish(c: Canvas, t: float, p: Dict) -> None:
    """
    猫抓鱼：左边一只猫伸爪子，右边一条鱼从水盆里跳起来。

    这是"复合场景"，单个素材拼不出来 —— 用户第一次说"画一个猫抓鱼"时，
    别名命中「猫」，屏上只出现一只孤零零走路的猫，他立刻发现不对。
    复合场景要么手写（像这里），要么认了让模型现画（难看）。
    """
    _ground(c)
    beat = 0.5 + 0.5 * math.sin(t * 3.0)          # 0..1 往返

    # 水盆 + 水花
    c.fill_rect(84, 50, 34, 10, True)
    c.fill_rect(88, 52, 26, 6, False)
    for i in range(3):
        dx = int(6 * math.sin(t * 7.0 + i * 1.3))
        c.set(96 + i * 6 + dx, 50 - int(4 * abs(beat)), True)

    # 鱼：上下跳
    fx, fy = 98, 34 - int(12 * abs(math.sin(t * 3.0)))
    c.fill_polygon([(fx - 7, fy), (fx - 16, fy - 6), (fx - 16, fy + 6)])
    c.ellipse(fx, fy, 11, 7, True, True)
    c.fill_polygon([(fx - 2, fy - 6), (fx + 2, fy - 12), (fx + 7, fy - 6)])
    c.circle(fx + 6, fy - 2, 2, False, True)

    # 猫：坐姿，身体在左
    body_y = 42
    c.ellipse(40, body_y, 21, 13, True, True)
    # 尾巴绕在身前
    c.thick_line(22, body_y + 4, 12, body_y - 6, 3)
    c.thick_line(12, body_y - 6, 16, body_y - 16, 3)
    # 前腿 + 伸出的爪子（追着鱼）
    c.thick_line(50, body_y + 6, 52, GROUND - 2, 5)
    paw_y = 30 - int(10 * beat)
    c.thick_line(52, body_y - 2, 70, paw_y, 4)
    c.circle(72, paw_y, 3, True, True)

    # 头
    hx, hy = 56, body_y - 18
    c.circle(hx, hy, 10, True, True)
    c.fill_polygon([(hx - 8, hy - 6), (hx - 5, hy - 18), (hx + 1, hy - 8)])
    c.fill_polygon([(hx + 3, hy - 8), (hx + 9, hy - 17), (hx + 11, hy - 5)])
    c.circle(hx + 2, hy - 1, 2, False, True)
    c.circle(hx + 8, hy - 2, 2, False, True)
    for dy in (-1, 3):
        c.hline(hx + 11, hy + 4 + dy, 8, True)


# ---------------------------------------------------------------- 图标位图素材
#
# 上面这些是"用几何图形拼"的，能用但粗糙。真正的观感提升来自位图：
# OpenMoji 的 black 线稿在 1-bit 屏上放大看依然干净（见 tools/build_icons.py）。
# 图标素材只做平移/上下浮动这类整体动画 —— 位图没法像几何体那样改姿势。

def _blit(c: Canvas, art, x: int, y: int, flip: bool = False) -> None:
    """把 (w, h, rows) 位图贴到 (x, y)。flip=True 左右翻。"""
    w, h, rows = art
    for yy in range(h):
        bits = rows[yy]
        if not bits:
            continue
        for xx in range(w):
            if (bits >> (w - 1 - xx)) & 1:
                c.set(x + (w - 1 - xx if flip else xx), y + yy, True)


#: 这些题材"贴地"，底边放在地面线上；其余居中浮着。
_GROUNDED = {
    "cat", "dog", "run", "walk", "robot", "ghost", "house", "car", "bus",
    "bike", "tree", "flower", "guitar", "book", "cake", "pizza", "gift",
    "apple", "crown", "key", "clock", "thumb", "smile",
}

#: 横向移动的（车、飞机、火箭）
_DRIVING = {"car": 18.0, "bus": 14.0, "plane": 22.0, "rocket": 12.0}

#: 上下浮动幅度（像素）与速度
_FLOATERS = {
    "fish": (3, 2.0), "balloon": (6, 1.6), "butterfly": (4, 3.2),
    "cloud": (2, 0.8), "bird": (3, 2.4), "rain": (0, 0), "snow": (0, 0),
    "plane": (2, 1.2), "rocket": (1, 0.9), "heart": (2, 4.0),
}


def _icon_sprite(name: str):
    """给一个图标生成 DrawFn：贴地/浮动 + 轻微动画。"""
    art = ICONS[name]
    w, h, _ = art

    def draw(c: Canvas, t: float, p: Dict) -> None:
        grounded = name in _GROUNDED
        if grounded:
            _ground(c)
            base_y = GROUND - h
        else:
            base_y = (64 - h) // 2

        x = (128 - w) // 2
        y = base_y

        speed = _DRIVING.get(name)
        if speed:
            # 在屏内来回跑（不跑出屏）：出屏再折回来这种动画在单帧静态图上会"半截"，
            # 而且用户第一眼常常正好看到它不在画面里。
            span = max(1, 128 - w - 16)
            phase = (t * speed) % (2 * span)
            x = 8 + int(phase if phase < span else 2 * span - phase)
            if name in ("plane", "rocket"):
                y = base_y - int(4 * abs(math.sin(t * 1.5)))
        else:
            amp, sp = _FLOATERS.get(name, (2, 2.6))
            if amp:
                y += int(round(amp * math.sin(t * sp)))
            if name in ("run", "walk"):
                # 跑动靠上下颠 + 左右小位移，位图本身不动
                y = GROUND - h - int(round(2 * abs(math.sin(t * 8.0))))
                x += int(round(6 * math.sin(t * 2.0)))
            elif name in ("rain", "snow"):
                off = int((t * 40) % 64)
                y = (off - 64 + h) % 128 - h + 8

        _blit(c, art, x, y)

    draw.__name__ = "icon_" + name
    return draw


ICON_SPRITES: Dict[str, DrawFn] = {n: _icon_sprite(n) for n in ICONS}


SPRITES: Dict[str, DrawFn] = {
    # 几何拼的只剩这两个还留着：电风扇没有合适的图标，
    # 猫抓鱼是"复合场景"，必须把猫和鱼摆到位，位图也能拼（见 cat_fish）
    "fan": fan,
    "cat_fish": cat_fish,
}
SPRITES.update(ICON_SPRITES)

#: 中文（以及常见说法）到素材名的映射。命中就走素材，不走模型。
ALIASES: Dict[str, str] = {
    "猫抓鱼": "cat_fish", "小猫抓鱼": "cat_fish", "猫钓鱼": "cat_fish",
    "猫吃鱼": "cat_fish",

    "猫": "cat", "猫咪": "cat", "小猫": "cat", "cat": "cat",
    "狗": "dog", "小狗": "dog", "狗狗": "dog", "dog": "dog",
    "鱼": "fish", "小鱼": "fish", "fish": "fish",
    "鸟": "bird", "小鸟": "bird", "bird": "bird",
    "蝴蝶": "butterfly", "butterfly": "butterfly",
    "花": "flower", "花朵": "flower", "鲜花": "flower", "flower": "flower",
    "树": "tree", "大树": "tree", "tree": "tree",
    "房子": "house", "小屋": "house", "房子": "house", "house": "house",
    "车": "car", "汽车": "car", "小汽车": "car", "car": "car",
    "公交车": "bus", "巴士": "bus", "bus": "bus",
    "自行车": "bike", "单车": "bike", "bike": "bike",
    "飞机": "plane", "plane": "plane",
    "火箭": "rocket", "rocket": "rocket",
    "太阳": "sun", "sun": "sun",
    "月亮": "moon", "moon": "moon",
    "星星": "star", "星": "star", "star": "star",
    "爱心": "heart", "心形": "heart", "心": "heart", "heart": "heart",
    "云": "cloud", "白云": "cloud", "cloud": "cloud",
    "雨": "rain", "下雨": "rain", "rain": "rain",
    "雪花": "snow", "下雪": "snow", "雪": "snow", "snow": "snow",
    "咖啡": "coffee", "coffee": "coffee",
    "书": "book", "书本": "book", "book": "book",
    "吉他": "guitar", "guitar": "guitar",
    "足球": "soccer", "soccer": "soccer",
    "球": "ball", "皮球": "ball", "ball": "ball",
    "跑步的人": "run", "跑步": "run", "奔跑": "run", "人在跑": "run",
    "赛跑": "run", "run": "run",
    "走路的人": "walk", "行人": "walk", "人走路": "walk", "walk": "walk",
    "机器人": "robot", "robot": "robot",
    "幽灵": "ghost", "鬼": "ghost", "ghost": "ghost",
    "火": "fire", "火焰": "fire", "fire": "fire",
    "苹果": "apple", "apple": "apple",
    "披萨": "pizza", "pizza": "pizza",
    "蛋糕": "cake", "cake": "cake",
    "礼物": "gift", "gift": "gift",
    "气球": "balloon", "balloon": "balloon",
    "皇冠": "crown", "crown": "crown",
    "笑脸": "smile", "smile": "smile",
    "点赞": "thumb", "thumb": "thumb",
    "音乐": "music", "音符": "music", "music": "music",
    "时钟": "clock", "钟表": "clock", "clock": "clock",
    "钥匙": "key", "key": "key",
    "电风扇": "fan", "风扇": "fan", "fan": "fan",

    # ---- 动物 ----
    "兔子": "rabbit", "小兔": "rabbit", "兔": "rabbit",
    "老鼠": "mouse", "小老鼠": "mouse", "仓鼠": "hamster",
    "狐狸": "fox", "熊": "bear", "小熊": "bear", "熊猫": "panda", "考拉": "koala",
    "老虎": "tiger", "虎": "tiger", "狮子": "lion", "奶牛": "cow", "牛": "cow",
    "猪": "pig", "小猪": "pig", "青蛙": "frog", "蛙": "frog",
    "猴子": "monkey", "猴": "monkey", "鸡": "chicken", "小鸡": "chicken",
    "企鹅": "penguin", "鸭子": "duck", "鸭": "duck", "猫头鹰": "owl",
    "蜜蜂": "bee", "蜂": "bee", "蛇": "snake", "乌龟": "turtle", "龟": "turtle",
    "章鱼": "octopus", "鲸鱼": "whale", "鲸": "whale", "鲨鱼": "shark",
    "龙": "dragon", "恐龙": "trex", "霸王龙": "trex", "长颈龙": "sauropod",
    "马": "horse", "小马": "horse", "羊": "sheep", "绵羊": "sheep",
    "大象": "elephant", "象": "elephant", "独角兽": "unicorn",

    # ---- 食物 ----
    "香蕉": "banana", "葡萄": "grapes", "草莓": "strawberry", "西瓜": "watermelon",
    "汉堡": "burger", "汉堡包": "burger", "薯条": "fries", "寿司": "sushi",
    "甜甜圈": "donut", "饼干": "cookie", "啤酒": "beer",

    # ---- 交通 ----
    "轮船": "ship", "船": "ship", "火车": "train", "滑板车": "scooter",
    "骑车的人": "cyclist", "骑行": "cyclist",

    # ---- 自然 / 天气 ----
    "闪电": "lightning", "雷电": "lightning", "彩虹": "rainbow",
    "海浪": "wave", "波浪": "wave", "向日葵": "sunflower", "四叶草": "clover",
    "地球": "earth",

    # ---- 物品 ----
    "灯泡": "bulb", "手机": "phone", "电脑": "laptop", "笔记本电脑": "laptop",
    "游戏机": "gamepad", "手柄": "gamepad", "篮球": "basketball", "网球": "tennis",
    "奖杯": "trophy", "宝石": "gem", "钻石": "gem", "锁": "lock", "锁头": "lock",
    "包裹": "package", "快递": "package", "调色板": "palette", "工具": "tools",
    "齿轮": "gear", "闹钟": "alarm", "邮件": "mail", "信封": "mail",

    # ---- 人物 ----
    "人": "person", "婴儿": "baby", "宝宝": "baby", "超人": "hero",
    "忍者": "ninja", "公主": "princess", "跳舞的人": "dancer", "舞蹈": "dancer",
    "瑜伽": "yoga", "游泳的人": "swimmer", "游泳": "swimmer",
}



#: 语义上"只是修饰"，不算画面内容的词。命中别名后要把它们剥掉，看看还剩什么。
_FILLER = re.compile(
    r"正在|在|的|一个|一只|一条|一张|一幅|一匹|一头|一棵|一朵|一群|一片|"
    r"一|两|三|几|"
    r"只|个|条|张|幅|匹|头|棵|朵|群|片|"
    r"栋|颗|座|间|台|辆|把|支|枝|根|束|杯|碗|块|滴|缕|阵|场|声|"
    r"走路|走着|散步|跑|转|动|可爱|小|大|人|"
    r"游|飞|爬|走|水里|水中|空中|天上|"
    r"我|你|他|她|它|让|给|帮|画|绘|手绘|显示|看看|一下|吧|呢|啊|吗|"
    r"屏幕|上|里|中|了|是|要|想"
)


def find(description: str) -> Optional[str]:
    """
    在描述里找素材。**长别名优先**，否则「猫在跑」会先命中「猫」而不是更具体的。

    ⚠ 只认"这一句就是在说这个素材"，不认"素材是句子的一部分"：

        画一只猫            → cat      （除了修饰词，剩下的就是"猫"）
        画一只正在走路的猫    → cat
        画一个猫抓鱼         → None     ← 剩下"抓鱼"，说明是个复合场景，交模型
        画一个猫在跑步       → None

    否则用户说"画一个猫抓鱼"，屏上只会出现一只孤零零的猫 —— 比他原本说的还差。
    """
    low = description.lower()
    best: Optional[str] = None
    best_alias = ""
    for alias, name in ALIASES.items():
        if alias in low and len(alias) > len(best_alias):
            best, best_alias = name, alias
    if best is None:
        return None

    rest = low.replace(best_alias, "")
    rest = _FILLER.sub("", rest)
    rest = re.sub(r"[\s,，。.!！?？:：、\"“”'‘’]", "", rest)
    if re.search(r"[\u4e00-\u9fffA-Za-z]", rest):
        return None        # 还有别的内容 —— 这不是"画一只猫"，是"画个有猫的场景"
    return best


def render_frame(name: str, t: float, params: Optional[Dict] = None) -> bytes:
    c = Canvas()
    SPRITES[name](c, t, params or {})
    return c.pack()
