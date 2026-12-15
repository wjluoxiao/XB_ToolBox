"""XB-BOX - 🎵 ACE 计划（plan）

官方 plan 只认这些字段（acemusic/lm/stages.py::PLAN_FIELDS）：
    bpm / caption / duration / keyscale / language / timesignature

本节点只写其中可控的四项：bpm / keyscale / language / timesignature。
  · 不写 caption —— 计划里的 caption 会覆盖风格节点的 caption（坑）；
  · 不写 duration —— 官方节点一定会用自己控件上的时长强制覆盖。

用法：
  1. 官方两个节点（Generate ABC / Generate Music）的 `Plan mode` 都选 `use supplied plan`；
  2. 把本节点的 `plan` 输出接到它们出现的 `plan` 输入框上（两个节点各接一次）；
  3. 切换 Plan mode 选项会让插口消失、连线掉落，切回来要重连。

「自动」模式输出空字符串：核心会把空计划当成"模型自己写"，是安全的。

CATEGORY: XB/ACE
"""

try:
    from ...libs.ace_music_tags import KEY_MODES, KEY_TONICS, LANGUAGES, TIMESIGNATURES
    from ...libs.ace_music_plan import build_plan, check_plan_fields, normalize_keyscale, plan_summary
except ImportError:  # 以文件方式直接加载时的兜底
    from ace_music_tags import KEY_MODES, KEY_TONICS, LANGUAGES, TIMESIGNATURES
    from ace_music_plan import build_plan, check_plan_fields, normalize_keyscale, plan_summary

AUTO = "自动 / Auto"
MANUAL = "手动 / Manual"
KEY_OPTIONS = [AUTO] + list(KEY_TONICS)
METER_OPTIONS = [AUTO] + list(TIMESIGNATURES)


class XB_AcePlan:
    """ACE 计划 — 下拉写官方 YAML 计划"""

    @classmethod
    def VALIDATE_INPUTS(cls, **kwargs):
        return True

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "模式": ([AUTO, MANUAL], {
                    "default": AUTO,
                    "tooltip": "自动：输出空字符串，模型按 caption + 歌词自己决定（等价官方默认）\n"
                               "手动：把下面的值写成计划，接到官方节点的 plan 输入框",
                }),
                "BPM数值": ("INT", {
                    "default": 0, "min": 0, "max": 300, "step": 1,
                    "tooltip": "0 = 不写进计划（让模型决定）。官方允许 0.08–300",
                }),
                "调性": (KEY_OPTIONS, {
                    "default": AUTO,
                    "tooltip": "主音；与「调式」拼成官方写法（升号 F# / 降号 B♭）。自动 = 不写",
                }),
                "调式": (list(KEY_MODES), {
                    "default": "major",
                    "tooltip": "大调 / 小调",
                }),
                "拍号": (METER_OPTIONS, {
                    "default": AUTO,
                    "tooltip": "官方只写拍号分子（3/4/6），模型按 X/4 处理。自动 = 不写",
                }),
                "语言": (list(LANGUAGES.keys()), {
                    "default": "自动 / Auto",
                    "tooltip": "人声语言码。\n"
                               "⚠️「自动」= 不写进计划；而官方 DIT 对带实词的歌词会把缺失的 language 当成 en\n"
                               "（中文 / 日文 / 韩文等歌词，请在这里选对应语言，否则发音会按英文处理）",
                }),
            }
        }

    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("plan",)
    OUTPUT_NODE = True
    FUNCTION = "build"
    CATEGORY = "XB/ACE"

    def build(self, 模式, BPM数值, 调性, 调式, 拍号, 语言):
        if 模式 == AUTO:
            summary = plan_summary("")
            return {"ui": {"text": [summary]}, "result": ("",)}

        plan = build_plan(
            bpm=BPM数值,
            keyscale="" if 调性 == AUTO else normalize_keyscale(调性, 调式),
            language=LANGUAGES.get(语言, ""),
            timesignature="" if 拍号 == AUTO else 拍号,
        )
        notes, warnings = check_plan_fields(plan)
        lines = [plan_summary(plan)]
        if not plan.strip():
            warnings.append("手动模式下什么都没填：等于让模型自己写计划")
        lines += [f"⚠️ {item}" for item in warnings]
        lines += [f"ℹ️ {item}" for item in notes]
        return {"ui": {"text": ["\n".join(lines)]}, "result": (plan,)}


NODE_CLASS_MAPPINGS = {"XB_AcePlan": XB_AcePlan}
NODE_DISPLAY_NAME_MAPPINGS = {"XB_AcePlan": "XB-BOX - 🎵 ACE 计划"}
