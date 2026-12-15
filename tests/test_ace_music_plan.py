"""CPU regression tests for the ACE Music Flash helper layer; no ComfyUI or GPU needed.

Run: python -m unittest discover -s tests -p 'test_ace_music_plan.py' -v
"""

import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "libs"))

import ace_music_plan as plan  # noqa: E402
import ace_music_tags as tags  # noqa: E402


class PlanBuildTests(unittest.TestCase):
    def test_field_order_matches_official_and_skips_caption_duration(self):
        text = plan.build_plan(bpm=96, keyscale="B♭ major", language="zh", timesignature="4")
        self.assertEqual([line.split(":", 1)[0] for line in text.splitlines()],
                         ["bpm", "keyscale", "language", "timesignature"])

    def test_empty_values_are_omitted(self):
        self.assertEqual(plan.build_plan(bpm=0, keyscale="", language="", timesignature=""), "")

    def test_keyscale_normalization(self):
        self.assertEqual(plan.normalize_keyscale("B♭", "minor"), "B♭ minor")
        self.assertEqual(plan.normalize_keyscale("F#", "major"), "F# major")

    def test_summary_reports_auto_mode(self):
        self.assertIn("自动", plan.plan_summary(""))

    def test_summary_lists_fields(self):
        summary = plan.plan_summary("bpm: 96\nkeyscale: C major\ntimesignature: 4\nlanguage: en")
        for piece in ("96", "C major", "4/4", "en"):
            self.assertIn(piece, summary)

    def test_abc_metas_match_plan_spelling(self):
        metas = plan.abc_metas("X:1\nT:Test\nM:3/4\nL:1/8\nQ:1/4=96\nK:Bb\n")
        self.assertEqual(metas["keyscale"], "B♭ major")
        self.assertEqual(metas["timesignature"], "3")
        self.assertEqual(metas["bpm"], 96)

    def test_plan_fields_reject_bad_keyscale(self):
        _notes, warnings = plan.check_plan_fields("keyscale: Bb major")
        self.assertTrue(any("调性写法" in item for item in warnings))

    def test_plan_fields_flag_caption_and_duration(self):
        notes, warnings = plan.check_plan_fields("bpm: 90\ncaption: x\nduration: 30")
        self.assertTrue(any("覆盖" in item for item in warnings))
        self.assertTrue(any("强制覆盖" in item for item in notes))

    def test_plan_without_language_warns_about_en_fallback(self):
        _notes, warnings = plan.check_plan_fields("bpm: 90\nkeyscale: C major")
        self.assertTrue(any("language" in item and "en" in item for item in warnings))

    def test_plan_with_language_does_not_warn(self):
        _notes, warnings = plan.check_plan_fields("bpm: 90\nkeyscale: C major\nlanguage: zh")
        self.assertFalse(any("language" in item for item in warnings))


class LyricsCheckTests(unittest.TestCase):
    def test_empty_lyrics_is_informational(self):
        notes, warnings = plan.check_lyrics_self("")
        self.assertFalse(warnings)
        self.assertTrue(any("纯音乐" in item for item in notes))

    def test_missing_tags_is_a_warning(self):
        _notes, warnings = plan.check_lyrics_self("just a line\nanother line")
        self.assertTrue(any("段落标签" in item for item in warnings))

    def test_single_chorus_after_two_verses_warns(self):
        lyrics = "[Verse 1]\none\n\n[Chorus]\ntwo\n\n[Verse 2]\nthree"
        _notes, warnings = plan.check_lyrics_self(lyrics)
        self.assertTrue(any("副歌只出现一次" in item for item in warnings))

    def test_missing_arrangement_notes_warns(self):
        lyrics = "[Verse 1]\none\n\n[Chorus]\ntwo\n\n[Verse 2 - Male Vocal, Full Band]\nthree"
        _notes, warnings = plan.check_lyrics_self(lyrics)
        self.assertTrue(any("主段落缺编曲注记" in item for item in warnings))

    def test_arrangement_notes_present_does_not_warn(self):
        lyrics = ("[Verse 1 - Male Vocal, Piano Only]\none\n\n"
                  "[Chorus - Full Band, Stacked Harmonies]\ntwo\n\n"
                  "[Verse 2 - Male Vocal, Full Band]\nthree\n\n"
                  "[Chorus - Full Band, Stacked Harmonies]\ntwo")
        _notes, warnings = plan.check_lyrics_self(lyrics)
        self.assertFalse(any("主段落缺编曲注记" in item for item in warnings))

    def test_plain_tags_only_is_informational_not_a_warning(self):
        # 官方工作流自带的范例就是纯标签
        lyrics = ("[Intro]\n(music box)\n\n[Verse 1]\none\n\n[Chorus]\ntwo\n\n"
                  "[Verse 2]\nthree\n\n[Chorus]\ntwo")
        notes, warnings = plan.check_lyrics_self(lyrics)
        self.assertFalse(any("注记" in item for item in warnings))
        self.assertTrue(any("纯标签" in item for item in notes))

    def test_budget_warns_past_4096(self):
        _notes, warnings = plan.check_budget("a" * 3000, "b" * 1200)
        self.assertTrue(any("4096" in item for item in warnings))

    def test_instrumental_conflict_is_flagged(self):
        _notes, warnings = plan.check_cross("instrumental lo-fi", "[Verse 1]\nsing a song")
        self.assertTrue(any("instrumental" in item for item in warnings))


