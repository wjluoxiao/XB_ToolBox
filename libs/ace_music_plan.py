"""ACE Music Flash 计划 / 预检的纯逻辑层

官方事实（docs/PROMPTING.md、acemusic/lm/stages.py、comfy/text_encoders/ace_music_flash.py）：
    · plan 是模型写的 YAML，字段顺序固定为 bpm, caption, duration, keyscale, language, timesignature；
    · 之后的一切（谱面、音乐 token、DiT）都跟着 plan 走；
    · plan 里的 caption 会覆盖节点上的 caption；
    · keyscale 写法是 "B♭ major" / "F# minor"，timesignature 只写拍号分子；
    · `use supplied plan` 时官方节点会**强制把 duration 行改成节点上的时长**；
    · caption + lyrics 合计 4096 字符，超出会被静默截断（截掉歌词末尾）。

所有检查都只是提醒，不阻断生成。
"""

import json
import re

try:
    import yaml
except ImportError:  # ComfyUI 环境必有 pyyaml；单独跑测试时用极简解析兜底
    yaml = None

MAX_TEXT = 4096
MAX_DURATION = 600.0
MIN_DURATION = 0.08

PLAN_FIELDS = ("bpm", "caption", "duration", "keyscale", "language", "timesignature")

# 官方 DiT 训练用的人声语言（acemusic/lm/conditions.py）；zxx = 纯音乐
VOCAL_LANGUAGES = {
    "ar", "az", "bg", "bn", "ca", "cs", "da", "de", "el", "en", "es", "fa", "fi", "fr",
    "he", "hi", "hr", "ht", "hu", "id", "is", "it", "ja", "ko", "la", "lt", "ms", "ne",
    "nl", "no", "pa", "pl", "pt", "ro", "ru", "sa", "sk", "sr", "sv", "sw", "ta", "te",
    "th", "tl", "tr", "uk", "ur", "vi", "yue", "zh", "zxx",
}

TAG_RE = re.compile(r"\[([^\[\]\n]*)\]")


# ─────────────────────────────────────────────────────────────
#  plan：构建 / 解析
# ─────────────────────────────────────────────────────────────
def strip_think(text: str) -> str:
    return (text or "").strip().removeprefix("<think>").removesuffix("</think>").strip()


def _scalar(value) -> str:
    """YAML 标量：能裸写就裸写（贴近模型的训练格式），否则用双引号转义。"""
    text = str(value)
    plain_safe = (
        text == text.strip()
        and not re.search(r"[:#\[\]{}&*!|>'\"%@`,\n\t]", text)
        and text[:1] not in ("-", "?", ":")
        and text.lower() not in ("true", "false", "null", "yes", "no", "on", "off", "~")
    )
    return text if plain_safe else json.dumps(text, ensure_ascii=False)


def emit_plan(meta: dict) -> str:
    """dict → plan 正文（不带 <think> 包裹，ComfyUI 会自己包）。字段顺序照官方。"""
    lines = []
    for key in PLAN_FIELDS:
        value = meta.get(key)
        if value is None or value == "":
            continue
        if key in ("duration", "bpm"):
            number = float(value)
            value = int(number) if number.is_integer() else round(number, 2)
        lines.append(f"{key}: {_scalar(value)}")
    return "\n".join(lines)


def _fallback_parse(body: str) -> dict:
    """没有 pyyaml 时的极简解析：只认「key: 值」的扁平映射。"""
    meta = {}
    for line in body.splitlines():
        match = re.match(r"^([A-Za-z_][\w-]*):\s?(.*)$", line)
        if not match:
            continue
        value = match.group(2).strip()
        if value.startswith('"') and value.endswith('"'):
            try:
                value = json.loads(value)
            except ValueError:
                value = value[1:-1]
        meta[match.group(1)] = value
    return meta


def parse_plan(text: str) -> dict:
    """plan 正文 → dict。空文本返回 {}；格式不对抛 ValueError。"""
    body = strip_think(text)
    if not body:
        return {}
    if yaml is None:
        return _fallback_parse(body)
    meta = yaml.safe_load(body)
    if not isinstance(meta, dict):
        raise ValueError("plan 必须是一段 YAML 映射（key: value）")
    return meta


def normalize_keyscale(tonic: str, mode: str) -> str:
    """下拉值 → 官方写法。升号保留 #，降号写成 ♭。"""
    tonic = (tonic or "C").strip().replace("b", "♭").replace("♯", "#")
    mode = (mode or "major").strip().lower()
    return f"{tonic} {'minor' if mode == 'minor' else 'major'}"


