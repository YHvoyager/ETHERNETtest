# -*- coding: utf-8 -*-
"""
agent.py —— 把「你想要什么」翻译成 OLED 上的画面。

【这个 agent 到底在干什么】

一句话：
    你描述一个画面 -> LLM 写一段画图代码 -> 沙箱里逐帧执行 -> 每帧
    1024 字节通过 UDP 发给板子。

这条链里最关键的判断是：**让 LLM 写代码，而不是让 LLM 输出像素**。
如果让 LLM 直接吐 1024 个字节的位图，它得逐像素推演，又慢又容易画坏。
而写一段 for 循环调用 c.circle() 的代码，对它来说是最自然的事 ——
它训练时读过几百万行这种代码。

【为什么不用「动作库」模式】

早先的设计是：预置 eyes()、horse() 这些函数，LLM 只做意图分类，
匹配到哪个就播哪个。问题是**能力被写代码的人锁死了** —— 想要
「一只打哈欠的猫」，库里没有，就没办法。

现在的设计：LLM 现场写 draw(c, t, p)。我预置的 eyes/horse 降级成
**示例**（给 LLM 看，也给你看），不再是能力的边界。

【三层回退】

    --anim eyes                直接播内置动画，不碰 LLM（最快、最可靠）
    --code 文件.py             直接播你写好的代码，不碰 LLM
    "一只打哈欠的猫"            交给 LLM 写代码，写完编译进缓存

第三层失败时（没配 API key、网络不通、LLM 写错），自动退回第一层
播内置动画，不会黑屏。

【用法】

    python agent.py check                     检查板子通不通
    python agent.py list                      列出内置动画
    python agent.py eyes                      播内置动画
    python agent.py eyes --fps 15 --seconds 10
    python agent.py horse --ascii             先在终端看字符画，不发板子
    python agent.py "一双慢慢眨的眼睛"          让 LLM 写代码再播
    python agent.py --code my_anim.py         播自己的代码
    python agent.py render eyes -t 1.5 -o f.png  存成一帧图片

【LLM 配置】

    环境变量（任一）：
        DEEPSEEK_API_KEY        DeepSeek（默认，便宜且写代码强）
        OPENAI_API_KEY          OpenAI 兼容接口
        OLED_AGENT_API_KEY      自定义

    可覆盖：
        OLED_AGENT_BASE_URL     默认 https://api.deepseek.com
        OLED_AGENT_MODEL        默认 deepseek-chat

    没配 key 时不会报错退出 —— 只是"描述式"入口不可用，
    内置动画和 --code 照常工作。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from typing import Dict, List, Optional

# 允许 `python pc_agent/agent.py` 和 `python -m pc_agent.agent` 两种跑法
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import anim          # noqa: E402
import bitmap        # noqa: E402
import sprites       # noqa: E402
from canvas import Canvas   # noqa: E402
from proto import Board, BoardError, DEFAULT_HOST, DEFAULT_PORT  # noqa: E402
from sandbox import Renderer, SandboxError, self_test  # noqa: E402

# ---------------------------------------------------------------------------
# LLM 系统提示词 —— 这是整个 agent 里最像「训练」的部分
#
# 它做了什么：把 Canvas 的 API 讲清楚、给两个完整例子、明确禁止事项。
# 好的提示词比微调便宜一万倍：改一行字就能调整行为，不用重新训练。
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """你是一个为 128x64 单色 OLED 屏幕写动画的工程师。

用户会用中文描述他想要的画面，你输出一段 Python 代码。

## 硬性要求

1. 必须定义函数 `def draw(c, t, p):`
   - `c` 是画布对象（128 宽 x 64 高，原点在左上角，x 向右，y 向下）
   - `t` 是时间，单位秒，从 0 开始，浮点数
   - `p` 是参数字典，可能为空
2. 只输出代码，不要 markdown 代码块标记，不要解释文字。
3. 只能 import math 和 random。不要用任何别的库。
4. 不要读写文件、不要网络、不要 print。
5. 每一帧都从空白画布开始 —— **不要在函数外面存状态**。
   同一个 t 必须永远画出同一帧。
6. 画面要能被看清：OLED 只有 128x64，线条至少 1 像素，
   重要元素建议用 fill=True。

## 画布 API

坐标：(0,0) 左上角，(127,63) 右下角。

    c.clear(on=False)                        清屏，on=True 是全亮
    c.set(x, y, on=True)                     画一个点
    c.get(x, y) -> bool                       读一个点
    c.xor(x, y)                              翻转一个点（做闪烁）

    c.hline(x, y, w, on=True)                水平线
    c.vline(x, y, h, on=True)                垂直线
    c.line(x0, y0, x1, y1, on=True)          任意直线（1 像素宽）
    c.thick_line(x0, y0, x1, y1, w=2)        加粗直线（w=2/3/4，画主体轮廓用这个）
    c.rect(x, y, w, h, on=True)              空心矩形
    c.fill_rect(x, y, w, h, on=True)         实心矩形

    c.circle(cx, cy, r, on=True, fill=False)         圆
    c.ring(cx, cy, r, thickness=2)                   圆环（有厚度，画头/轮子/外壳）
    c.ellipse(cx, cy, rx, ry, on=True, fill=False)   椭圆
    c.polygon([(x,y), ...], on=True, fill=False)     多边形
    c.fill_polygon([(x,y), ...])                     实心多边形

    c.text(x, y, "HELLO", on=True)           画 ASCII 文字，6x8 字体
    c.blit(x, y, w, h, bits, on=True)        贴位图
    c.scroll(dx, dy)                         整体平移
    c.invert_rect(x, y, w, h)                反色一块

    math 可直接用 sin/cos/sqrt/pi，random 可用 randint/uniform。

## 画面质量（用户会直接评价"不好看"，这几条决定成败）

屏幕只有 128x64，**画得"像"比画得"细"重要得多**：

1. **先定构图再画细节**：主体放在中间，高度占 40~56 像素（别只占中间 20 像素），
   下方留 8 像素地面线，四周至少留 4 像素边距。
2. **轮廓用 `thick_line` 或 `fill_*`，不要用 1 像素光秃秃的线**：
   人物/物体的外形用 2~3 像素的粗线或实心块，**内部细节才用 1 像素**。
