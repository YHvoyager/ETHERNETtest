# SD 画图技术文档（OLED 助手 · 2026-12-01）

> 这份文档讲清楚一件事：**怎么让本地 Stable Diffusion 画一张图，变成 128×64 OLED 能显示的 1024 字节。**
> 包含架构、每一层的原理、实测参数、踩过的坑，以及"你自己怎么改"。

---

## 0. 先说结论：什么时候该用 SD

| 需求 | 用哪个引擎 | 理由 |
|---|---|---|
| 常见题材（猫、狗、汉堡、飞机、时钟…） | **ninfer**（素材库/模板，0.2~2 秒） | 线条按屏尺寸手写，质量稳定 |
| 要动图 | **ninfer** | SD 出的是静态图，只能整图位移 |
| 素材库没有的**新题材**，想要"模型真的画出来" | **SD**（50~100 秒） | 唯一能凭空生成的路 |
| 要非常细节的成品图 | SD，但**先看好 128×64 装不装得下** | 见 §6 "信息量" |

**SD 不是画质更高的万能选项。** 它出图慢 50 倍，且对题材挑食：汉堡能成，冰激凌失败，鲸鱼原图漂亮但转成点阵几乎全黑。

---

## 1. 整体架构

```
   中文题材
      │
      ├─① 译名（离线词典优先，ninfer 27B 兜底）
      │     "狗" -> "a dog"（引擎没开也命中）；"鲸鱼" -> "a whale"
      │     ▲ 必须在停引擎【之前】做；引擎不在时靠离线词典，绝不把中文原样喂 SD
      │
      ├─② 停 ninfer 引擎          ← 腾内存（SD 要 ~2 GB，机器常驻只剩 0.8 GB）
      │
      ├─③ sd-cli.exe 出图          ← 512×256 严格 2:1，18 步，CFG 8，seed 11
      │     D:\sd\sd15-q8.gguf（SD1.5 Q8_0，1.76 GB）
      │     输出：512×256 PNG（白底黑线）
      │
      ├─④ 转点阵（sd_draw.to_frame）
      │     读 PNG 像素 → 灰度 → 找墨迹外接框 → 裁切 → 等比缩放 → 阈值
      │     输出：128×64 位图 → 1024 字节页格式帧
      │
      ├─⑤ 拉回 ninfer 引擎         ← finally 保证一定执行
      │
      └─⑥ 包成 draw(c,t,p)         ← 默认加"浮动"运动；发板子 / 预览
```

### 文件与职责

| 文件 | 干什么 |
|---|---|
| `pc_agent/sd_draw.py` | **核心**：译名、启停引擎、调 sd-cli、转点阵、CLI 入口 |
| `pc_agent/agent.py` | `sd_code_for()` 接入；`code_for(backend=)` 决定谁画；运动模板 |
| `pc_agent/api.py` | `/render`、`/play` 接收 `backend` 字段 |
| `pc_agent/index.html` | 界面上"ninfer / SD"切换按钮 |
| `pc_agent/img2oled.py` | 底层像素原语：读 PNG、灰度、盒式降采样、页格式打包 |
| `AGENTS.md` §10 | 每一处改动和踩坑的流水账（2026-11-30（七）~（十四）） |

---

## 2. 环境与版本（实测核对）

| 项目 | 值 |
|---|---|
| 模型 | `stable-diffusion-v1-5-pruned-emaonly`，量化 **Q8_0**，GGUF **1.76 GB** |
| 模型路径 | `D:\sd\sd15-q8.gguf` |
| 运行时 | `stable-diffusion.cpp` CPU 版，commit `b3319c0`（19 MB） |
| 运行时路径 | `D:\sd\sdcpu\sd-cli.exe` |
| 出图尺寸 | **512×256**（严格 2:1，匹配 OLED；转点阵只等比缩放，不横向拉伸，见 §4.1） |
| 步数 / CFG / seed / 线程 | 18 / 8 / 11 / 16 |
| 耗时 | 50~100 秒（取决于内存压力） |
| CUDA 版 | **未装上**：428 MB 二进制走 GitHub 三次断流、`ghfast.top` 代理也断。装上预计 ~7 秒 |

