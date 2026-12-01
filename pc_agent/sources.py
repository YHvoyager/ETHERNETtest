"""
sources.py —— 保存每次生图的"原图"，供网页右侧对照显示。

设计要点（踩过串图的坑，别改）：
1. **按题材 hash 存，不存 last.png**。
   曾经 SD 复用旧临时文件，把昨天的鲸鱼当成今天的汉堡缓存下来 —— 用户看到
   "画汉堡显示鲸鱼"。只存一个"最新"文件必然再次串图。这里用题材名做 key，
   画同一个题材永远拿到对应的原图。
2. 只存**元数据 + 图片本身**，不存 draw() 代码：
   - SD   -> 512x512 的 PNG 原图（转点阵之前）
   - SVG  -> 矢量源文件，渲染成 PNG 供 `<img>` 显示
   - 画布 -> 模型写的代码，存文本
3. 写入失败不影响主流程（绘图已经成功了，原图只是附加功能）。
"""

import hashlib
import os
import re
import time
from typing import Dict, Optional

_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sources")


def _key(description: str) -> str:
    return hashlib.sha1((description or "").strip().encode("utf-8")).hexdigest()[:12]


def _meta_path(key: str) -> str:
    return os.path.join(_DIR, key + ".json")


def _file_path(key: str, ext: str) -> str:
    return os.path.join(_DIR, key + ext)


def save_image(description: str, src_path: str, kind: str = "sd") -> Optional[str]:
    """把一张图片登记为该题材的原图。返回可访问的 URL 路径，失败返回 None。"""
    try:
        import shutil
        os.makedirs(_DIR, exist_ok=True)
        key = _key(description)
        ext = os.path.splitext(src_path)[1].lower() or ".png"
        dst = _file_path(key, ext)
        shutil.copyfile(src_path, dst)
        _write_meta(key, {
            "kind": kind,
            "file": os.path.basename(dst),
            "subject": description,
            "ts": time.time(),
        })
        return "/source/" + key
    except Exception:  # noqa: BLE001
        return None


def save_svg(description: str, svg_text: str) -> Optional[str]:
    """SVG 源文件：写 .svg 供下载，同时渲染成 PNG 供 <img> 显示。"""
    try:
        import img2oled
        os.makedirs(_DIR, exist_ok=True)
        key = _key(description)
        svg_path = _file_path(key, ".svg")
        with open(svg_path, "w", encoding="utf-8") as f:
            f.write(svg_text)
        png_path = _file_path(key, ".png")
        # rasterize 默认黑底，但 SVG 本身是"黑线白底"设计，黑底会把整张图反过来
        # （实测树懒原图显示成两个白色大圆+黑底，看着像眼睛）。强制白底。
        img2oled.rasterize(svg_path, png_path, 768, 384, background="#ffffff")
        _write_meta(key, {
            "kind": "svg",
            "file": os.path.basename(png_path),
            "svg_file": os.path.basename(svg_path),
            "subject": description,
            "ts": time.time(),
        })
        return "/source/" + key
    except Exception:  # noqa: BLE001
        return None


def save_code(description: str, code: str) -> Optional[str]:
    """画布路线：原图就是模型写的代码，存文本供查看。"""
    try:
        os.makedirs(_DIR, exist_ok=True)
        key = _key(description)
        path = _file_path(key, ".py")
        with open(path, "w", encoding="utf-8") as f:
            f.write(code)
        _write_meta(key, {
            "kind": "code",
            "file": os.path.basename(path),
            "subject": description,
            "ts": time.time(),
        })
        return "/source/" + key
    except Exception:  # noqa: BLE001
        return None


def _write_meta(key: str, meta: Dict) -> None:
    import json
    with open(_meta_path(key), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False)


def get(key: str) -> Optional[Dict]:
    """
    取原图元信息。key 必须严格是 12 位十六进制 —— 防目录穿越。
    """
    if not re.fullmatch(r"[0-9a-f]{12}", key or ""):
        return None
    import json
    path = _meta_path(key)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            meta = json.load(f)
    except Exception:  # noqa: BLE001
        return None
    fpath = _file_path(key, os.path.splitext(meta.get("file", ""))[1])
    if not os.path.isfile(fpath):
        return None
    meta["path"] = fpath
    meta["key"] = key
    return meta