3. **剪影优先**：能用一个实心形状表达的部位（头、身体、轮子、太阳）就用
   `circle(fill=True)` / `fill_polygon()` 直接填实；不要用一堆细线去"勾"。
4. **别画细碎的小东西**：小于 4x4 像素的元素在屏上就是一团噪点。
5. **对称靠计算，不靠手写坐标**：用循环 `for i in range(n): x = cx + int(r*math.cos(...))`。
6. **动画要有明显位移**：腿摆 ±10 像素、扇叶转 30°、物体横移 40 像素 ——
   变化小于 3 像素用户根本看不出在动。
7. 整屏点亮率控制在 **15%~45%**：太少显得空、太满糊成一团。

## 两条硬性禁令（违反任一条，用户一定说"不好看"）

**禁令一：不许画贯穿全屏的线。**

`hline(0, y, 128)`、`vline(x, 0, 64)` 这种"从边到边"的线，会把画面切成栅栏、
或者切成上下两半。这是"糊成一团"的第一大来源 —— 实测过一版瀑布：
14 根等距竖线 + 一条通栏地面线，屏上看起来就是监狱铁窗，完全读不出"水"。

- 地面线、水平面、地平线：画 **60~100 像素就停**，两头各留 10 像素以上空白。
- 需要"很多条线"的题材（水流、雨、草、栏杆）：**最多 3~4 束**，
  每束宽 2~4 像素，**相邻两束的间距 ≥ 10 像素**。密而匀 = 栅栏，疏而有别才是画。
- 要表现"一片"而不是"一条"，用**长短不一的短线段**（5~20 像素）分层铺，
  不要用等长线条等距重复。

**禁令二：主体之外必须是空的。**

画完先自查留白，这是构图的一部分，不是"没画完"：

- 屏幕上必须有**整列全空 ≥ 8 列**、**整行全空 ≥ 4 行**。
  没有任何一列是空的，说明你把画面涂满了 —— 那是噪音，不是画。
- **单个实心形状最多占 1/8 屏**：`fill_polygon` / `fill_rect` / `circle(fill=True)`
  的宽和高都不要超过 **32 像素**。想画更大的东西，就用几个小块拼，或者只画轮廓。
  （实测：一条 `fill_polygon([(0,8),(40,20),...,(0,60)])` 的"山体"一次就吃掉 40% 的屏，
  整幅画立刻变成一块白饼 —— 这比画错形状更致命。）
- 山体、岩壁、大地这类"大块"**用 2~3 块实心小丘拼**（每块 ≤ 32x24，彼此相接成一条山脊），
  再用几处 `on=False` 挖空当裂纹。**不要一整块填实**（吃满屏），**也不要只描 1 像素边**
  （1-bit 屏上线稿几乎看不见）—— 小块实心是这个尺寸下的唯一正解。
- 最左 5 列、最右 5 列、最上 6 行默认不点（有理由的边框、墙、地平线除外）。
- 主体（或主体群）应该占点亮像素的大头，背景的点缀不许超过主体的 1/3。
- 想不好该不该点时，**不点**。空出来的一定比填满好看。

## 先用骨架函数（决定"像不像"的关键）

下面这些函数已经把"头 / 躯干 / 腿 / 尾巴"的比例摆对了。**画动物、人物、鸟、鱼时
必须优先用它们**，不要自己摆坐标 —— 你自己摆的坐标糊成一团是常态。

    draw_quadruped(c, cx, cy, size=1.0, head_up=1.0, long_ears=0.0, neck_len=1.0, tail_up=0.0)
        四足动物：躯干 + 头 + 四条腿 + 尾巴 + 耳朵 + 挖空的眼睛
          猫 / 狗 / 老虎 / 老鼠 / 狐狸：默认参数
          兔子：long_ears=1.0
          马 / 长颈鹿：neck_len=1.5, size=1.15
          牛 / 大象：size=1.2, head_up=0.9
          尾巴翘起来：tail_up=1.0

    draw_biped(c, cx, cy, size=1.0, head_r=9, arms=1.0)
        直立：人、企鹅、站立的熊、机器人

    draw_bird(c, cx, cy, size=1.0, wings=1.0)
        鸟 / 鸡 / 鸭：圆身 + 头 + 喙 + 翅膀 + 细腿

    draw_fish(c, cx, cy, size=1.0)
        鱼：椭圆身 + 三角尾 + 背鳍 + 眼睛

    add_stripes(c, x0, y0, x1, y1, gap=6, width=2, on=False)
        竖条纹（老虎、斑马）。**注意 `on=False` 是挖空**：在实心身上画白色条纹
        看不出来，必须挖掉才是条纹。同理身体内部的纹理都用挖空。

**用法**：先调骨架，再在骨架上加细节（嘴、耳内、脚趾、纹路、尾巴姿势）——
细节才用 1~2 像素的挖空 / 细线，骨架本身不用你重画。
动画就改骨架参数或 `cx`（如 `size = 1 + 0.06 * sin(t * 4)`），别自己挪每条腿。

**汽车、房子、咖啡杯这类没有骨架的**，才按下面的"图标式"自己拼。

例子（老虎 = 骨架 + 条纹 + 嘴）：

    def draw(c, t, p):
        cx = 64 + int(3 * math.sin(t * 2.0))
        draw_quadruped(c, cx, 34, size=1.1, tail_up=0.6)
        add_stripes(c, cx - 14, 28, cx + 14, 44, gap=6, width=2, on=False)
        c.hline(cx + 24, 31, 6, True)       # 嘴

## 画法：图标式极简（照着学，不要自由发挥）

目标不是"素描"，是**一眼认得的极简图标**（像手机图标、像贴纸）。判据只有一条：
**隔着两米看这块屏，能不能认出是什么东西。**

- 整幅画只有 **3~8 个形状**，每个形状至少 6x6 像素。多一个形状就多一分噪音。
- 只用这几种画法：`circle(..., True, True)`（实心圆）、`ellipse(..., True, True)`（实心椭圆）、
  `fill_polygon([...])`、`thick_line(..., w=3..6)`、`fill_rect(...)`。
  **不要**用 1 像素的 `line/hline/vline` 去勾轮廓 —— 那是"线稿"，屏上看不清。