---

## 3. 提示词工程（最容易低估的一环）

### 3.1 必须是 coloring-book 硬描边

```
PROMPT = "a single {subject}, coloring book page style, thick black outlines only,
          white interior, unfilled shapes, no shading, white background,
          one object, centered, simple cartoon"
```

| 写法 | 实际结果（实测） |
|---|---|
| `black outline icon` | 抽象橙色图标，不是汉堡 |
| `black ink line drawing` | 铅笔**素描**，有阴影 → 二值化后糊成黑块 |
| **`coloring book page style`** | 粗黑描边 + 白底 → 唯一能在 1bpp 下站住 |

### 3.2 负向提示压住 SD1.5 的两个毛病

```
photo, shading, grayscale, gradient, color, blurry, text, hatching,
two, pair, duplicate, repeated, mirrored, side by side, split,
multiple objects, frame, border, sparkles, stars, decoration, pattern,
solid black, filled, silhouette, heavy ink
```

- `two / pair / duplicate / side by side`：**宽画布会诱导 SD1.5 复制主体**（冰激凌画成两个碗）
- `frame / border / sparkles`：它爱加边框和星状装饰，这些在 128×64 里全是噪点
- `filled / silhouette`：SD 常把馅料画成实心深色块，阈值一低就变成一大片白

### 3.3 中文必须先翻成**具体的**英文

SD1.5 的 CLIP 文本编码器只认英文。直接喂中文 → 一堆花纹。

| 中文 | 译名 | 结果 |
|---|---|---|
| 汉堡 | `a hamburger` | ✅ 能画 |
| 冰激凌 | `an ice cream` | ❌ 画成灯座（它不知道要不要蛋筒） |
| 冰激凌 | `an ice cream cone with two scoops` | 形状对了些，仍不理想 |

所以 `_to_english()` 的提示词要求"**画得出来的具体短语，要说清形状/容器/姿态**"，而不是简单翻译。

---

## 4. 转点阵：四个关键决策（附踩坑数据）

这是整个链路最值钱的部分，四条都是用失败换来的。

### 4.1 用 512×256 出图，不做后期横向拉伸（2026-12-01 改回）

用户明确要求：**"让他画 512*256 的图片"**，不要拿 512×512 方图后期强行拉宽。

| 方案 | 结果 |
|---|---|
| 512×512 + 后期非等比拉伸 | 主体确实铺满，但被拉扁；用户当场指出"怎么强行拉伸" |
| **512×256 原生 2:1** | 转点阵只做等比缩放，形状自然；实跑"一只小狗" 47 秒出图，是正常站姿的狗，无复制、无花纹 |

早期 512×256 出现过冰激凌画成两个碗，靠强负向提示词压住：
`two, pair, duplicate, repeated, mirrored, side by side, split, multiple objects`。
如果某次仍复制主体，换 seed 重画，**不要退回拉伸方图的路子**。

### 4.2 先缩灰度，再二值化

```
✅ crop(gray) → box_downsample → threshold
❌ crop(binary) → box_downsample  → 块内墨迹过半就整块点亮，细线糊成面饼
```

### 4.3 位图直接读像素，不要过浏览器

`img2oled.rasterize()` 用 Edge 截图，但**视口比 `--window-size` 略宽**，截图整体右移、左边留黑边 → 外接框被算成整张图（实测 bbox = 0..447，还多一条竖线）。

SD 输出的是 PNG 位图，直接 `img2oled.read_png()` 读，不需要浏览器。

### 4.4 阈值 120（不是 170）

SD 常给彩色/深色填充（橙色灰度≈154），阈值 170 会把填充一起点亮。降到 120 只留黑线。

### 4.5 裁切与铺满的算法

```python
ink = 灰度 < threshold
bbox = 所有墨点的外接框 + 2 像素边距
scale = min(126 / bbox宽, 60 / bbox高)      # 留边，别贴死屏
缩放灰度 → 阈值 → 居中贴到 128×64 黑底 → pack_pages()
```

