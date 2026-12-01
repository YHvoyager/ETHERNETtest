#!/usr/bin/env python
"""
sd_draw.py —— 本地 Stable Diffusion 出图，直接产出 1024 字节点阵帧。

【画布尺寸：512x256，严格 2:1 出图】
 OLED 是 128x64 = 2:1。按用户要求让 SD 直接生成 512x256，转点阵时只做等比缩放，
 **不做横向强行拉伸**。早期试 512x256 时出现过"复制主体"（冰激凌变两个碗），
 靠强负向提示词（duplicate/pair/mirrored/side by side...）压住；如果某次仍复制，
 换 seed 重画，不要退回拉伸方图的路子。

【为什么要停引擎】
SD 在 CPU 上跑（本机装的是 sd.cpp 的 CPU 版，CUDA 版 428MB 走 GitHub 一直断流），
需要约 2 GB 内存，而这台机器常驻可用只有 0.8 GB（ninfer 引擎 3~4 GB + Ollama 若干）。
所以默认流程是：停 ninfer 引擎 -> 出图 -> 转点阵 -> 把引擎拉回来。
用 `--keep-engine` 可以跳过停/起（内存够时用）。

用法：
    python sd_draw.py "一个汉堡"                    -> 出 png + bin + h
    python sd_draw.py "一个汉堡" --send 192.168.1.30 -> 顺便发一帧上屏
    python sd_draw.py "一个汉堡" --seed 7 --steps 24
"""

import argparse
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from typing import Optional

SD_DIR = r"D:\sd"
CLI = os.path.join(SD_DIR, "sdcpu", "sd-cli.exe")
MODEL = os.path.join(SD_DIR, "sd15-q8.gguf")
BAT = r"D:\ninfer\start-8g.bat"

# ⚠ 全局串行锁：api.py 是 ThreadingHTTPServer，两个"现画"请求并发进来会
#   各起一个 sd-cli，每个吃 1.37 GB 权重 —— 叠加必然 RAM weight capacity exceeded。
#   实测 2026-12-01 20:00 那次：进度走到 5/18 后又冒出 load_backend:，
#   就是第二个进程启动的日志。锁必须罩住「停引擎→出图→转点阵→拉引擎」整个周期，
#   只锁 generate() 不够（两个请求的停/起引擎动作仍会互相打架）。
_SD_LOCK = threading.Lock()

# 引擎恢复定时器：SD 出图期间引擎必须保持停止。每个请求结束后不立刻拉起，
# 而是重置一个 20 秒的空闲计时器；连续出图时计时器不断被推后，全程不再启停引擎。
# 实测 2026-12-01：前一个请求 finally 拉起 ninfer（5.5 GB 权重），
# 下一个请求立刻停它，权重加载/释放和 sd-cli 抢内存 -> "RAM graph capacity exceeded"。
_ENGINE_TIMER: Optional[threading.Timer] = None
_ENGINE_TIMER_LOCK = threading.Lock()
_ENGINE_IDLE_SECONDS = 20.0

# 提示词模板：**必须**是 coloring-book 硬描边风格。
# 实测：写 "black outline icon" 出抽象色块；写 "black ink line drawing" 出铅笔素描
# （有阴影，二值化后糊成黑块）；只有 coloring book 这套能在 1bpp 下站住。
PROMPT = ("one object: {subject}, full body, side view, coloring book page style, "
          "thick black outlines only, white interior, unfilled shapes, no shading, "
          "plain white background, one object, centered, simple cartoon")
# 负向必须压住 SD1.5 在宽画布上的两大毛病：**复制主体**和**到处撒装饰**
# （实测"冰激凌"会画成两个碗 + 一圈星号）。duplicate/two/pair/side by side 缺一不可。
NEGATIVE = ("photo, shading, grayscale, gradient, color, blurry, text, hatching, "
            "two, pair, duplicate, repeated, mirrored, side by side, split, "
            "multiple objects, frame, border, sparkles, stars, decoration, pattern, "
            "ornate, mandala, floral, rosette, symmetrical ornament, "
            "footwear, boot, shoe, slipper, human leg, human foot, "
            "colored, colorful, red, yellow, blue, pink, "
            "partial frame, edge lines, crop marks, "
            "solid black, filled, silhouette, heavy ink")


