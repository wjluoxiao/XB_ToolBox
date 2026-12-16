"""
XB-AudioSpectrumPro — 音频频谱可视化（多模式）
================================================
输入 AUDIO，按帧率逐帧渲染频谱/波形动态图像（IMAGE 批次），并原样透传音频与帧率，
可直接接入 XB_VideoCombine 合成带频谱的视频（透明背景时输出 RGBA，支持 Alpha 合成）。

两种频谱类型 × 4 种渲染模式：
  ring   圆环：向外环形 / 向内环形
  bars   柱状：横向柱状 / 镜像柱状

- 对数刻度：40Hz~16kHz，低频用长窗提高频率分辨率、高频用短窗保留节奏
- 线性刻度：20Hz~12kHz，避免后半段超出音乐能量而无波动
- 柱高按各频段自身峰值百分比归一化（1% 全局峰值下限），配合快起慢落包络
- 支持单声道 / 左 / 右 / 左右分屏

本节点完全独立，仅依赖 numpy / torch / Pillow。
"""

import math

import numpy as np
import torch
from PIL import Image, ImageDraw, ImageFilter


def _hex_to_rgb(hex_str: str, fallback=(163, 230, 53)):
    s = (hex_str or "").strip().lstrip("#")
    if len(s) == 6:
        try:
            return tuple(int(s[i : i + 2], 16) for i in (0, 2, 4))
        except ValueError:
            pass
    return fallback


def _lerp_color(c1, c2, t: float):
    t = max(0.0, min(1.0, float(t)))
    return tuple(int(round(c1[k] + (c2[k] - c1[k]) * t)) for k in range(3))


def _hsv_to_rgb(h: float, s: float, v: float):
    h = h % 1.0
    i = int(h * 6.0)
    f = (h * 6.0) - i
    p = v * (1.0 - s)
    q = v * (1.0 - f * s)
    t = v * (1.0 - (1.0 - f) * s)
    i = i % 6
    if i == 0:
        r, g, b = v, t, p
    elif i == 1:
        r, g, b = q, v, p
    elif i == 2:
        r, g, b = p, v, t
    elif i == 3:
        r, g, b = p, q, v
    elif i == 4:
        r, g, b = t, p, v
    else:
        r, g, b = v, p, q
    return (int(round(r * 255)), int(round(g * 255)), int(round(b * 255)))


TYPE_MODES = {
    "ring": [
        "ring_outward",
        "ring_inward",
    ],
    "bars": [
        "horizontal_bars",
        "mirrored_bars",
    ],
}

ALL_MODES = [m for modes in TYPE_MODES.values() for m in modes]

# 下拉选项显示值 = “中文 / English”；后端解析时同时兼容内部 key
SPECTRUM_TYPE_LABELS = {
    "ring": "圆环 / Ring",
    "bars": "柱状频谱 / Bars",
}

MODE_LABELS = {
    "ring_outward": "向外环形 / Ring Outward",
    "ring_inward": "向内环形 / Ring Inward",
    "horizontal_bars": "横向柱状 / Horizontal Bars",
    "mirrored_bars": "镜像柱状 / Mirrored Bars",
}

COLOR_PRESETS = {
    "custom": None,
    "neon_magenta_cyan": ("#FF4FD8", "#38E8FF", "#090C18"),
    "cyber_blue_grid": ("#00B8FF", "#6EF3FF", "#040B1A"),
    "mint_to_violet": ("#5CF2B8", "#B45CFF", "#090A17"),
    "amber_indigo_wave": ("#FF8A2B", "#7C4DFF", "#0B0A24"),
    "royal_gold_crest": ("#FF6EC7", "#3CE8FF", "#071338"),
    "eq_green_to_red": ("#22E538", "#FF2A1F", "#050507"),
    "rainbow_neon": ("#FF3B30", "#00C7BE", "#08080D"),
}

COLOR_STYLE_LABELS = {
    "custom": "自定义 / Custom",
    "neon_magenta_cyan": "霓虹品红青 / Neon Magenta Cyan",
    "cyber_blue_grid": "赛博蓝网格 / Cyber Blue Grid",
    "mint_to_violet": "薄荷紫罗兰 / Mint to Violet",
    "amber_indigo_wave": "琥珀靛蓝波 / Amber Indigo Wave",
    "royal_gold_crest": "皇家金冠 / Royal Gold Crest",
    "eq_green_to_red": "均衡绿红 / EQ Green to Red",
    "rainbow_neon": "彩虹霓虹 / Rainbow Neon",
}

