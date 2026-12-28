"""
XB-BOX - 🖼️ 遮罩添加（Mask Add） / 🖼️ 遮罩融合（Mask Merge）
================================================================================
「局部重绘 / 移除」的完整链路收进两个节点：
  遮罩添加：手绘遮罩 → 自动裁剪到遮罩周围 → 缩放到采样尺寸 → 输出 图像 / 遮罩 / 参数
  遮罩融合：生成图 → 校色 → 缩回裁剪原像素 → 贴回**原图原始分辨率**

· 裁剪（默认开）—— 取遮罩包围盒，四向各扩「遮罩短边 × 40%」，尺寸向上对齐「分辨率步数」；
                 超出原图的部分用边缘像素复制补齐（不裁掉上下文）。
                 这样采样像素全花在遮罩附近，小区域重绘不会被整图缩放吃掉细节。

· 缩放 —— 像素数量 + 分辨率步数决定采样尺寸（作用于裁剪后的区域）：
              total = megapixels × 1024 × 1024
              scale = sqrt(total / (裁剪宽 × 裁剪高))
              宽 = round(裁剪宽 × scale / steps) × steps    （高同理）
          重采样算法 5 种：nearest-exact / bilinear / area / bicubic / lanczos。

· 遮罩 —— 前面板可视化窗口里两种模式，结果存进隐藏部件 paint（归一化坐标，与像素无关）：
              {"v":1,"mode":"free","brush":0.03,
               "strokes":[{"r":0.03,"pts":[[x,y],...]}],   # 自由模式：手绘笔画
               "boxes":[[x,y,w,h],...]}                    # 圈选模式：多个矩形选区
          后端光栅化成**硬边二值**遮罩（不做任何模糊 / 外扩），只填掉内部空洞。
          硬边才认得准「移除标记区」：模糊过的遮罩会让移除类 LoRA 失效。
          遮罩为空时自动当作整图（并输出「遮罩为空」布尔）。

· 遮罩融合的羽化 —— 柔化只发生在**贴回时**：按「羽化 %」外扩 0.8×px + 高斯柔化 1×px
          （px = 遮罩平均边长 × %），给过渡带加 <1/255 的抖动避免 8bit 台阶。
          0 = 硬边（遮罩外逐位保留原图）；接缝明显时用 3~8。

· 移除着色 —— 打开后把遮罩区按「遮罩颜色」以 40% 不透明度涂进「图像」输出，
              配提示词「移除图像中的绿色区域」即可做「移除」。

· 输出 —— 图像（采样尺寸；开移除着色时=着色图）/ 遮罩（采样尺寸）/ 参数 / 宽 / 高 / 遮罩为空
          参数里带：原图（原始分辨率）、裁剪矩形、采样尺寸、最终遮罩、裁剪原图缩放版等。

坐标系约定：归一化坐标 (0~1)，原点在图像左上角；圈选矩形宽高独立，可任意长宽比。
"""

import json
import math

import numpy as np
import torch

RESAMPLE_OPTIONS = ["nearest-exact", "bilinear", "area", "bicubic", "lanczos"]
_PIL_FILTERS = {"lanczos": "LANCZOS", "area": "BOX", "bicubic": "BICUBIC",
                "bilinear": "BILINEAR", "nearest-exact": "NEAREST"}

MEGAPIXELS_MIN, MEGAPIXELS_MAX = 0.01, 16.0
STEPS_MIN, STEPS_MAX, STEPS_STEP = 8, 64, 8   # 分辨率步数：8 / 16 / 24 / 32 … 64
SIZE_MIN, SIZE_MAX = 16, 8192                 # 采样尺寸的兜底范围
FEATHER_PCT_MAX = 30                          # 贴回羽化（遮罩融合）百分比上限
FEATHER_PCT_DEFAULT = 5                       # 默认 5%：外扩 4% + 柔化 5%
EXPAND_RATIO = 0.4                            # 裁剪四向各扩「遮罩短边 40%」
TINT_ALPHA = 0.4                              # 移除着色不透明度
DEFAULT_MASK_COLOR = "#ff3c3c"                # 遮罩默认颜色（红）
PAINT_VERSION = 1
SEAM_VERSION = 2                              # 参数结构版本（v2 = 带裁剪 + 原图）
SEAM_TYPE = "XB_MASK_SEAM"                    # 自定义类型：遮罩添加 → 遮罩融合
PREVIEW_MAX_SIDE = 640                        # 预览临时图的长边上限
BRUSH_MIN, BRUSH_MAX = 0.0008, 0.5            # 笔刷半径（相对图宽）的合法范围
MAX_STROKES = 4000                            # 手绘笔画点上限（超过就丢新点，防脏数据卡死）
MAX_BOXES = 64                                # 圈选矩形选区的数量上限


# ── 数值工具 ────────────────────────────────────────────────────────────────
def _floor_half(value):
    """JS Math.round 的等价实现（Python 内置 round 是银行家舍入，会和前端差一格）。"""
    return math.floor(value + 0.5)


def _finite(value, default):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return v if math.isfinite(v) else default


def parse_color(text, default=None):
    """'#RRGGBB' / '#RGB' / 'RRGGBB' → (r, g, b) 0~1；非法值回落到默认红。"""
    fallback = default if default is not None else parse_hex(DEFAULT_MASK_COLOR)
    raw = str(text or "").strip().lstrip("#")
    if len(raw) == 3:
        raw = "".join(c * 2 for c in raw)
    if len(raw) != 6:
        return tuple(fallback)
    try:
        return tuple(int(raw[i:i + 2], 16) / 255.0 for i in (0, 2, 4))
    except ValueError:
        return tuple(fallback)


def parse_hex(text):
    return parse_color(text, (1.0, 0.235, 0.235))


