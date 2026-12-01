#!/usr/bin/env python
"""
img2oled.py — 把任意图片/SVG 转成 128x64 单色点阵，直接喂给现有 FB 通道。

【为什么要有这个工具】
让模型"写绘图代码"是错的方向：它看不见自己的输出，128x64 单色屏又没有抗锯齿余量，
一个像素的错位就毁掉造型。但让模型**产出 SVG** 是对的 —— SVG 是结构化文本，
它写得好，而且几何由渲染器保证。于是把两件事分开：

    模型/你/网上素材  --产出-->  SVG 或 PNG/JPG
                                  |
                        本脚本（纯代码，无模型）
                                  |
                    1024 字节帧  --FB/FBSEQ-->  板子 -> SSD1306

【为什么零依赖】
不需要 Pillow、不需要 cairosvg：
  * 光栅化交给 Edge 无头模式（`--screenshot`，把任意图片或 SVG 画进 512x256 的页面）
  * PNG 解码自己写（只处理 Edge 输出的 8bit 真彩、非隔行，够用且可控）
  * 抖动、二值化、C 数组、预览图全部标准库

用法：
    python img2oled.py 图.svg                       -> 图.bin / .h / .png
    python img2oled.py 照片.jpg --mode photo        -> 抖动版
    python img2oled.py icons/ -o frames/            -> 整个目录批量，输出连续帧号
    python img2oled.py 图.svg --ascii               -> 终端里直接看
    python img2oled.py 图.svg --send 192.168.1.30   -> 顺手发一帧到板子（FB 通道）

输出：
    .bin  1024 字节，正好是 FB 通道的载荷（页格式，bit0 在上）
    .h    C 数组，可直接 #include 进固件
    .png  4 倍放大的预览（黑底白点，和屏上观感一致）
"""

import argparse
import base64
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib

W, H = 128, 64


# ---------------------------------------------------------------------------
# 一、把任意图片 / SVG 光栅化成 PNG（借 Edge）
# ---------------------------------------------------------------------------

def _edge_path() -> str:
    for p in (
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ):
        if os.path.exists(p):
            return p
    found = shutil.which("msedge")
    if found:
        return found
    raise SystemExit("找不到 msedge.exe。装 Edge，或改 _edge_path() 里的路径。")


def rasterize(src: str, out_png: str, width: int, height: int,
              background: str = "#000000") -> str:
    """
    用 Edge 无头模式把 src 画进 width x height 的页面并存成 PNG。

    SVG 走 <img src="data:image/svg+xml;base64,...">，位图走对应 mime 的 data URI ——
    统一成 data URI 是为了绕开 file:// 的跨域限制（不设任何 --allow-file-access）。
    `object-fit: contain` 让浏览器自己做等比缩放和居中，脚本不用解析原图尺寸。
    """
    ext = os.path.splitext(src)[1].lower()
    mime = {
        ".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif",
        ".bmp": "image/bmp",
    }.get(ext)
    if mime is None:
        raise SystemExit("不支持的格式：%s（支持 svg/png/jpg/webp/gif/bmp）" % ext)

    with open(src, "rb") as f:
        data = base64.b64encode(f.read()).decode("ascii")

    html = """<!doctype html><html><head><meta charset="utf-8"><style>
html,body{margin:0;padding:0;width:100%%;height:100%%;background:%s;overflow:hidden}
img{width:100%%;height:100%%;object-fit:contain;display:block}
</style></head><body><img src="data:%s;base64,%s"></body></html>""" % (
        background, mime, data)

    tmp_html = out_png + ".html"
    with open(tmp_html, "w", encoding="utf-8") as f:
        f.write(html)

    cmd = [
        _edge_path(), "--headless=new", "--disable-gpu", "--hide-scrollbars",
        "--force-device-scale-factor=1", "--default-background-color=FF000000",
        "--window-size=%d,%d" % (width, height),
        "--screenshot=" + out_png,
        "file:///" + tmp_html.replace("\\", "/"),
    ]
    proc = subprocess.run(cmd, capture_output=True, timeout=120)
    if not os.path.exists(out_png) or os.path.getsize(out_png) < 64:
        raise SystemExit("Edge 光栅化失败：%s" % proc.stderr.decode("utf-8", "replace")[:300])
    return out_png


