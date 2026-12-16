"""CPU regression tests for XB_AudioSpectrumPro; no ComfyUI needed.

Run: python -m unittest discover -s tests -p 'test_audio_spectrum.py' -v
Requires numpy, torch and Pillow.
"""
import importlib.util
from pathlib import Path
import math
import unittest

import numpy as np
import torch


def load_node_module():
    path = Path(__file__).resolve().parents[1] / "nodes" / "audio" / "nodes_audio_spectrum.py"
    spec = importlib.util.spec_from_file_location("nodes_audio_spectrum", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class AudioSpectrumTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_node_module()
        cls.node = cls.mod.XB_AudioSpectrumPro()
        sample_rate = 8000
        t = torch.arange(sample_rate // 4, dtype=torch.float32) / sample_rate
        wave = 0.4 * torch.sin(2 * math.pi * 220 * t) + 0.2 * torch.sin(2 * math.pi * 880 * t)
        cls.sample_rate = sample_rate
        cls.audio = {"waveform": wave.view(1, 1, -1), "sample_rate": sample_rate}
        cls.params = dict(
            audio=cls.audio,
            spectrum_type=cls.mod.SPECTRUM_TYPE_LABELS["ring"],
            mode=cls.mod.MODE_LABELS["ring_outward"],
            color_style=cls.mod.COLOR_STYLE_LABELS["neon_magenta_cyan"],
            frequency_scale=cls.mod.FREQUENCY_SCALE_LABELS["log"],
            channel_mode=cls.mod.CHANNEL_MODE_LABELS["mix"],
            width=64,
            height=64,
            fps=4.0,
            num_bars=24,
            base_radius_ratio=0.32,
            max_bar_ratio=0.10,
            line_width=2,
            color_start="#F48FB1",
            color_end="#4DD0E1",
            bg_color="#0B1020",
            transparent_bg=False,
            glow_radius=2.0,
            glow_strength=0.8,
            bass_pulse=0.12,
            band_reactive_color=True,
            attack=0.85,
            decay=0.78,
            gain=1.6,
            enable_particles=False,
        )

    def render(self, **overrides):
        return self.node.render(**{**self.params, **overrides})

    def test_every_mode_renders(self):
        self.assertEqual(len(self.mod.ALL_MODES), 4)
        for spectrum_type, modes in self.mod.TYPE_MODES.items():
            for mode in modes:
                with self.subTest(spectrum_type=spectrum_type, mode=mode):
                    image, audio, fps = self.render(
                        spectrum_type=self.mod.SPECTRUM_TYPE_LABELS[spectrum_type],
                        mode=self.mod.MODE_LABELS[mode],
                    )
                    self.assertEqual(image.shape, (1, 64, 64, 3))
                    self.assertEqual(image.dtype, torch.float32)
                    self.assertGreaterEqual(float(image.min()), 0.0)
                    self.assertLessEqual(float(image.max()), 1.0)
                    self.assertIs(audio["waveform"], self.audio["waveform"])
                    self.assertEqual(audio["sample_rate"], self.sample_rate)
                    self.assertAlmostEqual(fps, 4.0)

    def test_internal_keys_and_display_labels_are_both_accepted(self):
        by_key, _, _ = self.render(spectrum_type="bars", mode="horizontal_bars")
        by_label, _, _ = self.render(
            spectrum_type=self.mod.SPECTRUM_TYPE_LABELS["bars"],
            mode=self.mod.MODE_LABELS["horizontal_bars"],
        )
        self.assertEqual(tuple(by_key.shape), tuple(by_label.shape))
        self.assertLess(float((by_key - by_label).abs().max()), 1e-6)

    def test_transparent_background_outputs_rgba(self):
        image, _, _ = self.render(transparent_bg=True)
        self.assertEqual(image.shape, (1, 64, 64, 4))

    def test_glow_strength_above_one_is_not_clamped(self):
        weak, _, _ = self.render(glow_strength=1.0)
        mid, _, _ = self.render(glow_strength=1.5)
        strong, _, _ = self.render(glow_strength=2.0)
        self.assertGreater(float((strong - weak).abs().max()), 1e-4)
        self.assertGreater(float((strong - mid).abs().max()), 1e-4)

    def test_frequency_scale_changes_band_layout(self):
        log_img, _, _ = self.render(frequency_scale=self.mod.FREQUENCY_SCALE_LABELS["log"])
        lin_img, _, _ = self.render(frequency_scale=self.mod.FREQUENCY_SCALE_LABELS["linear"])
        self.assertEqual(tuple(log_img.shape), tuple(lin_img.shape))
        self.assertGreater(float((log_img - lin_img).abs().max()), 1e-4)

    def _capture_levels(self, audio, **overrides):
        captured = []
        original = self.node._draw_frame

        def capture(**kwargs):
            captured.append(kwargs["levels"].copy())
            return original(**kwargs)

        self.node._draw_frame = capture
        try:
            self.render(
                audio=audio,
                spectrum_type=self.mod.SPECTRUM_TYPE_LABELS["bars"],
                mode=self.mod.MODE_LABELS["horizontal_bars"],
                **overrides,
            )
        finally:
            self.node._draw_frame = original
        return captured

    def test_attack_and_decay_shape_envelope(self):
        sr = self.sample_rate
        t = torch.arange(sr, dtype=torch.float32) / sr
        burst = torch.where(t < 0.3, 1.0, 0.0)
        audio = {
            "waveform": (burst * torch.sin(2 * math.pi * 220 * t)).view(1, 1, -1),
            "sample_rate": sr,
        }
        fast_attack = self._capture_levels(audio, fps=10.0, attack=1.0, decay=0.6)
        slow_attack = self._capture_levels(audio, fps=10.0, attack=0.15, decay=0.6)
        peaks_fast = [float(level.max()) for level in fast_attack]
        peaks_slow = [float(level.max()) for level in slow_attack]
        self.assertGreater(peaks_fast[1], peaks_slow[1])

        # 爆发结束后应逐帧衰减（允许中间帧不再增长）
        tail = peaks_fast[4:]
        self.assertTrue(all(tail[i] >= tail[i + 1] - 1e-6 for i in range(len(tail) - 1)))
        self.assertGreater(tail[0], tail[-1] + 1e-4)

    def _multi_tone_levels(self, scale_key, num_bars=64, fps=15.0, width=128):
        sr = self.sample_rate
        t = np.arange(sr * 2, dtype=np.float32) / sr
        tones = [60, 100, 150, 250, 450, 900, 1800, 3200]
        wave = np.zeros_like(t)
        for i, freq in enumerate(tones):
            am = 0.5 + 0.5 * np.sin(2 * math.pi * (1.5 + i * 0.5) * t + i)
            wave += 0.25 * am * np.sin(2 * math.pi * freq * t)
        wave /= max(1e-6, float(np.abs(wave).max()))
        audio = {
            "waveform": torch.from_numpy(wave.astype(np.float32)).view(1, 1, -1),
            "sample_rate": sr,
        }
        return np.stack(
            self._capture_levels(
                audio,
                frequency_scale=self.mod.FREQUENCY_SCALE_LABELS[scale_key],
                num_bars=num_bars,
                fps=fps,
                width=width,
                height=width,
            )
        )

    def test_linear_scale_keeps_high_frequency_bars_alive(self):
        levels = self._multi_tone_levels("linear")
        tail = levels[:, -16:]
        self.assertGreater(float(tail.mean()), 0.03)
        self.assertGreater(float(tail.std(axis=0).mean()), 0.005)

    def test_log_scale_low_bars_are_not_a_single_block(self):
        levels = self._multi_tone_levels("log")
        deltas = np.diff(levels, axis=0)
        corr = np.corrcoef(deltas[:, :-1].T, deltas[:, 1:].T)
        low_corr = float(np.mean([corr[i, i + 1] for i in range(15)]))
        self.assertLess(low_corr, 0.9)
        self.assertGreater(float(levels[:, :16].std(axis=0).mean()), 0.05)

    def test_audio_length_maps_to_frame_count(self):
        sr = self.sample_rate
        for duration, fps, expected in ((1.0, 4.0, 4), (1.5, 4.0, 6), (0.3, 10.0, 3)):
            t = torch.arange(int(sr * duration), dtype=torch.float32) / sr
            audio = {
                "waveform": torch.sin(2 * math.pi * 220 * t).view(1, 1, -1),
                "sample_rate": sr,
            }
            frames, _, _ = self.render(audio=audio, fps=fps)
            self.assertEqual(frames.shape[0], expected)

    def test_bar_height_is_normalized_by_band_peak(self):
        sr = self.sample_rate
        t = torch.arange(sr, dtype=torch.float32) / sr
        first_half = torch.arange(t.shape[0]) < t.shape[0] // 2
        amp = torch.where(first_half, 0.15, 1.0)
        audio = {
            "waveform": (amp * torch.sin(2 * math.pi * 220 * t)).view(1, 1, -1),
            "sample_rate": sr,
        }
        captured = []
        original = self.node._draw_frame

        def capture(**kwargs):
            captured.append(kwargs["levels"].copy())
            return original(**kwargs)

        self.node._draw_frame = capture
        try:
            self.render(
                audio=audio,
                spectrum_type=self.mod.SPECTRUM_TYPE_LABELS["bars"],
                mode=self.mod.MODE_LABELS["horizontal_bars"],
                fps=4.0,
            )
        finally:
            self.node._draw_frame = original

        peaks = [float(level.max()) for level in captured]
        self.assertAlmostEqual(max(peaks), 1.0, places=5)
        self.assertLess(min(peaks), 0.8)

    def test_ring_reserves_canvas_space(self):
        image, _, _ = self.render(
            spectrum_type=self.mod.SPECTRUM_TYPE_LABELS["ring"],
            mode=self.mod.MODE_LABELS["ring_outward"],
            base_radius_ratio=0.45,
            max_bar_ratio=0.30,
            bass_pulse=0.60,
            glow_radius=0.0,
            enable_particles=False,
            color_style=self.mod.COLOR_STYLE_LABELS["custom"],
            bg_color="#0B1020",
        )
        border = torch.cat(
            [
                image[:, 0, :, :].reshape(-1, 3),
                image[:, -1, :, :].reshape(-1, 3),
                image[:, :, 0, :].reshape(-1, 3),
                image[:, :, -1, :].reshape(-1, 3),
            ]
        )
        bg = torch.tensor([0x0B, 0x10, 0x20], dtype=torch.float32) / 255.0
        self.assertLess(float((border - bg).abs().max()), 1e-3)

    def test_stereo_channel_modes(self):
        sr = self.sample_rate
        t = torch.arange(sr // 2, dtype=torch.float32) / sr
        left = torch.sin(2 * math.pi * 220 * t)
        right = torch.sin(2 * math.pi * 1320 * t)
        stereo = {"waveform": torch.stack([left, right], dim=0).unsqueeze(0), "sample_rate": sr}

        mixed, _, _ = self.render(audio=stereo, channel_mode=self.mod.CHANNEL_MODE_LABELS["mix"])
        left_img, _, _ = self.render(audio=stereo, channel_mode=self.mod.CHANNEL_MODE_LABELS["left"])
        right_img, _, _ = self.render(audio=stereo, channel_mode=self.mod.CHANNEL_MODE_LABELS["right"])
        split, _, _ = self.render(audio=stereo, channel_mode=self.mod.CHANNEL_MODE_LABELS["split"])
        left_half, _, _ = self.render(
            audio=stereo,
            channel_mode=self.mod.CHANNEL_MODE_LABELS["left"],
            width=32,
        )
        right_half, _, _ = self.render(
            audio=stereo,
            channel_mode=self.mod.CHANNEL_MODE_LABELS["right"],
            width=32,
        )

        for img in (mixed, left_img, right_img, split):
            self.assertEqual(tuple(img.shape), (2, 64, 64, 3))
        self.assertGreater(float((left_img - right_img).abs().max()), 1e-4)
        self.assertGreater(float((split - mixed).abs().max()), 1e-4)
        # 左右分屏：左半幅对应左声道、右半幅对应右声道
        self.assertLess(float((split[:, :, :32] - left_half).abs().max()), 1e-6)
        self.assertLess(float((split[:, :, 32:] - right_half).abs().max()), 1e-6)

    def test_empty_audio_produces_a_frame(self):
        empty = {"waveform": torch.zeros(1, 1, 0), "sample_rate": self.sample_rate}
        image, _, _ = self.render(
            audio=empty,
            spectrum_type=self.mod.SPECTRUM_TYPE_LABELS["bars"],
            mode=self.mod.MODE_LABELS["horizontal_bars"],
        )
        self.assertEqual(image.shape, (1, 64, 64, 3))

    def test_particles_layout_differs_for_ring_and_bars(self):
        ring_off, _, _ = self.render(enable_particles=False, glow_radius=0.0)
        ring_on, _, _ = self.render(
            spectrum_type=self.mod.SPECTRUM_TYPE_LABELS["ring"],
            mode=self.mod.MODE_LABELS["ring_outward"],
            enable_particles=True,
            glow_radius=0.0,
        )
        bars_off, _, _ = self.render(
            spectrum_type=self.mod.SPECTRUM_TYPE_LABELS["bars"],
            mode=self.mod.MODE_LABELS["horizontal_bars"],
            enable_particles=False,
            glow_radius=0.0,
        )
        bars_on, _, _ = self.render(
            spectrum_type=self.mod.SPECTRUM_TYPE_LABELS["bars"],
            mode=self.mod.MODE_LABELS["horizontal_bars"],
            enable_particles=True,
            glow_radius=0.0,
        )
        ring_diff = (ring_on - ring_off).abs().max(dim=-1)[0][0] > 1e-4
        bars_diff = (bars_on - bars_off).abs().max(dim=-1)[0][0] > 1e-4
        self.assertGreater(int(ring_diff.sum()), 0)
        self.assertGreater(int(bars_diff.sum()), 0)

        # 圆环粒子集中在中心圆盘内；柱状粒子分布在柱体区域、位于基线之上
        ys, xs = torch.where(ring_diff)
        dist = (
            (xs.float() - 32.0) ** 2 + (ys.float() - 32.0) ** 2
        ).sqrt()
        self.assertLess(float(dist.max()), 32.0 * 0.72)
        ys_b, xs_b = torch.where(bars_diff)
        self.assertGreater(float(xs_b.float().std()), 1.0)
        self.assertLess(float(ys_b.float().max()), 64.0 * 0.85)
        self.assertGreater(float(ys_b.float().min()), 0.0)

    def test_every_visible_parameter_has_effect(self):
        sr = self.sample_rate
        t = torch.arange(sr, dtype=torch.float32) / sr
        env = 0.6 + 0.4 * torch.sin(2 * math.pi * 3.0 * t)
        full = env * (
            0.8 * torch.sin(2 * math.pi * 50 * t)
            + 0.35 * torch.sin(2 * math.pi * 330 * t)
            + 0.25 * torch.sin(2 * math.pi * 880 * t)
            + 0.15 * torch.sin(2 * math.pi * 2600 * t)
        )
        audio = {"waveform": full.view(1, 1, -1), "sample_rate": sr}
        common = dict(audio=audio, width=128, height=128, fps=8.0)
        variants = {
            "gain": (dict(gain=0.2), dict(gain=10.0)),
            "attack": (dict(attack=0.05), dict(attack=1.0)),
            "decay": (dict(decay=0.0), dict(decay=0.95)),
            "num_bars": (dict(num_bars=12), dict(num_bars=96)),
            "bass_pulse": (dict(bass_pulse=0.0), dict(bass_pulse=0.6)),
            "band_reactive_color": (dict(band_reactive_color=False), dict(band_reactive_color=True)),
            "frequency_scale": (
                dict(frequency_scale=self.mod.FREQUENCY_SCALE_LABELS["log"]),
                dict(frequency_scale=self.mod.FREQUENCY_SCALE_LABELS["linear"]),
            ),
            "color_style": (
                dict(color_style=self.mod.COLOR_STYLE_LABELS["neon_magenta_cyan"]),
                dict(color_style=self.mod.COLOR_STYLE_LABELS["rainbow_neon"]),
            ),
            "glow_radius": (dict(glow_radius=0.0), dict(glow_radius=20.0)),
            "enable_particles": (dict(enable_particles=False), dict(enable_particles=True)),
        }
        ring_only = {
            "base_radius_ratio": (dict(base_radius_ratio=0.08), dict(base_radius_ratio=0.45)),
            "max_bar_ratio": (dict(max_bar_ratio=0.02), dict(max_bar_ratio=0.30)),
        }
        line_width_variant = ("line_width", dict(line_width=1), dict(line_width=32))
        no_line_width = {
            self.mod.MODE_LABELS["horizontal_bars"],
            self.mod.MODE_LABELS["mirrored_bars"],
        }

        for spectrum_type, modes in self.mod.TYPE_MODES.items():
            for mode in modes:
                mode_label = self.mod.MODE_LABELS[mode]
                base = dict(
                    **common,
                    spectrum_type=self.mod.SPECTRUM_TYPE_LABELS[spectrum_type],
                    mode=mode_label,
                )

                cases = dict(variants)
                if spectrum_type == "ring":
                    cases.update(ring_only)
                if mode_label not in no_line_width:
                    cases[line_width_variant[0]] = (line_width_variant[1], line_width_variant[2])

                for name, (left, right) in cases.items():
                    with self.subTest(mode=mode, param=name):
                        img_l, _, _ = self.render(**base, **left)
                        img_r, _, _ = self.render(**base, **right)
                        diff = float((img_l - img_r).abs().max())
                        self.assertGreater(diff, 1e-4)


if __name__ == "__main__":
    unittest.main()
