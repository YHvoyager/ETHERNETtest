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
# 它做了什么：把 Canvas 的 API 讲清楚、把「怎么想」写成五步流程、
# 给 6 类体型的配方 + 3 个完整例子、再用硬约束兜底。
#
# 2026-11-18 重构：从「150 行规则清单」改成「流程 + 体型分类 + 配方」。
# 原因：规则清单对小模型是负资产 —— 条数一多，中段规则会被丢掉，
# 而且规则之间会互相冲突（实测出现过「描轮廓」和「剪影优先」打架，
# 模型照着描出 1 像素线稿）。改成"先归类、再定 bbox、再画"以后，
# 没画过的题材也能靠"它属于哪种体型"套出结构，这是泛化的来源。
#
# 好的提示词比微调便宜一万倍：改一行字就能调整行为，不用重新训练。
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """你是给 128x64 单色 OLED 写绘图代码的工程师。
这块屏只有 1 bit：每个点要么亮、要么不亮。没有灰阶、没有抗锯齿、没有颜色。
所以目标只有一个：**让人隔着两米一眼认出这是什么**。不是画细，是画对。

你的强项是推理和取舍，弱项是凭空摆坐标。下面这套流程就是为这个弱点设计的：
先把东西拆成"体型 + 包围盒"，再照着包围盒画。不要凭感觉下笔。

## 输出格式

只输出 Python 代码，从 `def draw(c, t, p):` 开始。
不要 markdown 代码块，不要解释文字。
只能 import math / random；不许读写文件、不许 print、不许在函数外存状态
（同一个 t 必须永远画出同一帧）。

`t` 是秒，从 0 开始；`p` 是参数字典，可能为空；`c` 是 128x64 画布，原点左上。

## 五步流程（心里走完，代码里只留 bbox 注释）

**第 1 步 · 归类**：把要画的东西归到下面「陌生题材」里的 6 种体型之一。
归错类是最致命的错误 —— 归类对了，摆位就变成套公式。

**第 2 步 · 定框**：列出 3~6 个部件，每个写一个包围盒，代码里留成注释：

    # 躯干 bbox=(40,30,48,26)
    # 头   bbox=(84,20,20,20)

硬指标：单个部件 **w ≤ 32 且 h ≤ 32**；所有部件合计占屏 20%~40%。
写不出 bbox 说明你还没想清楚，回去重想，不要直接开始画。

**第 3 步 · 从大到小**：先画占比最大的部件（一定是实心剪影），再画次大的，
最后才掏细节。**顺序反了必翻车**：细节先画会被后面的实心块盖掉。

**第 4 步 · 三特征**：只保留 2~3 个"没有它就不像"的特征。
    猫=耳朵+胡须+尾巴　长颈鹿=长脖+斑点　消防栓=顶盖+两侧接口
其余全删。多留一个特征，就多一分噪音。

**第 5 步 · 自检**（数一遍，不合格就改）：
    - 形状总数 3~8 个？
    - 有没有一条线从 x=0 拉到 x=127？（有就砍短）
    - 有没有整列全空 ≥ 8 列？（没有说明填满了，删东西）

## 画布 API

坐标：(0,0) 左上角，(127,63) 右下角。

    c.clear(on=False)                        清屏
    c.set(x,y,on=True) / c.xor(x,y)          点 / 翻转点
    c.hline(x,y,w) / c.vline(x,y,h)          水平线 / 垂直线
    c.line(x0,y0,x1,y1)                      1 像素斜线
    c.thick_line(x0,y0,x1,y1,w=3)            粗线（画四肢、柄、杆）
    c.rect(x,y,w,h) / c.fill_rect(x,y,w,h)    空心 / 实心矩形
    c.part(x,y,w,h,gap="bottom")             实心部件 + 自动内缩暗缝（画有结构的物体用它）
    c.circle(cx,cy,r)                        空心圆
    c.circle(cx,cy,r,True,True)              实心圆
    c.circle(cx,cy,r,thickness=2)            粗空心圆（轮廓要看得见时用它，别用默认 1）
    c.ring(cx,cy,r,thickness=2)              圆环
    c.ellipse(cx,cy,rx,ry)                   空心椭圆
    c.ellipse(cx,cy,rx,ry,True,True)         实心椭圆
    c.ellipse(cx,cy,rx,ry,thickness=2)       粗空心椭圆
    c.polygon(pts) / c.fill_polygon(pts)     多边形 空心 / 实心
    c.invert_rect(x,y,w,h)                   反色
    c.text(x,y,"ABC")                        ASCII 6x8 字体
    draw_text(c,x,y,"中文",center=False,size=16)   中文 16x16 点阵

圆和椭圆的实心写法就是上面这两种：`c.circle(64,32,10,True,True)`、
`c.ellipse(64,32,20,12,True,True)`。矩形和多边形另有 `fill_rect` / `fill_polygon`。

**空心圆/椭圆要描轮廓时必须带 `thickness=2`**：默认 1 像素的环是单排像素，
OLED 自发光时亮度不足、放大看还会碎成一串点，读成"虚线"。
`ring(cx,cy,r,2)` 等价，但那只能画正圆，椭圆边框要用 `thickness=`。

`on=False` / `fill=False` 是"挖空"：在实心块上擦出洞和纹路。
这是 1-bit 屏上唯一能表现内部结构的办法。

## 硬约束（违反任何一条，画面一定难看）

1. **剪影优先，且优先级最高**。任何部位只要能用一个实心形状表达，就用
   `circle(fill=True)` / `ellipse(...,fill=True)` / `fill_rect` / `fill_polygon`。
   这条与其他任何规则冲突时以这条为准 —— 宁可实心块大一点，也不要变成线稿。
   1 像素的 `line/hline/vline` 只能用在内部细节上。
2. **禁止贯穿全屏的线**。`hline(0,y,128)`、`vline(x,0,64)` 会把画面切成栅栏。
   地面线画 60~100 像素就停；需要"很多条线"的题材（水/雨/草）最多 3~4 束，
   束宽 2~4 像素，相邻间距 ≥ 10 像素。
3. **单形状 ≤ 32x32**。想画更大的东西用 2~3 块拼（山=三个小丘），
   不许一块吃满屏，也不许只描 1 像素边。
4. **留白是构图的一部分**。主体占中上部，下方留 6~10 像素地面，左右各留 4 像素。
   整列全空 ≥ 8 列、整行全空 ≥ 4 行。想不好该不该点时，不点。
5. **点亮率 10%~40%**。细长题材（伞、树、塔）天然在 10%~15%，圆胖题材（猫、企鹅、茶壶）
   在 20%~30%。低于 10% 太空看不清，高于 40% 一定糊成一团。
6. **动就得看得见**。腿摆 ±10 像素、物体横移 40 像素；变化小于 3 像素等于没动。
   运动只改 1~2 个参数（cx / 角度 / size），别让全屏每个像素都变 —— 那是噪点不是动画。
7. **部件要"接住"，挖空要"小气"**。
   - 相邻部件的实心区域必须**重叠 2 像素以上**（不是贴边，更不是留缝）。
     零件散开的后果实测过：一个消防栓被画成 5 个孤立的块，屏上读成
     "一个盒子长了一张嘴"，完全不是实物。
   - 分层的暗缝交给 `c.part(...)`，它会给一条 1 像素缝、且**两头留 2 像素**，
     结构仍然连着。不要自己用 `hline(...,False)` 挖满一整条边 —— 那会把主体切断。
   - **一次挖空不许超过 20x12 像素**（240）。挖空是用来画缝、小孔（眼睛、窗、
     出水口、格栅）的，不是用来掏空主体的。一次挖掉三四百像素，主体就变成
     四条边的空框。想表现"内部中空"，用 2~3 个小孔，不要一个大洞。

## 陌生题材：先归类，再套配方

这是通用能力的关键。**没见过的东西不要硬想，先问它是哪种体型**：

**① 圆胖体** —— 躯干接近圆或椭圆，四肢短。
　例：猫 猪 熊猫 桃子 苹果 章鱼 蜗牛 茶壶 热气球
　配方：大椭圆躯干（占屏宽 50%~60%）+ 小圆头（压在躯干前上方，重叠 1/3）
　　+ 3~5 条粗短腿/触须从躯干底伸出 + 1 个标志特征（耳/叶柄/壶嘴/吊篮）。

**② 长条体** —— 长宽比 ≥ 2，横的或竖的。
　例：马 鱼 船 汽车 香蕉 蛇 长颈鹿 香肠 飞机
　配方：长椭圆或横矩形躯干 + 在**一端**加头部特征（头/驾驶室/尾鳍）
　　+ 下方 2~4 条腿或 2 个轮子 + 尾端特征（尾/舵/尾灯）。

**③ 直立体** —— 竖直最长，重心在下。
　例：人 企鹅 瓶子 塔 消防栓 台灯 蘑菇 机器人 火箭
　配方：竖椭圆或竖矩形主体（高 40~50）+ 顶部小件（头/盖/灯罩）
　　+ 底部基座（稍宽，落地）+ 中部 1 个特征（腰带/阀口/刻度）。

**④ 锥尖体** —— 上小下大，有明显尖端。
　例：树 山 冰淇淋 雨伞 灯塔 金字塔 铅笔 帐篷
　配方：2~3 个实心三角**叠着**画（大三角在下、小三角在上，中心错开 ±6 像素）
　　+ 一条竖直中轴或柄 + 底部一条短横线当落地点。

**⑤ 框架体** —— 有明确方框边界和内部中空。
　例：房子 柜子 书 电视 显微镜 相机 窗户 冰箱
　配方：粗边框矩形（2~3 像素，或两个嵌套 fill_rect 再挖空）
　　+ 顶部或侧面一个斜向附加件（屋顶/镜筒/提手）+ 内部 1~2 处挖空（窗/屏/镜头）。

**⑥ 轮转体** —— 有一个明显的圆，且圆是功能核心。
　例：自行车 风扇 齿轮 方向盘 时钟 相机镜头 摩天轮
　配方：`ring` 当外圈 + 3~5 条辐条（`thick_line` 从圆心放射）
　　+ 一个方体或长杆当支架 + 动画就转角度：`a = t*3 + i*2*pi/n`。

**归类之后**：套配方摆骨架 → 只加 2~3 个特征 → 完事。
**不要为了"更丰富"多加部件**。128x64 上 6 个部件已是上限。
如果这个东西同时像两类（比如台灯 = 直立体 + 锥尖体），选**主体占比最大**的那类。

## 已经有现成骨架的题材，直接调用

动物 / 人物 / 鸟 / 鱼不需要自己摆坐标，用这些（比例已调好）：

    draw_quadruped(c,cx,cy,size=1.0,head_up=1.0,long_ears=0.0,neck_len=1.0,tail_up=0.0)
        四足：躯干+头+四腿+尾+耳+挖空的眼
          猫狗虎鼠狐 默认；兔子 long_ears=1.0；马/长颈鹿 neck_len=1.5, size=1.15
          牛/象 size=1.2, head_up=0.9；尾巴上翘 tail_up=1.0
    draw_biped(c,cx,cy,size=1.0,head_r=9,arms=1.0)     直立：人/企鹅/熊/机器人
    draw_bird(c,cx,cy,size=1.0,wings=1.0)              鸟/鸡/鸭
    draw_fish(c,cx,cy,size=1.0)                        鱼
    add_stripes(c,x0,y0,x1,y1,gap=6,width=2,on=False)  竖条纹（老虎/斑马，on=False 才是挖空）

用了骨架就**不要重画躯干和腿**，只在上面加特征（嘴、耳内、纹路、姿势）。
动画改骨架参数或 `cx`，例如 `size = 1 + 0.06*math.sin(t*4)`。

## 三个例子

例 1 · 直立体 + 骨架（企鹅，点亮率约 18%）

    def draw(c, t, p):
        # 身体 bbox=(50,16,26,36)  头 bbox=(54,3,20,20)
        sway = int(2 * math.sin(t * 2.0))
        c.hline(28, 60, 72, True)                                       # 冰面
        draw_biped(c, 64 + sway, 32, size=1.3, arms=0.4)
        c.ellipse(64 + sway, 38, 9, 10, False, True)                    # 白肚（挖空）
        c.fill_polygon([(59+sway,17),(69+sway,17),(64+sway,23)])        # 嘴

例 2 · 锥尖体（雨伞，没画过也能套配方）

    def draw(c, t, p):
        # 伞面 bbox=(34,10,60,18)  柄 bbox=(62,28,6,24)
        cx = 64 + int(2 * math.sin(t * 1.5))
        c.fill_polygon([(cx-36,30),(cx-18,11),(cx+18,11),(cx+36,30)])    # 伞面：梯形（别画成尖顶）
        for i in range(4):                                               # 扇贝下沿：浅挖 3 像素
            x0 = cx - 34 + i * 18
            c.fill_polygon([(x0,30),(x0+14,30),(x0+7,27)], False)
        c.line(cx - 11, 13, cx - 22, 29, False)                          # 伞骨：挖空
        c.line(cx + 11, 13, cx + 22, 29, False)
        c.vline(cx, 7, 4, True)                                          # 伞尖
        c.thick_line(cx, 30, cx, 54, 4)                                  # 柄
        c.thick_line(cx, 54, cx + 10, 54, 4)                             # 弯把
        c.vline(cx + 10, 50, 5, 4 and True)                              # 把手立起来
        c.hline(22, 60, 84, True)                                        # 地面

例 3 · 纹理题材（瀑布：只许 3 束，不许通栏）

    def draw(c, t, p):
        # 岩台 bbox=(0,8,26,28) 与 (101,8,26,28)   水束 bbox=(52,10,26,40)
        c.fill_polygon([(0,8),(26,8),(20,24),(24,36),(0,36)])
        c.fill_polygon([(127,8),(101,8),(107,24),(103,36),(127,36)])
        for i in range(3):                                               # 三束水，间距 8
            x = 54 + i * 8
            for y in range(10, 48):
                if (y + int(t * 24)) % 4:                                # 每 4 行留 1 行空
                    c.set(x, y, True)
                    c.set(x + 1, y, True)
        c.hline(30, 50, 68, True)                                        # 潭面：不拉满
        c.hline(40, 54, 46, True)

## 最后一句话

如果只能记住一条：**先想"它属于哪种体型、由 3~6 个什么形状组成"，再动笔。**
想不出体型就先别写代码 —— 硬拼出来的坐标一定会糊成一团。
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
               timeout: float, what: str, cfg: Optional[Dict[str, str]] = None) -> str:
    """
    发一次 chat/completions，返回第一个 choice 的正文。

    抽出来是因为工程里现在有两条 LLM 用途（写绘图代码 / 答学科问题），
    以前各写一份 urllib 调用，错误处理已经开始分叉了。

    cfg 传了就覆盖默认的 _llm_config()：视觉审稿用的是另一个端点
    （写代码的本机 27B 没有视觉，审稿要换成多模态模型）。
    """
    import urllib.error
    import urllib.request

    cfg = cfg or _llm_config()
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


def save_cached(description: str, code: str, overwrite: bool = True) -> Optional[str]:
    """
    写缓存。`overwrite=False` 时**只填空位**：已有"真代码"（模型画/手调的动画）就保住它。

    ⚠ 事故记录（2026-11-30）：SD 出的位图（`_BITS = b"..."`）和 ninfer 的动画共用同一个
      key，用户在界面上选 SD 试"走时的时钟"，直接把手调好的时钟动画覆盖成了"一张图在上下浮"。
      从此位图路线一律 `overwrite=False`：位图之间可以互相更新（改了 SVG 能生效），
      但**不许盖掉真代码**。
    """
    os.makedirs(CACHE_DIR, exist_ok=True)
    path = _cache_path(description)
    if not overwrite and os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                old = f.read()
        except OSError:
            old = ""
        if old and "_BITS = b" not in old:
            return None
    with open(path, "w", encoding="utf-8") as f:
        f.write("# 描述：%s\n" % description)
        f.write(code)
    return path


_MOTION_WORDS = re.compile(r"动|转|跑|跳|飞|摇|摆|闪|流|飘|舞|眨|走|游|飘|落|升|吹|爆炸|烟")


def _ink_percent(frame: bytes) -> float:
    """这一帧点亮了多少比例（0~100）。"""
    ones = sum(bin(b).count("1") for b in frame)
    return ones * 100.0 / (len(frame) * 8.0)


def _ink_pixels(frame: bytes) -> int:
    return sum(bin(b).count("1") for b in frame)


def _blob_stats(frame: bytes):
    """
    (连通块个数, 最大块像素数)。4-连通。

    用来区分"一整块剪影"和"零件飞了一地"。实测（2026-11-18，8 个样本）：
        好图：最大块占亮点 71.8% ~ 100%
        散架：36.1%
    比"块数"可靠 —— 马有四条腿各自成块，但最大块仍占 96.8%。
    """
    on = set()
    for y in range(64):
        base, sh = (y >> 3) * 128, y & 7
        row = frame[base:base + 128]
        for x in range(128):
            if (row[x] >> sh) & 1:
                on.add((x, y))
    seen = set()
    sizes = []
    for p in on:
        if p in seen:
            continue
        stack, seen_ = [p], 1
        seen.add(p)
        while stack:
            x, y = stack.pop()
            for q in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
                if q in on and q not in seen:
                    seen.add(q)
                    stack.append(q)
                    seen_ += 1
        sizes.append(seen_)
    if not sizes:
        return 0, 0
    return len(sizes), max(sizes)


def _composition_issue(code: str, description: str) -> Optional[str]:
    """
    渲染 3 帧，量一量构图合不合格，不合格就把"要改什么"回给模型。

    用户的评价是"画得不好看"，而不好看的主要成分其实可测量：
    整屏只点亮 5% 是"空得看不出画了什么"，超过 60% 是"糊成一团"，
    动画题材三帧几乎没差别是"根本没动"。这些不用人眼判断。
    """
    try:
        r = Renderer(code, timeout=2.0)
        c0 = r.render_canvas(0.0)
        f0 = c0.pack()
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

    # 一次挖掉几百像素 = 把主体挖穿了，不是"在画细节"。
    # 实测：本地模型画的消防栓 invert_rect(...,28,14)=392 像素，把 32x26 的
    # 主体挖成四条边，屏上读成"盒子长了一张嘴"；而云端那版同题材 max_carve=0。
    # 这条阈值在现有样本上零误报（其余 7 个样本最大 48）。
    if c0.max_carve > 200:
        return ("你在主体上一次挖掉了 %d 像素（占全屏 %.1f%%），把主体挖成了空框 —— "
                "屏上会读成\"一个盒子中间有个洞\"，不是实物。"
                "挖空只用来画 1 像素宽的缝（长度 ≤12）和 ≤4x4 的小孔"
                "（眼睛、窗、出水口）。想把部件分出层次，用 c.part(...)，"
                "不要用大块 invert_rect。"
                % (c0.max_carve, c0.max_carve * 100.0 / 8192.0))

    # 散架：部件没接住，各画各的。这是第二种失败模式（挖空是第一种）。
    # 阈值 45% 取自 8 个样本的两端（好图最低 71.8%，散架 36.1%）。
    # ⚠ 已知误判风险：烟花、星空、下雨这类"本来就该是许多小点"的题材
    #   会被判成散架。代价只是一次重写（重写更差时保留原版），可接受。
    n_blob, biggest = _blob_stats(f0)
    total = _ink_pixels(f0)
    if n_blob >= 4 and total and biggest * 100.0 / total < 45.0:
        return ("画面散成了 %d 个互不相连的块，最大那块只占亮点的 %.0f%% —— "
                "看起来像零件飞了一地，不是一个东西。"
                "让相邻部件互相重叠 2 像素以上接成整体（用 c.part 画，它会自动留暗缝）；"
                "只有眼睛、嘴、窗这类小孔允许单独存在。"
                % (n_blob, biggest * 100.0 / total))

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


_PHANTOM_API = {
    "fill_ellipse": "实心椭圆是 c.ellipse(cx,cy,rx,ry,True,True)，四个标量参数，不是两个元组",
    "fill_circle":  "实心圆是 c.circle(cx,cy,r,True,True)",
    "fill_oval":    "没有 fill_oval，椭圆一律 c.ellipse(cx,cy,rx,ry,True,True)",
    "draw_ellipse": "画椭圆用 c.ellipse(...)",
    "draw_circle":  "画圆用 c.circle(...)",
    "fill_egg":     "没有 fill_egg，用 c.ellipse(...)",
}

_API_HINT = ("\n\n【API 只能用这些】实心圆 `c.circle(cx,cy,r,True,True)`；"
             "实心椭圆 `c.ellipse(cx,cy,rx,ry,True,True)`；粗线 `c.thick_line(x0,y0,x1,y1,w)`。"
             "参数都是**标量**，不要传元组。")


def _api_lint(code: str) -> Optional[str]:
    """
    渲染前的静态检查：这段代码有没有调用不存在的 Canvas 方法。

    【为什么要在渲染前查】让渲染器去发现要多走一次完整渲染，而且它只会说
    "'Canvas' object has no attribute 'fill_ellipse'"，不含正确写法。
    这里直接给出"应该怎么写"，回灌给模型后一次改对的概率明显更高
    （§3.12.6 已记录：正面列写法有效，负面禁令反而提高幻觉概率）。

    实测（2026-11-30）：同一个「热气球」题材，本地模型连续两版都用了
    `c.fill_ellipse((cx-24,10),(24,21),True,True)` —— 连参数形状都是自己编的，
    所以提示里必须强调"参数是标量，不是元组"。
    """
    hits = [name for name in _PHANTOM_API if re.search(r"\b%s\s*\(" % name, code)]
    if not hits:
        return None
    detail = "；".join("%s（应为 %s）" % (n, _PHANTOM_API[n]) for n in hits)
    return "代码里用了不存在的 API：%s。%s" % (detail, _API_HINT)


def _validate_code(code: str) -> None:
    """静态检查 + 试渲染第 0 帧。不合法就抛 SandboxError（带可回灌的说明）。"""
    lint = _api_lint(code)
    if lint:
        raise SandboxError(lint)
    Renderer(code, timeout=1.0).render(0.0)


# ---------------------------------------------------------------------------
# SVG 路线（默认首选）：让模型产出 SVG，再由**确定性代码**光栅化成点阵
#
# 【为什么换路线】让模型直接写 draw(c,t,p) 是靠不住的：它看不见输出、1.75bit 量化
# 每次重写都抽签，128x64 又没有抗锯齿余量 —— 一个像素错位就毁造型（"冰激凌"被
# 画成三个叠起来的圆、"人脸"被画成一个完整的人）。
#
# 但让模型写 **SVG** 是它擅长的：SVG 是结构化文本，几何由渲染器保证。
# 剩下"变点阵"这一步是纯工程，交给 img2oled.py（Edge 光栅化 + 抖动 + 打包），
# 与模型无关、可复现。
#
# 实测（2026-11-30，本机 27B）：写一段 SVG 只需 **14 秒**，而写 canvas 代码要 40~60 秒 ——
# SVG 短、声明式、不需要算 Bresenham。
#
# 关掉这条路： set OLED_DRAW_SVG=0
# ---------------------------------------------------------------------------

_SVG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "svg")

# 关键词 -> svg/ 下的文件名。命中模板就不问模型，直接光栅化（确定性、零等待）。
_SVG_ALIASES = {
    "冰激凌": "icecream", "冰淇淋": "icecream", "雪糕": "icecream",
    "甜筒": "icecream", "蛋筒": "icecream",
    "人脸": "face", "一张脸": "face", "面孔": "face", "头像": "face", "脸部": "face",
}

_SVG_PROMPT = """只输出一个 SVG 元素，不要解释，不要 markdown 代码块。