- **主体必须是一整块连着的剪影**：头、身体、腿要重叠或相接，
  所有零件之间的空隙不要超过 1 像素。零件彼此分离是最常见的失败（看起来像散落的图块）。
- 细节最多两处：眼睛用 `circle(..., False, True)` 挖空两个洞；嘴用一条 5~8 像素的 `hline`。
- 想让内部"透气"就用 `on=False` 挖空（肚子、轮辐、窗），**不要**先描边再填色。
- 左右对称用 `cx ± n` 算，别手写两套坐标。
- 底部落在 y=58~60，顶部不低于 y=6，左右留 4 像素。

**比例（比形状更容易翻车）**：

- 头的大小约等于躯干的 **1/2**，压在躯干**前端上方**，和躯干重叠 1/3；
  头要明显高出躯干一个台阶，否则两者融成一个椭圆 —— 那就变成"一个蛋加两只耳朵"。
- 腿长 **≥ 10 像素**、宽 4~5，从躯干**底部**伸出去落到 y=58，不要从身体中间穿出来。
- 耳朵、角、翅膀这类特征部件 **≥ 8 像素**长、3~4 像素粗，因为小了就看不出来。

完整例子（企鹅 = 骨架 + 三处细节，点亮率约 22%）：

    def draw(c, t, p):
        sway = int(2 * math.sin(t * 2.0))
        draw_biped(c, 64 + sway, 30, size=1.0, arms=0.4)   # 身体/头/腿/翅已摆好
        c.ellipse(64 + sway, 40, 8, 12, False, True)       # 白肚子（挖空）
        c.fill_polygon([(60 + sway, 22), (68 + sway, 22), (64 + sway, 27)])  # 嘴

    def draw(c, t, p):
        cx = 64
        sway = int(2 * math.sin(t * 2.0))            # 整体轻轻晃
        c.ellipse(cx + sway, 40, 14, 18, True, True)   # 身体（实心）
        c.ellipse(cx + sway, 44, 9, 13, False, True)   # 肚子（挖空）
        c.circle(cx + sway, 22, 10, True, True)        # 头（和身体重叠）
        c.circle(cx + sway - 4, 21, 2, False, True)    # 左眼（挖空）
        c.circle(cx + sway + 4, 21, 2, False, True)    # 右眼
        c.fill_polygon([(cx + sway - 4, 28), (cx + sway + 4, 28), (cx + sway, 32)])  # 嘴
        c.thick_line(cx + sway - 8, 56, cx + sway - 12, 58, 4)   # 左脚
        c.thick_line(cx + sway + 8, 56, cx + sway + 12, 58, 4)   # 右脚

反例（**不要**这样，用户会说"不好看"）：一堆 1 像素细线、零件互不相连、
整屏涂满、画了十几处小细节。

**动物必须有腿**（`thick_line(..., w=4~5)`，从身体斜着落到 y=58）——
没有腿的动物在屏上就是一个"蛋"，用户第一眼认不出。
**特征部件不能省**：恐龙的背棘和长尾、兔子的长耳、大象的长鼻、鸟的翅膀、猫的耳朵。
画之前先在脑子里把主体拆成 3~6 个部件（躯干 / 头 / 腿 / 尾 / 特征），每个部件一个形状。

第二个例子（四足动物，注意腿是怎么落地的）：

    def draw(c, t, p):
        cx = 64
        bob = int(1 * math.sin(t * 4.0))
        c.ellipse(cx, 38 + bob, 22, 12, True, True)          # 躯干
        c.circle(cx + 22, 28 + bob, 9, True, True)           # 头（和躯干重叠）
        c.fill_polygon([(cx + 16, 22 + bob), (cx + 14, 12 + bob), (cx + 22, 20 + bob)])  # 耳朵
        c.circle(cx + 26, 27 + bob, 2, False, True)          # 眼（挖空）
        c.fill_polygon([(cx - 22, 32 + bob), (cx - 34, 26 + bob), (cx - 30, 38 + bob)])  # 尾巴
        for dx in (-14, -6, 8, 16):                          # 四条腿：从躯干底斜到地面
            c.thick_line(cx + dx, 46 + bob, cx + dx + 2, 58, 5)

## 中文文字（重要）

**显示中文必须用 draw_text()，不能用 c.text()。** c.text() 只有 ASCII 字库，
传中文会画出一堆问号或空白。

    draw_text(c, x, y, "你好")                     在 (x,y) 写中文，16x16 点阵
    draw_text(c, x, y, "温度 25", center=True)     可选水平居中（x 当作中心）
    draw_text(c, x, y, "你好", size=24)            可选字号（默认 16）

规则：
- **每个汉字占 16x16 像素**。128 宽一屏最多 8 个字，别写长句子。
- x 是左边缘（center=True 时是水平中心），y 是上边缘。
- 中英混排可以：「温度 25」这样一个字格里都能放下。
- 不要用 c.blit() 手动贴字 —— 计算点阵是 draw_text() 内部的事。
- **不要把 draw_text 当变量名**（它是函数），也别把 text 当变量名。
- 想让字更醒目：先用 c.fill_rect() 铺底，或者把字放大到 size=24/32。

## 例子 3：中文 + 动画

def draw(c, t, p):
    # 闪烁的提示文字，每 0.5 秒一次
    if (t % 1.0) < 0.5:
        draw_text(c, 64, 8, "正在充电", center=True)
    # 下面画一个跳动的电池格
    for i in range(4):
        c.rect(24 + i * 20, 36, 16, 14, True)
    level = int(t * 2) % 4 + 1
    c.fill_rect(24, 36, level * 20, 14, True)

## 例子 1：一只眨眼的眼睛

def draw(c, t, p):
    r = 20
    # 眨眼：每个周期前 10% 时间闭合
    phase = t % 4.0
    if phase < 0.4:
        blink = math.sin(phase / 0.4 * math.pi)
    else:
        blink = 0.0
    ry = max(1, int(r * (1.0 - blink * 0.9)))
    c.ellipse(64, 32, r, ry, True, False)
    if blink < 0.85:
        px = int(64 + 6 * math.sin(t * 1.3))
        c.circle(px, 32, 6, True, True)
        c.set(px - 2, 30, False)

