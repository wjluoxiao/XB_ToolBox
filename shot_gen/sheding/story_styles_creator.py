# MiniMax-H3 故事风格设定
# =========================
# 风格为「叙事重心谱系」：忠于用户剧情，只决定哪些内容占更多镜头/时长/扩写比例。
# 真实来源 = skills/jzl_creator/style/*.md（短剧创作专用；每个文件一个内置风格，文件名去数字前缀即下拉选项）。
# 用户导入的自定义风格存 <ComfyUI user>/jzl_skills_creator/style/*.md，由 skills_loader_creator 管理，
# 只在节点面板「自定义 skill」模式下可选，不混进内置下拉（避免旧工作流选项漂移）。
# 直接修改 .md 文件，重启 ComfyUI 或重新加载工作流即可生效。

import os as _os
import re as _re

# 短剧创作专用风格目录（skills/jzl_creator/style，与其它节点的 skill 目录完全隔离）
_STYLES_DIR = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))),
                          "skills", "jzl_creator", "style")

# ── 最小兜底（仅当 styles/ 目录不存在或无 .md 时使用，避免下拉为空）──
_FALLBACK = {
    "热血战斗": "动作重心：招式/对抗/打击反馈占最大篇幅，忠于剧情。",
    "悬疑惊悚": "悬念重心：信息差/伏笔/压迫感放大，忠于剧情。",
    "温馨日常": "情感重心：微动作/表情/语气/留白为镜头中心，忠于剧情。",
    "甜宠爽文": "反差爽点重心：揭晓/围观反应/浪漫时刻占最多篇幅，忠于剧情。",
    "宏大奇观": "世界奇观重心：环境/设定细节与角色「看见」占最多篇幅，忠于剧情。",
    "乡土喜乐": "喜剧重心：误会/夸张肢体/围观哄笑节奏欢快，忠于剧情。",
    "歌神舞台": "音乐节拍重心：表演/灯光/观众反应跟节拍，忠于剧情。",
}


# 已退役的风格名：「禁用风格」的职责已由 skill「01-提示词生成-不带风格」承担，md 已删除。
# 旧工作流里若仍存着这些名字，一律视为「不注入风格层」（resolve_style 返回空串），
# 绝不把字面量当规则文本注入；同时也是目录黑名单，防止覆盖式安装的残留文件冒回下拉。
RETIRED_STYLE_NAMES = {"禁用风格"}

# 旧工作流兼容 + 脏文件过滤：2026-09-07 风格 19→7 合并后，把已删除的旧风格名映射到合并后的新风格
# （使保存了旧风格名的旧工作流仍能取到新风格全文）。这些旧名同时是「styles/ 目录脏文件黑名单」：
# 升级后若旧 md 未删干净（覆盖式安装的常见残留），会自动忽略，避免下拉出现已废弃的老风格。
LEGACY_STYLE_MAP = {
    "古风武侠": "热血战斗",
    "修仙问道": "热血战斗",
    "悬疑推理": "悬疑惊悚",
    "恐怖惊悚": "悬疑惊悚",
    "谍战风云": "悬疑惊悚",
    "黑色电影": "悬疑惊悚",
    "历史权谋": "悬疑惊悚",
    "都市情感": "温馨日常",
    "校园青春": "温馨日常",
    "田园种田": "温馨日常",
    "奇幻冒险": "宏大奇观",
    "科幻未来": "宏大奇观",
    "末日废土": "宏大奇观",
    "霸总甜宠": "甜宠爽文",
    "逆袭打脸": "甜宠爽文",
    "穿越重生": "甜宠爽文",
    "乡村喜剧": "乡土喜乐",
}


def _load_styles_from_dir(lang="zh"):
    """读取内置风格目录；文件名去数字前缀即风格名。

    · lang="zh" → skills/style/*.md
    · lang="en" → skills/style/en/*.md（英文译文；缺译文时由 resolve_style 回退中文）
    已废弃的旧风格名（LEGACY_STYLE_MAP 的键）会被跳过——即使升级时旧 md 未删干净，
    下拉也不会再出现这些老风格（兼容覆盖式安装的残留文件）。"""
    styles = {}
    base = _os.path.join(_STYLES_DIR, "en") if str(lang or "").lower().startswith("en") else _STYLES_DIR
    if not _os.path.isdir(base):
        return styles
    names = [n for n in _os.listdir(base) if n.endswith(".md")]
    names.sort()
    for name in names:
        key = _re.sub(r"^\d+[-_]\s*", "", name[:-3]).strip()
        if not key or key in LEGACY_STYLE_MAP or key in RETIRED_STYLE_NAMES:  # 跳过空名、已废弃旧风格与退役风格
            continue
        try:
            with open(_os.path.join(base, name), encoding="utf-8") as _f:
                styles[key] = _f.read().strip()
        except Exception:
            continue
    return styles


STORY_STYLES = _load_styles_from_dir("zh") or dict(_FALLBACK)
STORY_STYLES_EN = _load_styles_from_dir("en")      # 可能为空（未放译文时由 resolve_style 回退中文）


def resolve_style(name, lang="zh"):
    """按风格名取风格全文；旧名自动映射到合并后的新风格。

    lang="en" 且存在英文译文时返回英文版，否则回退中文原文。
    空名 / 已退役名（「禁用风格」）返回空串 = 本段不注入风格层。
    """
    is_en = str(lang or "").lower().startswith("en")
    table = STORY_STYLES_EN if (is_en and STORY_STYLES_EN) else STORY_STYLES
    key = str(name or "").strip()
    if not key or key in RETIRED_STYLE_NAMES:
        return ""
    if key in table:
        return table[key]
    mapped = LEGACY_STYLE_MAP.get(key)
    if mapped and mapped in table:
        return table[mapped]
    # 英文表缺这一项 → 回退回中文（正常风格仍可用，不会变成空）
    if table is not STORY_STYLES and key in STORY_STYLES:
        return STORY_STYLES[key]
    # 目录里已经没有这个风格（文件被删/改名）→ 返回空串 = 本段不注入风格层。
    # 绝不把风格名字面量当规则文本注入（那是脏提示词）。
    return ""


# ── 下拉显示标签（前端 combo getOptionLabel 使用）────────────────────────
# 纯文件驱动：备注从每个风格 md 里那行 `> 适合 …` 现读，**不在代码里写死**。
# 新增一个 style/08-xxx.md 只要写上 `> 适合 …`，下拉立刻带上备注；删掉文件它就消失。
_SUIT_RE = _re.compile(r"^>\s*适合\s*(.+)$")


def style_suits(name):
    """从风格 md 里读 `> 适合 …` 那行（去掉前缀）；没有则返回空串。"""
    text = STORY_STYLES.get(str(name or "").strip(), "")
    if not text:
        text = STORY_STYLES_EN.get(str(name or "").strip(), "")
    for line in str(text or "").splitlines():
        m = _SUIT_RE.match(line.strip())
        if m:
            return m.group(1).strip()
    return ""


def style_label(name):
    """风格短名 → 下拉显示文本；备注现取自 md，查不到备注就只显示名字。"""
    key = str(name or "").strip()
    if not key:
        return name
    suits = style_suits(key)
    return f"{key}（适合 {suits}）" if suits else key


def style_labels():
    """{风格名: 显示文本}，全部由目录扫描结果现算（前端下拉备注用）。"""
    return {k: style_label(k) for k in STORY_STYLES}