`pack_pages()` 输出 **SSD1306 页格式**：1024 字节 = 8 页 × 128 列，每字节的 bit0 是最上面那个像素，和固件 `framebuf.h` 完全一致，板子收到直接 `memcpy`。

---

## 5. 引擎让位：为什么要停 27B

```
时间 ──────────────────────────────────────────────▶
   译名   停引擎       SD 出图        转帧    拉回引擎
   [1s]   [2s]       [50~100s]       [<1s]    [~5s]
    ▲       ▲                                    ▲
  要调 LLM  腾出 ~2GB 内存                    finally 保证执行
```

**顺序不能错**：译名要调本机 27B，必须赶在停引擎**之前**做。第一版顺序反了，靠"端口还没完全关闭"侥幸成功，不可靠。

引擎重启必须用 `cmd /c start` 真正脱离父进程。直接 `Popen(bat)` 即使带 `DETACHED_PROCESS`，父进程一退出引擎也被收走——表现为"弹一下就没了、8091 变 000"。

---

## 6. 能力边界：原图好 ≠ 能上屏

**鲸鱼是最典型的例子**（2026-12-01 实测）：

| 项目 | 数据 |
|---|---|
| SD 原图 | 512×256（改回 2:1 后），带褶皱纹理的鲸鱼 + 满屏水波，**画得很好** |
| 目标 | 128×64，面积只有原图的 **1/32** |
| 平均降采样 | 点亮率 **0.6%**（细线被平均冲淡，几乎全黑） |
| 最小值降采样 | 点亮率 **63%**（每格只要有一条线就点亮，糊成一片） |

**两种都不对——这张图的信息量本身就超了 30 倍，中间没有"魔法参数"能救。**

真正的解法是让 SD 画"极简"版（`minimal line art, few bold lines, no background`），或者干脆手写 SVG 模板。素材库里的 `whale.png` 能用但只有 40px 源图，边缘毛糙。

**结论**：SD 适合线条少、主体单一的题材；纹理密集、带背景的图注定在 128×64 上失效。

---

## 7. 接入助手的三种方式

### 7.1 界面切换

输入框上方两个按钮：

- **ninfer（快 · 适合动图）**：2 秒级，走模板/部件清单/27B 画布代码
- **SD（慢 ~50 秒 · 出图最细）**：强制本地 SD

选择存 `localStorage`，随 `/render`、`/play` 一起发给后端。

### 7.2 代码入口

```python
# agent.code_for(description, backend=...)
backend="sd"      # 强制 SD
backend="ninfer"  # 强制 ninfer 路线
backend="auto"    # 说"现画/自己画/重新画"才用 SD（默认）
```

文字里说"现画…"也能触发 SD，不必切按钮。

### 7.3 命令行

```bat
python pc_agent\sd_draw.py "一个汉堡"
python pc_agent\sd_draw.py "一个汉堡" --send 192.168.1.30
python pc_agent\sd_draw.py "一个汉堡" --seed 7 --steps 24 --threshold 110
python pc_agent\sd_draw.py "一个汉堡" --keep-engine   :: 内存够时跳过停引擎
```

产出三个文件：`<前缀>.src.png`（原始 SD 图）、`<前缀>.bin`（1024 字节）、`<前缀>.png`（4 倍放大的点阵预览）。

### 7.4 两个保护机制

| 机制 | 作用 |
|---|---|
| SD 结果单独缓存 | key 用 `描述 + " #sd"`，不覆盖 ninfer 的手调动画 |
| `save_cached(overwrite=False)` | 位图结果**不许**覆盖真代码（判据：旧文件里没有 `_BITS = b`） |

没有这两个保护时，选 SD 试"走时的时钟"会把手调的指针动画**永久覆盖**成一张浮动位图——表现就是"时钟不会走了"。

---

## 8. 动图：静态图 + 运动模板

**不让 SD 生成帧序列**：一帧 50 秒，且 SD1.5 没有时序一致性，连播是"抖动变形"不是"动作"。

做法是 SD 出一张静态图，`_bits_anim_code()` 包成会动的 `draw()`：

