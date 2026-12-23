# -*- coding: utf-8 -*-
"""@引用 → 官方 ref2va 标签的确定性编译层（短剧创作 / 导演台共用）。

设计目标：把「选素材」留给 LLM（只有它知道这一段剧情里有谁），
把「排序 / 配额 / 编号 / slots JSON」全部交给代码。这样
`<Picture N>` 与调度 slots 永远同源，物理上不可能错位。

LLM 输出（编译前）::

    **场景**: @场景A
    **角色**: @角色A、@角色B
    ===H3_PROMPT===
    subject_definitions:
    <Subject 1> 是 @场景A 中的月夜竹林。
    <Subject 2> 是 @角色A 中的张伟。
    <Audio 1> 是 <Subject 2> 的音色参考，取自 @音色A。
    ...
    ===SCENE_INSTRUCTION===   ← 不写，由本模块生成

编译后::

    **场景**: 月夜竹林
    **角色**: 张伟、小雨
    ===H3_PROMPT===
    subject_definitions:
    <Subject 1> 是 <Picture 1> 中的月夜竹林。
    <Subject 2> 是 <Picture 2> 中的张伟。
    <Audio 1> 是 <Subject 2> 的音色参考，取自 <Audio 1>。
    ...
    ===SCENE_INSTRUCTION===
    {"slots":["场景:场景A","角色:角色A","角色:角色B"]}

约定：
  · 槽位名 = 用户在「参考素材管理」里定的名字（角色A / 场景B / 音色C…）。
  · 每类独立编号：图片 1..9、视频 1..3、音频 1..3（官方编码上限）。
  · 超限直接报错（不静默截断），错误在整片编译完后一次性抛出。
  · 文本里完全没有 @引用 时视为「已编译剧本」，原样透传（兼容老剧本与手工编辑）。
"""
import json
import re

IMAGE, VIDEO, AUDIO = "image", "video", "audio"

# 官方参考编码上限（MiniMaxH3ReferenceToVideo）
LIMITS = {IMAGE: 9, VIDEO: 3, AUDIO: 3}

# 槽位名前缀 → 类别
_SLOT_KIND = {
    "场景": IMAGE, "角色": IMAGE, "道具": IMAGE, "分镜": IMAGE, "其他": IMAGE,
    "视频": VIDEO,
    "音色": AUDIO, "配乐": AUDIO, "念白": AUDIO, "音频": AUDIO, "音效": AUDIO, "音乐": AUDIO,
}

# slots JSON 里的「类型:」前缀（图片类用它自己的类型，视频/音频是固定前缀）
_JSON_TYPE = {IMAGE: None, VIDEO: "视频", AUDIO: "音频"}

_TYPE_PRIORITY = {"角色": 0, "场景": 1, "道具": 2, "分镜": 3, "其他": 4}

_BLOCK_RE = re.compile(r"\[SHOT_START\].*?\[SHOT_END\]", re.S)
# 旧的调度指令块（重新生成前先剥掉，避免重复）
_INSTR_RE = re.compile(
    r"===(?:SCENE|VIDEO|AUDIO)_INSTRUCTION===[^\n]*\n(?:[^\n]*\n)?", re.S)

_HEAD_END = "===H3_PROMPT==="


def slot_type(slot):
    """「角色A」→「角色」；认不出来返回 ""。"""
    s = str(slot or "").strip()
    for prefix in sorted(_SLOT_KIND, key=len, reverse=True):
        if s.startswith(prefix):
            return prefix
    return ""


def slot_kind(slot):
    """槽位名 → image / video / audio；认不出来返回 ""。"""
    return _SLOT_KIND.get(slot_type(slot), "")


def _json_type(slot):
    kind = slot_kind(slot)
    fixed = _JSON_TYPE.get(kind)
    return fixed or slot_type(slot)


def normalize_marks(text):
    """统一 @ 的全角/半角与前后空格：`＠ 角色A` → `@角色A`。"""
    return re.sub(r"[＠@]\s*", "@", str(text or ""))