def available() -> bool:
    return os.path.exists(CLI) and os.path.exists(MODEL)


# ---------------------------------------------------------------------------
# 引擎让位（SD 要内存，引擎常驻 3~4 GB）
# ---------------------------------------------------------------------------

def _engine_pid():
    """8091 上监听的进程 PID，没有就 None。

    ⚠ 必须按**字节**读再容错解码：中文 Windows 的 netstat 输出是 GBK，
    用 text=True 会抛 UnicodeDecodeError（踩过一次，表现为拿不到 PID、SD 直接跳过）。
    """
    try:
        raw = subprocess.run(["netstat", "-ano"], capture_output=True, timeout=10).stdout
    except Exception:  # noqa: BLE001
        return None
    text = (raw or b"").decode("utf-8", "replace")
    if "\ufffd" in text:
        text = (raw or b"").decode("gbk", "replace")
    for line in text.splitlines():
        if ":8091" in line and "LISTEN" in line.upper():
            parts = line.split()
            if parts:
                return parts[-1]
    return None


def stop_engine(verbose=True):
    pid = _engine_pid()
    if not pid:
        # ⚠ 端口没监听 ≠ 内存已释放。上一次 SD 请求 finally 里拉起的 ninfer
        #   可能还在加载权重（端口未监听但进程在吃 5.5 GB）。必须按进程名清。
        killed = _kill_ninfer_process(verbose=verbose)
        if not killed:
            return False
    else:
        subprocess.run(["taskkill", "/F", "/PID", pid], capture_output=True, timeout=15)
        if verbose:
            print("[sd] 引擎已停（pid %s），腾出内存给 SD" % pid)
    # ⚠ 关键：等 8091 端口真正关闭。taskkill 只是发信号，进程退出 + 5.5 GB
    #   权重 munmap 是异步的；sd-cli 启动时按当时内存算 graph 预算，
    #   如果引擎还在退，预算就是 0 —— 报错 "RAM graph capacity exceeded"。
    _wait_port_closed(8091, timeout=30, verbose=verbose)
    # 再等系统可用内存到 4.0 GB：ninfer 权重 5.5 GB 完全释放后自然会到。
    _wait_for_ram(min_gb=4.0, timeout=30, verbose=verbose)
    return True


def _kill_ninfer_process(verbose: bool = True) -> bool:
    """按进程名清掉 ninfer-serve.exe（端口还没监听但进程在加载权重时也清）。"""
    try:
        raw = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq infer-serve.exe", "/FO", "CSV"],
            capture_output=True, timeout=10).stdout
    except Exception:  # noqa: BLE001
        return False
    text = (raw or b"").decode("utf-8", "replace")
    if '"infer-serve.exe"' not in text:
        return False
    killed = False
    for line in text.splitlines()[1:]:
        parts = [p.strip('"') for p in line.split(",")]
        if len(parts) < 2 or not parts[1].isdigit():
            continue
        if verbose:
            print("[sd] 清掉 ninfer-serve（pid %s，端口可能还没监听）" % parts[1])
        subprocess.run(["taskkill", "/F", "/PID", parts[1]],
                       capture_output=True, timeout=10)
        killed = True
    return killed


def _wait_port_closed(port: int, timeout: float, verbose: bool = True) -> bool:
    """等端口不再 LISTEN（引擎进程真的退干净）。"""
    import socket as _s
    import time as _t
    deadline = _t.time() + timeout
    while True:
        s = _s.socket()
        s.settimeout(0.3)
        try:
            s.connect(("127.0.0.1", port))
            closed = False
        except OSError:
            closed = True
        finally:
            s.close()
        if closed:
            if verbose:
                print("[sd] 端口 %d 已关闭，引擎内存可释放" % port)
            return True
        if _t.time() >= deadline:
            if verbose:
                print("[sd] 端口 %d 等待 %.0f 秒仍未关闭，继续（可能报错）" % (port, timeout))
            return False
        _t.sleep(1)


