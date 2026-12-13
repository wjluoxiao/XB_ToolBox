"""ACE Music Flash 提示词词库与 20 条配方（XB/ACE 节点的单一数据源）

官方规范（docs/PROMPTING.md）：
    caption = 曲风 + 人声 + 乐器 + 情绪 + 制作 + 速度提示，一段英文描述；
    节奏 / 调性 / 拍号属于 plan（「ACE 计划」节点只输出 plan，接到官方节点的
    `use supplied plan` 文本框上）。

标签规则（与 tooltip 一致）：
    `[官方]` = 该英文措辞原样出现在官方文档或官方 200 条 examples.json 里（见
    ace_music_sources.py，由 tools/_gen_ace_sources.py 生成，可复算）；
    `[社区]` = 我们组合/补充的措辞。
    标签只代表"出处"，不代表模型一定照做。

与 YuE2 的差别：YuE2 是扁平标签串；ACE 是自然语言描述，纯音乐写 instrumental 即可，
不需要四连否定词。
"""

try:
    from .ace_music_sources import SOURCE
except ImportError:  # 以文件方式直接加载时的兜底
    from ace_music_sources import SOURCE

# ─────────────────────────────────────────────────────────────
#  通用占位词（这些不是内容选项，不加标签）
# ─────────────────────────────────────────────────────────────
FOLLOW = "跟随曲风 / Follow Genre"
UNSPECIFIED = "不指定 / Unspecified"
NO_SECONDARY = "无 / None"
CUSTOM = "自定义 / Custom"
INSTRUMENTAL = "纯音乐 / Instrumental"
NO_VOCALS = "无主唱 / No Vocals"

OFFICIAL = "官方"
COMMUNITY = "社区"

LANGUAGES = {
    "自动 / Auto": "",
    "中文 / zh": "zh",
    "英文 / en": "en",
    "日文 / ja": "ja",
    "韩文 / ko": "ko",
    "粤语 / yue": "yue",
    "西班牙文 / es": "es",
    "葡萄牙文 / pt": "pt",
    "法文 / fr": "fr",
    "德文 / de": "de",
    "俄文 / ru": "ru",
    "意大利文 / it": "it",
    "泰文 / th": "th",
    "越南文 / vi": "vi",
    "印尼文 / id": "id",
    "印地文 / hi": "hi",
    "阿拉伯文 / ar": "ar",
    "土耳其文 / tr": "tr",
}

KEY_TONICS = ("C", "C#", "D♭", "D", "E♭", "E", "F", "F#", "G", "A♭", "A", "B♭", "B")
KEY_MODES = ("major", "minor")
TIMESIGNATURES = ("3", "4", "6")


def source_of(term: str) -> str:
    return SOURCE.get((term or "").strip().lower(), COMMUNITY)


def is_official(term: str) -> bool:
    return source_of(term) == OFFICIAL


def _split_label(label: str) -> tuple:
    """`女声 / Female` → (`女声`, `Female`)；没有斜杠就原样返回。"""
    if " / " in label:
        cn, en = label.split(" / ", 1)
        return cn.strip(), en.strip()
    return label.strip(), label.strip()


def _opt(label: str, term: str) -> str:
    """内容选项：`[女声] female vocal`（中文含义 + 官方英文措辞）"""
    cn, _en = _split_label(label)
    return f"[{cn}] {term}"


def strip_tag(label: str) -> str:
    """去掉开头的 `[...] ` 前缀。"""
    text = (label or "").strip()
    if text.startswith("[") and "]" in text:
        return text.split("]", 1)[1].strip()
    return text


def _table(clean: dict) -> dict:
    """只保留官方措辞；中文含义作前缀。占位项（术语为空）保持原样。"""
    rows = {}
    for label, term in clean.items():
        if not term:
            rows[label] = term
        elif is_official(term):
            rows[_opt(label, term)] = term
    return rows


def _cn_of(label: str) -> str:
    """取选项的中文含义：`[男声] male vocal` → 男声；`男声 / Male` → 男声。"""
    text = (label or "").strip()
    if text.startswith("[") and "]" in text:
        return text[1:text.index("]")].strip()
    return _split_label(text)[0]


def _match(table: dict, label: str) -> str:
    """按显示名 / 去标签名 / 中文含义 / 英文术语 找 key（兼容旧工作流的值）。"""
    text = (label or "").strip()
    if text in table:
        return text
    plain = strip_tag(text)
    lowered = text.lower()
    cn_text = _cn_of(text)
    for key, term in table.items():
        if strip_tag(key) == plain or term == plain or term == lowered:
            return key
        if _cn_of(key) == cn_text and cn_text:
            return key
    raise KeyError(label)


def _find(table: dict, label: str) -> str:
    return _match(table, label)


# ─────────────────────────────────────────────────────────────
#  人声（音色 / 唱法合并进来：语料里能查到的说法才留）
# ─────────────────────────────────────────────────────────────
_VOCAL_CLEAN = {
    NO_VOCALS: "instrumental",
    "女声 / Female": "female vocal",
    "男声 / Male": "male vocal",
    "柔和女声 / Soft Female": "soft female vocal",
    "温暖人声 / Warm": "warm vocal",
    "深情人声 / Soulful": "soulful vocal",
    "低沉人声 / Deep": "deep vocal",
    "有力人声 / Powerful": "powerful vocal",
    "表现力人声 / Expressive": "expressive vocal",
    "福音唱法 / Gospel": "gospel",
    "合唱 / Choir": "choir",
    "念白 / Spoken Word": "spoken word",
    "和声伴唱 / Ad-libs": "ad-libs",
}
VOCAL_HINTS = _table(_VOCAL_CLEAN)

