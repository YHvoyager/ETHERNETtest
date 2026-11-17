"""把 OpenMoji 黑色线稿 PNG 压成 1-bit 位图，生成 icon_bitmaps.py。

为什么要有这个脚本：模型现写的绘图代码只能画出"多边形拼贴"，
真实素材（专业线稿）在 1-bit 屏上反而更好看。OpenMoji 的 black 版
是纯黑线稿 + 透明背景，正好等于"点亮像素"，缩到 56px 仍然干净。

用法：python tools/build_icons.py
输出：pc_agent/icon_bitmaps.py（纯数据，无依赖，运行时不需要 Pillow）
"""
import os

from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "..", "icons")
OUT = os.path.join(HERE, "..", "icon_bitmaps.py")

MAX_H = 56      # 屏高 64，留 8px 给地面/边距
MAX_W = 72      # 屏宽 128，别让一个素材横着占满
THRESHOLD = 100  # alpha > 100 算点亮
THICKEN = 1      # 膨胀几圈：OLED 是自发光的单像素点，1px 线稿看着发虚，加粗一圈正好


def _dilate(rows, nw, nh, times=1):
    """把位图向外膨胀 times 圈（4 邻域），线稿会变粗一圈。"""
    for _ in range(times):
        out = []
        for y in range(nh):
            bits = 0
            for x in range(nw):
                hit = (rows[y] >> (nw - 1 - x)) & 1
                if not hit:
                    for dy, dx in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                        yy, xx = y + dy, x + dx
                        if 0 <= yy < nh and 0 <= xx < nw:
                            if (rows[yy] >> (nw - 1 - xx)) & 1:
                                hit = 1
                                break
                if hit:
                    bits |= 1 << (nw - 1 - x)
            out.append(bits)
        rows = out
    return rows


def convert(path):
    im = Image.open(path).convert("RGBA")
    alpha = im.split()[3]
    bbox = alpha.getbbox()
    if not bbox:
        return None
    alpha = alpha.crop(bbox)
    w, h = alpha.size
    k = min(MAX_H / float(h), MAX_W / float(w), 1.0)
    nw, nh = max(1, int(round(w * k))), max(1, int(round(h * k)))
    alpha = alpha.resize((nw, nh), Image.LANCZOS)
    pix = alpha.load()
    rows = []
    for y in range(nh):
        bits = 0
        for x in range(nw):
            if pix[x, y] > THRESHOLD:
                bits |= 1 << (nw - 1 - x)
        rows.append(bits)
    if THICKEN:
        rows = _dilate(rows, nw, nh, THICKEN)
    return nw, nh, rows


def main():
    names = sorted(
        f[:-4] for f in os.listdir(SRC) if f.endswith(".png")
    )
    items = []
    for n in names:
        got = convert(os.path.join(SRC, n + ".png"))
        if not got:
            print("skip", n)
            continue
        w, h, rows = got
        items.append((n, w, h, rows))
        print("%-10s %dx%d" % (n, w, h))

    with open(OUT, "w", encoding="utf-8") as f:
        f.write('"""OpenMoji 1-bit 位图（自动生成，别手改）。\n\n')
        f.write("源：OpenMoji black 72x72 PNG，CC BY-SA 4.0 https://openmoji.org\n")
        f.write('由 pc_agent/tools/build_icons.py 生成。\n"""\n\n')
        f.write("# name -> (w, h, rows)，rows 是每行一个整数，最高位=最左像素\n")
        f.write("ICONS = {\n")
        for n, w, h, rows in items:
            f.write("    %r: (%d, %d, (\n" % (n, w, h))
            for i in range(0, len(rows), 8):
                f.write("        " + ", ".join("0x%X" % r for r in rows[i:i + 8]) + ",\n")
            f.write("    )),\n")
        f.write("}\n")
    print("written", OUT, len(items), "icons")


if __name__ == "__main__":
    main()