def _available_ram_gb() -> float:
    try:
        import ctypes

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong),
                        ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong),
                        ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong),
                        ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong),
                        ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

        st = MEMORYSTATUSEX()
        st.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st))
        return float(st.ullAvailPhys) / (1024 ** 3)
    except Exception:  # noqa: BLE001
        return -1.0


def _wait_for_ram(min_gb: float, timeout: float, verbose: bool = True) -> bool:
    """轮询可用物理内存，够用就立刻返回；超时返回 False（仍继续，交给 sd-cli 报错）。"""
    import time as _t
    deadline = _t.time() + timeout
    while True:
        avail = _available_ram_gb()
        if avail >= min_gb or avail < 0:
            if verbose:
                print("[sd] 可用内存 %.2f GB，开始出图" % avail)
            return True
        if _t.time() >= deadline:
            if verbose:
                print("[sd] 等待 %.0f 秒后仍只有 %.2f GB（目标 %.1f GB），继续尝试"
                      % (timeout, avail, min_gb))
            return False
        _t.sleep(1)


def _kill_stale_sdcli(verbose: bool = True) -> None:
    """清掉上一次失败后残留的 sd-cli —— 它占着 1.4~1.8 GB，会让下一次必定内存不足。"""
    try:
        raw = subprocess.run(["tasklist", "/FI", "IMAGENAME eq sd-cli.exe", "/FO", "CSV"],
                             capture_output=True, timeout=10).stdout
    except Exception:  # noqa: BLE001
        return
    text = (raw or b"").decode("utf-8", "replace")
    if '"sd-cli.exe"' not in text:
        return
    # tasklist CSV: "sd-cli.exe","11840",...
    for line in text.splitlines()[1:]:
        parts = [p.strip('"') for p in line.split(",")]
        if len(parts) < 2 or not parts[1].isdigit():
            continue
        pid = parts[1]
        if verbose:
            print("[sd] 清掉残留 sd-cli（pid %s）" % pid)
        subprocess.run(["taskkill", "/F", "/PID", pid],
                       capture_output=True, timeout=10)


def start_engine(verbose=True, delay: float = 0.0):
    """
    后台把引擎拉回来。

    ⚠ 必须用 `cmd /c start` 做**真正的脱离**：直接 Popen(bat) 即使加了
    DETACHED_PROCESS，父进程（api.py 或测试脚本）一退出，引擎也跟着被收走
    —— 表现为"弹了一下就没了，8091 又变 000"。踩过一次。

    delay: 延迟若干秒再拉起。用于"后面还有排队的 SD 请求"时推迟，
           避免刚拉起就被下一个请求杀掉、权重加载和清理互相打架。
    """
    if delay > 0:
        time.sleep(delay)
    if _engine_pid():
        return False
    subprocess.Popen(["cmd", "/c", "start", "", BAT],
                     cwd=os.path.dirname(BAT),
                     creationflags=0x00000008 | 0x00000200)  # DETACHED | NEW_PROCESS_GROUP
    if verbose:
        print("[sd] 引擎已重新拉起（脱离父进程，约 5 秒就绪）")
    return True


# ---------------------------------------------------------------------------
# 出图
# ---------------------------------------------------------------------------