约束（这块屏是 128x64 单色，1 像素就是 1 像素，没有灰阶余量）：
- viewBox="0 0 128 64"，第一行铺 <rect width="128" height="64" fill="#000"/>
- 主体一律 fill="#fff"；不要渐变、阴影、滤镜、文字、外部图片
- 主体高度 40~58 像素，水平居中（中心在 x=64）
- **部件之间必须留 1~2 像素黑缝**（让形状不重叠，或用 stroke="#000" 的线切一刀），
  否则渲染出来会糊成一团、认不出是什么
- 线宽至少 2 像素；关键识别特征要画得足够大
- 只画 3~5 个形状；宁可少画，不要把小部件堆成噪点
- 四足动物：一条躯干轮廓 + 4 条从躯干**下缘**伸出的腿，相邻腿间隔 ≥ 5px
- 眼睛用**挖空**（fill="#000" 的小椭圆），不要画成方块
- 所有部件要相互接触，不要悬浮散开

示例（「一只猫」——照这个结构写，比例按题材调整）：
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 64" width="128" height="64">
<rect width="128" height="64" fill="#000"/>
<path d="M22 52 L22 40 Q22 30 33 30 L84 30 Q94 30 94 41 L94 52 Z" fill="#fff"/>
<ellipse cx="101" cy="27" rx="14" ry="12" fill="#fff"/>
<path d="M90 17 L87 6 L98 13 Z" fill="#fff"/>
<path d="M109 17 L114 6 L115 15 Z" fill="#fff"/>
<path d="M24 38 Q13 32 17 24" stroke="#fff" stroke-width="3" fill="none"/>
<path d="M27 52 L31 60 M40 52 L40 60 M78 52 L78 60 M91 52 L87 60"
      stroke="#fff" stroke-width="3"/>