# ─────────────────────────────────────────────────────────────
#  乐器（只留官方语料里出现过的写法）
# ─────────────────────────────────────────────────────────────
_INSTRUMENT_CLEAN = {
    "原声吉他 / Acoustic Guitar": "acoustic guitar",
    "电吉他 / Electric Guitar": "electric guitar",
    "失真吉他 / Distorted Guitar": "distorted guitar",
    "清音吉他 / Clean Guitar": "clean electric guitar",
    "班卓琴 / Banjo": "banjo",
    "小提琴 / Fiddle": "fiddle",
    "弦乐组 / Strings": "strings",
    "大提琴 / Cello": "cello",
    "钢琴 / Piano": "piano",
    "电钢琴 / Electric Piano": "electric piano",
    "风琴 / Organ": "organ",
    "合成器铺底 / Synth Pads": "synth pads",
    "模拟合成器 / Analog Synth": "analog synth",
    "琶音合成器 / Arpeggio": "arpeggio",
    "电贝斯 / Electric Bass": "electric bass",
    "立式贝斯 / Upright Bass": "upright bass",
    "808 低音 / 808": "808",
    "架子鼓 / Drums": "drums",
    "刷鼓 / Brushed Drums": "brushed drums",
    "鼓机 / Drum Machine": "drum machine",
    "打击乐 / Percussion": "percussion",
    "铜管组 / Brass": "brass",
    "萨克斯 / Saxophone": "saxophone",
    "小号 / Trumpet": "trumpet",
    "长笛 / Flute": "flute",
    "口琴 / Harmonica": "harmonica",
    "手风琴 / Accordion": "accordion",
    "古筝 / Guzheng": "guzheng",
    "琵琶 / Pipa": "pipa",
    "乌德琴 / Oud": "oud",
    "尺八 / Shakuhachi": "shakuhachi",
    "太鼓 / Taiko": "taiko",
}
INSTRUMENT_HINTS = _table(_INSTRUMENT_CLEAN)

# ─────────────────────────────────────────────────────────────
#  情绪 / 制作 / 能量
# ─────────────────────────────────────────────────────────────
_MOOD_CLEAN = {
    UNSPECIFIED: "",
    "温暖 / Warm": "warm",
    "振奋 / Uplifting": "uplifting",
    "忧郁 / Melancholic": "melancholic",
    "怀旧 / Nostalgic": "nostalgic",
    "梦幻 / Dreamy": "dreamy",
    "黑暗 / Dark": "dark",
    "有力 / Energetic": "energetic",
    "浪漫 / Romantic": "romantic",
    "宁静 / Peaceful": "peaceful",
    "史诗 / Epic": "epic",
    "希望 / Hopeful": "hopeful",
    "俏皮 / Playful": "playful",
    "亲密 / Intimate": "intimate",
    "律动 / Groovy": "groovy",
    "自信 / Confident": "confident",
}
MOOD_HINTS = _table(_MOOD_CLEAN)

_PRODUCTION_CLEAN = {
    FOLLOW: "",
    "低保真 / Lo-Fi": "lo-fi",
    "现场 / Live": "live",
    "宽敞 / Spacious": "spacious",
    "复古 / Vintage": "vintage",
    "极简 / Minimal": "minimal",
    "粗糙 / Raw": "raw",
    "精致 / Polished": "polished",
    "温暖 / Warm": "warm",
}
PRODUCTION_HINTS = _table(_PRODUCTION_CLEAN)


BPM_HINTS = {
    UNSPECIFIED: "",
    "[社区] 慢板 / Slow Ballad": "slow ballad tempo",
    "[社区] 中慢 / Mid-Slow": "mid-slow groove",
    "[社区] 中速 / Midtempo": "midtempo groove",
    "[社区] 中快 / Uptempo": "uptempo feel",
    "[社区] 快 / Fast": "fast driving tempo",
}