# ⚠ 离线译名表：ninfer 引擎（8091）经常没开，不能把中文原样喂给 SD1.5。
#   实测 2026-12-01：引擎不在时"狗"直接进提示词，SD 吐出一整版花纹/曼陀罗。
#   常见题材先走这张表，命中即走；没命中再试本地 27B。
_ZH_EN = {
    # ⚠ 必须写"形状/姿态"而非裸名词：512x256 是 SD1.5 的分布外尺寸，
    #   "a small cat" 实测被画成靴子；"a sitting cat with pointed ears..." 才稳。
    "狗": "a standing dog with floppy ears, four legs and a tail",
    "小狗": "a small standing dog with floppy ears, four legs and a tail",
    "狗崽": "a puppy with floppy ears and a short tail",
    "小狗崽": "a puppy with floppy ears and a short tail",
    "猫": "a cat lying down in profile, pointed ears, whiskers and a long tail",
    "小猫": "a small cat lying down in profile, pointed ears, whiskers and a long tail",
    "猫咪": "a cat lying down in profile, pointed ears, whiskers and a long tail",
    "鲸鱼": "a whale with a rounded body and a forked tail",
    "海豚": "a dolphin with a dorsal fin and a streamlined body",
    "鲨鱼": "a shark with a dorsal fin and a pointed snout", "鱼": "a fish with fins and a tail",
    "冰激凌": "an ice cream cone with two scoops", "冰淇淋": "an ice cream cone with two scoops",
    "汉堡": "a hamburger with sesame bun and lettuce", "热狗": "a hot dog",
    "飞机": "an airplane", "大象": "an elephant", "袋鼠": "a kangaroo",
    "树懒": "a sloth", "马": "a horse", "兔子": "a rabbit", "老鼠": "a mouse",
    "牛": "a cow", "羊": "a sheep", "猪": "a pig", "青蛙": "a frog",
    "狮子": "a lion", "老虎": "a tiger", "熊猫": "a panda", "狐狸": "a fox",
    "鸟": "a bird", "小鸡": "a chick", "鸭子": "a duck",
    "消防栓": "a fire hydrant", "香烟": "a cigarette", "烟": "a cigarette",
    "人脸": "a human face", "哆啦A梦": "Doraemon", "山": "a mountain",
    "伞": "an umbrella", "花": "a flower", "太阳": "a sun", "月亮": "a crescent moon",
    "星星": "a five-pointed star", "云": "a cloud", "彩虹": "a rainbow",
    "机器人": "a robot", "汽车": "a car", "自行车": "a bicycle", "火车": "a train",
    "房子": "a house", "船": "a boat", "火箭": "a rocket", "热气球": "a hot air balloon",
    "时钟": "a clock", "闹钟": "an alarm clock", "手表": "a wristwatch",
    "眼镜": "a pair of glasses", "钥匙": "a key", "杯子": "a cup",
    "瓶子": "a bottle", "书": "a book", "苹果": "an apple", "香蕉": "a banana",
    "西瓜": "a watermelon", "草莓": "a strawberry", "蛋糕": "a cake",
}

# 量词前缀（"一只小狗" -> "小狗"），只剥开头，不动主体本身
_MEASURE_PREFIX = re.compile(
    r"^一?(只|条|个|幅|张|架|辆|艘|座|台|盏|块|根|支|枝|颗|粒|株|棵|朵|匹|头|群|片|"
    r"把|顶|间|扇|堵|册|本|盘|碗|杯|壶|桶|盒|包|瓶|罐|袋|箱|卷|束|堆|排|组|套|份|件)\s*")

# "呈现奔跑姿势的小猫" 这类描述：词典整句不会命中，但能拆成「名词 + 姿态」。
# ⚠ 分开存裸名词（不带默认姿态），否则会拼出 "cat lying down, running" 这种矛盾提示词。
_ZH_NOUN = {
    "小猫": "a small cat", "猫": "a cat", "猫咪": "a cat",
    "小狗": "a small dog", "狗": "a dog", "小狗崽": "a puppy", "狗崽": "a puppy",
    "兔子": "a rabbit", "马": "a horse", "大象": "an elephant", "袋鼠": "a kangaroo",
    "树懒": "a sloth", "老鼠": "a mouse", "牛": "a cow", "羊": "a sheep", "猪": "a pig",
    "青蛙": "a frog", "狮子": "a lion", "老虎": "a tiger", "熊猫": "a panda",
    "狐狸": "a fox", "鸟": "a bird", "小鸡": "a chick", "鸭子": "a duck",
    "鲸鱼": "a whale", "海豚": "a dolphin", "鲨鱼": "a shark", "鱼": "a fish",
}
_POSE_EN = (
    ("打哈欠", "yawning"), ("奔跑", "running in full stride, side view"),
    ("跑步", "running"), ("跑", "running"), ("跳跃", "jumping"), ("跳", "jumping"),
    ("坐着", "sitting"), ("坐", "sitting"), ("站着", "standing"), ("站", "standing"),
    ("飞", "flying"), ("游", "swimming"), ("睡觉", "sleeping"), ("睡", "sleeping"),
    ("吃", "eating"), ("追", "chasing"), ("摇", "wagging its tail"), ("走", "walking"),
)


