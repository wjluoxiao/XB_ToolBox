"""CPU regression tests for XB_MaskAdd / XB_MaskMerge; no ComfyUI installation needed.

Run: python -m unittest discover -s tests -p 'test_mask_add.py' -v
Requires torch only (the node module deliberately avoids ComfyUI imports).
"""
import importlib.util
import json
from pathlib import Path
import unittest

import torch


def load_module():
    path = Path(__file__).resolve().parents[1] / 'nodes' / 'image' / 'nodes_mask_add.py'
    spec = importlib.util.spec_from_file_location('xb_mask_add', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MASK = load_module()


def paint(text):
    return json.dumps(text)


class TargetSizeTests(unittest.TestCase):
    def test_scales_to_megapixels_with_step_alignment(self):
        self.assertEqual(MASK.target_size(2048, 2048, 1.0, 16), (1024, 1024))
        self.assertEqual(MASK.target_size(1024, 768, 1.0, 16), (1184, 880))
        w, h = MASK.target_size(1000, 700, 2.0, 32)
        self.assertEqual(w % 32, 0)
        self.assertEqual(h % 32, 0)
        self.assertAlmostEqual(w / h, 1000 / 700, delta=0.05)

    def test_steps_below_the_floor_are_clamped_to_8(self):
        w, h = MASK.target_size(512, 512, 1.0, 1)
        self.assertEqual((w, h), (1024, 1024))
        self.assertEqual(MASK.STEPS_MIN, 8)
        self.assertEqual(MASK.STEPS_MAX, 64)
        self.assertEqual(MASK.STEPS_STEP, 8)

    def test_never_below_steps(self):
        w, h = MASK.target_size(9999, 1, 0.01, 64)
        self.assertGreaterEqual(w, 64)
        self.assertGreaterEqual(h, 64)
        self.assertEqual(w % 64, 0)
        self.assertEqual(h % 64, 0)


class PaintParseTests(unittest.TestCase):
    def test_bad_json_falls_back_to_empty(self):
        p = MASK.parse_paint("not json")
        self.assertEqual(p["strokes"], [])
        self.assertEqual(p["boxes"], [])
        self.assertEqual(p["mode"], "free")

    def test_strokes_and_box_are_normalised(self):
        raw = paint({
            "v": 1, "mode": "box", "brush": 0.05,
            "strokes": [{"r": 0.04, "pts": [[0.1, 0.2], [1.7, -3]]}],
            "box": [0.25, 0.25, 0.5, 0.5],
        })
        p = MASK.parse_paint(raw)
        self.assertEqual(p["mode"], "box")
        self.assertEqual(p["brush"], 0.05)
        self.assertEqual(p["strokes"][0]["pts"][1], (1.0, 0.0))
        self.assertEqual(p["boxes"][0], (0.25, 0.25, 0.5, 0.5))

    def test_box_is_clamped_inside_the_image(self):
        p = MASK.parse_paint(paint({"box": [0.8, 0.8, 0.5, 0.5]}))
        self.assertAlmostEqual(p["boxes"][0][0] + p["boxes"][0][2], 1.0, places=6)
        self.assertAlmostEqual(p["boxes"][0][1] + p["boxes"][0][3], 1.0, places=6)

    def test_multiple_boxes_are_kept_and_legacy_box_is_merged(self):
        raw = paint({
            "mode": "box",
            "boxes": [[0.1, 0.1, 0.2, 0.2], [0.5, 0.5, 0.3, 0.3]],
            "box": [0.7, 0.05, 0.1, 0.1],
        })
        p = MASK.parse_paint(raw)
        self.assertEqual(len(p["boxes"]), 3)
        self.assertEqual(p["boxes"][1], (0.5, 0.5, 0.3, 0.3))

    def test_degenerate_boxes_are_dropped(self):
        p = MASK.parse_paint(paint({"boxes": [[0.2, 0.2, 0, 0.3], [0.2, 0.2, 0.3, 0], [0.2, 0.2, 0.3, 0.3]]}))
        self.assertEqual(len(p["boxes"]), 1)


class BBoxTests(unittest.TestCase):
    def test_paint_bbox_from_box_and_stroke(self):
        p = MASK.parse_paint(paint({"boxes": [[0.25, 0.5, 0.5, 0.25]]}))
        self.assertEqual(MASK.paint_bbox_px(p, 400, 200), (100.0, 100.0, 300.0, 150.0))
        p = MASK.parse_paint(paint({"brush": 0.05, "strokes": [{"r": 0.05, "pts": [[0.5, 0.5]]}]}))
        x0, y0, x1, y1 = MASK.paint_bbox_px(p, 200, 100)
        self.assertAlmostEqual(x0, 90.0, places=3)
        self.assertAlmostEqual(x1, 110.0, places=3)
        self.assertAlmostEqual(y0, 40.0, places=3)

    def test_empty_paint_has_no_bbox(self):
        self.assertIsNone(MASK.paint_bbox_px(MASK.parse_paint(""), 400, 400))

    def test_mask_bbox_maps_back_to_image_pixels(self):
        import numpy as np
        m = np.zeros((64, 64), dtype=float)
        m[16:48, 16:48] = 1.0
        self.assertEqual(MASK.mask_bbox_px(m, 256, 256), (64.0, 64.0, 192.0, 192.0))
        self.assertIsNone(MASK.mask_bbox_px(np.zeros((8, 8)), 256, 256))


class RasterizeTests(unittest.TestCase):
    def test_empty_paint_gives_zero_mask(self):
        arr = MASK.rasterize_paint(MASK.parse_paint(""), 64, 48)
        self.assertEqual(arr.shape, (48, 64))
        self.assertEqual(float(arr.max()), 0.0)

    def test_box_covers_the_selected_square(self):
        p = MASK.parse_paint(paint({"mode": "box", "box": [0.25, 0.25, 0.5, 0.5]}))
        arr = MASK.rasterize_paint(p, 64, 64)
        self.assertGreater(arr[32, 32], 0.9)
        self.assertEqual(arr[2, 2], 0.0)

    def test_multiple_boxes_are_union(self):
        p = MASK.parse_paint(paint({"mode": "box",
                                    "boxes": [[0.0, 0.0, 0.25, 0.25], [0.75, 0.75, 0.25, 0.25]]}))
        arr = MASK.rasterize_paint(p, 64, 64)
        self.assertGreater(arr[8, 8], 0.9)
        self.assertGreater(arr[56, 56], 0.9)
        self.assertEqual(arr[32, 32], 0.0)

    def test_view_maps_a_crop_window(self):
        # 画布只显示原图的右半部分（0.5~1.0）：整宽的框应该铺满画布
        p = MASK.parse_paint(paint({"boxes": [[0.5, 0.0, 0.5, 1.0]]}))
        arr = MASK.rasterize_paint(p, 32, 32, view=(0.5, 0.0, 1.0, 1.0))
        self.assertGreater(arr[16, 16], 0.9)


class FinishMaskTests(unittest.TestCase):
    def test_fills_holes_and_keeps_the_mask_hard_edged(self):
        mask = torch.zeros((1, 64, 64))
        mask[:, 10:54, 10:54] = 1.0
        mask[:, 28:36, 28:36] = 0.0          # 中间挖个洞
        out = MASK.finish_mask(mask)
        self.assertAlmostEqual(float(out[0, 32, 32]), 1.0, places=3)   # 空洞被填上
        self.assertEqual(float(out[0, 2, 2]), 0.0)

    def test_never_blurs_or_expands_the_mask(self):
        mask = torch.zeros((1, 64, 64))
        mask[:, 16:48, 16:48] = 1.0
        out = MASK.finish_mask(mask)
        self.assertTrue(torch.equal(out, mask))          # 一点都没被改
        self.assertTrue(set(out.unique().tolist()) <= {0.0, 1.0})


class RenderTests(unittest.TestCase):
    def setUp(self):
        torch.manual_seed(0)
        self.orig = torch.rand(1, 256, 256, 3)

    def board(self, **kw):
        kwargs = dict(upscale_method="bicubic", megapixels=0.0625, resolution_steps=16,
                      fill_color="#ff0000", paint="",
                      crop_to_mask=False, removal_tint=False, image=self.orig)
        kwargs.update(kw)
        return MASK.XB_MaskAdd().render(**kwargs)["result"]

    def test_six_outputs_and_sizes(self):
        paint_json = json.dumps({"mode": "box", "boxes": [[0.375, 0.375, 0.25, 0.25]]})
        img, mask, seam, w, h, empty = self.board(paint=paint_json)
        self.assertEqual(w, 256)
        self.assertEqual(h, 256)
        self.assertEqual(tuple(img.shape), (1, 256, 256, 3))
        self.assertEqual(tuple(mask.shape), (1, 256, 256))
        self.assertFalse(empty)
        self.assertEqual(seam["v"], 2)
        self.assertEqual(seam["target"], (256, 256))

    def test_crop_to_mask_shrinks_the_sampling_window(self):
        paint_json = json.dumps({"mode": "box", "boxes": [[0.375, 0.375, 0.25, 0.25]]})
        img, mask, seam, w, h, _ = self.board(crop_to_mask=True, paint=paint_json,
                                              megapixels=0.0625)
        left, top, cw, ch = seam["crop"]
        self.assertEqual(cw % 16, 0)
        self.assertEqual(ch % 16, 0)
        # 遮罩 64px → 四向各扩 round(64*0.4)=26 → 116 → 向上对齐到 128
        self.assertEqual((cw, ch), (128, 128))
        self.assertEqual((left, top), (64, 64))
        self.assertEqual((w, h), MASK.target_size(128, 128, 0.0625, 16))
        self.assertEqual(tuple(img.shape), (1, h, w, 3))
        # 遮罩在采样图上依然居中且成块
        self.assertGreater(float(mask[0, h // 2, w // 2]), 0.9)
        self.assertEqual(float(mask[0, 4, 4]), 0.0)

    def test_crop_window_can_go_outside_the_image(self):
        # 遮罩贴左上角：扩展量会越界，靠边缘像素复制补齐，不裁掉上下文
        paint_json = json.dumps({"mode": "box", "boxes": [[0.0, 0.0, 0.25, 0.25]]})
        img, mask, seam, w, h, _ = self.board(crop_to_mask=True, paint=paint_json)
        left, top, cw, ch = seam["crop"]
        self.assertLessEqual(left, 0)
        self.assertLessEqual(top, 0)
        self.assertEqual(tuple(img.shape), (1, h, w, 3))
        self.assertEqual(mask.shape, (1, h, w))

    def test_crop_off_uses_the_whole_image(self):
        paint_json = json.dumps({"mode": "box", "boxes": [[0.375, 0.375, 0.25, 0.25]]})
        _, _, seam, _, _, _ = self.board(crop_to_mask=False, paint=paint_json)
        self.assertEqual(seam["crop"], (0, 0, 256, 256))

    def test_empty_mask_falls_back_to_whole_image(self):
        img, mask, seam, w, h, empty = self.board(crop_to_mask=True, paint="")
        self.assertTrue(empty)
        self.assertAlmostEqual(float(mask.min()), 1.0, places=4)
        self.assertEqual(seam["crop"], (0, 0, 256, 256))

    def test_sampled_mask_is_hard_edged_binary(self):
        paint_json = json.dumps({"mode": "box", "boxes": [[0.375, 0.375, 0.25, 0.25]]})
        _, mask, _, _, _, _ = self.board(crop_to_mask=True, paint=paint_json)
        self.assertTrue(set(mask.unique().tolist()) <= {0.0, 1.0})   # 没有任何半透明过渡
        # 框外紧邻处必须干脆是 0（不模糊、不外扩）
        _, _, seam, w, h, _ = self.board(crop_to_mask=True, paint=paint_json)
        box = (0.375 * 256, 0.375 * 256, 0.625 * 256, 0.625 * 256)
        left, top, cw, ch = seam["crop"]
        ex = int(round((box[0] - left) * w / float(cw)))
        cy = h // 2
        self.assertEqual(float(mask[0, cy, ex - 1]), 0.0)
        self.assertEqual(float(mask[0, cy, ex + 2]), 1.0)

    def test_removal_tint_colours_the_image_inside_the_mask(self):
        paint_json = json.dumps({"mode": "box", "boxes": [[0.375, 0.375, 0.25, 0.25]]})
        plain, mask, _, _, _, _ = self.board(crop_to_mask=True, paint=paint_json)
        tinted, _, _, _, _, _ = self.board(crop_to_mask=True, paint=paint_json,
                                           removal_tint=True, fill_color="#00ff00")
        h, w = mask.shape[1], mask.shape[2]
        cy, cx = h // 2, w // 2
        self.assertGreater(float(tinted[0, cy, cx, 1]), float(plain[0, cy, cx, 1]) + 0.2)  # 绿色抬高
        # 遮罩外不着色
        self.assertTrue(torch.equal(tinted[0, 2, 2], plain[0, 2, 2]))

    def test_input_mask_is_unioned_and_drives_the_crop(self):
        src_mask = torch.zeros((1, 256, 256))
        src_mask[:, :64, :64] = 1.0
        img, mask, seam, w, h, empty = self.board(crop_to_mask=True, mask=src_mask,
                                                  megapixels=0.0625)
        self.assertFalse(empty)
        left, top, cw, ch = seam["crop"]
        self.assertLessEqual(left, 0)     # 遮罩贴在左上角 → 裁剪会越界
        self.assertGreater(float(mask[0, h // 2, w // 2]), 0.9)

    def test_missing_image_is_tolerated(self):
        res = MASK.XB_MaskAdd().render(upscale_method="area", megapixels=1.0,
                                       resolution_steps=16,
                                       fill_color="#ff0000", paint="", image=None)
        img, mask, seam, w, h, empty = res["result"]
        self.assertEqual(img.shape[0], 1)
        self.assertIsNone(seam["original"])
        self.assertTrue(empty)


class MergeTests(unittest.TestCase):
    def setUp(self):
        # 用线性渐变当原图：重采样不会改变数值，方便验证「贴回原分辨率」的数值关系
        ramp = torch.linspace(0.2, 0.8, 256).view(1, 1, 256, 1).expand(1, 256, 256, 3).clone()
        self.orig = ramp
        self.paint = json.dumps({"mode": "box", "boxes": [[0.375, 0.375, 0.25, 0.25]]})
        self.img, self.mask, self.seam, _, _, _ = MASK.XB_MaskAdd().render(
            upscale_method="bicubic", megapixels=0.0625, resolution_steps=16,
            fill_color="#ff0000", paint=self.paint,
            crop_to_mask=True, removal_tint=False, image=self.orig)["result"]

    def merged(self, gen, **kw):
        kwargs = dict(color_match=0.0, feather=0)
        kwargs.update(kw)
        return MASK.XB_MaskMerge().merge(gen, self.seam, **kwargs)

    def test_output_is_the_original_resolution(self):
        gen = torch.full_like(self.img, 0.25)
        out, mask = self.merged(gen)
        self.assertEqual(tuple(out.shape), (1, 256, 256, 3))
        self.assertEqual(tuple(mask.shape), (1, 256, 256))

    def test_outside_the_mask_original_survives_bit_exactly(self):
        gen = torch.full_like(self.img, 0.25)
        out, mask = self.merged(gen)
        # 裁剪框外（左上角）逐位不变
        self.assertTrue(torch.equal(out[0, 0:40, 0:40], self.orig[0, 0:40, 0:40]))
        # 裁剪框内、遮罩外也逐位不变
        left, top, cw, ch = self.seam["crop"]
        y, x = max(0, top) + 4, max(0, left) + 4
        self.assertTrue(torch.equal(out[0, y, x], self.orig[0, y, x]))
        # 遮罩中心换成生成内容
        self.assertAlmostEqual(float(out[0, 128, 128, 0]), 0.25, places=2)
        self.assertAlmostEqual(float(mask[0, 128, 128]), 1.0, places=2)

    def test_mask_region_follows_the_upscaled_generated_content(self):
        # 生成图左黑右白 → 遮罩内应能看出分界（说明是按裁剪矩形贴回、不是整图乱贴）
        gen = torch.zeros_like(self.img)
        gen[:, :, self.img.shape[2] // 2:, :] = 1.0
        out, _ = self.merged(gen)
        self.assertLess(float(out[0, 128, 110, 0]), 0.35)
        self.assertGreater(float(out[0, 128, 150, 0]), 0.65)

    def test_color_match_pulls_the_cast_back(self):
        cast = (self.img + 0.05).clamp(0.0, 1.0)   # 生成图整体偏亮 0.05
        off, _ = self.merged(cast, color_match=0.0)
        on, _ = self.merged(cast, color_match=1.0)
        ref = float(self.orig[0, 128, 128, 0])
        self.assertAlmostEqual(float(off[0, 128, 128, 0]), ref + 0.05, places=2)
        self.assertAlmostEqual(float(on[0, 128, 128, 0]), ref, places=2)

    def test_generated_size_mismatch_is_resampled(self):
        bigger = torch.full((1, 512, 512, 3), 0.5)
        out, mask = self.merged(bigger)
        self.assertEqual(tuple(out.shape), (1, 256, 256, 3))

    def test_legacy_seam_without_original_is_tolerated(self):
        gen = torch.full_like(self.img, 0.2)
        out, mask = MASK.XB_MaskMerge().merge(gen, {"v": 1}, color_match=0.5)
        self.assertEqual(tuple(out.shape), tuple(gen.shape))
        self.assertEqual(float(mask.max()), 0.0)

    def test_hard_edge_when_feather_is_zero(self):
        gen = torch.full_like(self.img, 0.25)
        _, mask = self.merged(gen, feather=0)
        self.assertTrue(set(mask.unique().tolist()) <= {0.0, 1.0})

    def test_feather_softens_and_expands_only_the_composite_mask(self):
        gen = torch.full_like(self.img, 0.25)
        hard_out, hard_mask = self.merged(gen, feather=0)
        soft_out, soft_mask = self.merged(gen, feather=6)
        # 遮罩融合的「遮罩」输出变成柔边 alpha，并且比硬边稍微外扩
        self.assertGreater(int(((soft_mask > 0.02) & (soft_mask < 0.98)).sum()), 0)
        self.assertGreater(int((soft_mask > 0.5).sum()), int((hard_mask > 0.5).sum()))
        # 离遮罩很远的地方仍然逐位是原图（羽化只在边界外面一点点）
        self.assertTrue(torch.equal(soft_out[0, 10:60, 10:60], self.orig[0, 10:60, 10:60]))
        # 过渡带上是原图与生成图的混合值（既不等于原图也不等于生成图）
        left, top, cw, ch = self.seam["crop"]
        band = ((soft_mask > 0.05) & (soft_mask < 0.95))[0]
        ys, xs = torch.where(band)
        y, x = int(ys[0]), int(xs[0])
        val = float(soft_out[0, y, x, 0])
        self.assertNotAlmostEqual(val, float(self.orig[0, y, x, 0]), places=4)
        self.assertNotAlmostEqual(val, 0.25, places=4)
        # 硬边版本在这些过渡像素上是非 0 即 1 的切换
        self.assertTrue(set(hard_mask.unique().tolist()) <= {0.0, 1.0})


class ColorMatchTests(unittest.TestCase):
    def test_brightness_cast_is_removed(self):
        torch.manual_seed(2)
        ref = torch.rand(1, 96, 96, 3)
        gen = (ref + 0.05).clamp(0.0, 1.0)
        mask = torch.zeros((1, 96, 96))
        mask[:, 40:56, 40:56] = 1.0          # 遮罩内不参与估计
        out = MASK.color_match_adjust(gen, ref, mask, 1.0)
        before = float((gen - ref).abs().mean())
        after = float((out - ref).abs().mean())
        self.assertLess(after, before * 0.25)

    def test_large_change_gives_up(self):
        torch.manual_seed(3)
        ref = torch.rand(1, 96, 96, 3)
        gen = (ref * 0.5).clamp(0.0, 1.0)    # 差太远，不该被硬拉
        mask = torch.zeros((1, 96, 96))
        out = MASK.color_match_adjust(gen, ref, mask, 1.0)
        self.assertTrue(torch.equal(out, gen))

    def test_zero_strength_is_noop(self):
        ref = torch.rand(1, 32, 32, 3)
        gen = (ref + 0.05).clamp(0.0, 1.0)
        mask = torch.zeros((1, 32, 32))
        out = MASK.color_match_adjust(gen, ref, mask, 0.0)
        self.assertTrue(torch.equal(out, gen))

    def test_no_candidates_outside_the_mask(self):
        ref = torch.rand(1, 32, 32, 3)
        gen = (ref + 0.05).clamp(0.0, 1.0)
        mask = torch.ones((1, 32, 32))       # 全是遮罩内 → 没有参考像素
        out = MASK.color_match_adjust(gen, ref, mask, 1.0)
        self.assertTrue(torch.equal(out, gen))


class PreviewMaskTests(unittest.TestCase):
    """预览遮罩（ui 给前端叠加的）必须是原图坐标的整幅遮罩，不能是采样尺寸。"""

    def test_places_sample_mask_back_into_image_space(self):
        out_mask = torch.ones((1, 64, 64))            # 采样尺寸，整块都是遮罩
        full = MASK._preview_mask_full(out_mask, (100, 50, 200, 120), 400, 300)
        self.assertEqual(tuple(full.shape), (1, 300, 400))
        self.assertGreater(full[0, 60:160, 110:290].min().item(), 0.9)    # 裁剪框内是遮罩
        self.assertEqual(full[0, :40, :].max().item(), 0.0)               # 框外为 0
        self.assertEqual(full[0, :, :90].max().item(), 0.0)
        self.assertEqual(full[0, :, 310:].max().item(), 0.0)

    def test_clips_crop_rect_that_goes_out_of_bounds(self):
        out_mask = torch.ones((2, 32, 32))
        full = MASK._preview_mask_full(out_mask, (-40, -30, 120, 120), 100, 90)
        self.assertEqual(tuple(full.shape), (2, 90, 100))
        self.assertEqual(full[0, :, 90:].max().item(), 0.0)
        self.assertGreater(full[0, 10:60, 10:60].min().item(), 0.9)

    def test_full_rect_is_returned_unchanged(self):
        out_mask = torch.rand((1, 40, 30))
        full = MASK._preview_mask_full(out_mask, (0, 0, 30, 40), 30, 40)
        self.assertTrue(torch.equal(full, out_mask))


if __name__ == '__main__':
    unittest.main()