# ── 目标尺寸 ────────────────────────────────────────────────────────────────
def target_size(image_w, image_h, megapixels, resolution_steps):
    """区域 (w, h) + 像素数量 + 分辨率步数 → 缩放后的 (W, H)，两边都是步数的整数倍。"""
    w = max(1, int(image_w))
    h = max(1, int(image_h))
    steps = int(max(STEPS_MIN, min(STEPS_MAX, _floor_half(_finite(resolution_steps, 16)))))
    mp = max(MEGAPIXELS_MIN, min(MEGAPIXELS_MAX, _finite(megapixels, 1.0)))
    total = mp * 1024.0 * 1024.0
    scale = math.sqrt(total / float(w * h))
    out_w = max(steps, int(_floor_half(w * scale / steps)) * steps)
    out_h = max(steps, int(_floor_half(h * scale / steps)) * steps)
    out_w = max(STEPS_MIN, min(SIZE_MAX, out_w))
    out_h = max(STEPS_MIN, min(SIZE_MAX, out_h))
    return int(out_w), int(out_h)


def _ceil_to(value, step):
    step = max(1, int(step))
    return int(math.ceil(float(value) / step) * step)


# ── 遮罩数据（归一化坐标）───────────────────────────────────────────────────
def _clamp01(value, default=0.0):
    v = _finite(value, default)
    return 0.0 if v < 0.0 else (1.0 if v > 1.0 else v)


def parse_paint(text):
    """paint 部件值 → {'mode','brush','strokes','boxes'}；任何脏数据都忽略。

    boxes 是**多个**矩形选区（每个 [x, y, w, h]，归一化，宽高独立）；旧版单数 "box" 也照收。
    """
    blank = {"mode": "free", "brush": 0.03, "strokes": [], "boxes": []}
    data = text
    if isinstance(text, str):
        raw = text.strip()
        if not raw:
            return dict(blank)
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return dict(blank)
    if not isinstance(data, dict):
        return dict(blank)

    mode = "box" if str(data.get("mode", "")).lower() == "box" else "free"
    brush = _finite(data.get("brush"), 0.03)
    brush = max(BRUSH_MIN, min(BRUSH_MAX, brush))

    strokes = []
    total = 0
    for item in (data.get("strokes") or []):
        if not isinstance(item, dict):
            continue
        radius = _finite(item.get("r"), brush)
        radius = max(BRUSH_MIN, min(BRUSH_MAX, radius))
        pts = []
        for pt in (item.get("pts") or []):
            if not isinstance(pt, (list, tuple)) or len(pt) < 2:
                continue
            pts.append((_clamp01(pt[0]), _clamp01(pt[1])))
            total += 1
        if pts:
            strokes.append({"r": radius, "pts": pts})
        if total >= MAX_STROKES:
            break

    boxes = []
    raw_boxes = data.get("boxes")
    if not isinstance(raw_boxes, (list, tuple)):
        raw_boxes = []
    legacy = data.get("box")
    if isinstance(legacy, (list, tuple)) and len(legacy) >= 4:
        raw_boxes = list(raw_boxes) + [legacy]
    for raw_box in raw_boxes:
        if not isinstance(raw_box, (list, tuple)) or len(raw_box) < 4:
            continue
        bx = _clamp01(raw_box[0])
        by = _clamp01(raw_box[1])
        bw = max(0.0, min(1.0, _finite(raw_box[2], 0.0)))
        bh = max(0.0, min(1.0, _finite(raw_box[3], 0.0)))
        bw = min(bw, 1.0 - bx)
        bh = min(bh, 1.0 - by)
        if bw > 1e-6 and bh > 1e-6:
            boxes.append((bx, by, bw, bh))
        if len(boxes) >= MAX_BOXES:
            break

    return {"mode": mode, "brush": brush, "strokes": strokes, "boxes": boxes}


def paint_bbox_px(paint, img_w, img_h):
    """手绘遮罩在原图像素空间的包围盒 (x0, y0, x1, y1)；空遮罩返回 None。"""
    img_w = max(1.0, float(img_w))
    img_h = max(1.0, float(img_h))
    x0, y0, x1, y1 = float("inf"), float("inf"), float("-inf"), float("-inf")
    for bx, by, bw, bh in paint.get("boxes") or []:
        x0 = min(x0, bx * img_w)
        y0 = min(y0, by * img_h)
        x1 = max(x1, (bx + bw) * img_w)
        y1 = max(y1, (by + bh) * img_h)
    for stroke in paint.get("strokes") or []:
        r = max(0.5, stroke["r"] * img_w)
        for nx, ny in stroke["pts"]:
            px, py = nx * img_w, ny * img_h
            x0 = min(x0, px - r)
            y0 = min(y0, py - r)
            x1 = max(x1, px + r)
            y1 = max(y1, py + r)
    if not (x1 > x0) or not (y1 > y0):
        return None
    x0 = max(0.0, min(img_w, x0))
    x1 = max(0.0, min(img_w, x1))
    y0 = max(0.0, min(img_h, y0))
    y1 = max(0.0, min(img_h, y1))
    if not (x1 > x0) or not (y1 > y0):
        return None
    return (x0, y0, x1, y1)


def mask_bbox_px(mask_2d, img_w, img_h):
    """[h,w] 遮罩数组 → 原图像素空间的包围盒；全黑返回 None。"""
    binary = np.asarray(mask_2d) > 0.05
    if not binary.any():
        return None
    rows = np.any(binary, axis=1)
    cols = np.any(binary, axis=0)
    r0, r1 = np.where(rows)[0][[0, -1]]
    c0, c1 = np.where(cols)[0][[0, -1]]
    h, w = binary.shape
    sx = float(img_w) / float(max(1, w))
    sy = float(img_h) / float(max(1, h))
    return (c0 * sx, r0 * sy, (c1 + 1) * sx, (r1 + 1) * sy)


def _fill_polyline(points, radius_px):
    """把离散的点列补成「相隔不超过半径」的密点，画出来的线才不会有断点。"""
    out = [points[0]]
    step = max(1.0, radius_px * 0.5)
    for x0, y0 in points[1:]:
        px, py = out[-1]
        dx, dy = x0 - px, y0 - py
        dist = math.hypot(dx, dy)
        if dist > step:
            n = int(dist / step)
            for i in range(1, n + 1):
                t = i / float(n + 1)
                out.append((px + dx * t, py + dy * t))
        out.append((x0, y0))
    return out