<ellipse cx="104" cy="25" rx="3" ry="4" fill="#000"/>
</svg>

要画的东西：「{description}」"""


def _find_svg_template(description: str):
    """按别名表或文件名找模板。返回 (名字, 路径) 或 (None, None)。"""
    if not os.path.isdir(_SVG_DIR):
        return None, None
    for key, name in _SVG_ALIASES.items():
        if key in description:
            path = os.path.join(_SVG_DIR, name + ".svg")
            if os.path.exists(path):
                return name, path
    for fname in sorted(os.listdir(_SVG_DIR)):
        if fname.lower().endswith(".svg") and fname[:-4] in description:
            return fname[:-4], os.path.join(_SVG_DIR, fname)
    return None, None


def _ask_llm_for_svg(description: str) -> Optional[str]:
    """问模型要一段 SVG。返回 <svg>...</svg> 或 None。"""
    text = _chat_text(
        [{"role": "user", "content": _SVG_PROMPT.format(description=description)}],
        temperature=0.4, max_tokens=900, timeout=_llm_timeout(180.0), what="SVG",
    )
    m = re.search(r"<svg.*?</svg>", text, re.S | re.I)
    if not m:
        return None
    # 模型偶尔会在 SVG 里写 width/height 覆盖 viewBox，去掉更稳
    svg = m.group(0)
    svg = re.sub(r'\s(width|height)="[^"]*"', "", svg, count=2)
    return svg


def _page_to_rows(page: bytes) -> bytes:
    """
    SSD1306 页格式 -> Canvas.blit 要的"按行、高位在前"（XBM 风格）。

    页格式：byte = gfx[(y>>3)*128 + x]，bit = y&7
    行格式：byte = rows[y*16 + (x>>3)]，bit = 7-(x&7)
    """
    out = bytearray(128 * 64 // 8)
    for y in range(64):
        base = (y >> 3) * 128
        sh = y & 7
        row = y * 16
        for x in range(128):
            if (page[base + x] >> sh) & 1:
                out[row + (x >> 3)] |= 1 << (7 - (x & 7))
    return bytes(out)


def _rows_to_page(rows: bytes) -> bytes:
    """Canvas.blit 的行格式 -> SSD1306 页格式（`_page_to_rows` 的逆运算）。

    ⚠ 把 `fit_frame()` 直接喂给 `_BITS` 是错的：它按页格式解码，
    行格式会被当成"整屏都是点"，铺完反而全亮。必须先转页格式。
    """
    out = bytearray(128 * 64 // 8)
    for y in range(64):
        base, sh = (y >> 3) * 128, y & 7
        row = y * 16
        for x in range(128):
            if (rows[row + (x >> 3)] >> (7 - (x & 7))) & 1:
                out[base + x] |= 1 << sh
    return bytes(out)


def _fit_rows(rows: bytes, target_w: int = 124, target_h: int = 60) -> bytes:
    """把 Canvas 行格式位图铺满，并保持行格式不变。"""
    import img2oled
    page = img2oled.fit_frame(_rows_to_page(rows),
                              target_w=target_w, target_h=target_h)
    return _page_to_rows(page)


# ⚠ 名字不能叫 _MOTION_WORDS：上面 578 行那个同名变量是**编译好的正则**，
#   模型画的动画用它判断"这句话是不是在要动"。今天新加的这个元组覆盖了它，
#   导致 `_MOTION_WORDS.search(...)` 报 AttributeError: 'tuple' object has no attribute 'search'
#   —— 表现是"现画一架飞机"直接播放失败。撞名踩过一次，改名收工。
_MOTION_RULES = (
    ("sway", ("摇晃", "摇摆", "左右", "摆")),
    ("pulse", ("闪烁", "闪一下", "呼吸灯", "闪")),
    # "会动的自行车" / "正在移动的云朵" 这类描述以前匹配不到，结果出来是静态图。
    # 这里的 bob 只是整体微动；部件级动画（轮子转）本地 27B 写画布代码质量太差，
    # 实测会画出轮子超出屏幕、重复填充的图，所以宁可用稳定的整体微动。
    ("bob", ("浮动", "飘", "呼吸", "上下", "动图", "动起来",
             "会动", "在动", "能动", "移动", "转动", "滚动")),
    ("none", ("静止", "别动", "不要动")),
)


def _motion_for(description: str) -> Optional[str]:
    """从描述里挑运动方式；没说就返回 None（由调用方决定默认值）。"""
    for motion, words in _MOTION_RULES:
        if any(w in description for w in words):
            return motion
    return None


def _bits_anim_code(bits: bytes, motion: str = "bob", fit: bool = True) -> str:
    """
    把一帧位图包成"会动"的 draw()。

    只有整体位移/闪烁 —— 因为素材是 SD 出的**静态图**，没有部件级信息，
    做不了挥手、眨眼那种关节动画（那要程序化逐帧重算几何，见 anim.py 的 cat/dog）。

    bob   上下浮动 2.5 像素（最不容易看出接缝，适合食物/静物）
    sway  左右摇摆 3 像素
    pulse 每 1.6 秒闪一次（明暗节奏）
    """
    # 在生成时就把位图铺满，而不是渲染时拉：这样 sway/bob 的 3 像素振幅
    # 仍是最终屏幕上的 3 像素，不会被放大成 13 像素。
    # 会平移的模板留 4 像素边距（120x56），否则铺到 124x60 后一 blit 位移就被裁掉。
    if fit:
        if motion in ("sway", "bob"):
            bits = _fit_rows(bits, target_w=120, target_h=56)
        else:
            bits = _fit_rows(bits)
    lit = "".join("\\x%02x" % b for b in bits)
    if motion == "sway":
        body = "    dx = int(round(3 * math.sin(t * 1.8)))\n    c.blit(dx, 0, 128, 64, _BITS)"
    elif motion == "pulse":
        body = ("    if int(t * 2.5) % 10 != 9:\n"
                "        c.blit(0, 0, 128, 64, _BITS)")
    else:
        body = "    dy = int(round(2.5 * math.sin(t * 2.2)))\n    c.blit(0, dy, 128, 64, _BITS)"
    head = ("# @fit-baked 生成画面：已裁到主体铺满 128x64（运动在原位）\n" if fit
            else "# @fit-baked 生成画面：按 128x64 原构图，未做拉伸\n")
    return (head +
            'import math\n\n'
            '# 由位图 + 运动模板生成（128x64 1bit，按行 MSB）\n'
            '_BITS = b"%s"\n\n\n'
            'def draw(c, t, p):\n'
            '    c.clear()\n'
            '%s\n' % (lit, body))


def _svg_bits_code(bits: bytes, motion: Optional[str] = None,
                   fit: bool = True) -> str:
    """生成一段 draw()：把预渲染好的位图 blit 上去。沙箱没有 bytes()，所以用字面量。

    fit=False 给 SD 512x256 路线用：源图本来就是 2:1，to_frame 已等比转好，
    再 fit 就是二次拉伸（用户明确反对"强行拉伸"）。
    """
    if motion and motion != "none":
        return _bits_anim_code(bits, motion, fit=fit)
    if fit:
        bits = _fit_rows(bits)
    lit = "".join("\\x%02x" % b for b in bits)
    head = ("# @fit-baked 生成画面：已裁到主体铺满 128x64（运动在原位）\n" if fit
            else "# @fit-baked 生成画面：按 128x64 原构图，未做拉伸\n")
    return (head +
            '# 由 SVG 光栅化而来（128x64 1bit，按行 MSB）\n'
            '_BITS = b"%s"\n\n\n'
            'def draw(c, t, p):\n'
            '    c.clear()\n'
            '    c.blit(0, 0, 128, 64, _BITS)\n' % lit)


def svg_code_for(description: str, verbose: bool = True) -> Optional[str]:
    """
    走 SVG 路线拿代码。返回 blit 版 draw()；任何一步不行就返回 None 让调用方兜底。
    """
    try:
        import img2oled  # 同目录
    except Exception as e:  # noqa: BLE001
        if verbose:
            print("[agent] img2oled 不可用（%s），走画布路径" % e)
        return None

    import tempfile

    name, path = _find_svg_template(description)
    if path:
        with open(path, encoding="utf-8") as f:
            svg_text = f.read()
        if verbose:
            print("[agent] SVG 模板命中：%s" % os.path.basename(path))
    else:
        if verbose:
            cfg = _llm_config()
            print("[agent] 让 %s 写 SVG……" % cfg["model"])
        svg_text = _ask_llm_for_svg(description)
        if not svg_text:
            if verbose:
                print("[agent] 模型没给出合法 SVG，走画布路径")
            return None
    _remember_source(description, "svg", svg_text)

    tmp_svg = os.path.join(tempfile.gettempdir(),
                           "oled_%s.svg" % re.sub(r"\W+", "_", description)[:24])
    with open(tmp_svg, "w", encoding="utf-8") as f:
        f.write(svg_text)
    try:
        page = img2oled.convert(tmp_svg)
    except SystemExit as e:            # img2oled 用 SystemExit 报错
        if verbose:
            print("[agent] SVG 光栅化失败（%s），走画布路径" % e)
        return None
    except Exception as e:             # noqa: BLE001
        if verbose:
            print("[agent] SVG 转换异常（%s），走画布路径" % e)
        return None
    if verbose:
        ink = sum(bin(b).count("1") for b in page)
        print("[agent] SVG -> 点阵 OK（点亮率 %.1f%%）" % (ink * 100.0 / 8192))
    if os.environ.get("OLED_AGENT_ENHANCE", "1") != "0":
        try:
            page = img2oled.enhance(page)      # 1px 线加粗、去孤点、填小洞
            if verbose:
                ink = sum(bin(b).count("1") for b in page)
                print("[agent] 出图收拾后（点亮率 %.1f%%）" % (ink * 100.0 / 8192))
        except Exception as e:                 # noqa: BLE001
            if verbose:
                print("[agent] enhance 跳过（%s）" % e)
    # ⚠ fit=False：SVG 提示词要求的就是 viewBox 0 0 128 64、主体居中、高 40~58，
    #   已经是按整屏设计好的构图。再裁 bbox 非等比拉伸会把设计拆坏（用户反馈
    #   "ninfer 出的图质量差"就是这个）。只有 SD 的 512x256 才需要单独等比转换。
    return _svg_bits_code(_page_to_rows(page), _motion_for(description), fit=False)


_SPEC_PROMPT = """把一句话变成部件清单，只输出一行 JSON。