# ─────────────────────────────────────────────────────────────
#  曲风：28 个官方 family（来自 examples.json 的 family 字段）
# ─────────────────────────────────────────────────────────────
FAMILIES = {
    "Rock": {
        "terms": "guitar-driven rock", "instruments": ("electric guitar", "drums"),
        "production": "polished", "bpm": 124, "timesignature": "4",
        "character": "Guitars carry the song and the chorus lands hard.",
    },
    "Pop": {
        "terms": "contemporary pop", "instruments": ("synth pads", "drums"),
        "production": "polished", "bpm": 110, "timesignature": "4",
        "character": "A memorable chorus and polished modern production.",
    },
    "Electronic": {
        "terms": "melodic electronic", "instruments": ("analog synth", "drum machine"),
        "production": "spacious", "bpm": 118, "timesignature": "4",
        "character": "Synth layers build and release around a steady pulse.",
    },
    "R&B": {
        "terms": "smooth contemporary R&B", "instruments": ("electric piano", "electric bass"),
        "production": "warm", "bpm": 86, "timesignature": "4",
        "character": "Laid-back groove under an expressive lead vocal.",
    },
    "Metal": {
        "terms": "heavy metal", "instruments": ("distorted guitar", "drums"),
        "production": "dense", "bpm": 150, "timesignature": "4",
        "character": "Riff-driven and relentless, with a cathartic release.",
    },
    "Dance": {
        "terms": "four-on-the-floor dance", "instruments": ("analog synth", "drum machine"),
        "production": "polished", "bpm": 126, "timesignature": "4",
        "character": "Built for the floor: a steady kick and a lift in the drop.",
    },
    "Regional Music": {
        "terms": "regional traditional music", "instruments": ("acoustic guitar", "percussion"),
        "production": "live", "bpm": 100, "timesignature": "4",
        "character": "Traditional phrasing with a modern arrangement underneath.",
    },
    "Country": {
        "terms": "country", "instruments": ("acoustic guitar", "pedal steel guitar"),
        "production": "warm", "bpm": 96, "timesignature": "4",
        "character": "Storytelling verses and a chorus that opens up like a singalong.",
    },
    "Punk": {
        "terms": "punk", "instruments": ("distorted guitar", "drums"),
        "production": "live", "bpm": 172, "timesignature": "4",
        "character": "Fast, raw and shout-along.",
    },
    "Hip Hop": {
        "terms": "hip hop", "instruments": ("808", "drum machine"),
        "production": "lo-fi", "bpm": 88, "timesignature": "4",
        "character": "A heavy low end with a vocal that sits forward in the mix.",
    },
    "Folk": {
        "terms": "folk", "instruments": ("acoustic guitar", "strings"),
        "production": "live", "bpm": 92, "timesignature": "4",
        "character": "Intimate and uncluttered, with the voice at the centre.",
    },
    "Reggae / Ska / Dancehall": {
        "terms": "reggae", "instruments": ("electric guitar", "electric bass"),
        "production": "vintage", "bpm": 76, "timesignature": "4",
        "character": "Offbeat skank and a deep, patient groove.",
    },
    "Gospel": {
        "terms": "gospel", "instruments": ("organ", "piano"),
        "production": "live", "bpm": 80, "timesignature": "4",
        "character": "Uplifting and communal, building to a joyful release.",
    },
    "Blues": {
        "terms": "blues", "instruments": ("electric guitar", "harmonica"),
        "production": "vintage", "bpm": 84, "timesignature": "4",
        "character": "Slow-burning and expressive, with room for fills.",
    },
    "Jazz": {
        "terms": "jazz", "instruments": ("piano", "upright bass"),
        "production": "live", "bpm": 120, "timesignature": "4",
        "character": "Loose, swinging and conversational.",
    },
    "Classical Music": {
        "terms": "orchestral classical", "instruments": ("strings", "piano"),
        "production": "spacious", "bpm": 96, "timesignature": "4",
        "character": "Dynamic and thematic, with clear development across sections.",
    },
    "New Age": {
        "terms": "new age", "instruments": ("synth pads", "piano"),
        "production": "spacious", "bpm": 72, "timesignature": "4",
        "character": "Calm and floating, with slow harmonic movement.",
    },
    "Ambient": {
        "terms": "ambient", "instruments": ("synth pads", "strings"),
        "production": "spacious", "bpm": 68, "timesignature": "4",
        "character": "Texture over melody, slowly evolving.",
    },
    "Darkwave": {
        "terms": "darkwave", "instruments": ("analog synth", "electric bass"),
        "production": "vintage", "bpm": 104, "timesignature": "4",
        "character": "Cold, pulsing and melancholic.",
    },
    "Easy Listening": {
        "terms": "easy listening", "instruments": ("electric piano", "strings"),
        "production": "polished", "bpm": 88, "timesignature": "4",
        "character": "Gentle and unobtrusive, warm throughout.",
    },
    "Psychedelia": {
        "terms": "psychedelic", "instruments": ("electric guitar", "organ"),
        "production": "vintage", "bpm": 108, "timesignature": "4",
        "character": "Hazy and swirling, with a hypnotic centre.",
    },
    "Industrial & Noise": {
        "terms": "industrial", "instruments": ("distorted guitar", "drum machine"),
        "production": "dense", "bpm": 130, "timesignature": "4",
        "character": "Mechanical, abrasive and uncompromising.",
    },
    "Ambient Pop": {
        "terms": "ambient pop", "instruments": ("synth pads", "drum machine"),
        "production": "spacious", "bpm": 96, "timesignature": "4",
        "character": "Soft-edged pop suspended in reverb.",
    },
    "Musical Theatre and Entertainment": {
        "terms": "musical theatre", "instruments": ("piano", "brass"),
        "production": "live", "bpm": 100, "timesignature": "4",
        "character": "Theatrical and narrative, with a big finish.",
    },
    "Singer-Songwriter": {
        "terms": "singer-songwriter", "instruments": ("acoustic guitar", "piano"),
        "production": "minimal", "bpm": 90, "timesignature": "4",
        "character": "Sparse and honest, carried by the voice.",
    },
    "Marching Band": {
        "terms": "marching band", "instruments": ("brass", "percussion"),
        "production": "live", "bpm": 120, "timesignature": "4",
        "character": "Bright and ceremonial, moving forward on a snare cadence.",
    },
    "Spoken Word": {
        "terms": "spoken word", "instruments": ("electric piano", "synth pads"),
        "production": "lo-fi", "bpm": 84, "timesignature": "4",
        "character": "The voice is the lead instrument, the arrangement stays low.",
    },
    "Dark Cabaret": {
        "terms": "dark cabaret", "instruments": ("piano", "cello"),
        "production": "live", "bpm": 104, "timesignature": "3",
        "character": "Theatrical and sinister, with a wry grin.",
    },
}