# ---------------------------------------------------------------------------
# 二、PNG 解码（只支持 Edge 会产出的子集：8bit 真彩/带 alpha、非隔行）
# ---------------------------------------------------------------------------

def read_png(path: str):
    """返回 (w, h, [(r,g,b), ...])。手写解码，省掉 Pillow 依赖。"""
    raw = open(path, "rb").read()
    if raw[:8] != b"\x89PNG\r\n\x1a\n":
        raise SystemExit("不是 PNG")
    pos, idat = 8, b""
    w = h = 0
    bit_depth = color_type = 0
    while pos < len(raw):
        (length,) = struct.unpack(">I", raw[pos:pos + 4])
        tag = raw[pos + 4:pos + 8]
        data = raw[pos + 8:pos + 8 + length]
        pos += 12 + length
        if tag == b"IHDR":
            w, h, bit_depth, color_type, _, _, interlace = struct.unpack(">IIBBBBB", data)
            if interlace:
                raise SystemExit("不支持隔行 PNG")
        elif tag == b"IDAT":
            idat += data
        elif tag == b"IEND":
            break
    if bit_depth != 8 or color_type not in (2, 6):
        raise SystemExit("只支持 8bit RGB/RGBA（Edge 截图就是这两种）")

    channels = 3 if color_type == 2 else 4
    stride = w * channels
    data = zlib.decompress(idat)
    prev = bytearray(stride)
    pixels = []
    p = 0
    for _y in range(h):
        ftype = data[p]
        p += 1
        line = bytearray(data[p:p + stride])
        p += stride
        if ftype == 1:      # Sub
            for i in range(channels, stride):
                line[i] = (line[i] + line[i - channels]) & 0xFF
        elif ftype == 2:    # Up
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 0xFF
        elif ftype == 3:    # Average
            for i in range(stride):
                a = line[i - channels] if i >= channels else 0
                line[i] = (line[i] + ((a + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:    # Paeth
            for i in range(stride):
                a = line[i - channels] if i >= channels else 0
                b = prev[i]
                c = prev[i - channels] if i >= channels else 0
                pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                line[i] = (line[i] + pr) & 0xFF
        prev = line
        for x in range(w):
            o = x * channels
            pixels.append((line[o], line[o + 1], line[o + 2]))
    return w, h, pixels


# ---------------------------------------------------------------------------
# 三、缩放 / 抖动 / 打包
# ---------------------------------------------------------------------------

def to_gray(w, h, pixels):
    """亮度（0..255），白=亮。用 Rec.601 的整数近似。"""
    return [((r * 77 + g * 150 + b * 29) >> 8) for (r, g, b) in pixels]


def box_downsample(gray, w, h, ow, oh):
    """整数倍盒式降采样：把 supersample 的灰阶平均回 128x64。"""
    out = []
    for oy in range(oh):
        y0 = oy * h // oh
        y1 = max(y0 + 1, (oy + 1) * h // oh)
        for ox in range(ow):
            x0 = ox * w // ow
            x1 = max(x0 + 1, (ox + 1) * w // ow)
            total = n = 0
            for y in range(y0, y1):
                base = y * w
                for x in range(x0, x1):
                    total += gray[base + x]
                    n += 1
            out.append(total // max(1, n))
    return out


def dither_fs(gray, w, h, threshold=128):
    """
    Floyd–Steinberg 误差扩散。用于照片/有明暗层次的素材：
    128x64 单色屏上，抖动比硬阈值保留了更多可辨认的层次。
    """
    buf = [float(v) for v in gray]
    on = bytearray(w * h)
    for y in range(h):
        for x in range(w):
            i = y * w + x
            v = buf[i]
            bit = 255 if v >= threshold else 0
            on[i] = 1 if bit else 0
            err = v - bit
            if x + 1 < w:
                buf[i + 1] += err * 7 / 16
            if y + 1 < h:
                if x > 0:
                    buf[i + w - 1] += err * 3 / 16
                buf[i + w] += err * 5 / 16
                if x + 1 < w:
                    buf[i + w + 1] += err * 1 / 16
    return on


def threshold_plain(gray, w, h, threshold=128):
    """硬阈值。用于 SVG/图标这类本来就是纯黑白线稿的素材，边缘最干净。"""
    return bytearray(1 if v >= threshold else 0 for v in gray)


def enhance(frame: bytes, w: int = 128, h: int = 64, thicken: bool = True,
            fill_holes: bool = True, denoise: bool = True,
            max_coverage: float = 0.30) -> bytes:
    """
    出图后的"收拾"一遍：1-bit 屏上最毁观感的是三件事——
      1) 1 像素细线  → 在 0.96 英寸屏上直接看不见（先膨胀 1 圈）
      2) 孤立单点    → 看起来像屏幕坏点（去掉）
      3) 1 像素小洞  → 看起来像脏东西（填掉）
    只做保守处理：覆盖率已经 >30% 的图不再膨胀，避免糊成一块。
    """
    on = bytearray(w * h)
    for y in range(h):
        page, bit = y >> 3, 1 << (y & 7)
        base = page * w
        for x in range(w):
            if frame[base + x] & bit:
                on[y * w + x] = 1

    def neighbors(x, y):
        for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1), (-1, -1), (1, -1), (-1, 1), (1, 1)):
            nx, ny = x + dx, y + dy
            if 0 <= nx < w and 0 <= ny < h:
                yield nx, ny

    if denoise:                                  # 去孤立点（8 邻域全黑）
        drop = [i for i in range(w * h) if on[i] and not any(on[ny * w + nx] for nx, ny in neighbors(i % w, i // w))]
        for i in drop:
            on[i] = 0

    if thicken:
        lit = sum(on)
        if lit / float(w * h) <= max_coverage:
            grown = bytearray(on)
            for y in range(h):
                for x in range(w):
                    if on[y * w + x]:
                        continue
                    lit_nb = sum(1 for nx, ny in neighbors(x, y) if on[ny * w + nx])
                    if lit_nb >= 2:              # 跨在两条线之间才补，避免整圈外扩成胖子
                        grown[y * w + x] = 1
            on = grown

    if fill_holes:                               # 填 1 像素小洞
        for y in range(1, h - 1):
            for x in range(1, w - 1):
                i = y * w + x
                if not on[i] and sum(1 for nx, ny in neighbors(x, y) if on[ny * w + nx]) >= 7:
                    on[i] = 1

    out = bytearray(w * ((h + 7) // 8))
    for y in range(h):
        page, bit = y >> 3, 1 << (y & 7)
        base = page * w
        for x in range(w):
            if on[y * w + x]:
                out[base + x] |= bit
    return bytes(out)


def pack_pages(on, w, h) -> bytes:
    """
    打包成 SSD1306 页格式：1024 字节 = 8 页 x 128 列，每字节是该列 8 个像素，
    bit0 在最上面。与工程里的 framebuf.h 完全一致，板子收到不用改就能 memcpy。
    """
    out = bytearray(w * ((h + 7) // 8))
    for y in range(h):
        page = y >> 3
        bit = y & 7
        row_base = page * w
        for x in range(w):
            if on[y * w + x]:
                out[row_base + x] |= (1 << bit)
    return bytes(out)


def fit_transform(frame: bytes, w: int = 128, h: int = 64,
                  target_w: int = 124, target_h: int = 60,
                  max_stretch: float = 4.6):
    """
    只算「怎么铺满」的变换参数，不改帧。

    返回 (x0, y0, cw, ch, ow, oh, offx, offy) 或 None（空帧 / 本来就铺满了）。
    拆出这一步是为了让动画所有帧共用同一个变换：如果每帧都重新量外接框，
    sway/bob 的位移会被"重新居中"抵消掉，用户就看不到微动了。

    max_stretch 是横向/纵向缩放比的上限。1.9 太保守：冰激凌原本只占 22% 宽，
    1.9 倍后仍只有 41%，用户仍看到两边空着。4.6 才能把细长主体拉到满宽。
    """
    on = bytearray(w * h)
    for y in range(h):
        page, bit = y >> 3, 1 << (y & 7)
        base = page * w
        for x in range(w):
            if frame[base + x] & bit:
                on[y * w + x] = 1

    xs, ys = [], []
    for y in range(h):
        row = y * w
        for x in range(w):
            if on[row + x]:
                xs.append(x)
                ys.append(y)
    if not xs:
        return None
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    cw, ch = x1 - x0 + 1, y1 - y0 + 1

    # 构图已经铺开的（宽高都 >= 85%）不要动：老缓存的汉堡是分散两团，
    # 再 fit 会把缺陷放大成"两个怪东西"。
    if cw >= w * 0.85 and ch >= h * 0.85:
        return None

    base_w = cw * (float(target_h) / ch)
    sx = min(float(target_w) / base_w, max_stretch) if base_w > 0 else 1.0
    sx = max(1.0, sx)
    ow = max(1, min(target_w, int(base_w * sx)))
    oh = target_h
    offx, offy = (w - ow) // 2, (h - oh) // 2
    return x0, y0, cw, ch, ow, oh, offx, offy


def apply_fit(frame: bytes, tf, w: int = 128, h: int = 64) -> bytes:
    """按给定变换贴一帧；tf=None 时原样返回。"""
    if tf is None:
        return frame
    x0, y0, cw, ch, ow, oh, offx, offy = tf
    on = bytearray(w * h)
    for y in range(h):
        page, bit = y >> 3, 1 << (y & 7)
        base = page * w
        for x in range(w):
            if frame[base + x] & bit:
                on[y * w + x] = 1

    out = bytearray(w * ((h + 7) // 8))
    for y in range(oh):
        sy = y0 + int(y * ch / oh)
        for x in range(ow):
            sx_src = x0 + int(x * cw / ow)
            if on[sy * w + sx_src]:
                dy = offy + y
                out[(dy >> 3) * w + offx + x] |= 1 << (dy & 7)
    return bytes(out)


def fit_frame_ex(frame: bytes, w: int = 128, h: int = 64,
                 target_w: int = 124, target_h: int = 60,
                 max_stretch: float = 4.6, transform=None):
    """返回 (铺满后的帧, 本次用的变换)。transform 可传入上帧的变换以复用。"""
    tf = transform if transform is not None else fit_transform(
        frame, w, h, target_w, target_h, max_stretch)
    return apply_fit(frame, tf, w, h), tf


def fit_frame(frame: bytes, w: int = 128, h: int = 64,
              target_w: int = 124, target_h: int = 60,
              max_stretch: float = 4.6, transform=None) -> bytes:
    """裁到墨迹外接框再铺满目标区域（非等比，横向最多 4.6 倍）。"""
    out, _ = fit_frame_ex(frame, w, h, target_w, target_h, max_stretch, transform)
    return out


def save_png(frame: bytes, path: str, scale: int = 4, invert: bool = False):
    """存预览图：黑底白点，和 OLED 观感一致。"""
    w, h = W * scale, H * scale
    raw = bytearray()
    for y in range(h):
        raw.append(0)
        sy = y // scale
        for x in range(w):
            sx = x // scale
            lit = (frame[(sy >> 3) * W + sx] >> (sy & 7)) & 1
            if invert:
                lit ^= 1
            v = 255 if lit else 0
            raw += bytes((v, v, v))

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + \
               struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    png = b"\x89PNG\r\n\x1a\n"
    png += chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(bytes(raw), 9))
    png += chunk(b"IEND", b"")
    with open(path, "wb") as f:
        f.write(png)


def to_c_array(frame: bytes, name: str) -> str:
    body = []
    for i in range(0, len(frame), 16):
        body.append("    " + ", ".join("0x%02X" % b for b in frame[i:i + 16]) + ",")
    return ("// %dx%d 单色点阵，页格式（bit0 在上），1024 字节\n"
            "static const unsigned char %s[%d] = {\n%s\n};\n"
            % (W, H, name, len(frame), "\n".join(body)))


def to_ascii(frame: bytes) -> str:
    lines = []
    for y in range(H):
        row = []
        for x in range(W):
            row.append("#" if (frame[(y >> 3) * W + x] >> (y & 7)) & 1 else ".")
        lines.append("".join(row))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 四、主流程
# ---------------------------------------------------------------------------

def convert(src: str, *, mode: str = "auto", threshold: int = 128,
            invert: bool = False, background: str = "#000000",
            supersample: int = 0) -> bytes:
    """一张图 -> 1024 字节。"""
    ext = os.path.splitext(src)[1].lower()
    if mode == "auto":
        # SVG / 图标是纯色线稿：按 1:1 光栅化 + 硬阈值，边缘最干净。
        # 位图有明暗层次：先 4 倍超采样再降采样 + 抖动，才留得住细节。
        mode = "graphic" if ext == ".svg" else "photo"
    if supersample <= 0:
        supersample = 1 if mode == "graphic" else 4

    rw, rh = W * supersample, H * supersample
    tmpdir = tempfile.mkdtemp(prefix="img2oled_")
    png = os.path.join(tmpdir, "raster.png")
    try:
        rasterize(src, png, rw, rh, background=background)
        w, h, px = read_png(png)
        gray = to_gray(w, h, px)
        if (w, h) != (W, H):
            gray = box_downsample(gray, w, h, W, H)
        if invert:
            gray = [255 - v for v in gray]
        on = (dither_fs(gray, W, H, threshold) if mode == "photo"
              else threshold_plain(gray, W, H, threshold))
        return pack_pages(on, W, H)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def send_frame(frame: bytes, host: str, port: int = 5000, seq: int = None):
    """走工程现有的 FB / FBSEQ 通道（UDP）。"""
    import socket
    payload = frame if seq is None else struct.pack("<H", seq & 0xFFFF) + frame
    cmd = b"FB" if seq is None else b"FBSEQ"
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.sendto(cmd + payload, (host, port))
    finally:
        s.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="图片/SVG -> 128x64 单色点阵")
    ap.add_argument("src", help="图片或 SVG；也可以给一个目录（批量）")
    ap.add_argument("-o", "--output", help="输出前缀（默认与输入同名）")
    ap.add_argument("--mode", choices=("auto", "graphic", "photo"), default="auto",
                    help="graphic=硬阈值(线稿/图标) photo=抖动(照片) auto=按扩展名")
    ap.add_argument("--threshold", type=int, default=128, help="二值化阈值 0-255")
    ap.add_argument("--invert", action="store_true", help="反色（黑底变白底）")
    ap.add_argument("--background", default="#000000", help="光栅化背景色")
    ap.add_argument("--supersample", type=int, default=0, help="超采样倍数（0=自动）")
    ap.add_argument("--ascii", action="store_true", help="只在终端打印，不写文件")
    ap.add_argument("--send", metavar="HOST", help="直接 UDP 发一帧到板子")
    ap.add_argument("--port", type=int, default=5000)
    ap.add_argument("--no-c", action="store_true", help="不生成 .h")
    args = ap.parse_args()

    if os.path.isdir(args.src):
        exts = (".svg", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")
        files = sorted(os.path.join(args.src, f) for f in os.listdir(args.src)
                       if f.lower().endswith(exts))
        if not files:
            raise SystemExit("目录里没有可用的图片")
        os.makedirs(args.output or "frames", exist_ok=True)
        for i, f in enumerate(files):
            out = os.path.join(args.output or "frames", "%04d" % i)
            frame = convert(f, mode=args.mode, threshold=args.threshold,
                            invert=args.invert, background=args.background,
                            supersample=args.supersample)
            with open(out + ".bin", "wb") as fh:
                fh.write(frame)
            print("%s -> %s.bin" % (os.path.basename(f), out))
        print("共 %d 帧。用 FBSEQ 连续发即可成动画。" % len(files))
        return 0

    frame = convert(args.src, mode=args.mode, threshold=args.threshold,
                    invert=args.invert, background=args.background,
                    supersample=args.supersample)

    if args.ascii:
        print(to_ascii(frame))
        return 0

    prefix = args.output or os.path.splitext(args.src)[0]
    with open(prefix + ".bin", "wb") as f:
        f.write(frame)
    save_png(frame, prefix + ".png", scale=4)
    if not args.no_c:
        name = os.path.splitext(os.path.basename(prefix))[0]
        name = "img_" + "".join(ch if ch.isalnum() else "_" for ch in name)
        with open(prefix + ".h", "w", encoding="utf-8") as f:
            f.write(to_c_array(frame, name))
    print("%s -> %s.bin / .png%s" % (args.src, prefix, "" if args.no_c else " / .h"))

    if args.send:
        send_frame(frame, args.send, args.port)
        print("已发送一帧到 %s:%d（FB 通道）" % (args.send, args.port))
    return 0


if __name__ == "__main__":
    sys.exit(main())