def ref_pattern(slot_names):
    """按「已知槽位名」构造 @引用正则（长名优先，避免前缀被截断）。"""
    names = sorted({str(n).strip() for n in (slot_names or []) if str(n).strip()},
                   key=len, reverse=True)
    if not names:
        return None
    body = "|".join(re.escape(n) for n in names)
    # 后面紧跟英数时不算引用（@角色AB 不匹配 角色A）；中文紧邻是允许的（@角色A的…）
    return re.compile(r"@(" + body + r")(?![A-Za-z0-9])")


def has_refs(text, pat):
    return bool(pat is not None and pat.search(str(text or "")))


_REF_RUN_RE = re.compile(r"@([^\s@，。；、,.;:：！？!?（）()\[\]【】\n]+)")


def normalize_ref_names(text, meta):
    """把 `@素材名`（如 @孙悟空）纠正成 `@槽位名`（@角色A）。

    LLM 偶尔会直接写素材名 —— 素材名在库里唯一时可以直接翻译；重名时保持原样，
    交给后面的「未知引用」检查报错，绝不猜。
    """
    idx = {}
    for slot, m in (meta or {}).items():
        nm = str((m or {}).get("name") or "").strip()
        if not nm:
            continue
        idx[nm] = None if nm in idx else slot

    def _repl(m):
        token = m.group(1)
        slot = idx.get(token)
        return "@" + slot if slot else m.group(0)

    return _REF_RUN_RE.sub(_repl, str(text or ""))


def normalize_ref_aliases(text, meta):
    """把「前缀写错、字母对」的 `@引用` 纠正成库里真实的槽位名。

    典型场景：LLM 看到示例里的 `@音色A` 就照写，但用户那条音频的类型是「音效/其他」，
    真实槽位叫 `@音频A`。只要同字母、同类别（图片/视频/音频）的唯一候选存在就纠正；
    多个候选时保持原样，交给「未知引用」检查报错 —— 绝不猜。

    返回 (新文本, [(写错的, 纠正成), ...])。
    """
    known = set((meta or {}).keys())
    by_letter = {}
    for slot in known:
        kind = slot_kind(slot)
        letter = slot[len(slot_type(slot)):]
        if kind and letter:
            by_letter.setdefault((kind, letter), []).append(slot)

    fixes = []

    def _fix(m):
        token = m.group(1)
        if token in known:
            return m.group(0)
        mm = re.match(r"^([^\x00-\x7F]+)([A-Z])$", token)      # 中文前缀 + 单个大写字母
        if not mm:
            return m.group(0)
        kind = _SLOT_KIND.get(mm.group(1))
        if not kind:
            return m.group(0)
        cands = by_letter.get((kind, mm.group(2))) or []
        if len(cands) != 1:
            return m.group(0)
        if (token, cands[0]) not in fixes:      # 同一处写错多次只报一次
            fixes.append((token, cands[0]))
        return "@" + cands[0]

    return _REF_RUN_RE.sub(_fix, str(text or "")), fixes


def find_unknown_refs(text, meta, pat):
    """找出文本里没被识别的 @引用（素材库里不存在 / 类型前缀写错）。"""
    known = set((meta or {}).keys())
    out = []
    for m in _REF_RUN_RE.finditer(str(text or "")):
        token = m.group(1)
        if token in known:
            continue
        if pat is not None and re.fullmatch(pat.pattern[1:], "@" + token):
            continue
        out.append("@" + token)
    return sorted(set(out))


def _priority(slot, meta):
    """排序键：按槽位类型（角色 → 场景 → 道具 → 分镜 → 其他，与 _SLOT_TYPE_ORDER 一致），最后按首次出现位置。"""
    return _TYPE_PRIORITY.get(slot_type(slot), 9)