FREQUENCY_SCALE_LABELS = {
    "log": "对数（音乐推荐） / Log",
    "linear": "线性 / Linear",
}

CHANNEL_MODE_LABELS = {
    "mix": "混合（单声道） / Mix (Mono)",
    "left": "左声道 / Left",
    "right": "右声道 / Right",
    "split": "左右分屏 / Split (L/R)",
}


def _resolve_choice(value, labels, fallback):
    """内部 key 或 “中文 / English” 显示值 → 内部 key。"""
    if value in labels:
        return value
    for key, label in labels.items():
        if value == label:
            return key
    return fallback


class XB_AudioSpectrumPro:
    """音频频谱可视化 — 多模式动态频谱/波形渲染。"""

    SPECTRUM_TYPES = list(SPECTRUM_TYPE_LABELS.values())
    MODES = [MODE_LABELS[m] for m in ALL_MODES]
    COLOR_STYLES = list(COLOR_STYLE_LABELS.values())
    FREQUENCY_SCALES = list(FREQUENCY_SCALE_LABELS.values())
    CHANNEL_MODES = list(CHANNEL_MODE_LABELS.values())

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "audio": ("AUDIO", {"tooltip": "输入音频（waveform + sample_rate）"}),
                "spectrum_type": (
                    cls.SPECTRUM_TYPES,
                    {"default": SPECTRUM_TYPE_LABELS["ring"], "tooltip": "频谱大类，决定模式下拉框里可选的模式"},
                ),
                "mode": (
                    cls.MODES,
                    {"default": MODE_LABELS["ring_outward"], "tooltip": "具体渲染模式（随频谱大类联动）"},
                ),
                "color_style": (
                    cls.COLOR_STYLES,
                    {"default": COLOR_STYLE_LABELS["neon_magenta_cyan"], "tooltip": "配色预设；选自定义时使用下方三个颜色参数"},
                ),
                "frequency_scale": (
                    cls.FREQUENCY_SCALES,
                    {"default": FREQUENCY_SCALE_LABELS["log"], "tooltip": "频率分箱方式：对数更符合音乐/人耳，线性为均匀频率刻度"},
                ),
                "channel_mode": (
                    cls.CHANNEL_MODES,
                    {"default": CHANNEL_MODE_LABELS["mix"], "tooltip": "立体声处理：混合 / 左 / 右 / 左右分屏（左右各占半幅）"},
                ),
                "width": ("INT", {"default": 512, "min": 128, "max": 4096, "step": 8, "tooltip": "输出图像宽度"}),
                "height": ("INT", {"default": 512, "min": 128, "max": 4096, "step": 8, "tooltip": "输出图像高度"}),
                "fps": (
                    "FLOAT",
                    {"default": 30.0, "min": 1.0, "max": 120.0, "step": 0.5, "tooltip": "输出帧率，同时决定每帧时间窗"},
                ),
                "num_bars": ("INT", {"default": 64, "min": 12, "max": 360, "tooltip": "频谱柱数量（对数模式下 48~80 高频细节与低频独立性更自然）"}),
                "base_radius_ratio": (
                    "FLOAT",
                    {"default": 0.32, "min": 0.08, "max": 0.45, "step": 0.01, "tooltip": "圆环模式的基础半径（占短边比例，自动为频谱预留空间）"},
                ),
                "max_bar_ratio": (
                    "FLOAT",
                    {"default": 0.10, "min": 0.02, "max": 0.30, "step": 0.01, "tooltip": "圆环模式的最大频谱长度（占短边比例，自动限制在画布内）"},
                ),
                "line_width": ("INT", {"default": 6, "min": 1, "max": 32, "tooltip": "线条基础宽度"}),
                "color_start": ("STRING", {"default": "#F48FB1", "tooltip": "起始颜色（配色风格=自定义时生效）"}),
                "color_end": ("STRING", {"default": "#4DD0E1", "tooltip": "结束颜色（配色风格=自定义时生效）"}),
                "bg_color": ("STRING", {"default": "#0B1020", "tooltip": "背景色（配色风格=自定义时生效）"}),
                "transparent_bg": (
                    "BOOLEAN",
                    {"default": False, "tooltip": "透明背景：输出 4 通道 RGBA 图像，便于视频叠加"},
                ),
                "glow_radius": (
                    "FLOAT",
                    {"default": 12.0, "min": 0.0, "max": 80.0, "step": 1.0, "tooltip": "光晕模糊半径，0 关闭"},
                ),
                "glow_strength": (
                    "FLOAT",
                    {"default": 0.8, "min": 0.0, "max": 2.0, "step": 0.05, "tooltip": "光晕强度，>1 时逐层叠加增强"},
                ),
                "bass_pulse": (
                    "FLOAT",
                    {"default": 0.12, "min": 0.0, "max": 0.60, "step": 0.02, "tooltip": "低音律动幅度（随低频能量缩放整体图形）"},
                ),
                "band_reactive_color": (
                    "BOOLEAN",
                    {"default": True, "tooltip": "根据高中低频能量动态微调整体配色"},
                ),
                "attack": (
                    "FLOAT",
                    {"default": 0.85, "min": 0.05, "max": 1.0, "step": 0.05, "tooltip": "上升速度：越大起得越快（1.0 = 瞬间到顶，0.85 ≈ 一帧到 85%）"},
                ),
                "decay": (
                    "FLOAT",
                    {"default": 0.78, "min": 0.0, "max": 0.98, "step": 0.01, "tooltip": "回落速度：每帧保留比例，越小落得越快、律动越干脆（0.78 ≈ 每帧降 22%）"},
                ),
                "gain": ("FLOAT", {"default": 1.6, "min": 0.1, "max": 10.0, "step": 0.1, "tooltip": "频谱增益（影响动态压缩，柱高最终按全曲峰值百分比归一化）"}),
                "enable_particles": ("BOOLEAN", {"default": True, "tooltip": "粒子特效：圆环模式在环内散射，柱状模式沿柱体上升"}),
            }
        }

    RETURN_TYPES = ("IMAGE", "AUDIO", "FLOAT")
    RETURN_NAMES = ("image", "audio", "fps")
    FUNCTION = "render"
    CATEGORY = "XB_ToolBox/Audio"

    def _resolve_mode(self, spectrum_type_key: str, mode_key: str) -> str:
        allowed = TYPE_MODES.get(spectrum_type_key)
        if not allowed:
            return mode_key if mode_key in ALL_MODES else "ring_outward"
        if mode_key in allowed:
            return mode_key
        return allowed[0]

    def _resolve_palette(self, color_style: str, color_start: str, color_end: str, bg_color: str):
        preset = COLOR_PRESETS.get(color_style)
        if preset is None:
            s_hex, e_hex, b_hex = color_start, color_end, bg_color
        else:
            s_hex, e_hex, b_hex = preset
        return (
            _hex_to_rgb(s_hex, (244, 143, 177)),
            _hex_to_rgb(e_hex, (77, 208, 225)),
            _hex_to_rgb(b_hex, (11, 16, 32)),
        )

    @staticmethod
    def _scale_alpha(img: Image.Image, scale: float) -> Image.Image:
        if scale == 1.0:
            return img
        r, g, b, a = img.split()
        a = a.point(lambda v: int(min(255, round(v * scale))))
        return Image.merge("RGBA", (r, g, b, a))

    @staticmethod
    def _fast_blur(img: Image.Image, radius: float) -> Image.Image:
        """大半径高斯模糊：先降采样再模糊再放大，速度约快 4~16 倍。

        颜色按 alpha 预乘后只对 RGB / Alpha 单通道分别缩放模糊，避免 Pillow
        处理 RGBA 缩放时丢色，最后再除回 alpha 还原发光颜色。
        """
        w, h = img.size
        factor = 1
        if min(w, h) >= 256 and radius >= 6.0:
            factor = 4
        elif min(w, h) >= 128 and radius >= 2.0:
            factor = 2
        if factor == 1:
            return img.filter(ImageFilter.GaussianBlur(radius=radius))

        arr = np.asarray(img, dtype=np.float32)
        alpha = arr[..., 3]
        premul_rgb = arr[..., :3] * (alpha[..., None] / 255.0)
        small_size = (max(1, w // factor), max(1, h // factor))
        blur_radius = max(0.5, radius / factor)
        rgb_small = Image.fromarray(np.clip(premul_rgb, 0, 255).astype(np.uint8), "RGB")
        alpha_small = Image.fromarray(np.clip(alpha, 0, 255).astype(np.uint8), "L")
        rgb_small = rgb_small.resize(small_size, Image.BILINEAR).filter(
            ImageFilter.GaussianBlur(radius=blur_radius)
        )
        alpha_small = alpha_small.resize(small_size, Image.BILINEAR).filter(
            ImageFilter.GaussianBlur(radius=blur_radius)
        )
        rgb_big = np.asarray(rgb_small.resize((w, h), Image.BILINEAR), dtype=np.float32)
        alpha_big = np.asarray(alpha_small.resize((w, h), Image.BILINEAR), dtype=np.float32)

        out_alpha = alpha_big[..., None] / 255.0
        rgb = np.where(out_alpha > 1e-6, rgb_big / np.maximum(out_alpha, 1e-6), 0.0)
        out = np.concatenate([np.clip(rgb, 0, 255), alpha_big[..., None]], axis=-1)
        return Image.fromarray(np.clip(out, 0, 255).astype(np.uint8), "RGBA")

    def _apply_glow(self, fg_rgba: Image.Image, glow_radius: float, glow_strength: float) -> Image.Image:
        if glow_radius <= 0.0 or glow_strength <= 0.0:
            return fg_rgba

        blurred = self._fast_blur(fg_rgba, glow_radius)
        if glow_strength <= 1.0:
            glow = self._scale_alpha(blurred, glow_strength)
        else:
            # glow_strength > 1 时重复叠加，让光晕更亮（alpha_composite 会把 alpha 推向饱和）
            glow = blurred
            extra = glow_strength - 1.0
            while extra > 1e-6:
                step = min(1.0, extra)
                glow = Image.alpha_composite(glow, self._scale_alpha(blurred, step))
                extra -= step

        return Image.alpha_composite(glow, fg_rgba)

    def _compute_frame_colors(
        self,
        levels: np.ndarray,
        num_bars: int,
        c_start,
        c_end,
        band_reactive_color: bool,
        rainbow_mode: bool = False,
    ):
        if rainbow_mode:
            return [_hsv_to_rgb(i / max(1, num_bars), 0.9, 1.0) for i in range(num_bars)]

        if not band_reactive_color:
            return [_lerp_color(c_start, c_end, i / max(1, num_bars - 1)) for i in range(num_bars)]

        n3 = max(1, num_bars // 3)
        bass_e = float(np.mean(levels[:n3]))
        mid_e = float(np.mean(levels[n3 : 2 * n3])) if num_bars > n3 else bass_e
        high_e = float(np.mean(levels[2 * n3 :])) if num_bars > 2 * n3 else mid_e

        denom = max(1e-5, bass_e + mid_e + high_e)
        treble_ratio = float(np.clip((0.3 * mid_e + 0.7 * high_e) / denom, 0.0, 1.0))

        colors = []
        for i in range(num_bars):
            pos_t = i / max(1, num_bars - 1)
            bar_val = float(levels[i])
            mix_t = float(np.clip(0.55 * pos_t + 0.35 * treble_ratio + 0.15 * bar_val, 0.0, 1.0))
            base_c = _lerp_color(c_start, c_end, mix_t)
            boost = 0.75 + 0.35 * bar_val
            tuned_c = tuple(int(min(255, round(ch * boost))) for ch in base_c)
            colors.append(tuned_c)
        return colors

    def _draw_frame(
        self,
        mode: str,
        color_style: str,
        frame_idx: int,
        width: int,
        height: int,
        num_bars: int,
        base_radius_ratio: float,
        max_bar_ratio: float,
        line_width: int,
        c_start,
        c_end,
        c_bg,
        transparent_bg: bool,
        glow_radius: float,
        glow_strength: float,
        bass_pulse_factor: float,
        band_reactive_color: bool,
        enable_particles: bool,
        levels: np.ndarray,
        angles: np.ndarray,
        cos_a: np.ndarray,
        sin_a: np.ndarray,
        rng: np.random.Generator,
    ) -> np.ndarray:
        cx, cy = width / 2.0, height / 2.0
        min_dim = min(width, height)
        is_ring_mode = mode.startswith("ring_")
        energy = float(np.mean(levels))

        if is_ring_mode:
            # 为频谱预留显示空间：基础半径 + 最大柱长 + 刻度始终限制在画布内，
            # 并额外扣除线宽，避免频谱被画布边缘裁切
            reserved_px = max(2.0, line_width * 0.5 + 2.0)
            max_extent = max(0.15, (min_dim * 0.5 - reserved_px) / min_dim)
            tick_px = max(3.0, min_dim * 0.012)
            tick_ratio = tick_px / min_dim
            base_ratio = max(0.05, min(base_radius_ratio, max_extent - tick_ratio - 0.02))
            bar_ratio = max(0.01, min(max_bar_ratio, max_extent - base_ratio - tick_ratio))
            span = base_ratio + bar_ratio + tick_ratio
            pulse = bass_pulse_factor
            if span * pulse > max_extent:
                pulse = max_extent / max(1e-6, span)
            r_base = min_dim * base_ratio * pulse
            r_min_tick = tick_px * pulse
            r_max_extra = min_dim * bar_ratio * pulse
        else:
            r_base = r_min_tick = r_max_extra = 0.0

        bar_colors = self._compute_frame_colors(
            levels=levels,
            num_bars=num_bars,
            c_start=c_start,
            c_end=c_end,
            band_reactive_color=band_reactive_color,
            rainbow_mode=(color_style == "rainbow_neon"),
        )

        fg = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(fg)

        if enable_particles:
            p_size = max(1, int(min_dim * 0.0022))
            if is_ring_mode:
                p_count = int(30 + energy * 180)
                if mode == "ring_outward":
                    # 向外环形：柱体在环外，粒子在环内散射
                    p_radii = np.sqrt(rng.random(p_count)) * max(12.0, r_base * 0.92)
                else:
                    # 向内环形：柱体在环内，粒子分布在环外
                    inner_r = r_base * 1.06
                    outer_r = min_dim * 0.49
                    p_radii = inner_r + rng.random(p_count) * max(0.0, outer_r - inner_r)
                p_theta = rng.random(p_count) * 2.0 * math.pi
                px = cx + p_radii * np.cos(p_theta)
                py = cy + p_radii * np.sin(p_theta)
                p_col = bar_colors[num_bars // 2] + (210,)
                for x_p, y_p in zip(px, py):
                    draw.ellipse(
                        [x_p - p_size, y_p - p_size, x_p + p_size, y_p + p_size],
                        fill=p_col,
                    )
            else:
                # 柱状：粒子沿柱体区域向上漂浮，颜色跟随所在位置的柱子
                p_count = int(20 + energy * 120)
                margin_x = max(8, width // 40)
                usable_w = max(16, width - margin_x * 2)
                if mode == "mirrored_bars":
                    base_y = cy
                    travel = max(12.0, height * 0.36)
                else:
                    base_y = int(height * 0.85)
                    travel = max(12.0, height * 0.62)
                px = margin_x + rng.random(p_count) * usable_w
                phase = (rng.random(p_count) + frame_idx * 0.08) % 1.0
                py = base_y - phase * travel
                for x_p, y_p in zip(px, py):
                    idx = min(
                        num_bars - 1,
                        max(0, int((x_p - margin_x) / usable_w * (num_bars - 1))),
                    )
                    draw.ellipse(
                        [x_p - p_size, y_p - p_size, x_p + p_size, y_p + p_size],
                        fill=bar_colors[idx] + (185,),
                    )

        if mode == "ring_outward":
            for i in range(num_bars):
                r0 = r_base
                r1 = r_base + r_min_tick + float(levels[i]) * r_max_extra
                draw.line(
                    [
                        (cx + r0 * cos_a[i], cy + r0 * sin_a[i]),
                        (cx + r1 * cos_a[i], cy + r1 * sin_a[i]),
                    ],
                    fill=bar_colors[i] + (255,),
                    width=line_width,
                )

        elif mode == "ring_inward":
            ring_col = bar_colors[num_bars // 2] + (180,)
            draw.ellipse(
                [cx - r_base, cy - r_base, cx + r_base, cy + r_base],
                outline=ring_col,
                width=max(1, line_width // 2),
            )
            max_inward = min(r_base * 0.75, r_min_tick + r_max_extra)
            for i in range(num_bars):
                pulse_len = r_min_tick + float(levels[i]) * max_inward
                r0 = r_base
                r1 = max(4.0, r_base - pulse_len)
                draw.line(
                    [
                        (cx + r0 * cos_a[i], cy + r0 * sin_a[i]),
                        (cx + r1 * cos_a[i], cy + r1 * sin_a[i]),
                    ],
                    fill=bar_colors[i] + (255,),
                    width=line_width,
                )

        elif mode == "horizontal_bars":
            margin_x = max(8, width // 40)
            usable_w = max(16, width - margin_x * 2)
            slot_w = usable_w / num_bars
            bar_w = max(2, int(slot_w * 0.62))
            max_bar_h = max(12, int(height * 0.65)) * bass_pulse_factor
            base_y = int(height * 0.85)
            for i in range(num_bars):
                bh = max(3, int(float(levels[i]) * max_bar_h))
                x0 = int(margin_x + i * slot_w + (slot_w - bar_w) / 2)
                x1 = x0 + bar_w
                y0 = base_y - bh
                y1 = base_y
                draw.rectangle([x0, y0, x1, y1], fill=bar_colors[i] + (255,))

        elif mode == "mirrored_bars":
            margin_x = max(8, width // 40)
            usable_w = max(16, width - margin_x * 2)
            slot_w = usable_w / num_bars
            bar_w = max(2, int(slot_w * 0.62))
            max_half_h = max(10, int(height * 0.36)) * bass_pulse_factor
            for i in range(num_bars):
                bh = max(2, int(float(levels[i]) * max_half_h))
                x0 = int(margin_x + i * slot_w + (slot_w - bar_w) / 2)
                x1 = x0 + bar_w
                col = bar_colors[i] + (255,)
                draw.rectangle([x0, cy - bh, x1, cy], fill=col)
                draw.rectangle([x0, cy, x1, cy + bh], fill=col)

        composed_fg = self._apply_glow(fg, glow_radius, glow_strength)

        if transparent_bg:
            return np.asarray(composed_fg, dtype=np.float32) / 255.0

        bg_img = Image.new("RGBA", (width, height), c_bg + (255,))
        out_rgb = Image.alpha_composite(bg_img, composed_fg).convert("RGB")
        return np.asarray(out_rgb, dtype=np.float32) / 255.0

    @staticmethod
    def _make_band_slices(freqs, edges, centers):
        slices = []
        for lo, hi, center in zip(edges[:-1], edges[1:], centers):
            a = int(np.searchsorted(freqs, lo, side="left"))
            b = int(np.searchsorted(freqs, hi, side="left"))
            slices.append((a, b, float(center)))
        return slices

    @staticmethod
    def _band_levels_from_power(power, freqs, slices):
        out = np.zeros(len(slices), dtype=np.float32)
        for i, (a, b, center) in enumerate(slices):
            if b > a:
                out[i] = float(np.sqrt(np.sum(power[a:b])))
            else:
                out[i] = float(np.sqrt(max(0.0, np.interp(center, freqs, power))))
        return out

    def _render_channel(self, mono, sample_rate, width, height, fps_safe, cfg) -> np.ndarray:
        mono = np.asarray(mono, dtype=np.float32).ravel()
        total_samples = mono.shape[0]
        total_frames = max(1, math.ceil(total_samples / max(1, sample_rate) * fps_safe))

        num_bars = cfg["num_bars"]
        angles = -math.pi / 2.0 + (2.0 * math.pi * np.arange(num_bars) / num_bars)
        cos_a = np.cos(angles)
        sin_a = np.sin(angles)

        nyq = sample_rate / 2.0
        is_log = cfg["frequency_scale"] == "log"
        if is_log:
            # 对数刻度：40Hz 起（次低频能量弱且分不清）；高频段用长窗提高低频分辨率
            fmin = 40.0
            fmax = max(fmin * 2.0, min(16000.0, nyq))
            edges = np.geomspace(fmin, fmax, num_bars + 1)
            centers = np.sqrt(edges[:-1] * edges[1:])
        else:
            # 线性刻度只覆盖有效听感范围 20Hz~12kHz，避免后半段全是静音
            fmin = 20.0
            fmax = max(fmin * 2.0, min(12000.0, nyq))
            edges = np.linspace(fmin, fmax, num_bars + 1)
            centers = (edges[:-1] + edges[1:]) / 2.0

        # 高频/线性用短窗保证节奏响应；对数刻度的低频用长窗保证频率分辨率
        win_short = max(256, int(round(sample_rate / fps_safe)))
        window_short = np.hanning(win_short)
        freqs_short = np.fft.rfftfreq(win_short, d=1.0 / sample_rate)
        norm_short = math.sqrt(2.0 / max(1.0, win_short * float(np.sum(window_short ** 2))))
        slices_short = self._make_band_slices(freqs_short, edges, centers)

        if is_log:
            win_long = max(win_short, int(min(8192, max(1024, sample_rate * 0.17))))
            window_long = np.hanning(win_long)
            freqs_long = np.fft.rfftfreq(win_long, d=1.0 / sample_rate)
            norm_long = math.sqrt(2.0 / max(1.0, win_long * float(np.sum(window_long ** 2))))
            slices_long = self._make_band_slices(freqs_long, edges, centers)
            long_mask = centers < 1000.0
        else:
            win_long = None
            window_long = freqs_long = norm_long = slices_long = long_mask = None

        def chunk_at(center, win):
            start = max(0, center - win // 2)
            end = start + win
            if end <= total_samples:
                return mono[start:end]
            out = np.zeros(win, dtype=np.float32)
            valid = max(0, total_samples - start)
            if valid > 0:
                out[:valid] = mono[start : start + valid]
            return out

        # 第一遍：逐帧计算频谱目标，并用「快起慢落」包络形成律动
        attack = float(cfg["attack"])
        decay = float(cfg["decay"])
        prev_env = np.zeros(num_bars, dtype=np.float32)
        all_levels = []
        for f in range(total_frames):
            center = int(round((f / fps_safe) * sample_rate))
            chunk_s = chunk_at(center, win_short)
            if chunk_s.shape[0] < win_short:
                chunk_s = np.pad(chunk_s, (0, win_short - chunk_s.shape[0]))
            power_s = (np.abs(np.fft.rfft(chunk_s * window_short)) * norm_short) ** 2
            levels = self._band_levels_from_power(power_s, freqs_short, slices_short)

            if is_log:
                chunk_l = chunk_at(center, win_long)
                if chunk_l.shape[0] < win_long:
                    chunk_l = np.pad(chunk_l, (0, win_long - chunk_l.shape[0]))
                power_l = (np.abs(np.fft.rfft(chunk_l * window_long)) * norm_long) ** 2
                levels_long = self._band_levels_from_power(power_l, freqs_long, slices_long)
                levels = np.where(long_mask, levels_long, levels)

            target = np.log1p(levels * cfg["gain"] * 10.0) / 3.0
            env = np.where(
                target > prev_env,
                prev_env + (target - prev_env) * attack,
                np.maximum(target, prev_env * decay),
            ).astype(np.float32)
            prev_env = env
            all_levels.append(env)

        # 第二遍：每根柱按该频段自身的峰值归一化（1% 全局峰值作为下限，
        # 避免把极弱底噪频段也放大到满高），这样高频段也能有完整起伏
        env_all = np.stack(all_levels, axis=0)
        band_peaks = env_all.max(axis=0)
        global_peak = max(1e-6, float(band_peaks.max()))
        denom = np.maximum(band_peaks, global_peak * 0.01)
        normalized = np.clip(env_all / denom[None, :], 0.0, 1.0)

        rng = np.random.default_rng(42)
        frames = []
        for f in range(total_frames):
            levels = normalized[f]

            bass_slice = levels[: max(1, num_bars // 5)]
            raw_bass = float(np.mean(bass_slice))
            bass_pulse_factor = 1.0 + raw_bass * cfg["bass_pulse"]

            frame_arr = self._draw_frame(
                mode=cfg["mode"],
                color_style=cfg["color_style"],
                frame_idx=f,
                width=width,
                height=height,
                num_bars=num_bars,
                base_radius_ratio=cfg["base_radius_ratio"],
                max_bar_ratio=cfg["max_bar_ratio"],
                line_width=cfg["line_width"],
                c_start=cfg["c_start"],
                c_end=cfg["c_end"],
                c_bg=cfg["c_bg"],
                transparent_bg=cfg["transparent_bg"],
                glow_radius=cfg["glow_radius"],
                glow_strength=cfg["glow_strength"],
                bass_pulse_factor=bass_pulse_factor,
                band_reactive_color=cfg["band_reactive_color"],
                enable_particles=cfg["enable_particles"],
                levels=levels,
                angles=angles,
                cos_a=cos_a,
                sin_a=sin_a,
                rng=rng,
            )
            frames.append(frame_arr)

        return np.stack(frames, axis=0)

    def render(
        self,
        audio,
        spectrum_type,
        mode,
        color_style,
        frequency_scale,
        channel_mode,
        width,
        height,
        fps,
        num_bars,
        base_radius_ratio,
        max_bar_ratio,
        line_width,
        color_start,
        color_end,
        bg_color,
        transparent_bg,
        glow_radius,
        glow_strength,
        bass_pulse,
        band_reactive_color,
        attack,
        decay,
        gain,
        enable_particles,
    ):
        waveform_tensor = audio["waveform"]
        sample_rate = int(audio["sample_rate"])
        fps_float = float(fps)
        fps_safe = max(1e-3, fps_float)

        stype_key = _resolve_choice(spectrum_type, SPECTRUM_TYPE_LABELS, "ring")
        mode_key = _resolve_choice(mode, MODE_LABELS, "ring_outward")
        active_mode = self._resolve_mode(stype_key, mode_key)
        style_key = _resolve_choice(color_style, COLOR_STYLE_LABELS, "neon_magenta_cyan")
        scale_key = _resolve_choice(frequency_scale, FREQUENCY_SCALE_LABELS, "log")
        channel_key = _resolve_choice(channel_mode, CHANNEL_MODE_LABELS, "mix")
        c_start, c_end, c_bg = self._resolve_palette(style_key, color_start, color_end, bg_color)

        waveform_np = waveform_tensor[0].detach().cpu().numpy()  # [C, T] 或 [T]
        if waveform_np.ndim == 1:
            channels = [np.asarray(waveform_np, dtype=np.float32)]
        else:
            channels = [
                np.asarray(waveform_np[i], dtype=np.float32) for i in range(waveform_np.shape[0])
            ]
        if not channels:
            channels = [np.zeros(0, dtype=np.float32)]
        channels = [np.ascontiguousarray(ch) for ch in channels]

        mono = (
            np.mean(np.stack(channels, axis=0), axis=0)
            if len(channels) > 1
            else channels[0]
        )

        cfg = dict(
            mode=active_mode,
            color_style=style_key,
            frequency_scale=scale_key,
            num_bars=num_bars,
            base_radius_ratio=base_radius_ratio,
            max_bar_ratio=max_bar_ratio,
            line_width=line_width,
            c_start=c_start,
            c_end=c_end,
            c_bg=c_bg,
            transparent_bg=transparent_bg,
            glow_radius=glow_radius,
            glow_strength=glow_strength,
            bass_pulse=bass_pulse,
            band_reactive_color=band_reactive_color,
            attack=attack,
            decay=decay,
            gain=gain,
            enable_particles=enable_particles,
        )

        if channel_key == "split" and len(channels) >= 2:
            w_left = max(1, width // 2)
            w_right = max(1, width - w_left)
            left_frames = self._render_channel(
                channels[0], sample_rate, w_left, height, fps_safe, cfg
            )
            right_frames = self._render_channel(
                channels[-1], sample_rate, w_right, height, fps_safe, cfg
            )
            n = min(left_frames.shape[0], right_frames.shape[0])
            frames = np.concatenate([left_frames[:n], right_frames[:n]], axis=2)
        else:
            if channel_key == "left":
                mono = channels[0]
            elif channel_key == "right":
                mono = channels[-1]
            frames = self._render_channel(
                mono, sample_rate, width, height, fps_safe, cfg
            )

        out_tensor = torch.from_numpy(np.ascontiguousarray(frames))
        out_audio = {
            "waveform": waveform_tensor,
            "sample_rate": sample_rate,
        }
        return (out_tensor, out_audio, fps_float)


NODE_CLASS_MAPPINGS = {
    "XB_AudioSpectrumPro": XB_AudioSpectrumPro,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "XB_AudioSpectrumPro": "XB-BOX - 🎵 音频频谱（多模式）",
}
