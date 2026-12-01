# -*- coding: utf-8 -*-
"""
rig.py —— 把「一张静态线稿」变成会动的点阵动画（2D 剪纸式骨骼）。

分工：SD 负责**形象**（它画动物确实比 27B 强一个档次），这里负责**运动**。
不做识别、不做分割学习，只用三个稳定的几何事实：
  1) 侧视四足动物的腿 = 底部一条带子里、按列投影分出来的若干竖条
  2) 腿的根 = 这条带子的上沿，摆动就是绕根旋转
  3) 身体只需要整体上下起伏 + 地面虚线滚动，就能读出"在跑"

用法（模块）：
    import rig
    rig.animate(frame_bytes, frames=48) -> [frame_bytes, ...]

用法（命令行，拿 SD 出的 png 直接做成 GIF）：
    python rig.py <src.png> <out_prefix> [--frames 48] [--push]
"""
import math
import os
import sys

W, H = 128, 64


# ----------------------------------------------------------------- 位图 <-> 网格
def decode(frame):
    rows = [[0] * W for _ in range(H)]
    for y in range(H):
        page, bit = y >> 3, 1 << (y & 7)
        base = page * W
        for x in range(W):
            if frame[base + x] & bit:
                rows[y][x] = 1
    return rows


def encode(rows):
    out = bytearray(W * ((H + 7) // 8))
    for y in range(H):
        page, bit = y >> 3, 1 << (y & 7)
        base = page * W
        for x in range(W):
            if rows[y][x]:
                out[base + x] |= bit
    return bytes(out)


def bbox(rows):
    xs, ys = [], []
    for y in range(H):
        for x in range(W):
            if rows[y][x]:
                xs.append(x)
                ys.append(y)
    if not xs:
        return None
    return min(xs), min(ys), max(xs), max(ys)


# ----------------------------------------------------------------- 腿部识别
def _belly_line(rows, box):
    """找腹部下沿：墨迹行宽从"很宽"突然收窄的那一行（腿就从这儿长出来）。"""
    x0, y0, x1, y1 = box
    h = y1 - y0 + 1
    counts = []
    for y in range(y0, y1 + 1):
        counts.append(sum(rows[y][x] for x in range(x0, x1 + 1)))
    width = x1 - x0 + 1
    lo = max(0, int(h * 0.40))                   # 只看下面 60%
    best, best_drop = None, 0
    for i in range(lo, len(counts) - 1):
        if counts[i] < width * 0.35:             # 本来就窄的行不算"腹部"
            continue
        drop = counts[i] - counts[i + 1]
        if drop > best_drop:
            best, best_drop = i, drop
    if best is None:
        return y1 - max(5, int(round(h * 0.25))) + 1
    return y0 + best + 1                          # 收窄后的第一行 = 腿的起点


def _row_runs(rows, y, x0, x1, min_len=2):
    """某一行里连续点亮的区间（能看出"腿与腿之间的缝"就靠它）。"""
    runs, cur = [], None
    for x in range(x0, x1 + 2):
        filled = x <= x1 and rows[y][x]
        if filled and cur is None:
            cur = x
        elif not filled and cur is not None:
            if x - cur >= min_len:
                runs.append((cur, x - 1))
            cur = None
    return runs


def find_legs(rows, box):
    """剪影/线稿通用：从底部往上找"同一行能分出 ≥3 段"的起始行，那就是腿的分叉处。"""
    x0, y0, x1, y1 = box
    band_top = None
    for y in range(y1, y0 - 1, -1):
        if len(_row_runs(rows, y, x0, x1)) >= 3:
            band_top = y
        elif band_top is not None:
            break
    if band_top is None:                          # 退化成"腹部下沿"
        band_top = _belly_line(rows, box)
    band_top = max(y0 + 1, band_top - 2)          # 往身体里让 2 行，旋转轴才不悬空

    runs = _row_runs(rows, min(y1 - 1, band_top + 3), x0, x1, min_len=2)
    if len(runs) < 2:
        runs = _row_runs(rows, y1, x0, x1, min_len=2)
    legs = [(a, b, band_top) for a, b in runs]
    if len(legs) > 4:
        legs = sorted(legs, key=lambda t: t[1] - t[0], reverse=True)[:4]
        legs.sort(key=lambda t: t[0])
    return legs, band_top


# ----------------------------------------------------------------- 旋转采样
def rotate_into(dst, src, rect, pivot, angle, rows_limit=None):
    """把 src 里 rect 区域的墨迹绕 pivot 旋转 angle（弧度）后写进 dst。"""
    x0, y0, x1, y1 = rect
    px, py = pivot
    ca, sa = math.cos(angle), math.sin(angle)
    cx, cy = (x0 + x1) * 0.5, (y0 + y1) * 0.5
    # 目标包围盒：以 pivot 为心、半径 = 到 rect 四角最远距离
    r = max(math.hypot(x - px, y - py) for x in (x0, x1) for y in (y0, y1)) + 1
    ty0, ty1 = max(0, int(py - r)), min(H - 1, int(py + r))
    tx0, tx1 = max(0, int(px - r)), min(W - 1, int(px + r))
    for ty in range(ty0, ty1 + 1):
        if rows_limit is not None and ty < rows_limit[0]:
            continue
        for tx in range(tx0, tx1 + 1):
            dx, dy = tx - px, ty - py
            sx = px + dx * ca + dy * sa
            sy = py - dx * sa + dy * ca
            ix, iy = int(round(sx)), int(round(sy))
            if x0 <= ix <= x1 and y0 <= iy <= y1 and src[iy][ix]:
                dst[ty][tx] = 1


def disc(rows, cx, cy, r):
    for y in range(max(0, int(cy - r)), min(H - 1, int(cy + r)) + 1):
        for x in range(max(0, int(cx - r)), min(W - 1, int(cx + r)) + 1):
            if (x - cx) ** 2 + (y - cy) ** 2 <= r * r + 0.5:
                rows[y][x] = 1


# ----------------------------------------------------------------- 主流程
def animate(frame, frames=48, amp=0.42, bob=1.4, ground_scroll=True, verbose=False):
    """
    amp  : 腿摆幅（弧度，0.42 ≈ 24°，再大线稿会断）
    bob  : 身体上下起伏幅度（像素）
    """
    src_rows = decode(frame)
    box = bbox(src_rows)
    if box is None:
        return [frame] * frames
    x0, y0, x1, y1 = box
    legs, band_top = find_legs(src_rows, box)

    # 腿部区域：左右各让 1 像素，向下到地面
    parts = []
    for i, (a, b, hip) in enumerate(legs[:4]):
        parts.append(((a - 1, hip, b + 1, min(H - 1, y1)),
                      ((a + b) * 0.5, hip),
                      i))

    ground_y = min(H - 2, y1 + 1)
    out = []
    for k in range(frames):
        t = k / float(frames)
        dy = int(round(bob * math.sin(4 * math.pi * t)))
        dst = [[0] * W for _ in range(H)]

        # 1) 身体：整体平移 dy（腿区域以外都算身体）
        for y in range(H):
            for x in range(W):
                if not src_rows[y][x]:
                    continue
                in_leg = any(px0 <= x <= px1 and band_top <= y for (px0, py0, px1, py1), _, _ in parts)
                if not in_leg:
                    ny = y + dy
                    if 0 <= ny < H:
                        dst[ny][x] = 1

        # 2) 腿：绕各自的根摆动，walk 相位 (0, π, π, 0)
        phase = (0.0, math.pi, math.pi, 0.0)
        for rect, pivot, i in parts:
            ang = amp * math.sin(2 * math.pi * t + phase[i % 4])
            rotate_into(dst, src_rows, rect, (pivot[0], pivot[1] + dy), ang, rows_limit=(band_top - 1,))

        # 3) 关节补点：腿根位置的缺口补一个小圆，避免"腿断了"
        for rect, pivot, i in parts:
            disc(dst, pivot[0], pivot[1] + dy, 1.6)

        # 4) 地面虚线：跟着跑动方向滚动
        if ground_scroll:
            off = int(round(t * 16)) % 16
            for x in range(-off, W, 16):
                for dx in range(0, 6):
                    if 0 <= x + dx < W:
                        dst[ground_y][x + dx] = 1

        out.append(encode(dst))

    if verbose:
        print("[rig] bbox=%s 腿=%d 根高=%d" % (box, len(parts), band_top))
    return out


def main():
    import argparse
    ap = argparse.ArgumentParser(description="把一张线稿/点阵图做成 2D 剪纸动画")
    ap.add_argument("src", help="源 PNG（SD 出的线稿，或用 --frame 时当作已转好的帧）")
    ap.add_argument("out", help="输出前缀")
    ap.add_argument("--frames", type=int, default=48)
    ap.add_argument("--fps", type=int, default=18)
    ap.add_argument("--push", action="store_true", help="直接推到板子")
    ap.add_argument("--seconds", type=float, default=3.0)
    args = ap.parse_args()

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import img2oled
    import sd_draw

    frame = sd_draw.to_frame(args.src)          # 512x256 线稿 -> 128x64 帧
    seq = animate(frame, frames=args.frames, verbose=True)

    # 存 GIF + 拼图
    try:
        from PIL import Image
    except ImportError:
        Image = None
    if Image is not None:
        imgs = []
        for f in seq:
            rows = decode(f)
            im = Image.new('1', (W, H), 0)
            for y in range(H):
                for x in range(W):
                    if rows[y][x]:
                        im.putpixel((x, y), 1)
            imgs.append(im)
        imgs[0].save(args.out + ".gif", save_all=True, append_images=imgs[1:],
                     duration=int(1000 / args.fps), loop=0)
        cols, rows_n = 4, (len(imgs) + 3) // 4
        sheet = Image.new('1', (W * cols, H * rows_n), 0)
        for i, im in enumerate(imgs[:cols * rows_n]):
            sheet.paste(im, ((i % cols) * W, (i // cols) * H))
        sheet.resize((W * cols * 2, H * rows_n * 2), Image.NEAREST).save(args.out + "_sheet.png")

    if args.push:
        import proto
        host = os.environ.get("OLED_HOST", "192.168.1.30")
        n = int(args.fps * args.seconds)
        for i, f in enumerate(seq[:n]):
            proto.send_frame(host, f, fps=args.fps)
        print("pushed %d frames" % min(n, len(seq)))
    print("ok: %s.gif" % args.out)


if __name__ == "__main__":
    main()