def build_plan(bpm=0, keyscale="", language="", timesignature="") -> str:
    """按官方字段顺序拼 plan；空值不写（模型自己补）。不写 caption / duration：
    caption 会覆盖风格节点，duration 一定会被官方节点改写。"""
    meta = {}
    if float(bpm or 0) > 0:
        meta["bpm"] = bpm
    if (keyscale or "").strip():
        meta["keyscale"] = keyscale.strip()
    if (language or "").strip():
        meta["language"] = language.strip()
    if (timesignature or "").strip():
        meta["timesignature"] = str(timesignature).strip()
    return emit_plan(meta)


def plan_summary(plan_text: str) -> str:
    """节点内显示的一行摘要。"""
    meta = parse_plan(plan_text)
    if not meta:
        return "计划：自动（交给模型按 caption + 歌词自己决定 BPM / 调性 / 拍号 / 语言）"
    parts = []
    for key, name in (("bpm", "BPM"), ("keyscale", "调性"), ("timesignature", "拍号"),
                      ("language", "语言"), ("caption", "caption"), ("duration", "时长")):
        value = meta.get(key)
        if value not in (None, ""):
            if key == "timesignature":
                value = f"{value}/4"
            elif key == "duration":
                value = f"{value} 秒（会被官方节点覆盖）"
            parts.append(f"{name} {value}")
    return "计划：" + (" · ".join(parts) if parts else "未设置任何字段")


# ─────────────────────────────────────────────────────────────
#  谱面（ABC）头信息：官方 acemusic/options.py::score_metas 的移植
# ─────────────────────────────────────────────────────────────
def abc_metas(abc: str) -> dict:
    metas = {}
    text = abc or ""
    key = re.search(r"^K:\s*([A-G])([#b]?)(m|min|minor|maj|major)?\s*$", text, re.M)
    if key:
        mode = "minor" if key.group(3) in ("m", "min", "minor") else "major"
        metas["keyscale"] = f"{key.group(1)}{key.group(2).replace('b', '♭')} {mode}"
    metre = re.search(r"^M:\s*(\d+)/(\d+)\s*$", text, re.M)
    if metre:
        metas["timesignature"] = metre.group(1)
    tempo = re.search(r"^Q:\s*(\d+)/(\d+)\s*=\s*(\d+(?:\.\d+)?)\s*$", text, re.M)
    if tempo:
        value = float(tempo.group(3)) * 4 * int(tempo.group(1)) / int(tempo.group(2))
        metas["bpm"] = int(value) if value.is_integer() else round(value, 1)
    return metas


def abc_headers(abc: str) -> dict:
    text = abc or ""
    return {name: bool(re.search(rf"^{name}:", text, re.M)) for name in ("X", "T", "M", "L", "Q", "K")}


# ─────────────────────────────────────────────────────────────
#  歌词结构
# ─────────────────────────────────────────────────────────────
def extract_tags(text: str) -> list:
    return [match.group(1).strip() for match in TAG_RE.finditer(text or "")]


def split_sections(text: str) -> list:
    sections = []
    current_tag, current_lines = None, []
    for raw in (text or "").splitlines():
        line = raw.strip()
        hit = TAG_RE.fullmatch(line)
        if hit:
            if current_tag is not None or any(x.strip() for x in current_lines):
                sections.append((current_tag, current_lines))
            current_tag, current_lines = hit.group(1).strip(), []
            continue
        current_lines.append(raw)
    if current_tag is not None or any(x.strip() for x in current_lines):
        sections.append((current_tag, current_lines))
    return sections


def _is_cjk(char: str) -> bool:
    code = ord(char)
    return (0x3400 <= code <= 0x4DBF or 0x4E00 <= code <= 0x9FFF
            or 0xF900 <= code <= 0xFAFF or 0x20000 <= code <= 0x2FA1F)


def syllable_count(line: str) -> int:
    total = 0
    for chunk in re.findall(r"[A-Za-z']+|[^\sA-Za-z']", line or ""):
        if re.fullmatch(r"[A-Za-z']+", chunk):
            total += max(1, len(re.findall(r"[aeiouy]+", chunk.lower())))
        elif _is_cjk(chunk):
            total += 1
    return total


def sung_text(lyrics: str) -> str:
    return re.sub(r"\[[^\[\]\n]*\]", " ", lyrics or "").strip()