# 官方 examples 的细分风格（全部来自语料 style 字段 → 官方）
STYLES_BY_FAMILY = {
    "Ambient": ["Ambient", "Dark Ambient", "Space Ambient"],
    "Ambient Pop": ["Ambient Pop"],
    "Blues": ["Acoustic Blues", "Blues", "Electric Blues", "Soul Blues"],
    "Classical Music": ["Maqāmic Music", "Southeast Asian Classical Music", "Western Classical Music"],
    "Country": ["Bluegrass", "Country", "Country Pop", "Honky Tonk", "Traditional Country"],
    "Dance": ["Dance", "Dance-Pop", "Disco", "Electronic Dance Music"],
    "Dark Cabaret": ["Dark Cabaret"],
    "Darkwave": ["Darkwave"],
    "Easy Listening": ["Easy Listening"],
    "Electronic": ["Indietronica", "Synthpop", "Synthwave", "Vapor"],
    "Folk": ["Contemporary Folk", "Traditional Folk Music"],
    "Gospel": ["Gospel"],
    "Hip Hop": ["Arabesque Rap", "Christian Hip Hop", "G-Funk", "Lo-Fi Hip Hop", "Pop Rap", "Trap"],
    "Industrial & Noise": ["Post-Industrial"],
    "Jazz": ["Afro-Jazz", "Big Band", "Jazz", "Jazz Fusion"],
    "Marching Band": ["Marching Band"],
    "Metal": ["Metal", "Metalcore", "Neoclassical Metal", "Power Metal", "Progressive Metal", "Symphonic Metal"],
    "Musical Theatre and Entertainment": ["Cabaret", "Musical Theatre and Entertainment"],
    "New Age": ["Andean New Age", "Celtic New Age", "New Age"],
    "Pop": ["Balkan Pop-Folk", "Cambodian Pop", "French Pop", "Pop", "Pop Rock", "Schlager"],
    "Psychedelia": ["Psychedelic Rock", "Psychedelic Soul", "Stoner Rock"],
    "Punk": ["Hardcore [Punk]", "Post-Punk", "Punk Rock"],
    "R&B": ["Acid Jazz", "Contemporary R&B", "Funk", "R&B", "Rhythm & Blues"],
    "Reggae / Ska / Dancehall": ["Reggae", "Reggae / Ska / Dancehall", "Rocksteady", "Ska"],
    "Regional Music": ["Asian Music", "European Music", "Hispanic Music", "Northern American Music"],
    "Rock": ["AOR", "Acoustic Rock", "Alternative Rock", "Glam Rock", "Hard Rock", "Progressive Rock", "Rock", "Rock & Roll"],
    "Singer-Songwriter": ["Singer-Songwriter"],
    "Spoken Word": ["Spoken Word"],
}

FAMILY_CN = {
    "Rock": "摇滚", "Pop": "流行", "Electronic": "电子", "R&B": "节奏布鲁斯",
    "Metal": "金属", "Dance": "舞曲", "Regional Music": "地域音乐", "Country": "乡村",
    "Punk": "朋克", "Hip Hop": "嘻哈", "Folk": "民谣", "Reggae / Ska / Dancehall": "雷鬼 / 斯卡 / 舞厅",
    "Gospel": "福音", "Blues": "布鲁斯", "Jazz": "爵士", "Classical Music": "古典",
    "New Age": "新世纪", "Ambient": "氛围", "Darkwave": "暗潮", "Easy Listening": "轻音乐",
    "Psychedelia": "迷幻", "Industrial & Noise": "工业与噪音", "Ambient Pop": "氛围流行",
    "Musical Theatre and Entertainment": "音乐剧与娱乐", "Singer-Songwriter": "唱作人",
    "Marching Band": "行进乐队", "Spoken Word": "念白", "Dark Cabaret": "暗黑卡巴莱",
}