## 例子 2：弹跳的球

def draw(c, t, p):
    y = 50 - abs(math.sin(t * 3.0)) * 35
    c.circle(int(64 + math.sin(t * 1.1) * 40), int(y), 8, True, True)
    c.hline(0, 58, 128, True)

## 现在，按用户的描述写代码。

只输出 Python 代码，从 `def draw` 开始。
"""


# ---------------------------------------------------------------------------
# LLM 客户端（不依赖任何 SDK，直接用标准库的 urllib 发 HTTP）
#
# 为什么不用 openai 这个包：少一个依赖，而且 DeepSeek / OpenAI /
# 本地 Ollama 的 /v1/chat/completions 接口是一样的。
# ---------------------------------------------------------------------------

class LLMError(RuntimeError):
    pass


def _is_local(base: str) -> bool:
    """base_url 指向本机？本机引擎（ninfer / Ollama / llama.cpp）不校验 Authorization。"""
    b = (base or "").lower()
    return ("127.0.0.1" in b) or ("localhost" in b) or ("0.0.0.0" in b)


def _llm_config() -> Dict[str, str]:
    """从环境变量里凑出一份配置。key 没配就抛错。"""
    base = os.environ.get("OLED_AGENT_BASE_URL", "https://api.deepseek.com")
    key = (os.environ.get("OLED_AGENT_API_KEY")
           or os.environ.get("DEEPSEEK_API_KEY")
           or os.environ.get("OPENAI_API_KEY")
           or "")
    # 本机引擎根本不看这个头，没必要逼用户去编一个假 key
    if not key and _is_local(base):
        key = "local"
    if not key:
        raise LLMError(
            "没有配置 API key。请设置环境变量 DEEPSEEK_API_KEY，例如：\n"
            "    set DEEPSEEK_API_KEY=sk-xxxx\n"
            "（没配也能用：--anim 播内置动画，--code 播你自己的代码）"
        )
    model = os.environ.get("OLED_AGENT_MODEL", "deepseek-chat")
    return {"key": key, "base": base.rstrip("/"), "model": model}


def _llm_timeout(default: float) -> float:
    """
    LLM 调用超时（秒）。

    【为什么必须能调】默认的 30s/60s 是按云端定的。本机小模型每秒只有
    15~20 token，写一段绘图代码要十几秒、偶尔还要二三十秒 —— 用云端默认值
    会被 `socket timeout` 误判成"模型挂了"，其实只是慢。

    环境变量 `OLED_AGENT_LLM_TIMEOUT` 覆盖；不设或填错就用调用方给的默认值。
    """
    raw = (os.environ.get("OLED_AGENT_LLM_TIMEOUT") or "").strip()
    if not raw:
        return default
    try:
        v = float(raw)
    except ValueError:
        return default
    return v if v > 0 else default


def _chat_url(base: str) -> str:
    """
    把 base_url 拼成完整的 chat/completions 地址。

    【为什么不能简单 base + "/v1/chat/completions"】

    不同厂商给出的 base_url 习惯不一样：

        DeepSeek    https://api.deepseek.com                  -> 要补 /v1/chat/completions
        OpenAI      https://api.openai.com                    -> 要补 /v1/chat/completions
        通义千问    https://dashscope.aliyuncs.com/compatible-mode/v1
                                                              -> 已经带 /v1，再补就 404
        智谱 GLM    https://open.bigmodel.cn/api/paas/v4       -> 版本号是 v4，不是 v1
        本地 Ollama http://localhost:11434/v1                  -> 带 /v1，且没有版本前缀

    所以规则是：**base 已经以 /v1（或 v2/v3/v4）结尾，就直接接
    /chat/completions；否则才补 /v1**。这样上面五种都能work，
    用户只填 base_url，不用记这个约定。
    """
    import re

    b = base.rstrip("/")
    # 已经是 .../v1 或 .../v4 这类版本路径结尾，不再补
    if re.search(r"/v\d+$", b):
        return b + "/chat/completions"
    return b + "/v1/chat/completions"


def _chat_text(messages, temperature: float, max_tokens: int,
               timeout: float, what: str) -> str:
    """
    发一次 chat/completions，返回第一个 choice 的正文。

    抽出来是因为工程里现在有两条 LLM 用途（写绘图代码 / 答学科问题），
    以前各写一份 urllib 调用，错误处理已经开始分叉了。
    """
    import urllib.error
    import urllib.request

    cfg = _llm_config()
    url = _chat_url(cfg["base"])
    body = {
        "model": cfg["model"],
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }

    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + cfg["key"],
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:400]
        raise LLMError("LLM 接口返回 %s：%s" % (e.code, detail)) from None
    except urllib.error.URLError as e:
        raise LLMError("连不上 LLM（%s）。检查网络和 %s" % (e.reason, url)) from None
    except Exception as e:  # noqa: BLE001
        raise LLMError("调用 LLM 出错：%s: %s" % (type(e).__name__, e)) from None

    try:
        text = payload["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise LLMError("LLM 返回的结构看不懂（%s）：%s"
                       % (what, json.dumps(payload)[:400])) from None

    return text


def ask_llm_for_code(description: str, timeout: float = None) -> str:
    """
    把用户的描述发给 LLM，拿回一段 draw() 代码。

    故意不重试：写代码失败时，让用户看到真实的错误比自动重试更有用
    （重试三次还是错，说明提示词或描述有问题，该改的是那些）。
    """
    if timeout is None:
        timeout = _llm_timeout(60.0)

    text = _chat_text(
        [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": description},
        ],
        temperature=0.7,
        max_tokens=2000,
        timeout=timeout,
        what="绘图代码",
    )

    return _strip_code_fence(text)


# ---------------------------------------------------------------------------
# 知识问答兜底
#
# 【为什么要它】`pc_agent/knowledge_db.json` 是离线四科知识库，命中就秒回、
# 不用模型。但它只覆盖写进去的那些主题 —— 用户问一个库里没有的概念，
# 以前只能回"知识库中没有找到匹配内容"。现在有了本机小模型，可以让它
# 补这一句，**离线、不花钱**。
#
# 提示词刻意压得很短：这模型每秒只有 ~18 token，答案写长了两件事都坏 ——
# 一是等 1 分钟，二是 128x64 的屏一页只放得下 4 行 × 8 个汉字。
# ---------------------------------------------------------------------------

KNOWLEDGE_PROMPT = """你是大学理工科助教。请用最短的话回答问题。