# ─────────────────────────────────────────────────────────────
#  检查（全部只是提醒）
# ─────────────────────────────────────────────────────────────
CONTRADICTIONS = (("slow", "high-energy"), ("慢", "炸"), ("安静", "激烈"), ("ballad", "dance"))

# 官方 Checklist 里"主段落要带编曲注记"对应的段落前缀
MAIN_SECTION_PREFIXES = ("verse", "chorus", "pre-chorus", "post-chorus", "bridge")


def check_lyrics_self(lyrics: str) -> tuple:
    """只检查歌词自身，不依赖 caption / 时长。"""
    notes, warnings = [], []
    text = lyrics or ""
    if not text.strip():
        notes.append("歌词为空：官方会按纯音乐处理（[Instrumental]）；要唱请补上实词")
        return notes, warnings

    tags = extract_tags(text)
    sections = split_sections(text)
    if not tags:
        warnings.append("没有段落标签：官方用 [Verse 1] / [Chorus] / [Bridge] 描述结构，缺标签编曲会缺少线索")
    else:
        numbered = [tag for tag in tags if re.search(r"\d", tag)]
        notes_count = sum(1 for tag in tags if " - " in tag)
        notes.append(f"段落 {len(sections)} 个、标签 {len(tags)} 个"
                     + ("（含编号，符合官方写法）" if numbered else "（未编号：重复段落建议写 [Verse 2]）"))
        notes.append(f"带编曲注记的段落 {notes_count} / {len(tags)}"
                     "（官方语料里 85% 的标签都带「 - 人声/编制」注记）")
        main_tags = [tag for tag in tags
                     if tag.split(" - ", 1)[0].strip().lower().startswith(MAIN_SECTION_PREFIXES)]
        missing_notes = [tag for tag in main_tags if " - " not in tag]
        if main_tags and missing_notes:
            if notes_count == 0:
                # 官方工作流自带的范例也是纯标签 → 只提示，不当问题报
                notes.append("主段落都是纯标签（官方模板范例同样如此）；想更精细控制谁唱 / 哪里进鼓，"
                             "可加「 - 人声/编制」的短注记")
            elif len(missing_notes) >= 2:
                warnings.append("部分主段落缺编曲注记：" + " ".join(f"[{tag}]" for tag in missing_notes[:4])
                                + "。同一个歌词里有的带了注记、有的没带，建议补齐或统一去掉")
        choruses = [tag for tag in tags if tag.lower().startswith(("chorus", "final chorus", "hook"))]
        verses = [tag for tag in tags if tag.lower().startswith("verse")]
        if len(choruses) == 1 and len(verses) >= 2:
            warnings.append("副歌只出现一次：官方明确「词写一次就唱一次」，重复副歌要把词再写一遍")

    empty = [tag for tag, content in sections if tag and not any(x.strip() for x in content)]
    if empty:
        notes.append("空段落（无实词）：官方就是用它写器乐段 / 独奏：" + " ".join(f"[{tag}]" for tag in empty))

    for tag, content in sections:
        counts = [syllable_count(line) for line in content if line.strip()]
        if len(counts) >= 2:
            notes.append(f"[{tag or '无标签'}] 每行音节 ≈ " + "/".join(str(c) for c in counts))
            if max(counts) - min(counts) >= 6:
                notes.append(f"  ↳ 同段音节差异大（{min(counts)}–{max(counts)}）：过长的行会被唱得赶")

    if text.count("[") != text.count("]"):
        warnings.append("方括号不配对：可能有一个段落标签没闭合")
    return notes, warnings


def check_caption_self(caption: str) -> tuple:
    notes, warnings = [], []
    text = (caption or "").strip()
    if not text:
        warnings.append("caption 为空：官方要求描述必填，空着等于让模型凭歌词猜风格")
        return notes, warnings

    lowered = text.lower()
    if len(text) < 30:
        notes.append(f"caption 只有 {len(text)} 字符，官方范例中位数约 350，描述太短控制力很弱")
    if len(text) > 600:
        notes.append(f"caption {len(text)} 字符，超过官方范例上限区间（约 600），会挤占歌词预算")
    chinese = sum(1 for char in text if _is_cjk(char))
    if chinese > len(text) * 0.3:
        notes.append("caption 里中文较多：官方训练语料以英文为主，英文描述 + 中文歌词最稳")
    for left, right in CONTRADICTIONS:
        if left in lowered and right in lowered:
            warnings.append(f"caption 同时出现「{left}」和「{right}」，互相矛盾的描述会被计划随意取舍")
    if "bpm" in lowered:
        notes.append("caption 里的 BPM 只是建议；要钉住速度请用「ACE 计划」节点")
    return notes, warnings