def _first_positions(text, pat):
    """{槽位名: 首次出现位置}。"""
    out = {}
    if pat is None:
        return out
    for m in pat.finditer(text):
        out.setdefault(m.group(1), m.start())
    return out


def _strip_instructions(block):
    """去掉（可能存在的）旧调度指令块，最后统一由本模块重新生成。"""
    return _INSTR_RE.sub("", block)


def _split_head(block):
    """分段块 → (分段信息头, 正文). 找不到 ===H3_PROMPT=== 时头为空。"""
    i = block.find(_HEAD_END)
    if i < 0:
        return "", block
    return block[:i], block[i:]


def _seg_title(block, fallback):
    m = re.search(r"###\s*(Video[_\s]*\d+)", block)
    if m:
        return re.sub(r"[_\s]+", "_", m.group(1)).replace("Video_", "Video_")
    return fallback


_AUDIO_DUP_RE = re.compile(r"^(<Audio (\d+)>.*)$")


def _dedupe_audio_line(line, kind_tag):
    """`<Audio 1> 是 <Subject 2> 的音色参考，取自 <Audio 1>` → 去掉行内重复的「取自 <Audio N>」。"""
    if kind_tag != "Audio":
        return line
    m = _AUDIO_DUP_RE.match(line)
    if not m:
        return line
    return re.sub(rf"[，,]?\s*(?:取自|from)\s*<Audio {m.group(2)}>", "", line)


def _drop_unknown_refs(block, unknowns):
    """丢弃引用了「素材库里不存在的槽位」的标记（LLM 幻觉，如库里只有音色A/B 却写了 @音色C）。

    · 整行以该引用开头（音频/视频定义行 `@音色C 是 <Subject 3> 的音色参考`）→ 整行删掉；
    · 其它位置只删 `@xxx` 本身，保留句子其余文字（句子照样成立，只是不再引用素材）。
    """
    pats = [re.escape(str(u).lstrip("@")) for u in (unknowns or []) if str(u)]
    if not pats:
        return block
    joined = "|".join(pats)
    head_re = re.compile(r"^\s*@(?:" + joined + r")(?![A-Za-z0-9])")
    tok_re = re.compile(r"@(?:" + joined + r")(?![A-Za-z0-9])")
    out = []
    for ln in str(block or "").splitlines():
        if head_re.match(ln):
            continue
        if not tok_re.search(ln):
            out.append(ln)
            continue
        ln = tok_re.sub("", ln)
        ln = re.sub(r"[、,，]\s*(?=[、,，]|$)", "", ln)   # 删标记后留下的孤立顿号
        ln = re.sub(r"[（(]\s*[）)]", "", ln)             # 删空的括号
        out.append(re.sub(r"\s{2,}", " ", ln).rstrip())
    return "\n".join(out)


def story_mentions(name, story):
    """素材名是否在**用户故事原文**里出现过（2 字以上子串命中即算相关）。

    用来拦「素材库里有、但故事根本没写到」的素材被 LLM 硬塞进画面
    （典型：故事只写菜园晒太阳，LLM 却给兔子加了一把刀并 @引用）。
    故事文本为空时不判定（返回 True），避免误杀。
    """
    n = str(name or "").strip()
    s = str(story or "")
    if not n or not s:
        return True
    if n in s:
        return True
    for size in range(len(n) - 1, 1, -1):
        for i in range(0, len(n) - size + 1):
            if n[i:i + size] in s:
                return True
    # 单字兜底：宁可留着，也不能误删故事里确实用到的角色/场景/道具
    return any(ch in s for ch in n)


_DIALOGUE_RE = re.compile(r"<d>(.*?)</d>", re.S)


def find_repeated_dialogue(script):
    """全片统计 <d>…</d>，返回 {台词: 出现次数}（只含出现 >1 次的）。

    原文有 N 句台词，生成结果里就该正好 N 次；同一句被挂到多个 [Shot N]
    或跨段重演，会让模型把同一句念好几遍。
    """
    counts = {}
    for m in _DIALOGUE_RE.finditer(str(script or "")):
        t = re.sub(r"\s+", " ", m.group(1)).strip()
        if t:
            counts[t] = counts.get(t, 0) + 1
    return {t: c for t, c in counts.items() if c > 1}