def rasterize_paint(paint, width, height, view=(0.0, 0.0, 1.0, 1.0)):
    """归一化 paint 数据 → [height, width] float32 遮罩（0~1）。

    view = (vx0, vy0, vx1, vy1) 是「画布对应的原图归一化区域」（裁剪后就是裁剪矩形）。
    笔刷半径 r 以**整图宽度**归一，换算到画布像素要乘 画布宽 / view 宽。
    """
    width = max(1, int(width))
    height = max(1, int(height))
    vx0, vy0, vx1, vy1 = view
    vw = max(1e-9, vx1 - vx0)
    vh = max(1e-9, vy1 - vy0)
    sx = width / vw
    sy = height / vh

    strokes = paint.get("strokes") or []
    boxes = paint.get("boxes") or []
    if not strokes and not boxes:
        return np.zeros((height, width), dtype=np.float32)

    def map_x(nx):
        return (nx - vx0) * sx

    def map_y(ny):
        return (ny - vy0) * sy

    try:
        from PIL import Image, ImageDraw

        # 直接按目标尺寸绘制，不做超采样 / 重采样 —— 遮罩必须是硬边二值（0 / 255）
        canvas = Image.new("L", (width, height), 0)
        draw = ImageDraw.Draw(canvas)
        for stroke in strokes:
            r = max(0.5, stroke["r"] * sx)
            pts = [(map_x(p[0]), map_y(p[1])) for p in _fill_polyline(stroke["pts"], r)]
            if len(pts) == 1:
                x, y = pts[0]
                draw.ellipse((x - r, y - r, x + r, y + r), fill=255)
                continue
            draw.line(pts, fill=255, width=max(1, int(round(r * 2))), joint="curve")
            for x, y in (pts[0], pts[-1]):          # 圆头笔刷：端点补圆
                draw.ellipse((x - r, y - r, x + r, y + r), fill=255)
        for box in boxes:
            x0 = map_x(box[0])
            y0 = map_y(box[1])
            x1 = map_x(box[0] + box[2])
            y1 = map_y(box[1] + box[3])
            draw.rectangle((x0, y0, x1, y1), fill=255)
        return (np.asarray(canvas) > 127).astype(np.float32)
    except Exception:
        arr = np.zeros((height, width), dtype=np.float32)
        yy, xx = np.mgrid[0:height, 0:width].astype(np.float32)
        for stroke in strokes:
            r = max(0.5, stroke["r"] * sx)
            for nx, ny in _fill_polyline(stroke["pts"], stroke["r"] * sx):
                cx = (nx - vx0) * sx
                cy = (ny - vy0) * sy
                arr[((xx - cx) ** 2 + (yy - cy) ** 2) <= r * r] = 1.0
        for box in boxes:
            x0 = int(round((box[0] - vx0) * sx))
            y0 = int(round((box[1] - vy0) * sy))
            x1 = int(round((box[0] + box[2] - vx0) * sx))
            y1 = int(round((box[1] + box[3] - vy0) * sy))
            arr[max(0, y0):min(height, y1), max(0, x0):min(width, x1)] = 1.0
        return arr


# ── 遮罩后处理：只填孔洞（不做任何模糊 / 外扩）──────────────────────────────
def fill_holes(mask_2d):
    """填掉遮罩内部的空洞（保留原有浮点值，只把空洞补成 1）。"""
    binary = mask_2d > 0.1
    if not binary.any():
        return mask_2d
    filled = None
    try:
        from scipy import ndimage
        filled = ndimage.binary_fill_holes(binary)
    except Exception:
        filled = None
    if filled is None:
        return mask_2d
    add = filled & ~binary
    if not add.any():
        return mask_2d
    out = mask_2d.copy()
    out[add] = 1.0
    return out


def finish_mask(mask_t):
    """[B,h,w] → 填掉内部空洞。**不模糊、不外扩**，遮罩保持硬边二值。"""
    arr = mask_t.detach().to(torch.float32).cpu().numpy().astype(np.float32)
    out = np.empty_like(arr)
    for b in range(arr.shape[0]):
        out[b] = np.clip(fill_holes(arr[b]), 0.0, 1.0)
    return torch.from_numpy(out.astype(np.float32))


# ── 张量工具（不依赖 ComfyUI，保证节点可独立运行）───────────────────────────
def _resize_image_pil(image, width, height, resample):
    """走 PIL 的 LANCZOS / BOX（torch 没有这两个）；失败返回 None 让调用方回退。"""
    try:
        from PIL import Image
    except Exception:
        return None
    try:
        filters = getattr(Image, "Resampling", Image)
        filt = getattr(filters, _PIL_FILTERS.get(resample, "BICUBIC"), filters.BICUBIC)
        data = (image.clamp(0.0, 1.0).cpu().numpy() * 255.0 + 0.5).astype(np.uint8)
        out = [np.asarray(Image.fromarray(frame).resize((width, height), filt),
                          dtype=np.float32) / 255.0 for frame in data]
        return torch.from_numpy(np.stack(out, axis=0))
    except Exception:
        return None


def resize_image(image, width, height, resample="bicubic"):
    """[B,H,W,C] → [B,height,width,C]；尺寸一致时原样返回（不重采样）。"""
    if image.shape[1] == height and image.shape[2] == width:
        return image
    if resample in ("lanczos", "area"):
        out = _resize_image_pil(image, width, height, resample)
        if out is not None:
            return out
    x = image.movedim(-1, 1)
    if resample == "nearest-exact":
        x = torch.nn.functional.interpolate(x, size=(height, width), mode="nearest-exact")
    else:
        mode = "bilinear" if resample == "bilinear" else "bicubic"
        x = torch.nn.functional.interpolate(x, size=(height, width), mode=mode,
                                            align_corners=False, antialias=True)
    return x.movedim(1, -1).clamp_(0.0, 1.0)


def resize_mask(mask, width, height):
    if mask.shape[-2] == height and mask.shape[-1] == width:
        return mask
    x = mask.unsqueeze(1)
    x = torch.nn.functional.interpolate(x, size=(height, width), mode="bilinear",
                                        align_corners=False, antialias=True)
    return x.squeeze(1).clamp_(0.0, 1.0)