STYLE_CN = {
    "AOR": "AOR 成人摇滚",
    "Acid Jazz": "酸性爵士",
    "Acoustic Blues": "原声布鲁斯",
    "Acoustic Rock": "原声摇滚",
    "Afro-Jazz": "非洲爵士",
    "Alternative Rock": "另类摇滚",
    "Ambient": "氛围",
    "Ambient Pop": "氛围流行",
    "Andean New Age": "安第斯新世纪",
    "Arabesque Rap": "阿拉伯风说唱",
    "Asian Music": "亚洲音乐",
    "Balkan Pop-Folk": "巴尔干民谣流行",
    "Big Band": "大乐团",
    "Bluegrass": "蓝草",
    "Blues": "布鲁斯",
    "Cabaret": "卡巴莱",
    "Cambodian Pop": "柬埔寨流行",
    "Celtic New Age": "凯尔特新世纪",
    "Christian Hip Hop": "基督教嘻哈",
    "Contemporary Folk": "当代民谣",
    "Contemporary R&B": "当代 R&B",
    "Country": "乡村",
    "Country Pop": "乡村流行",
    "Dance": "舞曲",
    "Dance-Pop": "舞曲流行",
    "Dark Ambient": "暗黑氛围",
    "Dark Cabaret": "暗黑卡巴莱",
    "Darkwave": "暗潮",
    "Disco": "迪斯科",
    "Easy Listening": "轻音乐",
    "Electric Blues": "电布鲁斯",
    "Electronic Dance Music": "电子舞曲",
    "European Music": "欧洲音乐",
    "French Pop": "法国流行",
    "Funk": "放克",
    "G-Funk": "G-Funk",
    "Glam Rock": "华丽摇滚",
    "Gospel": "福音",
    "Hard Rock": "硬摇滚",
    "Hardcore [Punk]": "硬核朋克",
    "Hispanic Music": "拉美音乐",
    "Honky Tonk": "酒馆乡村",
    "Indietronica": "独立电子",
    "Jazz": "爵士",
    "Jazz Fusion": "融合爵士",
    "Lo-Fi Hip Hop": "低保真嘻哈",
    "Maqāmic Music": "木卡姆音乐",
    "Marching Band": "行进乐队",
    "Metal": "金属",
    "Metalcore": "金属核",
    "Musical Theatre and Entertainment": "音乐剧与娱乐",
    "Neoclassical Metal": "新古典金属",
    "New Age": "新世纪",
    "Northern American Music": "北美音乐",
    "Pop": "流行",
    "Pop Rap": "流行说唱",
    "Pop Rock": "流行摇滚",
    "Post-Industrial": "后工业",
    "Post-Punk": "后朋克",
    "Power Metal": "力量金属",
    "Progressive Metal": "前卫金属",
    "Progressive Rock": "前卫摇滚",
    "Psychedelic Rock": "迷幻摇滚",
    "Psychedelic Soul": "迷幻灵魂",
    "Punk Rock": "朋克摇滚",
    "R&B": "节奏布鲁斯",
    "Reggae": "雷鬼",
    "Reggae / Ska / Dancehall": "雷鬼 / 斯卡 / 舞厅",
    "Rhythm & Blues": "节奏布鲁斯",
    "Rock": "摇滚",
    "Rock & Roll": "摇滚乐",
    "Rocksteady": "摇滚步",
    "Schlager": "施拉格",
    "Singer-Songwriter": "唱作人",
    "Ska": "斯卡",
    "Soul Blues": "灵魂布鲁斯",
    "Southeast Asian Classical Music": "东南亚古典",
    "Space Ambient": "太空氛围",
    "Spoken Word": "念白",
    "Stoner Rock": "石人摇滚",
    "Symphonic Metal": "交响金属",
    "Synthpop": "合成器流行",
    "Synthwave": "合成器浪潮",
    "Traditional Country": "传统乡村",
    "Traditional Folk Music": "传统民谣",
    "Trap": "陷阱说唱",
    "Vapor": "蒸汽波",
    "Western Classical Music": "西方古典",
}


def family_display(name: str) -> str:
    """`Pop` → `[流行] Pop`（方括号只给用户看，build_caption 会剥掉）。"""
    return f"[{FAMILY_CN.get(name, name)}] {name}"


def style_display(style: str) -> str:
    """`Pop Rock` → `[流行摇滚] Pop Rock`。"""
    return f"[{STYLE_CN.get(style, style)}] {style}"


FAMILY_OPTIONS = [family_display(name) for name in FAMILIES]
STYLE_OPTIONS = [style_display(style) for style in sorted({s for v in STYLES_BY_FAMILY.values() for s in v})]
ALL_STYLES = sorted({style for styles in STYLES_BY_FAMILY.values() for style in styles})