class PreflightReportTests(unittest.TestCase):
    def test_report_has_two_sections_and_status(self):
        report, ok = plan.preflight_report("warm folk", "just a line\nanother line")
        self.assertIn("歌词 ⚠️ 有待改进：", report)
        self.assertIn("设定", report)
        self.assertFalse(ok)

    def test_instrumental_input_reports_pass(self):
        report, ok = plan.preflight_report("ambient instrumental, soft pads", "")
        self.assertIn("✅ 通过验证", report)
        self.assertTrue(ok)

    def test_clean_input_reports_pass(self):
        lyrics = ("[Verse 1 - Female Vocal, Acoustic Guitar]\nwalking down the road\n\n"
                  "[Chorus - Full Band, Stacked Harmonies]\nhold on tight\n\n"
                  "[Verse 2 - Female Vocal, Full Band]\nwalking down the road\n\n"
                  "[Chorus - Full Band, Stacked Harmonies]\nhold on tight")
        report, ok = plan.preflight_report("warm folk with fingerpicked guitar", lyrics)
        self.assertIn("✅ 通过验证", report)
        self.assertTrue(ok)


class CaptionTests(unittest.TestCase):
    def _params(self, **overrides):
        params = {
            "配方": tags.CUSTOM, "曲风": "Pop", "细分风格": tags.FOLLOW,
            "融合曲风": tags.UNSPECIFIED, "人声编制": tags.NO_VOCALS,
            "主奏乐器": tags.FOLLOW, "辅助乐器": tags.FOLLOW,
            "情绪氛围": tags.UNSPECIFIED, "制作质感": tags.FOLLOW,
            "节奏能量": tags.UNSPECIFIED, "BPM数值": 0, "自定义补充": "",
        }
        params.update(overrides)
        return params

    def test_instrumental_marks_caption_without_vocals(self):
        caption, _bpm, instrumental, _note = tags.build_caption(self._params())
        self.assertTrue(instrumental)
        self.assertIn("instrumental", caption.lower())
        self.assertNotIn("vocal", caption.lower())

    def test_solo_instrument_when_no_secondary(self):
        caption, _bpm, _inst, _note = tags.build_caption(
            self._params(人声编制="女声 / Female", 主奏乐器="原声吉他 / Acoustic Guitar",
                         辅助乐器=tags.NO_SECONDARY))
        self.assertIn("solo acoustic guitar", caption)

    def test_recipes_are_20_and_reference_real_options(self):
        self.assertEqual(len(tags.RECIPES) - 1, 20)
        option_sets = {
            "人声编制": set(tags.VOCAL_HINTS),
            "主奏乐器": set(tags.INSTRUMENT_HINTS),
            "辅助乐器": set(tags.INSTRUMENT_HINTS),
            "情绪氛围": set(tags.MOOD_HINTS),
            "制作质感": set(tags.PRODUCTION_HINTS),
        }
        families = set(tags.FAMILY_OPTIONS)
        for name, values in tags.RECIPES.items():
            if not values:
                continue
            self.assertIn(values["曲风"], families, name)
            self.assertIn(values["细分风格"], tags.style_options(values["曲风"]), name)
            for widget, options in option_sets.items():
                self.assertIn(values[widget], options, f"{name}/{widget}")

    def test_recipe_applies_overrides(self):
        caption, bpm, _inst, _note = tags.build_caption(self._params(配方="流行摇滚 / Pop Rock"))
        self.assertEqual(bpm, 124)
        self.assertIn("Pop Rock", caption)

    def test_note_payload_has_chinese_labels(self):
        payload = tags.section_notes_payload()
        flat = [item for items in payload.values() for item in items]
        self.assertEqual(len(flat), 52)
        self.assertTrue(all(item["cn"] for item in flat))
        first = payload["人声 / Vocal"][0]
        self.assertEqual(first["label"], "[男声]Male Vocal")
        self.assertEqual(tags.note_display("Full Band", "全编制"), "[全编制]Full Band")

    def test_display_labels_keep_official_value(self):
        self.assertEqual(tags.family_display("Pop"), "[流行] Pop")
        self.assertEqual(tags.style_display("Alternative Rock"), "[另类摇滚] Alternative Rock")
        self.assertEqual(tags.strip_tag(tags.family_display("Pop")), "Pop")
        caption, _bpm, _inst, _note = tags.build_caption(self._params(曲风="[地域音乐] Regional Music",
                                                                       细分风格="[亚洲音乐] Asian Music"))
        self.assertIn("Asian Music", caption)
        self.assertNotIn("[", caption)

    def test_options_are_official_only_and_show_chinese_meaning(self):
        for table in (tags.VOCAL_HINTS, tags.INSTRUMENT_HINTS, tags.MOOD_HINTS, tags.PRODUCTION_HINTS):
            for key, term in table.items():
                if not term:
                    continue  # 跟随曲风等占位项
                self.assertTrue(key.startswith("["), key)
                self.assertTrue(tags.is_official(term), term)
        self.assertIn("跟随曲风 / Follow Genre", tags.PRODUCTION_HINTS)
        self.assertEqual(tags.strip_tag("[女声] female vocal"), "female vocal")
        self.assertEqual(tags._term(tags.VOCAL_HINTS, "[女声] female vocal"), "female vocal")
        # 旧工作流里的「女声 / Female」写法仍能匹配
        self.assertEqual(tags._term(tags.VOCAL_HINTS, "女声 / Female"), "female vocal")


if __name__ == "__main__":
    unittest.main()