def resize_mask_nearest(mask, width, height):
    """遮罩硬边缩放（最近邻）：不给遮罩引入半透明过渡。"""
    if mask.shape[-2] == height and mask.shape[-1] == width:
        return mask
    x = mask.unsqueeze(1)
    x = torch.nn.functional.interpolate(x, size=(height, width), mode="nearest")
    return x.squeeze(1).clamp_(0.0, 1.0)


def match_batch(tensor, batch):
    if tensor.shape[0] == batch:
        return tensor
    if tensor.shape[0] == 1:
        return tensor.expand(batch, *tensor.shape[1:])
    return tensor[:batch]


def extract_region(tensor, rect, pad="edge"):
    """按 rect=(l, t, w, h) 从 [B,H,W,C] / [B,H,W] 取一块；越界部分按 pad 补。

    pad='edge' → 复制边缘像素（图像）；pad='zero' → 补 0（遮罩）。
    """
    l, t, w, h = (int(v) for v in rect)
    big_h, big_w = int(tensor.shape[1]), int(tensor.shape[2])
    top = max(0, -t)
    bottom = max(0, t + h - big_h)
    left = max(0, -l)
    right = max(0, l + w - big_w)
    x = tensor
    if top or bottom or left or right:
        if x.ndim == 4:
            pads = ((0, 0), (top, bottom), (left, right), (0, 0))
        else:
            pads = ((0, 0), (top, bottom), (left, right))
        arr = x.detach().cpu().numpy()
        if pad == "edge":
            arr = np.pad(arr, pads, mode="edge")
        else:
            arr = np.pad(arr, pads, mode="constant", constant_values=0.0)
        x = torch.from_numpy(arr)
    y0 = t + top
    x0 = l + left
    return x[:, y0:y0 + h, x0:x0 + w]


def apply_tint(image_t, mask_t, color, alpha=TINT_ALPHA):
    """把遮罩区按 color 以 alpha 不透明度涂进图像（移除提示用）。"""
    c = torch.tensor(color, dtype=torch.float32).view(1, 1, 1, 3)
    m = (mask_t.clamp(0.0, 1.0) * float(alpha)).unsqueeze(-1)
    return (image_t * (1.0 - m) + c * m).clamp(0.0, 1.0)


def _preview_mask_full(out_mask, rect, src_w, src_h):
    """把「裁剪 / 采样尺寸」的最终遮罩贴回原图坐标，供前端按整张图叠加显示。

    预览窗的底图永远是原图（整幅），所以遮罩必须以原图坐标给前端；
    直接给采样尺寸会被拉伸铺满整幅图，看起来就像在选区外多出一块残留遮罩。
    """
    l, t, w, h = (int(v) for v in rect)
    if (l, t, w, h) == (0, 0, src_w, src_h):
        return out_mask
    full = torch.zeros((out_mask.shape[0], src_h, src_w), dtype=torch.float32)
    placed = resize_mask_nearest(out_mask, max(1, w), max(1, h))
    vx0, vy0 = max(0, l), max(0, t)
    vx1, vy1 = min(src_w, l + w), min(src_h, t + h)
    if vx1 > vx0 and vy1 > vy0:
        full[:, vy0:vy1, vx0:vx1] = placed[:, vy0 - t:vy1 - t, vx0 - l:vx1 - l]
    return full


def _mask_preview_payload(out_mask, color):
    """给前端（onExecuted）的临时预览：最终遮罩按「遮罩颜色」着色的一张 RGBA 图。

    out_mask 必须是**原图坐标**（整幅）的遮罩。
    """
    try:
        import os
        import time

        from PIL import Image
        import folder_paths
    except Exception:
        return {}
    ui = {}
    try:
        if isinstance(out_mask, torch.Tensor) and out_mask.shape[0] > 0:
            mask = out_mask[0].clamp(0.0, 1.0)
            alpha = (mask.numpy() * 255.0).round().astype(np.uint8)
            rgba = np.zeros(alpha.shape + (4,), dtype=np.uint8)
            r, g, b = color
            rgba[..., 0] = int(round(r * 255))
            rgba[..., 1] = int(round(g * 255))
            rgba[..., 2] = int(round(b * 255))
            rgba[..., 3] = alpha
            pil = Image.fromarray(rgba)
            pil.thumbnail((PREVIEW_MAX_SIDE, PREVIEW_MAX_SIDE))
            name = f"xb_maskadd_mask_{int(time.time() * 1000)}.png"
            pil.save(os.path.join(folder_paths.get_temp_directory(), name), compress_level=1)
            ui["xb_maskadd_mask"] = [{"filename": name, "subfolder": "", "type": "temp"}]
    except Exception:
        return {}
    return ui