def compile_block(block, meta, pat, label="", story=""):
    """编译单个分段块。

    meta: {槽位名: {"name": 素材名, "type": 类型, "kind": image/video/audio, ...}}
    pat:  ref_pattern() 的结果
    story: 用户故事原文；非空时剔除「故事里完全没提到」的素材引用（所见即所得）
    返回 (新块, 报告 dict, 错误 list[str])
    """
    errors = []
    report = {"label": label, "slots": {IMAGE: [], VIDEO: [], AUDIO: []},
              "names": {IMAGE: [], VIDEO: [], AUDIO: []}}

    if pat is None or not pat.search(block):
        return block, report, errors

    # ①0 未知 @引用（LLM 幻觉出的槽位）→ 先丢弃，避免污染后面的 head/body 解析。
    #    注意：**超配额**仍然硬报错中止；只有「库里根本没有这个槽位」才静默丢弃（记警告）。
    _unknown = find_unknown_refs(block, meta, pat)
    if _unknown:
        block = _drop_unknown_refs(block, _unknown)
        report["dropped"] = list(_unknown)

    # ①0b 素材库里有、但故事原文根本没写到的素材 → 视为「无中生有」，一并丢弃。
    #     所见即所得：素材库是「可用清单」，不是「必用清单」。
    if story:
        _irrelevant = []
        for slot in set(pat.findall(block)):
            if slot in (_unknown or []):
                continue
            nm = (meta.get(slot) or {}).get("name") or slot
            if not story_mentions(nm, story):
                _irrelevant.append(slot)
        if _irrelevant:
            block = _drop_unknown_refs(block, _irrelevant)
            report["irrelevant"] = [f"{s}（{(meta.get(s) or {}).get('name') or s}）"
                                    for s in _irrelevant]
        if not pat.search(block):
            return block, report, errors

    body_raw = _strip_instructions(block)
    head, body = _split_head(body_raw)

    # ① 引用去重：在「整块（分段信息头 + 正文）」上统一算首次出现位置，
    #    不能分别算 head/body 的位置再比较 —— 两个坐标系起点不同，排序会乱。
    pos_all = _first_positions(body_raw, pat)
    pos_body, pos_head = pos_all, {}
    all_slots = sorted(pos_all.keys(), key=lambda s: pos_all[s])

    buckets = {IMAGE: [], VIDEO: [], AUDIO: []}
    for slot in all_slots:
        kind = slot_kind(slot) or (meta.get(slot) or {}).get("kind") or ""
        if kind not in buckets:
            errors.append(f"{label}引用了认不出类型的「@{slot}」"
                          f"（槽位名前缀必须是 角色/场景/道具/分镜/视频/音色/配乐/念白/音频）")
            continue
        buckets[kind].append(slot)

    # ② 排序：槽位类型优先级 → 首次出现位置
    for kind in buckets:
        def key(s, _k=kind):
            return (_priority(s, meta), pos_all.get(s, 10 ** 6))
        buckets[kind].sort(key=key)

    # ③ 配额检查（硬报错，不截断）
    for kind in (IMAGE, VIDEO, AUDIO):
        n, cap = len(buckets[kind]), LIMITS[kind]
        # 超限也照样记进报告：日志里能直接看到「图 12/9 ⚠️ 是哪 12 个」
        report["slots"][kind] = list(buckets[kind])
        report["names"][kind] = [(meta.get(s) or {}).get("name") or s for s in buckets[kind]]
        if n > cap:
            names = "、".join("@" + s for s in buckets[kind])
            cn = {IMAGE: "图片", VIDEO: "视频", AUDIO: "音频"}[kind]
            errors.append(f"{label}{cn} {n} 条，超过官方编码上限 {cap} 条\n"
                          f"      引用：{names}")

    if errors:
        return block, report, errors

    # ④ 编号
    numbers = {}
    for kind in (IMAGE, VIDEO, AUDIO):
        for i, slot in enumerate(buckets[kind], 1):
            numbers[slot] = (kind, i)

    def label_of(slot):
        kind, i = numbers[slot]
        return {IMAGE: f"<Picture {i}>", VIDEO: f"<Video {i}>",
                AUDIO: f"<Audio {i}>"}[kind]

    def name_of(slot):
        return (meta.get(slot) or {}).get("name") or slot

    # ⑤ 回写：分段信息头换成素材名（给人看），正文换成官方标签
    new_head = pat.sub(lambda m: name_of(m.group(1)), head) if head else head
    new_body = pat.sub(lambda m: label_of(m.group(1)), body)

    # ⑤b 去掉行内重复的音频标签（LLM 常写「…音色参考，取自 <Audio N>」）
    new_body = "\n".join(_dedupe_audio_line(ln, "Audio" if "<Audio" in ln else "")
                          for ln in new_body.splitlines())

    # ⑥ 生成三个调度指令块（代码写，格式绝对正确）
    tail = []
    for kind, tag in ((IMAGE, "SCENE"), (VIDEO, "VIDEO"), (AUDIO, "AUDIO")):
        slots = [f"{_json_type(s)}:{s}" for s in buckets[kind]]
        tail.append(f"==={tag}_INSTRUCTION===\n"
                    + json.dumps({"slots": slots}, ensure_ascii=False,
                                 separators=(",", ":")))
    joined = new_head + new_body.rstrip()
    if not joined.endswith("[SHOT_END]"):
        joined = joined + "\n[SHOT_END]"
    block_out = joined[:-len("[SHOT_END]")].rstrip() + "\n\n" + "\n\n".join(tail) + "\n[SHOT_END]"

    # ⑦ 校验：正文里的每个标签都必须落在本次编号范围内
    for kind, tag in ((IMAGE, "Picture"), (VIDEO, "Video"), (AUDIO, "Audio")):
        used = [int(x) for x in re.findall(rf"<{tag} (\d+)>", new_body)]
        if used and max(used) > len(buckets[kind]):
            errors.append(f"{label}正文引用了 <{tag} {max(used)}>，"
                          f"但本段只分配了 {len(buckets[kind])} 条 {tag} 参考（编号应 ≤ {len(buckets[kind])}）")
    if errors:
        return block, report, errors
    return block_out, report, errors