# ─────────────────────────────────────────────────────────────
#  20 条配方（按官方 200 条语料的风格频次挑选）
# ─────────────────────────────────────────────────────────────
_RECIPES_CLEAN = {
    "流行摇滚 / Pop Rock": {
        "曲风": "Pop", "细分风格": "Pop Rock", "人声编制": "男声 / Male",
        "主奏乐器": "电吉他 / Electric Guitar", "辅助乐器": "架子鼓 / Drums",
        "情绪氛围": "有力 / Energetic", "制作质感": "精致 / Polished", "BPM数值": 124,
    },
    "当代流行 / Pop": {
        "曲风": "Pop", "细分风格": "Pop", "人声编制": "女声 / Female",
        "主奏乐器": "合成器铺底 / Synth Pads", "辅助乐器": "鼓机 / Drum Machine",
        "情绪氛围": "振奋 / Uplifting", "制作质感": "精致 / Polished", "BPM数值": 110,
    },
    "合成器流行 / Synthpop": {
        "曲风": "Electronic", "细分风格": "Synthpop", "人声编制": "女声 / Female",
        "主奏乐器": "模拟合成器 / Analog Synth", "辅助乐器": "鼓机 / Drum Machine",
        "情绪氛围": "梦幻 / Dreamy", "制作质感": "精致 / Polished", "BPM数值": 118,
    },
    "合成器浪潮 / Synthwave": {
        "曲风": "Electronic", "细分风格": "Synthwave", "人声编制": "男声 / Male",
        "主奏乐器": "模拟合成器 / Analog Synth", "辅助乐器": "鼓机 / Drum Machine",
        "情绪氛围": "怀旧 / Nostalgic", "制作质感": "复古 / Vintage", "BPM数值": 100,
    },
    "迪斯科 / Disco": {
        "曲风": "Dance", "细分风格": "Disco", "人声编制": "女声 / Female",
        "主奏乐器": "电贝斯 / Electric Bass", "辅助乐器": "弦乐组 / Strings",
        "情绪氛围": "俏皮 / Playful", "制作质感": "复古 / Vintage", "BPM数值": 116,
    },
    "电子舞曲 / EDM": {
        "曲风": "Dance", "细分风格": "Electronic Dance Music", "人声编制": "女声 / Female",
        "主奏乐器": "模拟合成器 / Analog Synth", "辅助乐器": "鼓机 / Drum Machine",
        "情绪氛围": "有力 / Energetic", "制作质感": "精致 / Polished", "BPM数值": 128,
    },
    "硬摇滚 / Hard Rock": {
        "曲风": "Rock", "细分风格": "Hard Rock", "人声编制": "男声 / Male",
        "主奏乐器": "失真吉他 / Distorted Guitar", "辅助乐器": "架子鼓 / Drums",
        "情绪氛围": "有力 / Energetic", "制作质感": "现场 / Live", "BPM数值": 138,
    },
    "另类摇滚 / Alternative Rock": {
        "曲风": "Rock", "细分风格": "Alternative Rock", "人声编制": "男声 / Male",
        "主奏乐器": "电吉他 / Electric Guitar", "辅助乐器": "架子鼓 / Drums",
        "情绪氛围": "忧郁 / Melancholic", "制作质感": "现场 / Live", "BPM数值": 126,
    },
    "朋克摇滚 / Punk Rock": {
        "曲风": "Punk", "细分风格": "Punk Rock", "人声编制": "男声 / Male",
        "主奏乐器": "失真吉他 / Distorted Guitar", "辅助乐器": "架子鼓 / Drums",
        "情绪氛围": "有力 / Energetic", "制作质感": "现场 / Live", "BPM数值": 172,
    },
    "力量金属 / Power Metal": {
        "曲风": "Metal", "细分风格": "Power Metal", "人声编制": "男声 / Male",
        "主奏乐器": "失真吉他 / Distorted Guitar", "辅助乐器": "架子鼓 / Drums",
        "情绪氛围": "史诗 / Epic", "制作质感": "宽敞 / Spacious", "BPM数值": 160,
    },
    "福音 / Gospel": {
        "曲风": "Gospel", "细分风格": "Gospel", "人声编制": "合唱 / Choir",
        "主奏乐器": "风琴 / Organ", "辅助乐器": "钢琴 / Piano",
        "情绪氛围": "振奋 / Uplifting", "制作质感": "现场 / Live", "BPM数值": 80,
    },
    "节奏布鲁斯 / R&B": {
        "曲风": "R&B", "细分风格": "R&B", "人声编制": "深情人声 / Soulful",
        "主奏乐器": "电钢琴 / Electric Piano", "辅助乐器": "电贝斯 / Electric Bass",
        "情绪氛围": "浪漫 / Romantic", "制作质感": "低保真 / Lo-Fi", "BPM数值": 86,
    },
    "放克 / Funk": {
        "曲风": "R&B", "细分风格": "Funk", "人声编制": "男声 / Male",
        "主奏乐器": "电贝斯 / Electric Bass", "辅助乐器": "鼓机 / Drum Machine",
        "情绪氛围": "律动 / Groovy", "制作质感": "现场 / Live", "BPM数值": 104,
    },
    "陷阱说唱 / Trap": {
        "曲风": "Hip Hop", "细分风格": "Trap", "人声编制": "男声 / Male",
        "主奏乐器": "808 低音 / 808", "辅助乐器": "鼓机 / Drum Machine",
        "情绪氛围": "黑暗 / Dark", "制作质感": "低保真 / Lo-Fi", "BPM数值": 140,
    },
    "爵士 / Jazz": {
        "曲风": "Jazz", "细分风格": "Jazz", "人声编制": "无主唱 / No Vocals",
        "主奏乐器": "钢琴 / Piano", "辅助乐器": "立式贝斯 / Upright Bass",
        "情绪氛围": "温暖 / Warm", "制作质感": "现场 / Live", "BPM数值": 120,
    },
    "当代民谣 / Contemporary Folk": {
        "曲风": "Folk", "细分风格": "Contemporary Folk", "人声编制": "女声 / Female",
        "主奏乐器": "原声吉他 / Acoustic Guitar", "辅助乐器": "大提琴 / Cello",
        "情绪氛围": "忧郁 / Melancholic", "制作质感": "极简 / Minimal", "BPM数值": 88,
    },
    "传统民谣 / Traditional Folk": {
        "曲风": "Folk", "细分风格": "Traditional Folk Music", "人声编制": "男声 / Male",
        "主奏乐器": "原声吉他 / Acoustic Guitar", "辅助乐器": "班卓琴 / Banjo",
        "情绪氛围": "怀旧 / Nostalgic", "制作质感": "现场 / Live", "BPM数值": 92,
    },
    "乡村 / Country": {
        "曲风": "Country", "细分风格": "Country", "人声编制": "男声 / Male",
        "主奏乐器": "原声吉他 / Acoustic Guitar", "辅助乐器": "小提琴 / Fiddle",
        "情绪氛围": "温暖 / Warm", "制作质感": "温暖 / Warm", "BPM数值": 96,
    },
    "电影配乐 / Cinematic": {
        "曲风": "Classical Music", "细分风格": "Western Classical Music", "人声编制": "无主唱 / No Vocals",
        "主奏乐器": "弦乐组 / Strings", "辅助乐器": "合成器铺底 / Synth Pads",
        "情绪氛围": "史诗 / Epic", "制作质感": "宽敞 / Spacious", "BPM数值": 92,
    },
    "亚洲风格 / Asian": {
        "曲风": "Regional Music", "细分风格": "Asian Music", "人声编制": "女声 / Female",
        "主奏乐器": "古筝 / Guzheng", "辅助乐器": "琵琶 / Pipa",
        "情绪氛围": "忧郁 / Melancholic", "制作质感": "宽敞 / Spacious", "BPM数值": 76,
    },
}