示例：
汉堡 -> {"builder":"stack","layers":["bun_bottom","cheese","patty","lettuce","bun_top"],"decor":[]}
蛋糕 -> {"builder":"stack","layers":["sponge","icing"],"decor":["candle"]}

可用部件：bun_top bun_bottom patty lettuce cheese tomato sponge cream icing berry candle
规则：只选 3~6 个；按从下往上写（最后一个是顶）。
要画：「%s」"""

# 只有这些题材才走"部件堆叠"。别的题材（猫、飞机）硬套会出四不像。
_STACK_WORDS = ("汉堡", "三明治", "肉夹馍", "蛋糕", "千层", "面包", "热狗",
                "甜筒", "cupcake", "cup cake", "帕尼尼", "贝果", "饼干塔")


def spec_code_for(description: str, verbose: bool = True) -> Optional[str]:
    """
    部件清单路线：模型只选部件（1~2 秒、输出几十 token），几何由 compose.py 算。

    【为什么这条路能成而 SVG 不行】同一句"一个汉堡"：
      27B 直接写 SVG        -> 三条横杠（没有几何感）
      7B 直接写 SVG         -> 三个矩形竖着堆成一根白柱
      27B 只选部件 + 代码摆  -> 汉堡（穹顶面包/波浪生菜/芝士/肉饼/底面包）
    模型擅长"汉堡有面包和肉饼"，不擅长"面包该在 y=20、宽 86"。把后者交给代码。
    """
    if not any(w in description for w in _STACK_WORDS):
        return None
    try:
        import compose
    except Exception:  # noqa: BLE001
        return None

    try:
        text = _chat_text(
            [{"role": "user", "content": _SPEC_PROMPT % description}],
            temperature=0.2, max_tokens=160, timeout=_llm_timeout(120.0), what="部件清单",
        )
    except LLMError:
        return None

    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        spec = json.loads(m.group(0))
    except ValueError:
        return None

    layers = [n for n in spec.get("layers", []) if n in compose.PARTS]
    if len(layers) < 2:
        return None
    spec["layers"] = layers

    try:
        frame = compose.render(spec)
    except Exception as e:  # noqa: BLE001
        if verbose:
            print("[agent] 部件清单渲染失败（%s）" % e)
        return None
    if verbose:
        print("[agent] 部件清单：%s + %s"
              % ("/".join(layers), "/".join(spec.get("decor", [])) or "无装饰"))
    # 同 SVG 路线：compose 也是按 128x64 整屏摆位的，不要再 fit 拉伸
    return _svg_bits_code(_page_to_rows(frame), _motion_for(description), fit=False)


def _remember_source(description: str, kind: str, value: str) -> None:
    """登记本次生图的原图，供网页右侧对照。失败绝不影响绘图主流程。"""
    try:
        import sources
        if kind == "sd":
            sources.save_image(description, value, "sd")
        elif kind == "svg":
            sources.save_svg(description, value)
        else:
            sources.save_code(description, value)
    except Exception:  # noqa: BLE001
        pass


def sd_code_for(description: str, verbose: bool = True,
                strict: bool = False) -> Optional[str]:
    """
    本地 Stable Diffusion 出图路线：真的让模型画，再二值化成点阵。

    sd_draw.py 内部会"停引擎 -> 出图 -> 转点阵 -> 拉起引擎"（CPU 版要 2 GB 内存）。
    出图约 50~100 秒（CPU，512x256 严格 2:1 + 等比转点阵，18 步）；不横向拉伸。
    关掉这条路： set OLED_DRAW_SD=0；强制走这条： set OLED_DRAW_SD=always
    """
    if (os.environ.get("OLED_DRAW_SD", "1") or "1") == "0":
        return None
    try:
        import sd_draw
    except Exception as e:  # noqa: BLE001
        if strict:
            raise RuntimeError("SD 模块加载失败：%s" % e) from e
        return None
    if not sd_draw.available():
        if verbose:
            print("[agent] 没装 sd-cli 或模型，跳过 SD 路线")
        if strict:
            raise RuntimeError("没装 sd-cli 或模型：%s / %s"
                               % (sd_draw.CLI, sd_draw.MODEL))
        return None
    try:
        import os as _os
        import tempfile as _tf
        src_png = _os.path.join(_tf.gettempdir(), "sd_source_%s.png" % _os.getpid())
        # 512x256 原生 2:1：to_frame 只裁 bbox + 等比缩到 124x60。
        # 绝对不能再走 # @fit 拉伸——用户明确反对"强行拉伸方图"。
        frame = sd_draw.render(description, verbose=verbose, source_out=src_png,
                               fill=True)
        _remember_source(description, "sd", src_png)
    except Exception as e:  # noqa: BLE001
        if verbose:
            print("[agent] SD 出图失败（%s）" % e)
        # 用户明确选了 SD 引擎时，绝不能悄悄回退到 ninfer：
        # 8091 没开时会甩出 "LLMError 10061"，用户以为是网络坏了，
        # 实际是译名/出图失败。strict 下把真正的 SD 原因抛给前端。
        if strict:
            raise RuntimeError("SD 出图失败：%s" % e) from e
        return None
    # SD 素材默认让它轻微浮动（纯静态图标在 OLED 上显得死板）；
    # 说"静止/别动"可以关掉。
    motion = _motion_for(description) or "bob"
    if verbose and motion != "none":
        print("[agent] 运动模板：%s" % motion)
    return _svg_bits_code(_page_to_rows(frame), motion, fit=False)


def _clean_subject(text: str) -> str:
    """去掉"现画/自己画"这类指令词，别把它们塞进 SD 的提示词里。"""
    return re.sub(r"^(现画|现生成|自己画|重新画|用模型画|画)\s*", "", text or "").strip() or text


def code_for(description: str, use_cache: bool = True,
             verbose: bool = True, backend: str = "auto") -> str:
    """
    拿一段能用的绘图代码。backend 控制谁先画：
      backend="sd"     -> SD 优先，失败再回退 ninfer 路线
      backend="ninfer" -> 走 ninfer 路线（模板/部件清单/模型写 SVG/模型写画布）
      backend="auto"   -> 说"现画"才用 SD，否则 ninfer 路线（默认）

    backend 决定"谁来画"，界面上可切换：
      "sd"     —— 强制本地 Stable Diffusion：慢（~50 秒），最细，适合成品图
      "ninfer" —— 强制 ninfer 路线（模板/部件清单/SVG）：2 秒级，线条干净，适合动图
      "auto"   —— 说"现画"才用 SD，否则走 ninfer 那一套（默认）
    """
    backend = (backend or "auto").strip().lower()
    explicit_new = bool(re.search(r"现画|现生成|自己画|重新画|用模型画", description or ""))
    force_sd = (os.environ.get("OLED_DRAW_SD", "") or "").lower() == "always"
    if backend == "sd":
        force_sd = True
    elif backend == "ninfer":
        force_sd = False
        explicit_new = False
    description = _clean_subject(description)

    # 0) 画图路线选择（2026-12-01 增加）：默认回到"明天见老师"那版的老路线 ——
    #    让模型直接写 make(c) 画布代码，不经过 SVG 光栅化、也不经过部件清单。
    #    OLED_DRAW_ROUTE=canvas 老路线（默认） / svg 矢量路线 / spec 部件清单 / sd 强制 SD
    route = (os.environ.get("OLED_DRAW_ROUTE", "canvas") or "canvas").strip().lower()
    if route in ("canvas", "legacy", "old") and not (explicit_new or force_sd):
        return _code_for_canvas(description, use_cache=use_cache, verbose=verbose)

    # 1) 本地 SD 出图：真的让模型画（约 50 秒，CPU）。
    # ⚠ 不能无条件走 SD：它会把本该 2 秒出图的需求全拖成 50 秒（踩过）。
    #   SD 的结果单独用 " #sd" 后缀缓存，免得和 ninfer 版本互相覆盖。
    if explicit_new or force_sd:
        if use_cache:
            cached_sd = load_cached(description + " #sd")
            if cached_sd is not None:
                return cached_sd
        sd_code = sd_code_for(description, verbose=verbose, strict=force_sd)
        if sd_code:
            try:
                _validate_code(sd_code)
                if use_cache:
                    save_cached(description + " #sd", sd_code, overwrite=False)
                return sd_code
            except SandboxError as e:
                if verbose:
                    print("[agent] SD 版渲染失败（%s）" % e)
                if force_sd:
                    raise RuntimeError("SD 版渲染失败：%s" % e) from e

    # 2) 部件清单路线：模型只选部件（约 1~2 秒、几十 token），几何由 compose.py 算。
    #    只对堆叠类题材生效（见 _STACK_WORDS），别的题材直接跳过。
    spec_code = spec_code_for(description, verbose=verbose)
    if spec_code:
        try:
            _validate_code(spec_code)
            if use_cache:
                save_cached(description, spec_code, overwrite=False)
            return spec_code
        except SandboxError as e:
            if verbose:
                print("[agent] 部件清单版渲染失败（%s），继续尝试下一条路" % e)

    if (os.environ.get("OLED_DRAW_SVG", "1") or "1") != "0":
        # 只在"命中模板"或"这个题材还没缓存"时才走 SVG：
        # 已缓存的画布作品（手调过、验证过）不被自动覆盖。
        _name, _path = _find_svg_template(description)
        if _path or (not use_cache) or load_cached(description) is None:
            code = svg_code_for(description, verbose=verbose)
            if code:
                try:
                    _validate_code(code)
                    if use_cache:
                        save_cached(description, code, overwrite=False)
                    return code
                except SandboxError as e:
                    if verbose:
                        print("[agent] SVG 版渲染失败（%s），回退画布路径" % e)
    return _code_for_canvas(description, use_cache=use_cache, verbose=verbose)


def _is_baked(code: str) -> bool:
    """判断这段代码是不是"烘焙位图"（SVG/部件清单/素材库的产物）。

    老路线（模型直接写画布代码）和烘焙位图的观感完全不同；走老路线时必须
    跳过这些缓存，否则用户看到的还是矢量版那一套。
    """
    if not code:
        return False
    return ("@fit-baked" in code) or ("_BITS" in code) or ("<svg" in code) \
        or ("compose." in code) or ("icon_bitmaps" in code)


def _code_for_canvas(description: str, use_cache: bool = True,
                     verbose: bool = True) -> str:
    """拿到一段能用的代码：先查缓存，再问 LLM，最后验证一遍。"""
    if use_cache:
        cached = load_cached(description)
        if cached is not None and _is_baked(cached):
            if verbose:
                print("[agent] 缓存里是矢量/位图版，老路线跳过它，重新让模型画")
            cached = None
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
        _validate_code(code)
    except SandboxError as e:
        first_error = e
        if verbose:
            print("[agent] 第一版跑不起来：%s" % e)
            print("[agent] 把报错原文回给模型，重写（最多两版）……")
        # 两次而不是一次：本地模型的幻觉 API 会**连续两版都犯**。
        # 实测 2026-11-30「一个热气球」：两版都写 fill_ellipse，只重试一次就直接放弃了。
        for attempt in (1, 2):
            try:
                retry = ask_llm_for_code(
                    description
                    + "\n\n【上一版在渲染第 0 帧时报错，必须修掉再交】\n"
                    + str(e)[:400]
                )
                _validate_code(retry)
                code = retry
                break
            except SandboxError as e2:
                e = e2
                if attempt == 2:
                    raise SandboxError(
                        "LLM 写出的代码没能通过检查：%s\n\n--- 代码 ---\n%s"
                        % (first_error, code)
                    ) from None
                if verbose:
                    print("[agent] 重写第 %d 版仍然不行：%s" % (attempt, e2))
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
            _validate_code(retry)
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
            _validate_code(retry)
            if _composition_issue(retry, description) is None:
                code = retry
        except SandboxError as e:
            if verbose:
                print("[agent] 重写的那版更差（%s），保留第一版" % e)
        except Exception as e:  # noqa: BLE001
            if verbose:
                print("[agent] 重写失败（%s），保留第一版" % e)

    # 视觉审稿（可选）：把渲染出来的三帧拼图给多模态模型看，指出「不像」的具体问题。
    # 没配 OLED_CRITIC_* 时这里是空操作，不影响原有行为。
    code = _critique_stage(code, description, verbose)

    if use_cache:
        path = save_cached(description, code)
        if verbose:
            print("[agent] 代码已缓存：%s" % path)
    _remember_source(description, "code", code)
    # ⚠ 不再打 "# @fit"：画布代码的构图是模型在 128x64 上自己排的，
    #   留白、背景、多部件相对位置都是画面的一部分。再裁 bbox 非等比拉伸
    #   会把构图拆坏（用户反馈"ninfer 出的图质量差"）。
    #   需要铺满的是 SD 的 512x256 转点阵，那条路已在 sd_code_for 里单独处理。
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


def _png_bytes(frame: bytes, scale: int = 4) -> bytes:
    """
    把一帧编码成 PNG 字节（默认放大 4 倍，不然 128x64 太小看不清）。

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
    return _png_pack(raw, w, h)