# ── 节点 ────────────────────────────────────────────────────────────────────
class XB_MaskAdd:
    """🖼️ 遮罩添加 —— 手绘遮罩 → 裁剪到遮罩 → 缩放到采样尺寸，输出采样图 + 遮罩 + 参数。"""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "upscale_method": (RESAMPLE_OPTIONS, {
                    "default": "area",
                    "tooltip": (
                        "缩放算法：\n"
                        "nearest-exact = 最近邻精确版，像素画/硬边（不模糊）\n"
                        "bilinear = 双线性，最快\n"
                        "area = 面积平均，缩小最干净\n"
                        "bicubic = 双三次（通用）\n"
                        "lanczos = 最锐利，放大小图首选"
                    ),
                }),
                "megapixels": ("FLOAT", {
                    "default": 1.0, "min": MEGAPIXELS_MIN, "max": MEGAPIXELS_MAX, "step": 0.01,
                    "tooltip": "像素数量（百万像素）：把「裁剪后的区域」缩放到指定总像素数",
                }),
                "resolution_steps": ("INT", {
                    "default": 16, "min": STEPS_MIN, "max": STEPS_MAX, "step": STEPS_STEP,
                    "tooltip": "分辨率步数（边长对齐）：采样宽高与裁剪尺寸都吸附成它的整数倍，可选 8 / 16 / 24 / 32 … 64",
                }),
                "fill_color": ("STRING", {
                    "default": DEFAULT_MASK_COLOR,
                    "multiline": False,
                    "tooltip": "遮罩颜色（节点表面用色块选择器调，这里只存 #RRGGBB；也是「移除着色」用的颜色）",
                }),
                "paint": ("STRING", {
                    "default": "",
                    "multiline": False,
                    "tooltip": "内部字段：可视化窗口里的手绘笔画 / 圈选选区（归一化坐标），请用鼠标在预览窗里画",
                }),
                "crop_to_mask": ("BOOLEAN", {
                    "default": True,
                    "label_on": "只重绘遮罩范围",
                    "label_off": "整图重绘",
                    "tooltip": (
                        "开启 = 只把遮罩周围裁出来（四向各扩遮罩短边 40%）再缩放，\n"
                        "采样像素全花在遮罩附近，小区域重绘 / 移除细节最好；\n"
                        "关闭 = 整图缩放重绘。"
                    ),
                }),
                "removal_tint": ("BOOLEAN", {
                    "default": False,
                    "label_on": "把遮罩涂成遮罩颜色",
                    "label_off": "输出原图",
                    "tooltip": (
                        "打开 = 「图像」输出里把遮罩区按遮罩颜色以 40% 不透明度涂上，\n"
                        "配合提示词「移除图像中的绿色区域」即可做移除（遮罩颜色记得选绿色）。"
                    ),
                }),
            },
            "optional": {
                "image": ("IMAGE", {"tooltip": "要添加遮罩的图片"}),
                "mask": ("MASK", {"tooltip": "已有遮罩：与手绘遮罩取并集后输出（白色 = 需要生成）"}),
            },
        }

    RETURN_TYPES = ("IMAGE", "MASK", SEAM_TYPE, "INT", "INT", "BOOLEAN")
    RETURN_NAMES = ("图像", "遮罩", "参数", "宽", "高", "遮罩为空")
    FUNCTION = "render"
    CATEGORY = "XB_ToolBox/Image"
    DESCRIPTION = (
        "遮罩添加：手绘 / 圈选生成遮罩，自动裁剪到遮罩周围并缩放到采样尺寸（像素数量 + 分辨率步数）。"
        "遮罩是硬边二值（不模糊、不外扩，只填内部空洞）。"
        "输出 图像（采样尺寸；开移除着色时为着色图）+ 遮罩（采样尺寸）+ "
        "参数（原图 / 裁剪矩形 / 遮罩，给『遮罩融合』贴回原分辨率用）+ 宽 + 高 + 遮罩为空。"
    )

    @classmethod
    def VALIDATE_INPUTS(cls, **kwargs):
        # 宽容校验：paint / fill_color 是前端自由字段，输入可能被上游断开，都不该拦住执行
        return True

    def render(self, upscale_method="area", megapixels=1.0, resolution_steps=16,
               fill_color=DEFAULT_MASK_COLOR, paint="",
               crop_to_mask=True, removal_tint=False, image=None, mask=None):
        color = parse_color(fill_color)
        source = image if isinstance(image, torch.Tensor) and image.ndim == 4 else None

        if source is None:
            empty_img = torch.zeros((1, SIZE_MIN, SIZE_MIN, 3), dtype=torch.float32)
            empty_mask = torch.zeros((1, SIZE_MIN, SIZE_MIN), dtype=torch.float32)
            seam = {
                "v": SEAM_VERSION, "source": None, "target": (SIZE_MIN, SIZE_MIN),
                "crop": (0, 0, SIZE_MIN, SIZE_MIN), "original": None, "sample": None,
                "mask": empty_mask, "resample": upscale_method,
                "color": color, "tint": bool(removal_tint), "mask_empty": True,
            }
            return {"ui": _mask_preview_payload(empty_mask, color),
                    "result": (empty_img, empty_mask, seam, SIZE_MIN, SIZE_MIN, True)}

        source = source[..., :3].to(torch.float32).cpu()
        src_h, src_w = int(source.shape[1]), int(source.shape[2])
        batch = int(source.shape[0])
        steps = int(max(STEPS_MIN, min(STEPS_MAX, _floor_half(_finite(resolution_steps, 16)))))

        parsed = parse_paint(paint)
        bbox = paint_bbox_px(parsed, src_w, src_h)

        source_mask = None
        if isinstance(mask, torch.Tensor) and mask.ndim >= 3 and mask.numel() > 0:
            source_mask = mask.to(torch.float32).cpu().reshape(
                mask.shape[0], mask.shape[-2], mask.shape[-1])
            if source_mask.shape[-2] != src_h or source_mask.shape[-1] != src_w:
                source_mask = resize_mask(source_mask, src_w, src_h)
            source_mask = match_batch(source_mask, batch)
            m_bbox = mask_bbox_px(source_mask[0].numpy(), src_w, src_h)
            if m_bbox is not None:
                if bbox is None:
                    bbox = m_bbox
                else:
                    bbox = (min(bbox[0], m_bbox[0]), min(bbox[1], m_bbox[1]),
                            max(bbox[2], m_bbox[2]), max(bbox[3], m_bbox[3]))

        mask_empty = bbox is None

        # 裁剪矩形（原图像素，可越界；越界由 extract_region 补边）
        if bool(crop_to_mask) and not mask_empty:
            bx0, by0, bx1, by1 = bbox
            short_side = min(bx1 - bx0, by1 - by0)
            pad = int(_floor_half(short_side * EXPAND_RATIO))
            left, top = bx0 - pad, by0 - pad
            right, bottom = bx1 + pad, by1 + pad
            crop_w = _ceil_to(int(math.ceil(right - left)), steps)
            crop_h = _ceil_to(int(math.ceil(bottom - top)), steps)
            center_x, center_y = (left + right) / 2.0, (top + bottom) / 2.0
            left = int(_floor_half(center_x - crop_w / 2.0))
            top = int(_floor_half(center_y - crop_h / 2.0))
            rect = (left, top, crop_w, crop_h)
        else:
            rect = (0, 0, src_w, src_h)

        rect_l, rect_t, rect_w, rect_h = rect
        target_w, target_h = target_size(rect_w, rect_h, megapixels, resolution_steps)

        crop_image = extract_region(source, rect, pad="edge")
        resized = resize_image(crop_image, target_w, target_h, upscale_method)

        view = (rect_l / float(src_w), rect_t / float(src_h),
                (rect_l + rect_w) / float(src_w), (rect_t + rect_h) / float(src_h))
        painted = torch.from_numpy(rasterize_paint(parsed, target_w, target_h, view=view))
        out_mask = painted.unsqueeze(0).expand(batch, target_h, target_w).clone()

        if source_mask is not None:
            crop_mask = extract_region(source_mask, rect, pad="zero")
            crop_mask = resize_mask(crop_mask, target_w, target_h)
            out_mask = torch.maximum(out_mask, crop_mask.clamp(0.0, 1.0))

        if mask_empty:
            out_mask = torch.ones((batch, target_h, target_w), dtype=torch.float32)
        else:
            out_mask = finish_mask(out_mask)

        out_image = apply_tint(resized, out_mask, color) if bool(removal_tint) else resized

        seam = {
            "v": SEAM_VERSION,
            "source": (src_w, src_h),
            "target": (target_w, target_h),
            "crop": rect,
            "original": source,
            "sample": resized,
            "mask": out_mask,
            "resample": upscale_method,
            "color": color,
            "tint": bool(removal_tint),
            "mask_empty": bool(mask_empty),
        }
        return {"ui": _mask_preview_payload(_preview_mask_full(out_mask, rect, src_w, src_h), color),
                "result": (out_image, out_mask, seam, target_w, target_h, bool(mask_empty))}