def _display(widget: str, clean_value):
    """把配方里的干净标签转换成控件显示值（只保留官方措辞，带中文前缀）。"""
    if widget == "曲风":
        return family_display(clean_value)
    if widget == "细分风格":
        return style_display(clean_value)
    if widget == "BPM数值":
        return int(clean_value)
    table = {
        "人声编制": VOCAL_HINTS,
        "主奏乐器": INSTRUMENT_HINTS,
        "辅助乐器": INSTRUMENT_HINTS,
        "情绪氛围": MOOD_HINTS,
        "制作质感": PRODUCTION_HINTS,
    }.get(widget)
    if table is None:
        return clean_value
    return _find(table, clean_value)


RECIPES = {CUSTOM: {}}
RECIPES.update({
    name: {widget: _display(widget, value) for widget, value in values.items()}
    for name, values in _RECIPES_CLEAN.items()
})

# 段落标签：显示为「[中文]EnglishTag」，插入歌词时只取 EnglishTag。
# 官方 PROMPTING 明列的：Intro / Verse 1-2 / Pre-Chorus / Chorus / Post-Chorus / Bridge /
# Breakdown / Instrumental Break / Guitar Solo / Interlude / Final Chorus / Outro；
# 其余（Hook / Drop / Ad-lib / Verse 3）属社区写法。
SECTION_TAGS = (
    "[前奏]Intro", "[主歌1]Verse 1", "[主歌2]Verse 2", "[预副歌]Pre-Chorus",
    "[合唱]Chorus", "[后副歌]Post-Chorus", "[记忆点]Hook", "[桥段]Bridge",
    "[骤停]Breakdown", "[间奏]Interlude", "[器乐段]Instrumental Break",
    "[吉他独奏]Guitar Solo", "[最终合唱]Final Chorus", "[尾奏]Outro",
    "[主歌3]Verse 3", "[高潮]Drop", "[即兴]Ad-lib",
)


def section_tag_english(label: str) -> str:
    """`[合唱]Chorus` → `Chorus`"""
    text = (label or "").strip()
    if text.startswith("[") and "]" in text:
        return text.split("]", 1)[1].strip()
    return text


# 常用编曲注记（破折号后的内容），分组的措辞都取自官方 200 条语料。
# 官方 PROMPTING：`[Chorus - Full Band, Stacked Harmonies]` 这种写法就是训练语料的标注方式，
# 是控制"谁唱 / 哪里进鼓 / 独奏放哪"最直接的手段；官方 Checklist 也要求主段落带注记。
SECTION_NOTES = {
    "人声 / Vocal": [
        ("Male Vocal", "男声"), ("Female Vocal", "女声"), ("Male & Female Vocals", "男女声"),
        ("Male & Female Duet", "男女对唱"), ("Duet, Layered Harmonies", "对唱·叠层和声"),
        ("Stacked Harmonies", "叠层和声"), ("Layered Harmonies", "分层和声"),
        ("Gang Harmonies", "群唱和声"), ("Soft Female Vocal", "柔美女声"),
        ("Soft Vocal", "轻柔人声"), ("Restrained Vocals", "克制人声"),
        ("Whispered Female Vocal", "耳语女声"), ("Ad-Libs", "即兴伴唱"),
        ("Gospel Runs", "福音转音"), ("A cappella", "无伴奏清唱"),
    ],
    "编制 / Arrangement": [
        ("Full Band", "全编制"), ("Full Band Enters", "全编制进入"),
        ("Full Band, Stacked Harmonies", "全编制·叠层和声"),
        ("Full Band, Layered Vocals", "全编制·分层人声"),
        ("Layered Vocals", "分层人声"),
        ("Stripped Back, Piano and Vocal", "收窄·钢琴+人声"),
        ("Stripped Back, Bass and Percussion", "收窄·贝斯+打击乐"),
        ("Half-Time, Clean Guitar, Soft Vocal", "半速·清音吉他·轻柔人声"),
        ("Biggest Chorus, Full Groove, Ad-Libs", "最强副歌·完整律动·即兴伴唱"),
        ("Softer", "更柔"), ("Softened", "转柔"), ("Build", "推进"),
    ],
    "器乐 / Instrumental": [
        ("Guitar Riff", "吉他动机"), ("Guitar Solo", "吉他独奏"),
        ("Extended Guitar Solo", "延长吉他独奏"),
        ("Soaring Lead Guitar, Full Band", "高飞主音吉他·全编制"),
        ("Melodic Electric Lead, Driving Drums", "旋律电吉他主音·推进鼓"),
        ("Saxophone Solo", "萨克斯独奏"), ("Piano & Strings", "钢琴+弦乐"),
        ("Synth Arpeggio", "合成器琶音"), ("Clean Arpeggiated Guitar", "清音琶音吉他"),
        ("Banjo & Fiddle", "班卓+小提琴"), ("Fiddle Melody", "小提琴旋律"),
        ("Staccato Strings, Synth Hook", "断奏弦乐·合成器钩子"),
    ],
    "过渡 / Transition": [
        ("Rising Strings, Snare Build", "上扬弦乐·军鼓推进"),
        ("Rising Synths, Snare Build", "上扬合成器·军鼓推进"),
        ("Snare Build, Open Chords", "军鼓推进·开放和弦"),
        ("Rising Guitars, Build", "上扬吉他·推进"),
        ("Brass Accents, Build", "铜管重音·推进"),
        ("Call and Response", "呼应"), ("Whistling", "口哨"), ("with Choir", "加入合唱"),
    ],
    "收尾 / Ending": [
        ("Instrumental Fade Out", "器乐淡出"), ("Song Ends Abruptly", "突然结束"),
        ("Piano Fades Out", "钢琴淡出"), ("Beat Drops Out", "鼓点消失"),
        ("Guitars Ring Out, Drums Settle", "吉他延音·鼓落定"),
    ],
}


