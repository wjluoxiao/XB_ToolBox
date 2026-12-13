"""XB-BOX - 🎵 ACE 歌词

官方歌词规范（docs/PROMPTING.md）：
  · 只放「要唱的词」+ [段落标签]，风格 / 乐器 / 语言一律写进 caption；
  · `[Chorus - Full Band, Stacked Harmonies]` 破折号后是编曲注记（训练语料就是这么标的）；
  · 没有实词的段落 = 器乐段；整首没有实词 → 官方把歌词转成 [Instrumental]；
  · 词写一次就唱一次，重复副歌必须把词再写一遍。

节点只输出一路 lyrics，直接接官方 Generate ABC / Generate Music 的 lyrics 输入。
段落标签面板在 web/xb_ace_lyrics.js 里，按钮带 `[官方]` / `[社区]` 徽标。

CATEGORY: XB/ACE
"""

try:
    from ...libs.ace_music_tags import SECTION_TAGS, section_tag_english
except ImportError:  # 以文件方式直接加载时的兜底
    from ace_music_tags import SECTION_TAGS, section_tag_english

TAG_LIST = [section_tag_english(tag) for tag in SECTION_TAGS]


class XB_AceLyrics:
    """ACE 歌词 — 段落标签 + 编曲注记"""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "lyrics_text": ("STRING", {
                    "default": "",
                    "multiline": True,
                    "tooltip": (
                        "歌词正文 + 段落标签（点上方「➕ 添加段落标签 / 注记」插入）。\n"
                        "面板三种模式：只插标签 / 标签+注记 / 只插注记；注记取自官方语料。\n"
                        "可用标签：" + " ".join(f"[{tag}]" for tag in TAG_LIST) + "\n"
                        "官方写法是「[Chorus - Full Band, Stacked Harmonies]」：破折号后写编曲注记，"
                        "这是控制谁唱 / 哪里进鼓 / 独奏放哪最直接的手段（官方 Checklist 要求主段落带注记）。\n"
                        "纯音乐：留空，或只写标签不写实词\n"
                        "⚠️ 不要写风格 / 乐器 / BPM（那是 caption 的事）"
                    ),
                }),
            }
        }

    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("lyrics",)
    FUNCTION = "build"
    CATEGORY = "XB/ACE"

    def build(self, lyrics_text):
        return (lyrics_text,)


NODE_CLASS_MAPPINGS = {"XB_AceLyrics": XB_AceLyrics}
NODE_DISPLAY_NAME_MAPPINGS = {"XB_AceLyrics": "XB-BOX - 🎵 ACE 歌词"}