硬性要求：
1. 只输出中文正文，不要寒暄，不要重复问题，不要加标题。
2. 总共不超过 100 字，最多 3 行，每行不超过 18 字（答案要显示在 128x64 的小屏上）。
3. 结构：第一句给结论，第二句给一条关键公式或一个易错点。
4. 不要 Markdown（不要 #、*、-、`），公式用纯文本，例如 h(t)=e^-t*u(t)。
5. 问题不属于信号与系统、数字信号处理、普通物理、机器人数学时，
   只回一句：这个问题超出我的知识范围。
"""


def answer_knowledge(question: str, timeout: float = None) -> str:
    """让 LLM 答一个本地知识库没命中的问题，返回纯文本答案。"""
    if timeout is None:
        # 本机小模型答 100 字要约 8~15 秒，留足余量
        timeout = _llm_timeout(120.0)

    text = _chat_text(
        [
            {"role": "system", "content": KNOWLEDGE_PROMPT},
            {"role": "user", "content": question},
        ],
        temperature=0.3,
        max_tokens=400,
        timeout=timeout,
        what="知识问答",
    )

    return _strip_code_fence(text).strip()


def _strip_code_fence(text: str) -> str:
    """
    模型经常不听话，还是把代码包在 ```python 里。

    与其在提示词里反复强调，不如直接在这里剥掉 —— 提示词是软的，
    解析器是硬的。
    """
    t = text.strip()
    if not t.startswith("```"):
        return t
    lines = t.split("\n")
    # 去掉第一行的 ``` 或 ```python
    lines = lines[1:]
    # 去掉结尾的 ```
    while lines and lines[-1].strip() in ("```", ""):
        lines.pop()
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 渲染代码缓存 —— 这是「skill accumulation」的落地
#
# LLM 写成功一次的代码存到 disk，下次同一个描述直接用。
# 知识存在文件里，不在模型权重里。这就是"越用越好用"的实现方式。
# ---------------------------------------------------------------------------

CACHE_DIR = os.path.join(_HERE, "code_cache")


def _cache_path(description: str) -> str:
    import hashlib
    h = hashlib.sha1(description.strip().encode("utf-8")).hexdigest()[:12]
    safe = "".join(ch if ch.isalnum() else "_" for ch in description)[:32]
    return os.path.join(CACHE_DIR, "%s_%s.py" % (safe, h))


def load_cached(description: str) -> Optional[str]:
    path = _cache_path(description)
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    return None


def save_cached(description: str, code: str) -> str:
    os.makedirs(CACHE_DIR, exist_ok=True)
    path = _cache_path(description)
    with open(path, "w", encoding="utf-8") as f:
        f.write("# 描述：%s\n" % description)
        f.write(code)
    return path


_MOTION_WORDS = re.compile(r"动|转|跑|跳|飞|摇|摆|闪|流|飘|舞|眨|走|游|飘|落|升|吹|爆炸|烟")


def _ink_percent(frame: bytes) -> float:
    """这一帧点亮了多少比例（0~100）。"""
    ones = sum(bin(b).count("1") for b in frame)
    return ones * 100.0 / (len(frame) * 8.0)


def _composition_issue(code: str, description: str) -> Optional[str]:
    """
    渲染 3 帧，量一量构图合不合格，不合格就把"要改什么"回给模型。

    用户的评价是"画得不好看"，而不好看的主要成分其实可测量：
    整屏只点亮 5% 是"空得看不出画了什么"，超过 60% 是"糊成一团"，
    动画题材三帧几乎没差别是"根本没动"。这些不用人眼判断。
    """
    try:
        r = Renderer(code, timeout=2.0)
        f0 = r.render(0.0)
        f1 = r.render(0.5)
        f2 = r.render(1.0)
    except SandboxError:
        return None  # 编译/超时问题交给上游的编译检查报错，别在这里掩盖

    ink = _ink_percent(f0)
    if ink < 6.0:
        return ("整屏只点亮了 %.0f%%，太空了，屏上几乎看不出画的是什么。"
                "把主体放大到高度 40 像素以上、用实心形状或 thick_line(w=2~3) 加粗轮廓。"
                % ink)
    if ink > 62.0:
        return ("整屏点亮了 %.0f%%，糊成一团。留出背景，主体不要占满全屏，"
                "线条之间留 2 像素空隙。" % ink)

    if _MOTION_WORDS.search(description):
        moved = max(sum(1 for i in range(len(f0)) if f0[i] != f1[i]),
                    sum(1 for i in range(len(f0)) if f0[i] != f2[i]))
        if moved < 4:
            return ("这是动画题材，但 0 秒和 1 秒的画面几乎没有区别（只变了 %d 个字节），"
                    "看起来是静止的。让肢体/扇叶/物体的位移至少 8 像素。" % moved)
    return None


def _needs_skeleton(description: str) -> bool:
    """这句话描述的是不是动物/人物（该走骨架函数的题材）。"""
    return bool(re.search(
        r"猫|狗|虎|狮|熊|兔|鼠|狐|马|牛|羊|猪|象|鹿|猴|猿|企鹅|鸟|鸡|鸭|鹅|鱼|"
        r"龙|恐龙|人|男孩|女孩|宝宝|公主|忍者|超人|机器人|骑士",
        description))


def _uses_skeleton(code: str) -> bool:
    """这段代码有没有调用骨架函数。"""
    return any(k in code for k in ("draw_quadruped", "draw_biped",
                                   "draw_bird", "draw_fish"))