def _panels_png(frames, scale: int = 3, gap: int = 6) -> bytes:
    """
    把多帧横向拼成一张 PNG —— 送给多模态模型做视觉审稿用。

    为什么拼成一张而不是发三张：一次请求带三张图，便宜模型经常只看第一张；
    拼成一张它必须"从左到右都看一遍"。白色 6 像素缝隙用来分隔三个时间点。
    """
    import struct  # noqa: F401  （保持与 _png_bytes 一致的依赖集合）
    if not frames:
        raise ValueError("_panels_png 需要至少一帧")
    pw, ph = 128 * scale, 64 * scale
    n = len(frames)
    w = pw * n + gap * (n - 1)
    h = ph
    raw = bytearray()
    white = b"\xff" * (gap * 3)
    for y in range(h):
        raw.append(0)
        sy = y // scale
        for i, frame in enumerate(frames):
            if i:
                raw += white
            for x in range(pw):
                sx = x // scale
                bit = (frame[(sy >> 3) * 128 + sx] >> (sy & 7)) & 1
                v = 255 if bit else 0
                raw += bytes((v, v, v))
    return _png_pack(raw, w, h)


def _png_pack(raw: bytearray, w: int, h: int) -> bytes:
    import struct
    import zlib

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    png = b"\x89PNG\r\n\x1a\n"
    png += chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(bytes(raw), 9))
    png += chunk(b"IEND", b"")
    return png