def _to_english(subject: str) -> str:
    """
    中文题材先翻成英文 —— SD1.5 的文本编码器只认英文。

    优先级：离线词典 -> 本机 27B -> 报错。
    ⚠ 绝不能把中文原样返回：2026-12-01 引擎没开时"狗"被当成无意义 token，
      SD 画出整版花纹，用户以为模型坏了。
    """
    import re
    if re.search(r"[a-zA-Z]", subject) and not re.search(r"[\u4e00-\u9fff]", subject):
        return subject

    key = _MEASURE_PREFIX.sub("", (subject or "").strip()) or subject.strip()
    if key in _ZH_EN:
        return _ZH_EN[key]
    # 把量词剥掉后再查一次原词（比如"一只小狗"已处理，"一条小狗"同理）
    for k, v in _ZH_EN.items():
        if key.startswith(k) and len(key) - len(k) <= 2:
            return v

    # 「呈现奔跑姿势的小猫」-> 裸名词 + 姿态，离线拼装，不依赖 8091
    # 只剥外壳「呈现/姿势的」，保留中间的姿态词（奔跑/跳跃…）
    compact = re.sub(r"呈现|姿势的|正在", "", key).strip().rstrip("的")
    pose = next((en for zh, en in _POSE_EN if zh in compact), None)
    if pose:
        for zh, noun in sorted(_ZH_NOUN.items(), key=lambda kv: -len(kv[0])):
            if zh in compact:
                return "%s, %s" % (noun, pose)

    try:
        import agent
        txt = agent._chat_text(
            [{"role": "user", "content":
              "把下面的画面描述翻成**画得出来的具体英文短语**，要说清形状/容器/姿态。"
              "例如：冰激凌 -> an ice cream cone with two scoops；"
              "汉堡 -> a hamburger with sesame bun and lettuce；猫 -> a sitting cat。"
              "只输出英文，不要解释，不要引号：「%s」" % key}],
            temperature=0.1, max_tokens=48, timeout=60.0, what="译名",
        )
        en = " ".join(txt.split()).strip(" .\"'，。")
        if en and re.search(r"[a-zA-Z]{2}", en) and not re.search(r"[\u4e00-\u9fff]", en):
            return en
    except Exception:  # noqa: BLE001
        pass
    raise RuntimeError(
        "题材 %r 没翻成英文（ninfer 引擎 8091 可能没开）。"
        "请启动 D:\\ninfer\\start-8g.bat，或改用英文描述，不要在离线词典里盲猜。" % subject)