def note_display(note: str, cn: str) -> str:
    """`[男声]Male Vocal`（方括号只给用户看，插入时只用英文）。"""
    return f"[{cn}]{note}"


def section_notes_payload() -> dict:
    """给前端的结构：{分组: [{en, cn, label}]}"""
    return {
        group: [{"en": en, "cn": cn, "label": note_display(en, cn)} for en, cn in items]
        for group, items in SECTION_NOTES.items()
    }

# 需要检查"是否带编曲注记"的主段落前缀（官方 Checklist 的 main sections）
MAIN_SECTION_PREFIXES = ("verse", "chorus", "pre-chorus", "post-chorus", "bridge")


def genre_options():
    return FAMILY_OPTIONS


def recipe_options():
    return list(RECIPES.keys())


def style_options(family_display_name=None):
    """细分风格：给了家族（显示名或干净名）就取该家族，否则取全集。"""
    family = strip_tag(family_display_name) if family_display_name else None
    if family in STYLES_BY_FAMILY:
        return [FOLLOW] + [style_display(style) for style in STYLES_BY_FAMILY[family]]
    return [FOLLOW] + [style_display(style) for style in ALL_STYLES]


def apply_recipe(params: dict) -> dict:
    overrides = RECIPES.get(params.get("配方", CUSTOM)) or {}
    if not overrides:
        return params
    merged = dict(params)
    for key, value in overrides.items():
        if key in merged:
            merged[key] = value
    return merged


def _term(table: dict, label: str) -> str:
    if not label:
        return ""
    try:
        return table[_match(table, label)]
    except KeyError:
        return ""


def _cap(text: str) -> str:
    text = (text or "").strip()
    return (text[:1].upper() + text[1:]) if text else text


def build_caption(params: dict) -> tuple:
    """维度参数 → (caption, 建议BPM, 是否纯音乐, 附加说明)。

    输出形态照官方语料：第一句把曲风/乐器/人声/速度/情绪/制作串起来，
    第二句是编曲走向（示例里常见的 "builds to..." 句式），最后接自定义补充。
    """
    params = apply_recipe(params)
    family = FAMILIES.get(strip_tag(params.get("曲风")), {}) or {}
    style = strip_tag(params.get("细分风格", FOLLOW))
    vocal_term = _term(VOCAL_HINTS, params.get("人声编制", ""))
    instrumental = vocal_term == "instrumental" or strip_tag(params.get("人声编制", "")) in (
        strip_tag(NO_VOCALS), strip_tag(INSTRUMENTAL))

    terms = _cap(style if style not in (strip_tag(FOLLOW), strip_tag(UNSPECIFIED), "") else family.get("terms", ""))
    fusion = strip_tag(params.get("融合曲风", UNSPECIFIED))
    if fusion not in (strip_tag(UNSPECIFIED), "", style):
        terms = f"{terms} with {fusion.lower()} influences"

    primary = _term(INSTRUMENT_HINTS, params.get("主奏乐器", FOLLOW)) or family.get("instruments", ("", ""))[0]
    secondary_label = strip_tag(params.get("辅助乐器", FOLLOW))
    if secondary_label == strip_tag(FOLLOW):
        secondary = family.get("instruments", ("", ""))[1]
    elif secondary_label == strip_tag(NO_SECONDARY):
        secondary = ""
    else:
        secondary = _term(INSTRUMENT_HINTS, params.get("辅助乐器", NO_SECONDARY))
    if secondary == primary:
        secondary = ""
    instruments = f"solo {primary}" if primary and not secondary else ", ".join(x for x in (primary, secondary) if x)

    if instrumental:
        vocal = "instrumental"
    else:
        vocal = _term(VOCAL_HINTS, params.get("人声编制", ""))

    bpm = int(params.get("BPM数值") or 0)
    tempo = f"{bpm} BPM" if bpm > 0 else ""

    mood = _term(MOOD_HINTS, params.get("情绪氛围", UNSPECIFIED))
    production = _term(PRODUCTION_HINTS, params.get("制作质感", FOLLOW)) or family.get("production", "")

    head = [terms] + [x for x in (instruments, vocal, tempo, f"{mood} mood" if mood else "") if x]
    line = ", ".join(x for x in head if x).strip()
    if production:
        line = f"{line}, with {production} production" if line else f"with {production} production"
    caption = (_cap(line) + ".") if line else ""
    if instrumental and "instrumental" not in caption.lower():
        caption = caption.rstrip(".") + ", instrumental."

    extra = (params.get("自定义补充") or "").strip()
    if extra:
        caption = f"{caption} {extra}".strip()

    note = "（纯音乐：歌词留空或只留段落标签，官方会自动转成 [Instrumental]）" if instrumental else ""
    return caption.strip(), bpm or int(family.get("bpm") or 0), instrumental, note
