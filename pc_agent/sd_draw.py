#!/usr/bin/env python
"""
sd_draw.py —— 本地 Stable Diffusion 出图，直接产出 1024 字节点阵帧。

【画布尺寸：512x512 原生方图 + 自动裁主体】
 OLED 是 128x64 = 2:1。试过直接按 512x256（严格 2:1）生成，结果 SD1.5 在训练分布外
 疯狂复制主体（冰激凌画成两个碗）。最终方案是：**512x512 原生尺寸出图**，
 再由 to_frame() 按墨迹外接框裁掉空白、等比铺满 128x64。详见 to_frame() 的说明。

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
import subprocess
import sys
import tempfile
import time
from typing import Optional

SD_DIR = r"D:\sd"
CLI = os.path.join(SD_DIR, "sdcpu", "sd-cli.exe")
MODEL = os.path.join(SD_DIR, "sd15-q8.gguf")
BAT = r"D:\ninfer\start-8g.bat"

# 提示词模板：**必须**是 coloring-book 硬描边风格。
# 实测：写 "black outline icon" 出抽象色块；写 "black ink line drawing" 出铅笔素描
# （有阴影，二值化后糊成黑块）；只有 coloring book 这套能在 1bpp 下站住。
PROMPT = ("a single {subject}, coloring book page style, thick black outlines only, "
          "white interior, unfilled shapes, no shading, white background, "
          "one object, centered, simple cartoon")
# 负向必须压住 SD1.5 在宽画布上的两大毛病：**复制主体**和**到处撒装饰**
# （实测"冰激凌"会画成两个碗 + 一圈星号）。duplicate/two/pair/side by side 缺一不可。
NEGATIVE = ("photo, shading, grayscale, gradient, color, blurry, text, hatching, "
            "two, pair, duplicate, repeated, mirrored, side by side, split, "
            "multiple objects, frame, border, sparkles, stars, decoration, pattern, "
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
        return False
    subprocess.run(["taskkill", "/F", "/PID", pid], capture_output=True, timeout=15)
    if verbose:
        print("[sd] 引擎已停（pid %s），腾出内存给 SD" % pid)
    time.sleep(2)
    return True


def start_engine(verbose=True):
    """
    后台把引擎拉回来。

    ⚠ 必须用 `cmd /c start` 做**真正的脱离**：直接 Popen(bat) 即使加了
    DETACHED_PROCESS，父进程（api.py 或测试脚本）一退出，引擎也跟着被收走
    —— 表现为"弹了一下就没了，8091 又变 000"。踩过一次。
    """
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

def _to_english(subject: str) -> str:
    """
    中文题材先翻成英文 —— SD1.5 的文本编码器只认英文。

    实测：直接把"汉堡"塞进提示词，出来是一堆花纹/两个并排的怪东西（模型把中文
    当成了无意义 token）。翻成 "a hamburger" 后立刻正常。

    翻译走本机 27B（1~2 秒）；引擎不在或翻译失败就原样返回，不阻塞出图。
    """
    import re
    if re.search(r"[a-zA-Z]", subject) and not re.search(r"[\u4e00-\u9fff]", subject):
        return subject
    try:
        import agent
        txt = agent._chat_text(
            [{"role": "user", "content":
              "把下面的画面描述翻成**画得出来的具体英文短语**，要说清形状/容器/姿态。"
              "例如：冰激凌 -> an ice cream cone with two scoops；"
              "汉堡 -> a hamburger with sesame bun and lettuce；猫 -> a sitting cat。"
              "只输出英文，不要解释，不要引号：「%s」" % subject}],
            temperature=0.1, max_tokens=48, timeout=60.0, what="译名",
        )
        en = " ".join(txt.split()).strip(" .\"'，。")
        if en and re.search(r"[a-zA-Z]{2}", en):
            return en
    except Exception:  # noqa: BLE001
        pass
    return subject


def generate(subject: str, out_png: str, steps: int = 18, seed: int = 11,
             width: int = 512, height: int = 512, verbose: bool = True) -> str:
    """调 sd-cli 出图。返回 out_png 路径。\n\n    默认 512x512 = SD1.5 的原生尺寸，最稳；不要随手改成 2:1（见 to_frame 的说明）。\n    """
    if not available():
        raise RuntimeError("sd-cli 或模型不存在：%s / %s" % (CLI, MODEL))
    subject_en = _to_english(subject)
    if verbose and subject_en != subject:
        print("[sd] 提示词译名：%s -> %s" % (subject, subject_en))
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
    proc = subprocess.run(cmd, capture_output=True, timeout=900)  # 不要 text=True：sd-cli 输出含 GBK 字节，解码会崩
    if proc.returncode != 0 or not os.path.exists(out_png):
        tail = (proc.stdout or b"")[-400:] + (proc.stderr or b"")[-400:]
        raise RuntimeError("sd-cli 没出图（rc=%s）：%s"
                           % (proc.returncode, tail.decode("utf-8", "replace")))
    if verbose:
        print("[sd] 出图 %.0fs -> %s" % (time.time() - t0, out_png))
    return out_png


def to_frame(png: str, threshold: int = 120, fill: bool = True) -> bytes:
    """
    图片 -> 1024 字节页格式帧：**自动裁到主体，再铺满 128x64**。

    【为什么不再固定按 2:1 生成】
    SD1.5 只学过 512x512 方图，2:1 属于训练分布之外，宽画布会诱导它"填满宽度"
    （实测冰激凌连出三个碗）。所以是 **512x512 出图 + 后处理裁切**。

    【fill=True：非等比铺满】
    旧版用 `min(126/cw, 60/ch)` 等比缩放：方图主体缩放后约 60x60，
    在 128x64 屏上**左右各空 34 像素**（用户截图就是这个问题）。
    现在改成宽高**分别缩放**到 124x60，把主体拉宽填满；
    横向拉伸上限和 `img2oled.fit_frame` 一致（4.6 倍），细长主体也能铺满。
    fill=False 保留旧行为（纯等比，供 agent 统一交给 Renderer 铺满，避免二次拉伸）。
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
    xs = [x for y in range(h) for x in range(w) if ink[y * w + x]]
    if not xs:
        raise ValueError("整张图没有可画的内容（全白）")
    ys = [y for y in range(h) for x in range(w) if ink[y * w + x]]
    pad = 2
    x0, x1 = max(0, min(xs) - pad), min(w - 1, max(xs) + pad)
    y0, y1 = max(0, min(ys) - pad), min(h - 1, max(ys) + pad)
    cw, ch = x1 - x0 + 1, y1 - y0 + 1

    # 目标尺寸：留 2 像素边，别贴死屏
    TARGET_W, TARGET_H = 124, 60
    MAX_STRETCH = 4.6    # 与 img2oled.fit_frame 一致：细长主体也要能拉到满宽
    if fill:
        # 先按高度等比缩放，得到"不变形"的基准宽度
        base_w = cw * (float(TARGET_H) / ch)
        # 横向拉伸比：想把 base_w 拉到 TARGET_W，但最多 1.9 倍
        sx = min(float(TARGET_W) / base_w, MAX_STRETCH) if base_w > 0 else 1.0
        sx = max(1.0, sx)          # 主体本来就宽于屏时不要往回缩
        ow = max(1, min(TARGET_W, int(base_w * sx)))
        oh = TARGET_H
    else:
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
           source_out: Optional[str] = None, fill: bool = True) -> bytes:
    """
    一句话 -> 一帧。内部处理引擎让位与恢复。

    source_out: 若给出路径，把**转点阵之前的 512x512 原图**复制一份过去，
    供网页对照显示。不传就不留（默认，避免堆磁盘）。
    """
    # ⚠ 翻译必须在停引擎**之前**：译名要走本机 27B，引擎一停就调不到。
    #   第一版把 stop_engine 放在前面，靠"端口还没完全关闭"侥幸成功，不可靠。
    subject_en = _to_english(subject)
    stopped = False
    if not keep_engine:
        stopped = stop_engine(verbose=verbose)
    try:
        tmp = os.path.join(tempfile.gettempdir(), "sd_oled.png")
        generate(subject_en, tmp, steps=steps, seed=seed, verbose=verbose)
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
                    help="用旧的等比缩放（两边留空），默认非等比铺满 128x64")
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
        generate(subject_en, png, steps=args.steps, seed=args.seed)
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