def compile_script(text, meta, tag="短剧创作", limits=None, log=None, story=""):
    """整片编译：把每段的 @槽位名 换成官方标签，并生成三个调度指令块。

    返回 (新剧本, 报告 list, 错误 list)。错误非空时调用方应直接中止（别进编码）。
    文本里没有任何 @引用 → 视为已编译剧本，原样返回（report=[]）。
    story 非空时：剔除「故事原文没写到」的素材引用（防止 LLM 从素材库里随便抓道具/场景）。
    """
    src, alias_fixes = normalize_ref_aliases(normalize_ref_names(normalize_marks(text), meta), meta)
    if alias_fixes and log:
        for bad, good in alias_fixes:
            log(f"[JZL-{tag}] ℹ️ 槽位名自动纠正：@{bad} → @{good}"
                f"（音频前缀按素材类型而定，请以素材说明里的槽位名为准）")
    pat = ref_pattern(list((meta or {}).keys()))
    if not has_refs(src, pat):
        # 没有 @引用：可能是已编译剧本，也可能 LLM 写了素材库里不存在的槽位
        unknown = find_unknown_refs(src, meta, pat)
        if unknown:
            return str(text or ""), [], [
                "剧本里引用了素材库中不存在的槽位：" + "、".join(unknown)
                + "\n      请检查「参考素材管理」里的槽位名，或确认模型是否写错了类型前缀"
            ]
        return str(text or ""), [], []

    reports, errors = [], []
    idx = 0

    def _one(m):
        nonlocal idx
        idx += 1
        blk = m.group(0)
        label = f"第 {idx} 段「{_seg_title(blk, f'Video_{idx:03d}')}」："
        new_blk, rep, errs = compile_block(blk, meta, pat, label=label, story=story)
        rep["index"] = idx
        reports.append(rep)
        errors.extend(errs)
        return new_blk

    out = _BLOCK_RE.sub(_one, src)

    # 块外残留的 @引用（视觉锚点表/状态账本里偶尔会写）→ 换成素材名，不参与调度
    if pat is not None:
        out = pat.sub(lambda m: (meta.get(m.group(1)) or {}).get("name") or m.group(1), out)
    return out, reports, errors