def check_budget(caption: str, lyrics: str) -> tuple:
    notes, warnings = [], []
    total = len(caption or "") + len(lyrics or "")
    if total > MAX_TEXT:
        warnings.append(f"caption + 歌词 = {total} 字符，超过官方 4096 上限 → **会被静默截断**（截掉歌词末尾）")
    else:
        notes.append(f"caption + 歌词 = {total} / 4096 字符")
    return notes, warnings


def check_cross(caption: str, lyrics: str) -> tuple:
    """跨节点检查：预算 + 纯音乐矛盾 + 语言混用。"""
    notes, warnings = check_budget(caption, lyrics)
    caption_text = (caption or "").lower()
    if sung_text(lyrics) and "instrumental" in caption_text:
        warnings.append("caption 说 instrumental，但歌词里有实词：两者矛盾，模型会二选一")
    if not sung_text(lyrics) and caption_text and "instrumental" not in caption_text:
        notes.append("歌词没有实词：会被当成纯音乐；若要人声请补词，否则建议在 caption 里写 instrumental")
    return notes, warnings


def check_plan_fields(plan_text: str) -> tuple:
    """检查计划里的官方字段写法（只提醒，不阻断）。"""
    notes, warnings = [], []
    text = (plan_text or "").strip()
    if not text:
        notes.append("计划为空：交给模型自己写（等价官方默认）")
        return notes, warnings
    try:
        meta = parse_plan(text)
    except Exception as error:
        warnings.append(f"计划解析失败：{error}")
        return notes, warnings
    if not meta:
        notes.append("计划为空：交给模型自己写")
        return notes, warnings

    bpm = meta.get("bpm")
    if bpm is not None:
        try:
            value = float(bpm)
            if not 0.08 <= value <= 300:
                warnings.append(f"计划 BPM {value} 超出官方范围 0.08–300")
        except (TypeError, ValueError):
            warnings.append(f"计划 BPM 不是数字：{bpm!r}")
    if meta.get("keyscale") not in (None, ""):
        if not re.fullmatch(r"[A-G][#♭]? (major|minor)", str(meta["keyscale"]).strip()):
            warnings.append(f"调性写法不认识：{meta['keyscale']!r}，官方写法是「B♭ major」「F# minor」")
    if meta.get("timesignature") not in (None, ""):
        if str(meta["timesignature"]).strip() not in ("3", "4", "6"):
            warnings.append(f"拍号只支持 3/4/6，收到 {meta['timesignature']!r}")
    if meta.get("language") not in (None, ""):
        if str(meta["language"]).strip().lower() not in VOCAL_LANGUAGES:
            warnings.append(f"语言码 {meta['language']!r} 不在官方词表里（会退化成英文）")
    else:
        warnings.append("计划里没写 language：歌词有实词时，官方 DIT 会直接按英文 en 处理"
                        "（中文 / 日文等歌词请选对应语言）")
    if meta.get("caption"):
        warnings.append("计划里带了 caption：它会覆盖风格节点的 caption，确认是你要的")
    if meta.get("duration") not in (None, ""):
        notes.append("计划里的 duration 会被官方节点的时长强制覆盖（写了也没用）")
    return notes, warnings


# ─────────────────────────────────────────────────────────────
#  预检报告（两段：歌词 / 设定）
# ─────────────────────────────────────────────────────────────
def _status(warnings) -> str:
    return "⚠️ 有待改进" if warnings else "✅ 通过验证"


def _block(title: str, notes, warnings) -> str:
    lines = [f"{title} {_status(warnings)}：" if warnings else f"{title} {_status(warnings)}"]
    if warnings:
        lines += [f"· {item}" for item in warnings]
    for item in notes:
        lines.append(f"· {item}")
    return "\n".join(lines)


def preflight_report(caption: str, lyrics: str, plan: str = "") -> tuple:
    """预检节点用：返回 (报告文本, 是否全部通过)。"""
    lyric_notes, lyric_warnings = check_lyrics_self(lyrics)

    set_notes, set_warnings = [], []
    for notes, warnings in (check_caption_self(caption), check_cross(caption, lyrics), check_plan_fields(plan)):
        set_notes += notes
        set_warnings += warnings

    text = "\n\n".join([
        "【ACE 预检】",
        _block("歌词", lyric_notes, lyric_warnings),
        _block("设定", set_notes, set_warnings),
    ])
    return text, not lyric_warnings and not set_warnings