def code_for(description: str, use_cache: bool = True,
             verbose: bool = True) -> str:
    """拿到一段能用的代码：先查缓存，再问 LLM，最后验证一遍。"""
    if use_cache:
        cached = load_cached(description)
        if cached is not None:
            if verbose:
                print("[agent] 命中代码缓存：%s" % _cache_path(description))
            return cached

    if verbose:
        cfg = _llm_config()
        print("[agent] 让 %s 写代码……" % cfg["model"])
    code = ask_llm_for_code(description)

    # 拿到就立刻试跑 —— 晚了会发到板子上才发现是坏的
    try:
        Renderer(code, timeout=1.0).render(0.0)
    except SandboxError as e:
        first_error = e
        if verbose:
            print("[agent] 第一版跑不起来：%s" % e)
            print("[agent] 把报错原文回给模型，重写一版……")
        try:
            retry = ask_llm_for_code(
                description
                + "\n\n【上一版在渲染第 0 帧时报错，必须修掉再交】\n"
                + str(e)[:400]
            )
            Renderer(retry, timeout=1.0).render(0.0)
            code = retry
        except SandboxError:
            raise SandboxError(
                "LLM 写出的代码没能通过检查：%s\n\n--- 代码 ---\n%s"
                % (first_error, code)
            ) from None
        except Exception as e2:  # noqa: BLE001
            raise SandboxError(
                "LLM 写出的代码没能通过检查：%s（重写也失败：%s）\n\n--- 代码 ---\n%s"
                % (first_error, e2, code)
            ) from None

    # 骨架体检：动物/人物题材如果没调用骨架函数，几乎一定糊成一团 → 明确要求重画一版
    if _needs_skeleton(description) and not _uses_skeleton(code):
        if verbose:
            print("[agent] 这一版没走骨架函数，要求重画……")
        try:
            retry = ask_llm_for_code(
                "用骨架函数画：" + description
                + "\n\n【硬性要求】第一行就调用 draw_quadruped / draw_biped / "
                  "draw_bird / draw_fish 之一（例：draw_biped(c, 64, 30, size=1.0)），"
                  "然后只在这上面加细节（眼睛、嘴、脚、纹路）。"
                  "**不要自己写躯干和腿的坐标**。只输出代码。"
            )
            Renderer(retry, timeout=1.0).render(0.0)
            if _uses_skeleton(retry):
                code = retry
        except Exception as e:  # noqa: BLE001
            if verbose:
                print("[agent] 重画失败（%s），保留原版" % e)

    # 构图体检：不合格就带着具体问题再要一版（只重试一次，别让用户等太久）
    issue = _composition_issue(code, description)
    if issue is not None:
        if verbose:
            print("[agent] 这一版构图不合格：%s" % issue)
            print("[agent] 带反馈重写一版……")
        try:
            retry = ask_llm_for_code(
                description + "\n\n【上一版已判为不合格，必须按下面这条改】\n" + issue
            )
            Renderer(retry, timeout=1.0).render(0.0)
            if _composition_issue(retry, description) is None:
                code = retry
        except SandboxError as e:
            if verbose:
                print("[agent] 重写的那版更差（%s），保留第一版" % e)
        except Exception as e:  # noqa: BLE001
            if verbose:
                print("[agent] 重写失败（%s），保留第一版" % e)

    if use_cache:
        path = save_cached(description, code)
        if verbose:
            print("[agent] 代码已缓存：%s" % path)
    return code


# ---------------------------------------------------------------------------
# 播放循环
# ---------------------------------------------------------------------------

def _render_once(renderer, t: float, params: Dict) -> bytes:
    """渲染一帧，兼容两种调用者。

    play() 有两个入口，传进来的东西形状不一样：

    * 路径 A（内置动画 / --code 文件）：传的是**裸函数** fn(t, params) -> bytes
    * 路径 B（LLM 写的代码）：传的是 **Renderer 对象**，它自己管超时

    早先 play() 里写死了 renderer.render(t, params)，于是 --anim 一跑到第一帧
    就 `AttributeError: 'function' object has no attribute 'render'`。
    这个 bug 一直没暴露，是因为在此之前板子从来没有成功回过包 ——
    play() 根本没机会执行到渲染那一步。

    所以这里按"有没有 .render 方法"分派，两条路都走通。
    """
    fn = getattr(renderer, "render", None)
    if callable(fn):
        return fn(t, params)
    return renderer(t, params)


def play(renderer, board: Optional[Board], fps: float, seconds: float,
         params: Dict, seq: bool = True, stats_every: float = 0.0) -> None:
    """
    主循环：渲染 -> 发帧 -> 睡到下一帧的时间点。

    【为什么要"睡到下一帧的时间点"而不是 sleep(1/fps)】

    渲染 + 发送要花时间（哪怕只有 1 毫秒）。如果写成：

        while ...:
            render(); send(); time.sleep(1/fps)

    那实际周期是 1/fps + 渲染耗时，帧率会系统性偏低。正确写法是
    按绝对时间轴对齐：

        deadline = start + n/fps
        render(); send(); sleep(deadline - now)

    这样即使某一帧慢了，下一帧会自然赶上，平均帧率准确。

    【注意】

    这里发帧的速率**远高于板子能显示的速率**（I2C 100kHz 下整屏约
    11fps）。板子端 framebuf 的策略是"新帧直接覆盖暂存区"，
    所以多余帧只是被覆盖掉，不会积压。这比在 PC 端限速到 11fps 更好：
    PC 不知道自己发的包丢没丢，多发几个能让板子总是拿到最新画面。
    """
    start = time.time()
    frame_no = 0
    total = int(seconds * fps) if seconds > 0 else 0
    last_stats = 0.0

    try:
        while True:
            if total and frame_no >= total:
                break

            t = frame_no / fps
            try:
                frame = _render_once(renderer, t, params)
            except SandboxError as e:
                print("\n[agent] 渲染第 %d 帧失败：%s" % (frame_no, e))
                break

            if board is not None:
                board.send_frame(frame, seq=(frame_no & 0xFFFF) if seq else None)

            frame_no += 1

            # 进度显示
            if board is None:
                pass
            elif stats_every > 0 and time.time() - last_stats >= stats_every:
                last_stats = time.time()
                try:
                    print("[agent] %s" % board.fb_stat().strip())
                except BoardError:
                    print("[agent] 板子没回 FB? 统计（丢包或超时）")

            # 按绝对时间轴对齐
            deadline = start + frame_no / fps
            gap = deadline - time.time()
            if gap > 0:
                time.sleep(gap)

    except KeyboardInterrupt:
        print("\n[agent] 用户中断")
    finally:
        # 收拾干净：让板子停在最后一帧上，而不是刷了一半的状态
        pass

    elapsed = time.time() - start
    actual = frame_no / elapsed if elapsed > 0 else 0.0
    print("[agent] 共发 %d 帧，用时 %.1f 秒，实际 %.1f fps"
          % (frame_no, elapsed, actual))