def _save_png(frame: bytes, path: str, scale: int = 4) -> None:
    """把一帧存成 PNG。编码细节见 `_png_bytes`。"""
    with open(path, "wb") as f:
        f.write(_png_bytes(frame, scale))


# ---------------------------------------------------------------------------
# 视觉审稿（B 方案：让模型"看见"自己画的东西）
#
# 【为什么必须单独配一个端点】写代码用的本机 27B 是纯文本模型
# （/v1/models 里 modalities.vision=false），它看不见渲染结果 —— 这也是
# 「效果总是差一点」的结构性原因：它无法自我收敛。审稿必须换成多模态模型，
# 所以这里是**另一套**环境变量，不跟 OLED_AGENT_* 混：
#
#     set OLED_CRITIC_BASE_URL=http://127.0.0.1:11434/v1   ← 推荐本机 Ollama
#     set OLED_CRITIC_MODEL=qwen2.5vl:3b                   ← 本机视觉模型，免费
#     set OLED_CRITIC_ROUNDS=2                             （0 = 关闭，默认 2）
#     set OLED_CRITIC_MAX_IMAGES=2                         （硬上限，默认 2）
#     set OLED_CRITIC_API_KEY=...                          （本地端点可省）
#
# ⚠ 成本：视觉模型按**图片**计费，一轮一张 1152x192 的图（约 400~500 图片 token）
#   ＋ 约 200 文字 token，Rounds=2 就是一只画 2 次图片调用。**别默认指向旗舰
#   多模态模型** —— 一张旗舰图的价钱能顶几十次文本调用。默认推荐本机 Ollama。
#
# 【为什么不敢默认打开】§3.12.6 记过：把**字符画**喂回去让模型改，兔子从
# "有腿"退化成"一个蛋"。那次失败的原因不是"自评无用"，而是**文本模型读
# 字符画同样看不见**。视觉审稿是另一回事，但没配端点时必须安静跳过，
# 不能让没配的人凭空多等两轮。
# ---------------------------------------------------------------------------