def meta_from_slot_assets(slot_to_asset):
    """{槽位名: {name, type, kind, asset}} ← 由「槽位名 → 资产名」反推。

    导演台（nodes_asset_manager）手里只有 slot_to_asset（值形如「图片1 场景 月夜竹林」），
    用它构造最小 meta 就能复用同一套编译层（排序按槽位名前缀）。
    """
    meta = {}
    for slot, asset in (slot_to_asset or {}).items():
        s = str(slot or "").strip()
        if not s:
            continue
        parts = str(asset or "").split()
        typ = parts[1] if len(parts) > 1 else slot_type(s)
        if len(parts) > 2:
            name = " ".join(parts[2:])
        elif parts:
            name = parts[-1]
        else:
            name = s
        meta[s] = {"slot": s, "type": typ, "kind": slot_kind(s), "name": name,
                   "asset": asset, "desc": ""}
    return meta


def format_report(reports, tag="短剧创作"):
    """把编译结果压成几行日志（每段用量 + 被谁占用）。"""
    if not reports:
        return []
    lines = []
    for rep in reports:
        parts = []
        for kind, cn in ((IMAGE, "图"), (VIDEO, "视频"), (AUDIO, "音频")):
            n, cap = len(rep["slots"][kind]), LIMITS[kind]
            flag = " ⚠️" if n > cap else ""
            parts.append(f"{cn} {n}/{cap}{flag}")
        detail = []
        for kind, cn in ((IMAGE, "图"), (VIDEO, "视频"), (AUDIO, "音频")):
            if rep["slots"][kind]:
                detail.append(f"{cn}=" + "、".join(rep["slots"][kind]))
        lines.append(f"[JZL-{tag}]   {rep.get('label', '')}".rstrip()
                     + " ｜ ".join(parts)
                     + (("  ← " + " / ".join(detail)) if detail else ""))
    return lines


_OVER_LIMIT = "超过官方编码上限"


def format_errors(errors, meta=None):
    """错误清单 → 一段可读的处置建议（超限 / 引用错误分开给建议）。"""
    if not errors:
        return ""
    over = any(_OVER_LIMIT in e for e in errors)
    if over:
        head = ("❌ 参考素材超出官方编码上限，已中止（未进入编码，不浪费显存）\n"
                "  官方上限：图片 9 / 视频 3 / 音频 3\n\n")
    else:
        head = "❌ 参考素材引用有误，已中止（未进入编码，不浪费显存）\n\n"
    parts = [head + "\n".join("  " + e for e in errors)]
    if meta:
        parts.append("  当前可用槽位：" + "、".join("@" + s for s in sorted(meta)))
    if over:
        parts.append("  处置建议：\n"
                     "    · 图片超限 → 去掉本段不参与画面的参考图，或把该段拆成两段\n"
                     "    · 视频超限 → 只保留本段真正需要的运镜/动作参考\n"
                     "    · 音频超限 → 减少本段开口人数，或把配乐/念白改成纯文本描述")
    parts.append("  共 %d 处问题，修好后重新运行。" % len(errors))
    return "\n".join(parts)