# ---------------------------------------------------------------------------
# 命令行
# ---------------------------------------------------------------------------

def _cmd_check(args) -> int:
    """确认板子在、命令通道通、帧统计能读。"""
    print("[agent] 目标 %s:%d" % (args.host, args.port))
    with Board(args.host, args.port, timeout=args.timeout) as b:
        try:
            print("  PING     -> %s" % b.ping().strip())
        except BoardError as e:
            print("  PING     -> 失败：%s" % e)
            print("\n排查顺序：网线 -> 板子串口有没有 [LINK] UP -> "
                  "ping %s -> Windows 防火墙" % args.host)
            return 1
        for name, fn in (("INFO", b.info), ("FB?", b.fb_stat),
                         ("OLED STAT", b.oled_stat)):
            try:
                print("  %-9s-> %s" % (name, fn().strip()))
            except BoardError as e:
                print("  %-9s-> 失败：%s" % (name, e))
    return 0


def _cmd_list(args) -> int:
    print("内置动画（用 --anim 名字 播放）：")
    for name in sorted(anim.ANIMS):
        doc = (anim.ANIMS[name].__doc__ or "").strip().split("\n")[0]
        print("  %-10s %s" % (name, doc))
    print("\n也可以直接描述你要什么，让 LLM 现场写：")
    print('  python agent.py "一双慢慢眨的眼睛"')
    return 0


def _resolve_code(args) -> Optional[str]:
    """按优先级决定用哪段代码：--code 文件 > 描述 > None（用内置动画）。"""
    if args.code:
        with open(args.code, "r", encoding="utf-8") as f:
            return f.read()
    if args.text:
        return code_for(" ".join(args.text),
                        use_cache=not args.no_cache)
    return None


def _make_renderer(args) -> tuple:
    """
    返回 (render 可调用对象, 说明字符串)。

    render 的签名统一成 render(t, params) -> bytes，这样 play() 不用
    关心背后是内置动画还是沙箱代码。
    """
    # 描述里是素材库画过的题材就直接用，别让模型现写（它画得丑，还慢 20 秒）。
    # ⚠ 必须在 _resolve_code() 之前判：那一步会直接把描述丢给模型。
    if args.text and not args.code and not args.anim:
        name = sprites.find(" ".join(args.text))
        if name:
            print("[agent] 命中素材库：%s（手工画的画面，不走模型）" % name)
            fn = anim.get(name)
            return (lambda t, p: _render_named(fn, t, p)), "素材库 %s" % name

    code = _resolve_code(args)

    if code is not None:
        renderer = Renderer(code, timeout=args.render_timeout)
        return (lambda t, p: renderer.render(t, p)), "沙箱代码"

    if args.anim:
        name = args.anim
        fn = anim.get(name)          # KeyError 会让 main 报清楚
        return (lambda t, p: _render_named(fn, t, p)), "内置动画 %s" % name

    raise SystemExit("要么给 --anim 名字，要么给一段描述文字，要么给 --code 文件。")


def _render_named(fn, t: float, params: Dict) -> bytes:
    c = Canvas()
    fn(c, t, params)
    return c.pack()


def _cmd_render(args) -> int:
    """渲染一帧存成 PNG，或者打到终端看字符画。不发板子。"""
    fn, _ = _make_renderer(args)
    frame = fn(args.at, {})

    if args.ascii_ or not args.output:
        c = Canvas()
        c.gfx = bytearray(frame)
        print(c.to_ascii())
        if not args.output:
            return 0

    if args.output:
        _save_png(frame, args.output)
        print("[agent] 已写出 %s" % args.output)
    return 0


def _save_png(frame: bytes, path: str, scale: int = 4) -> None:
    """
    把一帧存成 PNG（默认放大 4 倍，不然 128x64 太小看不清）。

    scale=1 存出来就是屏上的真实观感，调图时先用它看真实效果，再用 4 倍看细节，
    不然容易"4 倍看着还行、上板糊成一团"。

    故意不依赖 Pillow：手写 PNG 只需要 zlib + struct，标准库就够。
    少一个依赖，环境坏掉的概率就少一分。
    """
    import struct
    import zlib

    w, h = 128 * scale, 64 * scale
    raw = bytearray()
    for y in range(h):
        raw.append(0)  # 每行的 filter 字节
        sy = y // scale
        for x in range(w):
            sx = x // scale
            bit = (frame[(sy >> 3) * 128 + sx] >> (sy & 7)) & 1
            v = 255 if bit else 0
            raw += bytes((v, v, v))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    png = b"\x89PNG\r\n\x1a\n"
    png += chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(bytes(raw), 9))
    png += chunk(b"IEND", b"")

    with open(path, "wb") as f:
        f.write(png)


# 常见厂商的兼容端点，--envcheck 里列出来给用户抄
_KNOWN_ENDPOINTS = {
    "deepseek": ("https://api.deepseek.com", "deepseek-chat"),
    "openai":   ("https://api.openai.com", "gpt-4o-mini"),
    "qwen":     ("https://dashscope.aliyuncs.com/compatible-mode/v1",
                 "qwen-plus"),
    "zhipu":    ("https://open.bigmodel.cn/api/paas/v4", "glm-4-flash"),
    "ollama":   ("http://localhost:11434/v1", "qwen2.5:7b"),
}