CRITIC_PROMPT = """你是画面记录员。下面这张图是 128x64 单色 OLED 屏上的实际渲染结果，
从左到右是动画的 0 秒、0.5 秒、1 秒（各 128x64 像素，放大 {scale} 倍拼接，白色竖缝是分隔线）。

用 2~3 句话**只描述你看到的形状**：有哪些形状、各自大概在什么位置、彼此怎么连接。
不要评价像不像，不要给建议，不要提用户想画什么。"""

DIAGNOSE_PROMPT = """用户要在 128x64 单色 OLED 屏上画：「{description}」

一个只看到画面的人这样描述渲染结果：
---
{observation}
---

请判断这个画面能不能一眼看出是「{description}」。

第 1 行**只写一个词**：OK 或 BAD。
若写 BAD，第 2 行起最多 3 条修改，每条一行，格式为：
    <部位>目前<现状> → 改成<具体数值>
格式示例（只是格式，不要照抄内容）：某部位目前位置偏上 → 下移 4 像素并加宽到 16。

规矩：
- 每条必须能落到画布 API 上：c.circle / c.ellipse / c.line / c.thick_line / c.rect /
  c.fill_rect / c.polygon / c.fill_polygon / c.part / c.hline / c.vline。
- **不要在主体内部挖大块**：在实心形状里挖 >4x4 的洞会读成"眼睛"或"破洞"。
  分块/纹理只能用 1 像素宽的缝（c.part 自带暗缝，或用 hline/vline 挖 1px 长条）。
- 不要输出绘图代码，不要评价风格配色。
- 缺关键部件、比例明显失衡、"只是一个圆加一个方块"，都算 BAD。"""