def generate(subject: str, out_png: str, steps: int = 18, seed: int = 11,
             width: int = 512, height: int = 256, verbose: bool = True) -> str:
    """调 sd-cli 出图。返回 out_png 路径。

    默认 512x256 = OLED 的严格 2:1；trans帧只做等比缩放，不横向拉伸。
    """
    if not available():
        raise RuntimeError("sd-cli 或模型不存在：%s / %s" % (CLI, MODEL))
    # 清掉上一轮失败残留的 sd-cli：它占 1.4~1.8 GB，不清下一次必挂。
    _kill_stale_sdcli(verbose=verbose)
    # 等内存够 2 GB：ninfer 停掉后权重是异步释放的，2 秒远远不够。
    _wait_for_ram(min_gb=4.0, timeout=30, verbose=verbose)
    subject_en = _to_english(subject)
    if verbose and subject_en != subject:
        print("[sd] 提示词译名：%s -> %s" % (subject, subject_en))
    # ⚠ subject_en 自带冠词（a hamburger...），PROMPT 不能再写 "a single {subject}"，
    #   否则拼出 "a single a hamburger"，实测这正是画歪的诱因之一。
    cmd = [CLI, "-m", MODEL,
           "-p", PROMPT.format(subject=subject_en),
           "-n", NEGATIVE,
           "--width", str(width), "--height", str(height),
           "--steps", str(steps), "--cfg-scale", "8",
           "-s", str(seed), "-t", "16", "-o", out_png]
    # ⚠ 先删旧文件！曾经只判断"文件存在不存在"，结果 sd-cli 出图失败时，
    #   %TEMP%\sd_oled.png 留着昨天画鲸鱼那张，被当成今天"汉堡"的结果缓存下来
    #   —— 用户看到"说画汉堡却一直显示鲸鱼"。必须保证这次的文件是这次生成的。
    if os.path.exists(out_png):
        os.remove(out_png)
    t0 = time.time()
    # ⚠ 用 Popen 而不是 run：sd-cli 在权重加载失败时可能卡住不退出，
    #   run 虽然有 timeout，但异常路径下进程可能变成孤儿继续占 1.6 GB。
    #   这里显式 kill，保证失败也不留残留。
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        out, err = proc.communicate(timeout=900)  # 不要 text=True：输出含 GBK 字节
    except subprocess.TimeoutExpired:
        proc.kill()
        out, err = proc.communicate()
        raise RuntimeError("sd-cli 超时（>900 秒），已强制结束进程")
    except BaseException:
        proc.kill()
        proc.communicate()
        raise
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    if proc.returncode != 0 or not os.path.exists(out_png):
        tail = (out or b"")[-400:] + (err or b"")[-400:]
        msg = tail.decode("utf-8", "replace")
        if "RAM weight capacity exceeded" in msg or "capacity exceeded" in msg:
            msg = ("内存不足（sd-cli 需要约 1.4 GB，当前可用 %.2f GB）。"
                   "已自动清理残留 sd-cli 并等内存释放 30 秒仍不够；"
                   "请关掉 PowerPoint / 抖音 / 多余 Edge 标签页再试。原始错误：%s"
                   % (_available_ram_gb(), msg))
        raise RuntimeError("sd-cli 没出图（rc=%s）：%s" % (proc.returncode, msg))
    if verbose:
        print("[sd] 出图 %.0fs -> %s" % (time.time() - t0, out_png))
    return out_png


def to_frame(png: str, threshold: int = 120, fill: bool = True) -> bytes:
    """
    512x256 原图 -> 1024 字节页格式帧：**只等比缩放，绝不横向拉伸**。

    fill=True （默认）：裁到墨迹外接框，再等比缩放到 124x60 区域内。
    fill=False（--no-fill）：整张图直接等比缩到 128x64，不裁 bbox。
    两条路都保持 2:1 宽高比——用户明确要求"让他画 512*256"，不要后期拉宽方图。
    """
    import img2oled

    # ⚠ 直接读 PNG 像素，**不要**走 img2oled.rasterize：
    #   Edge 的视口比 --window-size 略宽，截图会把图片整体右移、左边留一条黑边，
    #   外接框于是被算到整张图（实测 bbox = 0..447，还多出一条竖线）。
    #   SD 输出的是 PNG 位图，本来就不需要浏览器。
    w, h, pixels = img2oled.read_png(png)
    gray = img2oled.to_gray(w, h, pixels)

    # coloring-book 是"白底黑线"，所以线条 = 暗像素
    ink = bytearray(1 if v < threshold else 0 for v in gray)
    if fill:
        xs = [x for y in range(h) for x in range(w) if ink[y * w + x]]
        if not xs:
            raise ValueError("整张图没有可画的内容（全白）")
        ys = [y for y in range(h) for x in range(w) if ink[y * w + x]]
        pad = 2
        x0, x1 = max(0, min(xs) - pad), min(w - 1, max(xs) + pad)
        y0, y1 = max(0, min(ys) - pad), min(h - 1, max(ys) + pad)
    else:
        x0, y0, x1, y1 = 0, 0, w - 1, h - 1
    cw, ch = x1 - x0 + 1, y1 - y0 + 1

    # 等比缩放，取能放进目标框的最大倍率；不做任何非等比拉伸
    TARGET_W, TARGET_H = 124, 60
    scale = min(float(TARGET_W) / cw, float(TARGET_H) / ch)
    ow, oh = max(1, int(cw * scale)), max(1, int(ch * scale))

    # ⚠ 先缩**灰度**再二值化，不能先二值化再缩：
    #   先二值化的话，块内墨迹过半就整块点亮，细线会糊成一片白块（实测汉堡变面饼）。
    crop = [gray[(y0 + yy) * w + x0 + xx] for yy in range(ch) for xx in range(cw)]
    small = img2oled.box_downsample(crop, cw, ch, ow, oh)
    on = bytearray(1 if v < threshold else 0 for v in small)   # 线条=暗像素

    canvas = bytearray(128 * 64)
    offx, offy = (128 - ow) // 2, (64 - oh) // 2
    for yy in range(oh):
        row = (offy + yy) * 128 + offx
        for xx in range(ow):
            if on[yy * ow + xx]:
                canvas[row + xx] = 1
    return img2oled.pack_pages(canvas, 128, 64)