| 运动 | 实现 | 适用 |
|---|---|---|
| `bob`（SD 默认） | `dy = round(2.5*sin(t*2.2))` | 食物/静物，最耐看 |
| `sway` | `dx = round(3*sin(t*1.8))` | 摇摆 |
| `pulse` | `int(t*2.5)%10==9` 时熄灭 0.4 秒 | 闪烁/呼吸灯 |

描述里说"浮动/飘/呼吸/动图" → bob；"摇晃/摆" → sway；"闪烁/闪" → pulse；"静止/别动" → 关掉。

**边界**：只有整图位移，没有关节动画。挥手、眨眼、走路必须程序化逐帧重算几何（`anim.py` 里的 cat/dog/human_walk 就是），那是手绘活。

---

## 9. 故障排查表（全部是真实踩过的）

| 现象 | 原因 | 处理 |
|---|---|---|
| `generate failed: diffusion compute failed` + `RAM weight capacity exceeded` | 内存不够 | 确认引擎已停；停完等 5~8 秒再跑 |
| `AttributeError: 'tuple' object has no attribute 'search'` | `_MOTION_WORDS` 撞名（既是正则又被定义成元组） | 元组改名 `_MOTION_RULES` |
| `'NoneType' object has no attribute 'splitlines'` | `netstat` 中文输出是 GBK，`text=True` 解码崩 | 按字节读 + 容错解码 |
| 出图是一堆花纹/曼陀罗 | 中文直接喂给了 SD1.5（ninfer 引擎没开、译名失败） | 离线词典先翻成具体英文（狗→a dog）；词典没命中就报"请启动 8091"，不盲发中文 |
| 画成两个并排的东西 | 2:1 宽画布诱导复制主体 | 负向加 `two/pair/duplicate/mirrored/side by side`，或换 seed；**不要退回拉伸方图** |
| 主体被拉扁、两边被塞满 | 512×512 方图后期非等比拉伸 | 已改回 512×256 原生 2:1，转点阵只等比缩放 |
| 点阵几乎全白/全黑 | 线太密，信息量超 30 倍 | 改提示词"少线条"，或做模板 |
| 左侧多一条白线 | Edge 光栅化右移 | 位图直接读像素，不过浏览器 |
| "时钟不会走了" | 位图缓存覆盖了手调动画 | `overwrite=False` + `" #sd"` 独立 key |
| 引擎"弹一下就没了" | 子进程随父进程被收走 | `cmd /c start` 真正脱离 |
| 页面一直显示"播放中…" | 文案误导，实际在生成 | 已改为"生成中…（SD 约 50 秒）" |

---

## 10. 你自己怎么调（改哪里、怎么验证）

| 想改什么 | 改哪里 | 怎么验证 |
|---|---|---|
| 线条风格 | `sd_draw.py` 的 `PROMPT` / `NEGATIVE` | 先只改一处，跑 `python sd_draw.py "题材"` 看 `.src.png` |
| 线粗/细节取舍 | `to_frame(threshold=...)`，默认 120 | 120 / 140 / 170 各存一张点阵 PNG 对比 |
| 主体占屏比例 | `to_frame()` 里的 `126.0 / 60.0` | 调大更满、调小留白更多 |
| 随机性 | `--seed`（默认 11） | 同一个 seed 结果可复现；换 seed 相当于重抽 |
| 步数/速度 | `--steps`（默认 18） | 降到 12 更快但细节掉；升到 24 更慢 |
| 运动幅度 | `agent.py` 的 `_bits_anim_code()` | 渲染 t=0 和 t=0.5 两帧，看字节差是否为 0 |
| 加装 CUDA 版提速 | 下载 428 MB CUDA 版 sd.cpp 到 `D:\sd\sdcpu\` | 先确认 `sd-cli.exe --version` 和显存占用 |

**诊断纪律**：一次只换一个变量。SD 出图结果受提示词、seed、阈值三者共同影响，同时改两个就不知道是哪个起的作用。

---

## 11. 一句话记住

> **SD 负责"从无到有画一张"，`to_frame()` 负责"把它压进 128×64"，ninfer 负责"快和动"。**
> 三者各自守好自己的边界，别用 SD 去做模板能做的事，也别指望 30 倍信息量能塞进一块小屏。