def _cmd_envcheck() -> int:
    """只检查 LLM 环境是否就绪，不发任何网络请求到板子。"""
    for name in ("OLED_AGENT_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY"):
        v = os.environ.get(name, "")
        print("  %-20s %s" % (name, ("已设置 (" + v[:6] + "..." + ")")
                              if v else "未设置"))
    base = os.environ.get("OLED_AGENT_BASE_URL", "https://api.deepseek.com")
    model = os.environ.get("OLED_AGENT_MODEL", "deepseek-chat")
    print("  %-20s %s" % ("base_url", base))
    print("  %-20s %s" % ("model", model))
    print("  %-20s %s" % ("最终请求地址", _chat_url(base)))

    # 常见的国产兼容端点，方便对照着填
    print("\n换厂商的话，设这两个环境变量就行：")
    for name, (b, m) in _KNOWN_ENDPOINTS.items():
        print("  %-10s base=%s" % (name, b))
        print("  %-10s model=%s" % ("", m))

    try:
        _llm_config()
        print("\n[agent] API key 就绪，可以让 LLM 写代码了。")
        return 0
    except LLMError as e:
        print("\n[agent] %s" % e)
        return 1


def _cmd_sandbox_test() -> int:
    """只跑沙箱自检，不联网、不碰 LLM、不需要 API key。"""
    ok, total = self_test()
    print("[agent] 沙箱自检：%d/%d 拦住" % (ok, total))
    if ok != total:
        print("[agent] ⚠ 沙箱有漏，先别让 LLM 写代码")
        return 1
    return 0


def _cmd_play(args) -> int:
    fn, what = _make_renderer(args)

    board = None
    if not args.ascii_ and not args.dry:
        board = Board(args.host, args.port, timeout=args.timeout)
        try:
            print("[agent] PING -> %s" % board.ping().strip())
        except BoardError as e:
            print("[agent] 板子没回 PING：%s" % e)
            print("[agent] 用 --ascii 可以只在终端看效果，不发板子。")
            board.close()
            return 1

    if args.ascii_:
        # 终端里按帧画字符画。用 \033[H 把光标移回左上角，实现"原地刷新"。
        print("\033[2J", end="")   # 清屏
        start = time.time()
        total = int(args.seconds * args.fps) if args.seconds > 0 else 0
        n = 0
        while not total or n < total:
            t = n / args.fps
            frame = fn(t, {})
            c = Canvas()
            c.gfx = bytearray(frame)
            sys.stdout.write("\033[H")
            sys.stdout.write("t=%.2fs  frame=%d  (%s)\n" % (t, n, what))
            sys.stdout.write(c.to_ascii())
            sys.stdout.write("\n")
            sys.stdout.flush()
            n += 1
            gap = (start + n / args.fps) - time.time()
            if gap > 0:
                time.sleep(gap)
        return 0

    if args.dry:
        frame = fn(0.0, {})
        print("[agent] --dry：渲染了 1 帧 %d 字节，没有发送" % len(frame))
        return 0

    print("[agent] 播放：%s，%g fps，%s"
          % (what, args.fps,
             "无限" if args.seconds <= 0 else "%.0f 秒" % args.seconds))
    print("[agent] Ctrl+C 停止")
    play(fn, board, fps=args.fps, seconds=args.seconds,
         params={}, seq=not args.no_seq, stats_every=args.stats)
    if board is not None:
        board.close()
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="agent",
        description="用自然语言控制 STM32 板子上的 OLED 显示",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("【用法】")[1].split("【LLM 配置】")[0]
        if "【用法】" in __doc__ else None,
    )
    ap.add_argument("text", nargs="*",
                    help="描述你想要的画面，例如 \"一双会动的眼睛\"")
    ap.add_argument("--host", default=DEFAULT_HOST,
                    help="板子 IP（默认 %s）" % DEFAULT_HOST)
    ap.add_argument("--port", type=int, default=DEFAULT_PORT,
                    help="板子 UDP 端口（默认 %d）" % DEFAULT_PORT)
    ap.add_argument("--timeout", type=float, default=1.0,
                    help="UDP 超时秒数（默认 1.0）")

    ap.add_argument("--anim", "-a", default=None,
                    help="播内置动画，名字见 --list")
    ap.add_argument("--code", "-c", default=None,
                    help="播一个 .py 文件里的 draw(c,t,p)")
    ap.add_argument("--list", "-l", action="store_true",
                    help="列出内置动画")
    ap.add_argument("--check", action="store_true",
                    help="检查板子连通性")
    ap.add_argument("--render", action="store_true",
                    help="只渲染一帧，不播放（配 -t / -o）")
    ap.add_argument("--test", action="store_true",
                    help="只跑沙箱自检")
    ap.add_argument("--envcheck", action="store_true",
                    help="检查 LLM 环境变量/API key 是否配好")

    ap.add_argument("--fps", type=float, default=20.0,
                    help="发送帧率（默认 20）")
    ap.add_argument("--seconds", "-s", type=float, default=0.0,
                    help="播放多少秒，0 表示一直播（默认 0）")
    ap.add_argument("--at", "-t", type=float, default=1.0,
                    help="--render 时取哪个时刻的帧（默认 1.0）")
    ap.add_argument("--output", "-o", default=None,
                    help="--render 时把帧写成 PNG")
    ap.add_argument("--ascii", dest="ascii_", action="store_true",
                    help="只在终端画字符画，不发板子")
    ap.add_argument("--dry", action="store_true",
                    help="渲染但不发送，也不画字符画")
    ap.add_argument("--no-seq", action="store_true",
                    help="发帧不带序号（默认带，用于抗乱序）")
    ap.add_argument("--stats", type=float, default=0.0,
                    help="每隔几秒打印一次 FB? 统计（默认不打）")
    ap.add_argument("--no-cache", action="store_true",
                    help="不让 LLM 用缓存，强制重新生成代码")
    ap.add_argument("--render-timeout", type=float, default=1.0,
                    help="单帧渲染超时秒数（默认 1.0）")

    args = ap.parse_args(argv)

    if args.list:
        return _cmd_list(args)
    if args.check:
        return _cmd_check(args)
    if args.render:
        return _cmd_render(args)
    if args.test:
        return _cmd_sandbox_test()
    if args.envcheck:
        return _cmd_envcheck()

    return _cmd_play(args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except (SandboxError, LLMError) as e:
        print("\n[agent] 出错：%s" % e, file=sys.stderr)
        sys.exit(2)