def _critic_config() -> Optional[Dict[str, str]]:
    """视觉审稿端点的配置。没配全就返回 None（调用方安静跳过）。"""
    base = (os.environ.get("OLED_CRITIC_BASE_URL") or "").strip()
    model = (os.environ.get("OLED_CRITIC_MODEL") or "").strip()
    if not base or not model:
        return None
    key = (os.environ.get("OLED_CRITIC_API_KEY") or "").strip()
    if not key and _is_local(base):
        key = "local"
    if not key:
        return None
    return {"key": key, "base": base.rstrip("/"), "model": model}


def critique_code(description: str, code: str,
                  cfg: Optional[Dict[str, str]] = None,
                  verbose: bool = True) -> Optional[str]:
    """
    两段式审稿：**视觉模型只负责看，文本模型负责判断**。

    为什么要拆开（2026-11-30 实测）：让小视觉模型（qwen2.5vl:3b）直接给"带坐标的
    修改意见"，它会退化成机械填空 —— 三轮实测里出现过「主体不对→改成一个圆」×3、
    以及把提示词里的示例原样复述。但让它**描述看到什么**，它相当准
    （"两个圆形图案，每个中心有小点，周围有白色轮廓"）。

    所以：VL 出"观察"，写代码的文本模型拿观察去对照意图、出判断和改法。
    这样每一步都在各自擅长的范围内。

    返回判断文本（首行 OK / BAD）；没有可用端点或渲染失败时返回 None。
    """
    import base64

    cfg = cfg or _critic_config()
    if cfg is None:
        return None

    try:
        r = Renderer(code, timeout=2.0)
        frames = [r.render(t) for t in (0.0, 0.5, 1.0)]
    except SandboxError:
        return None  # 跑不起来的代码，交给上游的编译检查报错

    scale = 3
    png = _panels_png(frames, scale=scale)
    data_uri = "data:image/png;base64," + base64.b64encode(png).decode("ascii")

    # 第一段：眼睛。只描述，不判断。
    observation = _chat_text(
        [{
            "role": "user",
            "content": [
                {"type": "text", "text": CRITIC_PROMPT.format(scale=scale)},
                {"type": "image_url", "image_url": {"url": data_uri}},
            ],
        }],
        temperature=0.1, max_tokens=220, timeout=_llm_timeout(120.0),
        what="画面观察", cfg=cfg,
    ).strip()
    if verbose and observation:
        print("[agent] 视觉观察：%s" % observation.replace("\n", " ")[:160])

    # 第二段：脑子。拿观察对照意图，出判断。
    verdict = _chat_text(
        [{
            "role": "user",
            "content": DIAGNOSE_PROMPT.format(
                description=description, observation=observation
            ) + "\n\n【当时画它的代码（截断）】\n" + code[:700],
        }],
        temperature=0.2, max_tokens=400, timeout=_llm_timeout(180.0),
        what="结构判断",
    )
    return verdict.strip()


def _critique_stage(code: str, description: str, verbose: bool = True) -> str:
    """
    视觉审稿循环：看 → 提意见 → 重写 → 再看。最多 OLED_CRITIC_ROUNDS 轮。

    采纳规则与既有阶段一致：**新版本必须通过构图质检才替换旧版本**，
    否则保留上一版（宁可不变好，也不能变差）。
    """
    cfg = _critic_config()
    if cfg is None:
        return code
    try:
        rounds = int(os.environ.get("OLED_CRITIC_ROUNDS", "2"))
    except ValueError:
        rounds = 2
    # 硬上限：不管 ROUNDS 填多大，图片调用次数不超过 MAX_IMAGES。
    # 加这个是因为有人（我）第一次试的时候直接拿旗舰多模态跑了两轮，
    # 每轮一张图 —— 视觉模型按图计费，旗舰模型一张图就能顶几十次文本调用。
    try:
        cap = int(os.environ.get("OLED_CRITIC_MAX_IMAGES", "2"))
    except ValueError:
        cap = 2
    if cap > 0:
        rounds = min(rounds, cap)
    if rounds <= 0:
        return code
    if verbose:
        # 把"要花多少次图片调用"在花钱之前说出来，而不是事后解释
        print("[agent] 视觉审稿启用：模型 %s，最多 %d 轮 = 最多 %d 次图片调用"
              % (cfg["model"], rounds, rounds))

    for i in range(rounds):
        try:
            crit = critique_code(description, code, cfg, verbose)
        except LLMError as e:
            if verbose:
                print("[agent] 视觉审稿失败（%s），跳过" % e)
            return code
        if not crit:
            return code
        # 审稿人第一行只表态 OK / BAD。OK 就收工；BAD 才拿后面的话去重写。
        # 早期版本给的是 "NO_ISSUE" 出口，实测 3B 模型会把它当逃生门 —— 明明只是
        # "一个圆加一个方块"也判 NO_ISSUE，一轮都没改。改成强制二选一。
        head = crit.strip().lstrip("*#- ").upper()[:4]
        if head.startswith("OK") or head.startswith("NO_IS") or head.startswith("GOOD"):
            if verbose:
                print("[agent] 视觉审稿：判为 OK（第 %d 轮）" % (i + 1))
            return code
        if verbose:
            print("[agent] 视觉审稿第 %d 轮意见：\n%s" % (i + 1, crit))

        try:
            retry = ask_llm_for_code(
                description
                + "\n\n【上一版渲染出来的实际画面被审稿人判为「不像」，按下面意见改】\n"
                + crit[:800]
                + "\n\n【API 提醒】实心圆 `c.circle(cx,cy,r,True,True)`，"
                  "实心椭圆 `c.ellipse(cx,cy,rx,ry,True,True)`；没有 fill_ellipse。"
            )
            _validate_code(retry)
        except SandboxError as e:
            # 按意见重写时模型最常犯的错是**编造 API**（fill_ellipse / fill_circle），
            # 实测第一次就撞上了。与 code_for 处理第一版的做法一致：把报错原文回给它，
            # 再给一次机会；同时按 §10 记录的"正面列写法比负面禁令有效"再强调一遍。
            if verbose:
                print("[agent] 按意见重写报错（%s），把错误回给它再试一次" % e)
            try:
                retry = ask_llm_for_code(
                    description
                    + "\n\n【审稿意见】\n" + crit[:800]
                    + "\n\n【上一版的实际报错，必须修掉】\n" + str(e)[:300]
                    + "\n\n【再强调一次 API】实心圆只有 `c.circle(cx,cy,r,True,True)`，"
                      "实心椭圆只有 `c.ellipse(cx,cy,rx,ry,True,True)`；"
                      "**不存在 fill_ellipse / fill_circle**。"
                )
                _validate_code(retry)
            except Exception as e2:  # noqa: BLE001
                if verbose:
                    print("[agent] 回灌报错后仍失败（%s），保留上一版" % e2)
                return code
        except Exception as e:  # noqa: BLE001
            if verbose:
                print("[agent] 按审稿意见重写失败（%s），保留上一版" % e)
            return code

        if _composition_issue(retry, description) is None:
            code = retry
            if verbose:
                print("[agent] 已采纳第 %d 轮修改" % (i + 1))
        else:
            if verbose:
                print("[agent] 修改版构图更差，保留上一版")
            return code
    return code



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