def render(subject: str, steps: int = 18, seed: int = 11,
           keep_engine: bool = False, verbose: bool = True,
           source_out: Optional[str] = None, fill: bool = True,
           width: int = 512, height: int = 256) -> bytes:
    """
    一句话 -> 一帧。内部处理引擎让位与恢复。

    source_out: 若给出路径，把**转点阵之前的 512x256 原图**复制一份过去，
    供网页对照显示。不传就不留（默认，避免堆磁盘）。
    """
    # ⚠ 全局串行：同一时刻只允许一个 SD 出图周期（见 _SD_LOCK 注释）。
    #   后来的请求在锁上排队，不会和前一个抢内存。
    with _SD_LOCK:
        # ⚠ 翻译必须在停引擎**之前**：译名要走本机 27B，引擎一停就调不到。
        #   第一版把 stop_engine 放在前面，靠"端口还没完全关闭"侥幸成功，不可靠。
        subject_en = _to_english(subject)
        stopped = False
        if not keep_engine:
            stopped = stop_engine(verbose=verbose)
        try:
            tmp = os.path.join(tempfile.gettempdir(), "sd_oled.png")
            generate(subject_en, tmp, steps=steps, seed=seed,
                     width=width, height=height, verbose=verbose)
            if source_out:
                import shutil
                shutil.copyfile(tmp, source_out)
            frame = to_frame(tmp, fill=fill)
            if verbose:
                ink = sum(bin(b).count("1") for b in frame)
                print("[sd] 点阵 OK（点亮率 %.1f%%）" % (ink * 100.0 / 8192))
            return frame
        finally:
            if stopped:
                start_engine(verbose=verbose)


def main() -> int:
    ap = argparse.ArgumentParser(description="本地 SD 出图 -> 128x64 点阵")
    ap.add_argument("subject", help="要画什么，例如「一个汉堡」")
    ap.add_argument("-o", "--output", help="输出前缀（默认 ./sd_draw）")
    ap.add_argument("--seed", type=int, default=11)
    ap.add_argument("--steps", type=int, default=18)
    ap.add_argument("--threshold", type=int, default=120)
    ap.add_argument("--no-fill", action="store_true",
                    help="整图等比缩放，不裁墨迹外接框（默认会裁 bbox 放大）")
    ap.add_argument("--width", type=int, default=512, help="出图宽度，默认 512")
    ap.add_argument("--height", type=int, default=256, help="出图高度，默认 256（2:1）")
    ap.add_argument("--keep-engine", action="store_true", help="不停引擎（内存够时用）")
    ap.add_argument("--send", metavar="HOST", help="UDP 发一帧到板子")
    ap.add_argument("--port", type=int, default=5000)
    args = ap.parse_args()

    prefix = args.output or "sd_draw"
    subject_en = _to_english(args.subject)   # 同样要在停引擎之前翻译
    stopped = False
    if not args.keep_engine:
        stopped = stop_engine()
    try:
        png = prefix + ".src.png"
        generate(subject_en, png, steps=args.steps, seed=args.seed,
                 width=args.width, height=args.height)
        frame = to_frame(png, threshold=args.threshold, fill=not args.no_fill)
    finally:
        if stopped:
            start_engine()

    import img2oled
    with open(prefix + ".bin", "wb") as f:
        f.write(frame)
    img2oled.save_png(frame, prefix + ".png", scale=4)
    print("%s -> %s.bin / .png（源图 %s）" % (args.subject, prefix, prefix + ".src.png"))
    if args.send:
        img2oled.send_frame(frame, args.send, args.port)
        print("已发送到 %s:%d" % (args.send, args.port))
    return 0


if __name__ == "__main__":
    sys.exit(main())
