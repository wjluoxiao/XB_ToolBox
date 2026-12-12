"""生成 libs/ace_music_sources.py（官方 / 社区标签来源表）

判定规则（与节点 tooltip 一致）：
    英文措辞**原样出现**在官方文档（docs/PROMPTING.md 等）或官方 200 条
    acemusic/data/examples.json 语料里 → "官方"，否则 → "社区"。

用法：
    python tools/_gen_ace_sources.py [官方仓库路径]
默认官方仓库路径：D:\\AI_JZL\\ACE-Music-V1-Flash-main
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "libs" / "ace_music_examples.json"
TARGET = ROOT / "libs" / "ace_music_sources.py"
DEFAULT_DOCS = Path(r"D:\AI_JZL\ACE-Music-V1-Flash-main")

TERMS = [
    # 乐器
    "acoustic guitar", "electric guitar", "distorted guitar", "clean electric guitar", "banjo",
    "pedal steel guitar", "fiddle", "strings", "cello", "piano", "electric piano", "organ",
    "synth pads", "analog synth", "arpeggio", "electric bass", "upright bass", "808", "drums",
    "brushed drums", "drum machine", "percussion", "brass", "saxophone", "trumpet", "flute",
    "harmonica", "guzheng", "erhu", "dizi", "pipa", "oud", "sitar", "shakuhachi", "taiko",
    "accordion", "choir pads",
    # 人声
    "female vocal", "male vocal", "soft female vocal", "warm vocal", "soulful vocal", "deep vocal",
    "powerful vocal", "expressive vocal", "gospel", "choir", "spoken word", "ad-libs", "duet vocals",
    "child vocal", "rap vocal", "breathy vocal", "husky vocal", "ethereal vocal", "smooth vocal",
    "raspy vocal",
    # 情绪
    "warm", "uplifting", "melancholic", "nostalgic", "dreamy", "dark", "energetic", "romantic",
    "peaceful", "epic", "hopeful", "playful", "intimate", "groovy", "confident", "mysterious",
    # 制作
    "clean modern", "lo-fi", "live", "spacious", "vintage", "minimal", "raw", "polished",
    "wide spacious", "dense",
    # 速度
    "bpm",
    # 纯音乐
    "instrumental",
]


def collect_text(docs_root: Path) -> str:
    parts = []
    if docs_root.exists():
        for name in ("PROMPTING.md", "HOW_IT_WORKS.md", "API.md", "COVER.md"):
            path = docs_root / "docs" / name
            if path.exists():
                parts.append(path.read_text(encoding="utf-8", errors="ignore"))
        skill = docs_root / "skills" / "acemusic" / "SKILL.md"
        if skill.exists():
            parts.append(skill.read_text(encoding="utf-8", errors="ignore"))
    return "\n".join(parts).lower()


def main() -> int:
    docs_root = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_DOCS
    examples = json.loads(EXAMPLES.read_text(encoding="utf-8"))
    corpus = " ".join(item["caption"] for item in examples).lower()
    docs = collect_text(docs_root)

    lines = [
        '"""官方 / 社区标签来源表（由 tools/_gen_ace_sources.py 生成，勿手改）',
        "",
        "判定：英文措辞原样出现在官方文档或官方 200 条语料里 → 官方；否则 → 社区。",
        '"""',
        "",
        "SOURCE = {",
    ]
    official = 0
    for term in TERMS:
        source = "官方" if (term in corpus or term in docs) else "社区"
        official += source == "官方"
        lines.append(f'    "{term}": "{source}",')
    lines += ["}", ""]
    TARGET.write_text("\n".join(lines), encoding="utf-8", newline="\n")
    print(f"wrote {TARGET} ({len(TERMS)} terms, {official} official, {len(TERMS) - official} community)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
