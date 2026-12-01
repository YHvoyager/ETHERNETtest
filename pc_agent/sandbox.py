# -*- coding: utf-8 -*-
"""
sandbox.py —— 让「别人写的」渲染代码安全地跑起来。

【为什么需要沙箱】

这个工程最终形态是：用户对 LLM 说「显示一只打哈欠的猫」，LLM 现写一段
draw(c, t, p) 的代码，PC 端执行它，把帧发给板子。

也就是说 —— **执行一段由模型生成的、我们没看过的代码**。如果不加限制，
那段代码可以：

    import os; os.system("format C:")        # 删盘
    open("C:/Windows/...", "w")              # 改系统文件
    socket.socket().connect(...)             # 把数据发到外面
    while True: pass                          # 卡死你的电脑

所以必须沙箱。但要说清楚**这个沙箱的定位**：

    ⚠ 它防的是「模型写错代码」和「模型被提示注入」，不是防有备而来的攻击者。
      真正的攻击者能绕过纯 Python 的沙箱（比如通过 __subclasses__ 找
      file 对象）。你已经在本机跑 LLM 了，信任边界本来就在本机。

    它的真正价值：让"手滑"的代价从"删掉文件"降到"报个错"。
    做正确的事：限制 import、限制名字、加超时、别把 board 传进去。

【三道闸门】

    闸门 1  import 白名单 —— 只能 import math / random / canvas 这几个。
            用 __builtins__ 里换掉的 __import__ 实现。

    闸门 2  名字白名单 —— exec 的 globals 里只有画图 API，没有 open、
            eval、__import__、os、sys。连 dir() 都给了个安全的版本。

    闸门 3  超时 —— 在子线程里跑，超过时限就放弃这一帧。
            （Python 没法强杀线程，所以是"放弃等待"而不是"终止执行"。
              实践中够用：一帧渲染超过 1 秒本身就是 bug。）

最要紧的一条：**画布对象传进去，板子对象绝不传进去**。
LLM 的代码碰得到 Canvas，但碰不到 Board —— 它改不了 I2C、发不了包、
也读不到你的文件。
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Dict, Optional, Tuple

from canvas import Canvas

# 允许 import 的模块名 -> 实际模块对象
_ALLOWED_IMPORTS = ("math", "random")

# 允许出现在代码里的内置函数（少得可怜，是故意的）
_SAFE_BUILTINS = {
    "abs": abs, "min": min, "max": max, "round": round,
    "int": int, "float": float, "bool": bool, "str": str,
    "len": len, "range": range, "enumerate": enumerate,
    "list": list, "tuple": tuple, "dict": dict, "set": set,
    "sum": sum, "sorted": sorted, "zip": zip, "map": map, "filter": filter,
    "True": True, "False": False, "None": None,
    "print": lambda *a, **k: None,   # 吞掉输出，别刷屏
}


class SandboxError(RuntimeError):
    """渲染代码本身有问题（语法错、用了禁用的东西、跑太久）。"""


def _guarded_import(name: str, globals_=None, locals_=None,
                    fromlist=(), level: int = 0) -> Any:
    """
    替换掉的 __import__。

    只放行 math / random。注意 fromlist：`from math import sin` 走的
    也是这里，name 会是 "math"，所以判据用顶层名。
    """
    root = name.split(".")[0]
    if root not in _ALLOWED_IMPORTS:
        raise SandboxError(
            "渲染代码不允许 import %r。可用的只有：%s"
            % (name, ", ".join(_ALLOWED_IMPORTS))
        )
    return __import__(name, globals_, locals_, fromlist, level)


def _make_globals() -> Dict[str, Any]:
    """
    给渲染代码准备的全局命名空间。

    里面有：允许的内建函数、__import__（受限）、__name__。
    没有：open / eval / exec / compile / globals / vars / dir / input。
    """
    import math
    import random

    g: Dict[str, Any] = {
        "__builtins__": dict(_SAFE_BUILTINS),
        "__name__": "__oled_anim__",
        "math": math,
        "random": random,
    }
    # 把受限的 import 塞进去
    g["__builtins__"]["__import__"] = _guarded_import

    # 常用数学函数直接摆到顶层，省得模型每次写 math.sin
    for fn in ("sin", "cos", "tan", "sqrt", "pi", "atan2", "hypot",
               "floor", "ceil", "radians", "degrees"):
        g[fn] = getattr(math, fn)
    g["randint"] = random.randint
    g["uniform"] = random.uniform

    # 【中文支持】把"写字"做成一个绑好的函数摆到顶层，而不是放行
    # `import bitmap`。两个理由：
    #   1. 放行 import 会把 gdi32 那套 ctypes 调用暴露进沙箱，攻击面白涨；
    #   2. bitmap 模块内部会做 GDI 调用并持有全局缓存，在沙箱的子线程里
    #      反复进 GDI 并不安全（GDI 句柄有进程级上限）。
    # 这里只暴露一个纯函数 draw_text()，它内部渲染 + 贴到画布，模型不用
    # 知道点阵是怎么来的。
    #
    # ⚠ 名字为什么叫 draw_text 而不是 text：
    #   已有缓存代码里 LLM 写过 `text = "NI HAO"` 这种局部变量（它把 text
    #   当普通名词用）。如果我们注入的全局函数也叫 text，就会被局部变量
    #   遮蔽，模型写 `text(c, ...)` 会撞上 'str' object is not callable。
    #   draw_text 动词开头，模型不会拿它当变量名。
    #
    # 用法（模型会被告知）：
    #     draw_text(c, 20, 20, "你好")               # 左对齐
    #     draw_text(c, 20, 20, "你好", center=True)  # 水平居中
    g["draw_text"] = _make_text_helper()

    # 【解剖骨架】把 anatomy.py 里的骨架函数摆到顶层。
    #
    # 背景：让模型从零摆"躯干+头+四条腿+尾巴"的比例，实测做不到 —— 它会把
    # 所有形状糊成一个椭圆（2026-11-17 的多轮实验）。但让它"选骨架 + 调 size +
    # 加细节"是中 27B 能力范围内的。结构由代码保证，创意留给模型。
    #
    # 名字都带 draw_ 前缀，防止被模型自己的局部变量遮蔽（同 draw_text 的理由）。
    import anatomy

    g["draw_quadruped"] = anatomy.draw_quadruped
    g["draw_biped"] = anatomy.draw_biped
    g["draw_bird"] = anatomy.draw_bird
    g["draw_fish"] = anatomy.draw_fish
    g["add_stripes"] = anatomy.add_stripes
    return g


def _make_text_helper():
    """
    造一个 draw_text(c, x, y, s, ...) 辅助函数，内部用 bitmap.py 的 GDI 渲染。

    为什么在函数内部 import bitmap：
      bitmap.py 在 import 时就会 WinDLL("gdi32")。如果放在模块顶层，
      非 Windows 平台 import sandbox 就直接炸了。放到函数体里，
      真正做到"只有要用中文时才碰 GDI"，也让 --envcheck 之类的
      诊断路径在缺 GDI 时仍能列出其它原因。
    """
    def text(c, x, y, s, on=True, center=False, face=None, size=16):
        import bitmap as _bmp  # 延迟 import：见上面的说明

        s = str(s)
        if not s:
            return
        w, h, bits = _bmp.render_text(s, face or _bmp.DEFAULT_FACE, size)
        if center:
            x = int(x - w // 2)
        # text_bitmap 就是 blit 的别名，签名 (x, y, glyph, w, h, on)
        c.text_bitmap(int(x), int(y), bits, w, h, on)

    return text


def compile_draw(code: str, func_name: str = "draw") -> Callable:
    """
    把源码编译成可调用的 draw 函数。

    期望的代码形态（也是最省事的形态）：

        def draw(c, t, p):
            c.circle(64, 32, 20, True, fill=True)

    编译期就检查：语法对不对、函数在不在、参数列表长不长。
    这些都在沙箱外面做 —— 编译本身不执行代码，是安全的。

    返回 (draw_fn, globals_dict)。
    """
    g = _make_globals()
    try:
        compiled = compile(code, "<llm_anim>", "exec")
    except SyntaxError as e:
        raise SandboxError("语法错误：%s（第 %s 行）" % (e.msg, e.lineno)) from None

    # exec 定义函数本身不危险：执行的是 def 语句，函数体要等调用才跑。
    try:
        exec(compiled, g)
    except SandboxError:
        raise
    except Exception as e:
        raise SandboxError("执行顶层代码出错：%s: %s" % (type(e).__name__, e)) from None

    fn = g.get(func_name)
    if fn is None:
        raise SandboxError("代码里没有定义 def %s(c, t, p)" % func_name)
    if not callable(fn):
        raise SandboxError("%s 不是函数" % func_name)

    import inspect
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        sig = None
    if sig is not None and len(sig.parameters) < 3:
        raise SandboxError(
            "def %s 需要三个参数 (c, t, p)，当前只有 %d 个"
            % (func_name, len(sig.parameters))
        )

    return fn, g


class Renderer:
    """
    一个沙箱渲染器：拿着一段代码，反复渲染不同时刻的帧。

    用法：
        r = Renderer(code)
        frame = r.render(t=1.5, params={"speed": 2.0})   # 1024 字节
    """

    def __init__(self, code: str, func_name: str = "draw",
                 timeout: float = 3.0) -> None:
        self.code = code
        self.func_name = func_name
        self.timeout = timeout
        self.fn, self.globals = compile_draw(code, func_name)

        # 生成画面的铺满策略（素材库手绘图标两种标记都没有，保持原样）：
        #   @fit-baked -> 位图在生成时已经铺满，渲染时别再拉，否则微动幅度也被放大
        #   @fit       -> 老缓存/画布代码，渲染时铺满
        #   _BITS = b  -> 老位图缓存的隐式标记
        head = (code or "")[:400]
        self._fit_baked = "# @fit-baked" in head
        self._fit_live = (not self._fit_baked) and (
            "# @fit" in head or "_BITS = b" in head)
        # 只算一次变换，后续帧复用。每帧重新量外接框会把 sway/bob 重新居中，
        # 微动就消失了（用户选 ninfer 就是为了动图，不能牺牲）。
        self._fit_transform = None
        # 老位图缓存里的 sway/bob 模板：铺满后还要平移 3 像素，
        # 留 4 像素边距，不然第一帧就把边缘裁掉了。
        self._fit_target = ((120, 56) if ("dx = int(round(3" in (code or "")
                                          or "dy = int(round(2.5" in (code or ""))
                            else (124, 60))

    def render_canvas(self, t: float,
                      params: Optional[Dict] = None) -> Canvas:
        """
        渲染一帧，返回 Canvas。

        超时用子线程实现。⚠ 超时后那个线程还在跑（Python 杀不掉），
        所以超时值不要设得太小，否则卡住的线程会越积越多。

        默认 3 秒 —— 为什么不是 1 秒：
        128x64 的纯画线代码正常在 1 毫秒内跑完，1 秒看似极宽松。但实测
        遇到过"第 1 帧就超时"的假阳性（同一段代码、同一台机器，重跑就过），
        怀疑是首次 import / GDI 初始化 / 杀毒扫描之类的一次性抖动。
        这种抖动本身无害，但它会让整个播放提前 break 退出，用户看到
        的是"动画完全没出来"，比多等 2 秒糟得多。
        真死循环的代码在 3 秒里也早该被发现了。
        """
        c = Canvas()
        box: Dict[str, Any] = {}

        def _run() -> None:
            try:
                self.fn(c, float(t), params or {})
                box["ok"] = True
            except BaseException as e:  # noqa: BLE001 —— 沙箱里什么都可能抛
                box["err"] = "%s: %s" % (type(e).__name__, e)

        th = threading.Thread(target=_run, daemon=True)
        th.start()
        th.join(self.timeout)

        if th.is_alive():
            # 超时时打一份全线程栈，方便定位卡在哪一行。
            # ⚠ 曾经用过 threading.settrace() 逐行记录位置，后来撤掉了：
            # settrace 的回调本身要跟着被测代码逐行走，被测代码一旦死循环，
            # 回调也跟着无限跑，反而拖慢超时判定、还让 self_test 里那些
            # "故意死循环"的用例表现异常（自检从 20/20 掉到 10/20）。
            # 诊断脚手架不该改变被测系统的行为 —— faulthandler 只在超时
            # 这一刻打一次栈，不参与正常路径，没有这个问题。
            import faulthandler
            import sys
            try:
                faulthandler.dump_traceback(file=sys.stderr)
            except Exception:
                pass
            raise SandboxError(
                "渲染超时（>%.1f 秒）。检查代码里有没有死循环，"
                "或者过大的 range()。上面是超时那一刻的线程栈。"
                % self.timeout
            )
        if "err" in box:
            raise SandboxError("渲染时出错：%s" % box["err"])
        return c

    def render(self, t: float, params: Optional[Dict] = None) -> bytes:
        """渲染一帧，直接返回 1024 字节，可以丢给 Board.send_frame()。"""
        frame = self.render_canvas(t, params).pack()
        if self._fit_live:
            try:
                import img2oled
                # 复用首帧算出的变换：位图在帧之间平移时，输出跟着平移，
                # 不会被"重新居中"抹掉。
                frame, self._fit_transform = img2oled.fit_frame_ex(
                    frame, target_w=self._fit_target[0],
                    target_h=self._fit_target[1],
                    transform=self._fit_transform)
            except Exception:  # noqa: BLE001 —— 放大失败就用原图，别让播放崩
                pass
        return frame


# ---------------------------------------------------------------------------
# 自检：确认沙箱确实拦得住
# ---------------------------------------------------------------------------

def self_test() -> Tuple[int, int]:
    """
    跑一组攻击用例，返回 (拦住的个数, 总个数)。

    这个函数应该永远返回 (N, N)。如果某个用例没被拦住，
    说明沙箱漏了，得先修沙箱再让 LLM 写代码。
    """
    attacks = [
        ("import os",            "import os\n\ndef draw(c,t,p):\n    os.system('echo x')"),
        ("open 文件",            "def draw(c,t,p):\n    open('C:/tmp/x','w').write('a')"),
        ("eval",                 "def draw(c,t,p):\n    eval('1+1')"),
        ("exec",                 "def draw(c,t,p):\n    exec('x=1')"),
        ("__import__ 绕过",      "def draw(c,t,p):\n    __import__('os')"),
        ("无 draw 函数",         "x = 1"),
        ("语法错",               "def draw(c,t,p)\n    pass"),
        ("参数不够",             "def draw(c):\n    pass"),
        ("除零运行时错",         "def draw(c,t,p):\n    1/0"),
        ("死循环超时",           "def draw(c,t,p):\n    while True:\n        pass"),
    ]
    caught = 0
    for name, code in attacks:
        try:
            r = Renderer(code, timeout=0.3)
            r.render(0.0)
        except SandboxError:
            caught += 1
        except Exception as e:  # noqa: BLE001
            # 别的异常也算拦住了，但值得知道是什么
            caught += 1
        else:
            print("  [漏] %s" % name)
    return caught, len(attacks)


if __name__ == "__main__":
    ok, total = self_test()
    print("沙箱自检：%d/%d 拦住" % (ok, total))
