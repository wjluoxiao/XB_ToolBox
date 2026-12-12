"""XB-BOX - 🎵 ACE 风格描述（caption）

官方规范（docs/PROMPTING.md）：caption 是「听者能听到什么」的一段英文描述 —— 曲风、
人声、乐器、情绪、制作、速度提示。它**不负责**钉住 BPM / 调性 / 拍号（那是「ACE 计划」
节点输出的 plan 的事）。

每个内容选项都带 `[官方]` / `[社区]` 前缀：
    [官方] = 该英文措辞原样出现在官方文档或官方 200 条语料里（可复算）；
    [社区] = 我们组合/补充的措辞。
标签只代表"出处"，不代表模型一定照做。

输出只有一路 caption，直接接官方 Generate ABC / Generate Music 的 caption 输入。

CATEGORY: XB/ACE
"""

try:
    from ...libs.ace_music_tags import (
        CUSTOM, FAMILIES, FOLLOW, INSTRUMENT_HINTS, MOOD_HINTS,
        NO_SECONDARY, PRODUCTION_HINTS, RECIPES, STYLE_OPTIONS, UNSPECIFIED, VOCAL_HINTS,
        build_caption, FAMILY_OPTIONS, family_display, style_options,
    )
except ImportError:  # 以文件方式直接加载时的兜底
    from ace_music_tags import (
        CUSTOM, FAMILIES, FOLLOW, INSTRUMENT_HINTS, MOOD_HINTS,
        NO_SECONDARY, PRODUCTION_HINTS, RECIPES, STYLE_OPTIONS, UNSPECIFIED, VOCAL_HINTS,
        build_caption, FAMILY_OPTIONS, family_display, style_options,
    )

INSTRUMENT_OPTIONS = list(INSTRUMENT_HINTS.keys())
DEFAULT_FAMILY = family_display("Pop")
DEFAULT_VOCAL = next(key for key, term in VOCAL_HINTS.items() if term == "female vocal")

TAG_TIP = ("选项只保留官方文档 / 官方 200 条语料里出现过的英文措辞；"
           "方括号里是中文含义，括号后是真正写进 caption 的英文。\n"
           "⚠️ 出处可信 ≠ 模型一定照做。")


class XB_AceCaption:
    """ACE 风格描述 — 维度下拉 → 英文 caption 段落"""

    @classmethod
    def VALIDATE_INPUTS(cls, **kwargs):
        return True

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "配方": (list(RECIPES.keys()), {
                    "default": CUSTOM,
                    "tooltip": "一键配方：20 条来自官方语料高频风格，切换后自动回填下方维度（仍可手改）",
                }),
                "曲风": (FAMILY_OPTIONS, {
                    "default": DEFAULT_FAMILY,
                    "tooltip": "官方 200 条语料的 family（28 类）。决定默认乐器、制作质感与建议 BPM。\n" + TAG_TIP,
                }),
                "细分风格": (style_options(DEFAULT_FAMILY), {
                    "default": FOLLOW,
                    "tooltip": "官方语料的 style（88 个，随「曲风」联动）。「跟随曲风」= 用家族描述。\n" + TAG_TIP,
                }),
                "融合曲风": ([UNSPECIFIED] + STYLE_OPTIONS, {
                    "default": UNSPECIFIED,
                    "tooltip": "可选：叠加第二个风格（写成「with … influences」；这句连接词是我们的整理）",
                }),
                "人声编制": (list(VOCAL_HINTS.keys()), {
                    "default": DEFAULT_VOCAL,
                    "tooltip": "人声类型（已合并音色 / 唱法，只留语料里出现过的说法）。\n"
                               "选「无主唱」= 纯音乐：caption 写 instrumental，歌词请留空或只留段落标签。\n" + TAG_TIP,
                }),
                "主奏乐器": ([FOLLOW] + INSTRUMENT_OPTIONS, {
                    "default": FOLLOW,
                    "tooltip": "官方建议点名扛歌的乐器；「跟随曲风」取该曲风的默认编制。\n" + TAG_TIP,
                }),
                "辅助乐器": ([FOLLOW, NO_SECONDARY] + INSTRUMENT_OPTIONS, {
                    "default": FOLLOW,
                    "tooltip": "辅助乐器；选「无」+ 主奏乐器 = 独奏编制（solo …）。\n" + TAG_TIP,
                }),
                "情绪氛围": (list(MOOD_HINTS.keys()), {
                    "default": UNSPECIFIED,
                    "tooltip": "情绪定语（写成「… mood」）。\n" + TAG_TIP,
                }),
                "制作质感": (list(PRODUCTION_HINTS.keys()), {
                    "default": FOLLOW,
                    "tooltip": "混音质感（写成「with … production」）。\n" + TAG_TIP,
                }),
                "BPM数值": ("INT", {
                    "default": 0, "min": 0, "max": 300, "step": 1,
                    "tooltip": "0 = 不写速度。\n"
                               "填 1–300 会在 caption 里写「96 BPM」——这只是给模型的建议，不是硬约束。\n"
                               "要真正钉死速度 / 调性 / 拍号，请用「ACE 计划」节点输出 plan。",
                }),
                "自定义补充": ("STRING", {
                    "default": "", "multiline": True,
                    "tooltip": "长尾描述，直接追加在最后（如「现场鼓组、观众和声」）",
                }),
            }
        }

    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("caption",)
    FUNCTION = "build"
    CATEGORY = "XB/ACE"

    def build(self, 配方, 曲风, 细分风格, 融合曲风, 人声编制, 主奏乐器, 辅助乐器,
              情绪氛围, 制作质感, BPM数值, 自定义补充):
        params = {
            "配方": 配方, "曲风": 曲风, "细分风格": 细分风格, "融合曲风": 融合曲风,
            "人声编制": 人声编制, "主奏乐器": 主奏乐器, "辅助乐器": 辅助乐器,
            "情绪氛围": 情绪氛围, "制作质感": 制作质感,
            "BPM数值": BPM数值, "自定义补充": 自定义补充,
        }
        caption, _bpm, _instrumental, _note = build_caption(params)
        return (caption,)


NODE_CLASS_MAPPINGS = {"XB_AceCaption": XB_AceCaption}
NODE_DISPLAY_NAME_MAPPINGS = {"XB_AceCaption": "XB-BOX - 🎵 ACE 风格描述"}