# ── 颜色还原（贴回时消除模型整体偏色）─────────────────────────────────────
def _resize_small(arr, sw, sh):
    """[h,w] 或 [h,w,C] 缩到 (sw, sh)，纯 torch（area/bilinear）。"""
    t = torch.from_numpy(np.asarray(arr, dtype=np.float32))
    is2d = t.ndim == 2
    if is2d:
        t = t.unsqueeze(0)
    else:
        t = t.permute(2, 0, 1)
    t = t.unsqueeze(0)
    if sw <= t.shape[-1] and sh <= t.shape[-2]:
        t = torch.nn.functional.interpolate(t, size=(sh, sw), mode="area")
    else:
        t = torch.nn.functional.interpolate(t, size=(sh, sw), mode="bilinear", align_corners=False)
    a = t.squeeze(0).numpy()
    if is2d:
        return a[0]
    return np.transpose(a, (1, 2, 0))


def _gaussian_blur_np(arr, sigma):
    """[h,w] float32 高斯模糊（边界复制）。"""
    r = max(1, int(math.ceil(sigma * 3)))
    x = np.arange(-r, r + 1, dtype=np.float32)
    k = np.exp(-0.5 * (x / float(sigma)) ** 2)
    k = k / k.sum()
    h, w = arr.shape
    pad = np.pad(arr, ((r, r), (0, 0)), mode="edge")
    out = np.zeros_like(arr, dtype=np.float32)
    for i, wgt in enumerate(k):
        out += wgt * pad[i:i + h, :]
    pad = np.pad(out, ((0, 0), (r, r)), mode="edge")
    out2 = np.zeros_like(arr, dtype=np.float32)
    for i, wgt in enumerate(k):
        out2 += wgt * pad[:, i:i + w]
    return out2


def _erode3(mask):
    p = np.pad(mask, 1, mode="edge")
    h, w = mask.shape
    out = np.ones_like(mask)
    for dy in range(3):
        for dx in range(3):
            out &= p[dy:dy + h, dx:dx + w]
    return out


def color_match_adjust(gen_t, ref_t, mask_t, strength):
    """按「遮罩外」像素估计 per-channel 增益 + 偏移，把生成图的整体偏色拉回原图。

    gen_t / ref_t: [B,h,w,3] float32（采样尺寸）；mask_t: [B,h,w]。
    · 候选：RGB 各通道差 ≤24/255、灰度差 ≤18/255、高频结构一致（权重 >0.8）、遮罩外、3×3 腐蚀
    · 至少 5% 像素参与；IRLS(6 轮) 拟合 gain∈[0.9,1.1] + offset∈±24/255
    · 稳定区域（残差 <0.035）不足 60% 时放弃（模型改动太大，不校色更安全）
    """
    if strength <= 0 or gen_t is None or ref_t is None or mask_t is None:
        return gen_t
    gen = gen_t.detach().to(torch.float32).cpu().numpy()
    ref = ref_t.detach().to(torch.float32).cpu().numpy()
    msk = mask_t.detach().to(torch.float32).cpu().numpy()
    b_size, h, w, _ = gen.shape
    scale = min(1.0, 256.0 / max(1, max(h, w)))
    sw = max(1, int(round(w * scale)))
    sh = max(1, int(round(h * scale)))
    out = gen.copy()
    gray_w = np.array([0.299, 0.587, 0.114], dtype=np.float32)
    for b in range(b_size):
        src = _resize_small(gen[b], sw, sh)
        tgt = _resize_small(ref[b], sw, sh)
        mk = _resize_small(msk[b], sw, sh) if msk[b].shape != (sh, sw) else msk[b]
        src_gray = src @ gray_w
        tgt_gray = tgt @ gray_w
        src_detail = src_gray - _gaussian_blur_np(src_gray, 1.5)
        tgt_detail = tgt_gray - _gaussian_blur_np(tgt_gray, 1.5)
        struct = 1.0 / (1.0 + ((src_detail - tgt_detail) / 0.02) ** 2)
        cand = (np.max(np.abs(tgt - src), axis=2) <= 24.0 / 255.0)
        cand &= (np.abs(tgt_gray - src_gray) <= 18.0 / 255.0) & (struct > 0.8) & (mk <= 0.02)
        cand = _erode3(cand)
        need = max(16.0, cand.size * 0.05)
        if float(cand.sum()) < need:
            continue
        s = src[cand].astype(np.float64)
        t = tgt[cand].astype(np.float64)
        sw_ = struct[cand].astype(np.float64)
        gain = np.ones(3, dtype=np.float64)
        offset = np.median(t - s, axis=0)
        ok = True
        for _ in range(6):
            resid = t - (s * gain + offset)
            center = np.median(resid, axis=0)
            scale_r = np.maximum(np.median(np.abs(resid - center), axis=0) * 1.4826, 0.004)
            dev = np.max(np.abs(resid - center) / (4.685 * scale_r), axis=1)
            wts = np.maximum(1.0 - dev ** 2, 0.0) ** 2 * sw_
            wsum = wts.sum()
            if wsum < max(16.0, len(s) * 0.1):
                ok = False
                break
            wts = wts[:, None] / wsum
            s_mean = (s * wts).sum(axis=0)
            t_mean = (t * wts).sum(axis=0)
            var = ((s - s_mean) ** 2 * wts).sum(axis=0)
            cov = ((s - s_mean) * (t - t_mean) * wts).sum(axis=0)
            gain = np.clip((cov + 1e-4) / (var + 1e-4), 0.9, 1.1)
            offset = np.clip(t_mean - s_mean * gain, -24.0 / 255.0, 24.0 / 255.0)
        if not ok:
            continue
        stable = (np.max(np.abs(t - (s * gain + offset)), axis=1) < 0.035) & (sw_ > 0.5)
        if float(stable.sum()) < max(need, len(s) * 0.6):
            continue
        k = min(1.0, max(0.0, float(strength)))
        g = (1.0 + (gain - 1.0) * k).astype(np.float32)
        o = (offset * k).astype(np.float32)
        out[b] = np.clip(gen[b] * g + o, 0.0, 1.0)
    return torch.from_numpy(out.astype(np.float32))


class XB_MaskMerge:
    """🖼️ 遮罩融合 —— 生成图缩回裁剪原像素，按遮罩贴回原图（输出 = 原图分辨率）。"""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image": ("IMAGE", {
                    "tooltip": "采样 / 解码后的生成图（尺寸应与「遮罩添加」输出的图像一致）",
                }),
                "seam": (SEAM_TYPE, {
                    "tooltip": "「遮罩添加」的「参数」输出：原图 / 裁剪矩形 / 采样尺寸 / 最终遮罩",
                }),
                "color_match": ("FLOAT", {
                    "default": 0.5, "min": 0.0, "max": 1.0, "step": 0.1,
                    "tooltip": "颜色还原强度：只用遮罩外（模型不该改）的像素估整体增益+偏移，把接缝处的偏色拉回原图；0 = 关闭",
                }),
                "feather": ("INT", {
                    "default": FEATHER_PCT_DEFAULT, "min": 0, "max": FEATHER_PCT_MAX, "step": 1,
                    "tooltip": (
                        "接缝羽化（百分比，相对遮罩平均边长）：只在**贴回时**把融化的边界柔开——\n"
                        "外扩 0.8×px + 高斯柔化 1×px（px = 平均边长 × %）。\n"
                        "0 = 硬边（遮罩外逐位保留原图，边界可能看到 1px 接缝）；接缝明显时用 3~8。"
                    ),
                }),
            }
        }

    RETURN_TYPES = ("IMAGE", "MASK")
    RETURN_NAMES = ("图像", "遮罩")
    FUNCTION = "merge"
    CATEGORY = "XB_ToolBox/Image"
    DESCRIPTION = (
        "把生成图融合回原图：先按遮罩外像素校色，再缩回裁剪原像素，用（可羽化的）遮罩贴到**原图原始分辨率**上——"
        "遮罩外（含裁剪框外）逐位保留原图像素。不管模型把遮罩外画成什么样，原图都不会变。"
        "「羽化」只作用于贴回过渡带，不会把柔边传给模型。"
    )

    @classmethod
    def VALIDATE_INPUTS(cls, **kwargs):
        return True

    def merge(self, image, seam, color_match=0.5, feather=FEATHER_PCT_DEFAULT):
        info = seam if isinstance(seam, dict) else {}
        gen = image if isinstance(image, torch.Tensor) and image.ndim == 4 else None
        if gen is None:
            return (image, torch.zeros((1, 64, 64), dtype=torch.float32))

        gen = gen[..., :3].to(torch.float32).cpu()
        target = info.get("target")
        target_w, target_h = (int(target[0]), int(target[1])) if target else (
            int(gen.shape[2]), int(gen.shape[1]))
        resample = info.get("resample") or "bicubic"
        if (int(gen.shape[2]), int(gen.shape[1])) != (target_w, target_h):
            print(f"[XB-BOX 遮罩融合] 生成图 {gen.shape[2]}×{gen.shape[1]} 与采样尺寸 "
                  f"{target_w}×{target_h} 不一致，已按采样尺寸重采样")
            gen = resize_image(gen, target_w, target_h, resample)
        batch = int(gen.shape[0])

        original = info.get("original")
        mask = info.get("mask")
        sample = info.get("sample")
        rect = info.get("crop")
        if (not isinstance(original, torch.Tensor) or original.ndim != 4
                or not isinstance(mask, torch.Tensor) or mask.ndim != 3 or not rect):
            # 没有原图（遮罩添加没接图，或旧版参数）：生成内容原样输出
            return (gen.clamp(0.0, 1.0),
                    torch.zeros((batch, target_h, target_w), dtype=torch.float32))

        mask = match_batch(mask.to(torch.float32).cpu(), batch)
        if mask.shape[-2] != target_h or mask.shape[-1] != target_w:
            mask = resize_mask(mask, target_w, target_h)
        mask = mask.clamp(0.0, 1.0)

        if isinstance(sample, torch.Tensor) and sample.ndim == 4 and color_match > 0:
            sample = match_batch(sample[..., :3].to(torch.float32).cpu(), batch)
            if sample.shape[1] != target_h or sample.shape[2] != target_w:
                sample = resize_image(sample, target_w, target_h, resample)
            gen = color_match_adjust(gen, sample, mask, color_match)

        orig = match_batch(original[..., :3].to(torch.float32).cpu(), batch)
        src_h, src_w = int(orig.shape[1]), int(orig.shape[2])

        left, top, crop_w, crop_h = (int(v) for v in rect)
        crop_w, crop_h = max(1, crop_w), max(1, crop_h)
        gen_crop = resize_image(gen, crop_w, crop_h, resample)
        mask_crop = resize_mask_nearest(mask, crop_w, crop_h)
        feather_pct = max(0, min(FEATHER_PCT_MAX, int(_floor_half(_finite(feather, FEATHER_PCT_DEFAULT)))))
        if feather_pct > 0:
            mask_crop = feather_compose_mask(mask_crop, feather_pct, left, top, src_w, src_h)

        out = orig.clone()
        mask_full = torch.zeros((batch, src_h, src_w), dtype=torch.float32)
        vx0, vy0 = max(0, left), max(0, top)
        vx1, vy1 = min(src_w, left + crop_w), min(src_h, top + crop_h)
        if vx1 > vx0 and vy1 > vy0:
            sl = slice(vy0 - top, vy1 - top)
            sc = slice(vx0 - left, vx1 - left)
            m = mask_crop[:, sl, sc].unsqueeze(-1)
            base = orig[:, vy0:vy1, vx0:vx1, :]
            gen_part = gen_crop[:, sl, sc, :]
            mixed = gen_part * m + base * (1.0 - m)
            if feather_pct > 0:
                mixed = _dither_transition(mixed, gen_part, base, m, vx0, vy0)
            out[:, vy0:vy1, vx0:vx1, :] = mixed
            mask_full[:, vy0:vy1, vx0:vx1] = mask_crop[:, sl, sc]
        return (out.clamp(0.0, 1.0), mask_full)


def _dilate2d(mask_2d, radius):
    """圆形结构元膨胀 radius px（浮点遮罩，边界复制）。"""
    r = int(radius)
    if r <= 0:
        return mask_2d
    try:
        import cv2
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * r + 1, 2 * r + 1))
        return cv2.dilate(mask_2d.astype(np.float32), kernel)
    except Exception:
        pass
    try:
        from scipy import ndimage
        return ndimage.grey_dilation(mask_2d, size=(2 * r + 1, 2 * r + 1))
    except Exception:
        pass
    h, w = mask_2d.shape
    pad = np.pad(mask_2d, r, mode="edge")
    out = np.zeros_like(mask_2d)
    step = max(1, r // 4)
    for dy in range(0, 2 * r + 1, step):
        for dx in range(0, 2 * r + 1, step):
            out = np.maximum(out, pad[dy:dy + h, dx:dx + w])
    return out


def feather_compose_mask(mask_crop, feather_pct, left, top, src_w, src_h):
    """贴回用的柔边遮罩：外扩 0.8×px + 高斯羽化 px（px = 遮罩平均边长 × %）。

    只作用于「遮罩融合」的合成，不会改「遮罩添加」输出给模型的硬边遮罩。
    裁剪框贴着原图边缘时（人工边界）把过渡压到 0，避免原图边缘出现一圈亮/暗线。
    """
    arr = mask_crop.detach().to(torch.float32).cpu().numpy().astype(np.float32)
    b, h, w = arr.shape
    out = np.zeros_like(arr)
    ys = np.arange(h, dtype=np.float32)
    xs = np.arange(w, dtype=np.float32)
    for i in range(b):
        m = arr[i]
        binary = m > 0.5
        if not binary.any():
            continue
        rows = np.any(binary, axis=1)
        cols = np.any(binary, axis=0)
        r0, r1 = np.where(rows)[0][[0, -1]]
        c0, c1 = np.where(cols)[0][[0, -1]]
        mean_side = ((c1 - c0 + 1) + (r1 - r0 + 1)) / 2.0
        px = max(1, int(round(mean_side * float(feather_pct) / 100.0)))
        m = _dilate2d(m, int(round(px * 0.8)))
        m = _gaussian_blur_np(m, float(px))
        wy = np.ones(h, dtype=np.float32)
        wx = np.ones(w, dtype=np.float32)
        if top > 0:
            wy = np.minimum(wy, ys / float(px))
        if top + h < src_h:
            wy = np.minimum(wy, (h - 1 - ys) / float(px))
        if left > 0:
            wx = np.minimum(wx, xs / float(px))
        if left + w < src_w:
            wx = np.minimum(wx, (w - 1 - xs) / float(px))
        wy = np.clip(wy, 0.0, 1.0)
        wx = np.clip(wx, 0.0, 1.0)
        wy = wy * wy * (3.0 - 2.0 * wy)
        wx = wx * wx * (3.0 - 2.0 * wx)
        out[i] = np.clip(m * wy[:, None] * wx[None, :], 0.0, 1.0)
    return torch.from_numpy(out.astype(np.float32))


def _dither_transition(mixed, gen_part, base, m, x0, y0):
    """半透明过渡带加 <1/255 的确定性抖动：避免 8bit 量化把渐变切成台阶/亮边。"""
    arr = mixed.numpy().astype(np.float32)
    a = m.numpy()[..., 0]
    h, w = a.shape[1], a.shape[2]
    xs = np.arange(x0, x0 + w, dtype=np.float64)[None, :]
    ys = np.arange(y0, y0 + h, dtype=np.float64)[:, None]
    noise = np.mod(52.9829189 * np.mod(xs * 0.06711056 + ys * 0.00583715, 1.0), 1.0) / 255.0
    band = ((a > 0.0) & (a < 1.0)).astype(np.float32)
    add = (noise.astype(np.float32)[None, :, :] * band)[..., None]
    lo = np.minimum(gen_part.numpy(), base.numpy())
    hi = np.maximum(gen_part.numpy(), base.numpy())
    arr = np.minimum(arr + add, hi)
    arr = np.maximum(arr, lo)
    return torch.from_numpy(arr.astype(np.float32))


NODE_CLASS_MAPPINGS = {
    "XB_MaskAdd": XB_MaskAdd,
    "XB_MaskMerge": XB_MaskMerge,
}
NODE_DISPLAY_NAME_MAPPINGS = {
    "XB_MaskAdd": "XB-BOX - 🖼️ 遮罩添加",
    "XB_MaskMerge": "XB-BOX - 🖼️ 遮罩融合",
}
