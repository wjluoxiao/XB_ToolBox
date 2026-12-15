/**
 * XB-BOX - 🎵 ACE 歌词 — 前端面板
 * ============================================================
 * 节点：XB_AceLyrics（后端 nodes_audio/nodes_ace_lyrics.py）
 *
 * 面板功能：
 *   · 三种插入模式：只插标签 / 标签+注记 / 只插注记（蓝色选中态）
 *   · 段落标签（显示「[中文]English」，插入只取 English）
 *   · 常用编曲注记（官方 200 条语料里的破折号写法，带中文含义）
 *   · 面板字号 A− / A+ 与界面缩放 − / +（偏好记在 localStorage，Ctrl/⌘+滚轮也可）
 *
 * 官方规范（docs/PROMPTING.md）：
 *   `[Chorus - Full Band, Stacked Harmonies]` 破折号后是编曲注记，这就是训练语料的标注方式；
 *   官方 Checklist 要求主段落带短注记；词写一次就唱一次。
 *
 * ⚠️ Nodes 2.0：`widget.element / inputEl` 可能是**已脱离文档**的旧元素，
 *    真正显示的是 Vue 组件渲染的 textarea。定位 / 写入都必须走
 *    `[data-node-id="…"]` 里的活 textarea，否则读不到光标（会退化成插到末尾）。
 */

import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";

const NODE_TYPE = "XB_AceLyrics";
const TEXT_WIDGET = "lyrics_text";
const PICKER_ID = "xb-ace-lyrics-picker";

const LS_MODE = "xb_ace_lyrics_mode";
const LS_FONT = "xb_ace_lyrics_font";
const LS_UI = "xb_ace_lyrics_ui";

const MODES = [
    { id: "tag", label: "只插标签", tip: "点标签 → 在光标处插入 [Chorus]（不换行）" },
    { id: "tag_note", label: "标签 + 注记", tip: "先点标签选中，再点注记 → 插入 [Chorus - Full Band, …]" },
    { id: "note", label: "只插注记", tip: "把光标放在已有标签后面（如 [Chorus|]），点注记 → 插入「 - Full Band, …」" },
];

/** 节点 id → 最近一次聚焦的 textarea（点面板按钮时输入框会失焦） */
const lastByNode = new Map();

/**
 * 节点 id → 用户最后一次把光标放在输入框里的位置 {start, end}。
 * 用 document 级事件代理（而不是绑在 textarea 上）：Nodes 2.0 会重建整个 DOM，
 * 绑在旧元素上的监听会失效 —— 这正是"又跑到末尾去"的根因。
 */
const caretByNode = new Map();

function recordCaretFromElement(el) {
    if (!el || el.tagName !== "TEXTAREA") return;
    if (document.activeElement !== el) return;          // 只采信用户真在输入框里的光标
    const holder = el.closest?.("[data-node-id]");
    const id = holder?.getAttribute?.("data-node-id");
    if (!id) return;
    lastByNode.set(String(id), el);
    caretByNode.set(String(id), { start: el.selectionStart, end: el.selectionEnd });
}

for (const type of ["pointerup", "mouseup", "keyup", "select"]) {
    document.addEventListener(type, (event) => recordCaretFromElement(event.target), true);
}
document.addEventListener("selectionchange", () => {
    const el = document.activeElement;
    if (el && el.tagName === "TEXTAREA") recordCaretFromElement(el);
});
document.addEventListener("focusin", (event) => {
    const el = event.target;
    if (!el || el.tagName !== "TEXTAREA") return;
    const holder = el.closest?.("[data-node-id]");
    const id = holder?.getAttribute?.("data-node-id");
    lastByNode.set(id ? String(id) : "__any__", el);
}, true);

// 注记中文兜底表：后端未重启时 /xb_toolbox/ace_music 仍返回纯字符串数组，
// 这里按英文注记补中文，保证面板始终可读（后端重启后会优先用 payload 里的 label）。
const NOTE_CN = {
    "Male Vocal": "男声", "Female Vocal": "女声", "Male & Female Vocals": "男女声",
    "Male & Female Duet": "男女对唱", "Duet, Layered Harmonies": "对唱·叠层和声",
    "Stacked Harmonies": "叠层和声", "Layered Harmonies": "分层和声",
    "Gang Harmonies": "群唱和声", "Soft Female Vocal": "柔美女声",
    "Soft Vocal": "轻柔人声", "Restrained Vocals": "克制人声",
    "Whispered Female Vocal": "耳语女声", "Ad-Libs": "即兴伴唱",
    "Gospel Runs": "福音转音", "A cappella": "无伴奏清唱",
    "Full Band": "全编制", "Full Band Enters": "全编制进入",
    "Full Band, Stacked Harmonies": "全编制·叠层和声",
    "Full Band, Layered Vocals": "全编制·分层人声", "Layered Vocals": "分层人声",
    "Stripped Back, Piano and Vocal": "收窄·钢琴+人声",
    "Stripped Back, Bass and Percussion": "收窄·贝斯+打击乐",
    "Half-Time, Clean Guitar, Soft Vocal": "半速·清音吉他·轻柔人声",
    "Biggest Chorus, Full Groove, Ad-Libs": "最强副歌·完整律动·即兴伴唱",
    "Softer": "更柔", "Softened": "转柔", "Build": "推进",
    "Guitar Riff": "吉他动机", "Guitar Solo": "吉他独奏",
    "Extended Guitar Solo": "延长吉他独奏",
    "Soaring Lead Guitar, Full Band": "高飞主音吉他·全编制",
    "Melodic Electric Lead, Driving Drums": "旋律电吉他主音·推进鼓",
    "Saxophone Solo": "萨克斯独奏", "Piano & Strings": "钢琴+弦乐",
    "Synth Arpeggio": "合成器琶音", "Clean Arpeggiated Guitar": "清音琶音吉他",
    "Banjo & Fiddle": "班卓+小提琴", "Fiddle Melody": "小提琴旋律",
    "Staccato Strings, Synth Hook": "断奏弦乐·合成器钩子",
    "Rising Strings, Snare Build": "上扬弦乐·军鼓推进",
    "Rising Synths, Snare Build": "上扬合成器·军鼓推进",
    "Snare Build, Open Chords": "军鼓推进·开放和弦",
    "Rising Guitars, Build": "上扬吉他·推进",
    "Brass Accents, Build": "铜管重音·推进",
    "Call and Response": "呼应", "Whistling": "口哨", "with Choir": "加入合唱",
    "Instrumental Fade Out": "器乐淡出", "Song Ends Abruptly": "突然结束",
    "Piano Fades Out": "钢琴淡出", "Beat Drops Out": "鼓点消失",
    "Guitars Ring Out, Drums Settle": "吉他延音·鼓落定",
};

/** 注记 → {en, label}；payload 条目可能是对象（新后端）或字符串（旧后端） */
function noteEntry(item) {
    if (item && typeof item === "object") {
        return { en: item.en, label: item.label || noteDisplay(item.en, item.cn) };
    }
    const en = String(item);
    return { en, label: noteDisplay(en, NOTE_CN[en]) };
}

/** `[男声]Male Vocal`（与段落标签的 `[合唱]Chorus` 风格一致）；没有中文就只显示英文 */
function noteDisplay(en, cn) {
    return cn ? `[${cn}]${en}` : en;
}

let dataCache = null;
let dataFetch = null;

function loadData() {
    if (dataCache) return Promise.resolve(dataCache);
    if (!dataFetch) {
        dataFetch = api.fetchApi("/xb_toolbox/ace_music")
            .then((r) => r.json())
            .then((d) => { dataCache = d || {}; return dataCache; })
            .catch(() => { dataCache = {}; return dataCache; });
    }
    return dataFetch;
}

function getTextWidget(node) {
    return (node?.widgets || []).find((w) => w.name === TEXT_WIDGET) || null;
}

/** 节点值：Nodes 2.0 有时把真实值放在 _state.value */
function widgetText(w) {
    const value = w?._state?.value ?? w?.value;
    return value == null ? "" : String(value);
}

function nodeRoot(node) {
    try {
        if (node?.id != null) {
            const dom = document.querySelector(`[data-node-id="${node.id}"]`);
            if (dom) return dom;
        }
    } catch (_) { /* ignore */ }
    return node?.htmlElements?.root ?? node?.element ?? null;
}

/** 找本节点里「活着的」歌词输入框（按值匹配，兜底取可见的那个） */
function findTextarea(w, node) {
    const root = nodeRoot(node);
    if (root?.querySelectorAll) {
        const list = Array.from(root.querySelectorAll("textarea"));
        if (list.length === 1) return list[0];
        if (list.length > 1) {
            const text = widgetText(w);
            const match = list.find((t) => String(t.value ?? "") === text);
            if (match) return match;
            const visible = list.find((t) => t.offsetParent !== null || t.clientHeight > 0);
            return visible || list[0];
        }
    }
    for (const el of [w?.element, w?.inputEl]) {
        if (el?.tagName === "TEXTAREA" && el.isConnected) return el;
    }
    const cached = lastByNode.get(String(node?.id)) || lastByNode.get("__any__");
    return cached?.isConnected ? cached : null;
}

/** 保留入口（兼容旧调用）：光标记录已改为 document 级事件代理，不需要绑元素 */
function bindCursorTracking(w, node) {
    const ta = findTextarea(w, node);
    if (ta) lastByNode.set(String(node?.id ?? "__any__"), ta);
}

/** 当前文本 + 选区：用户点的光标优先（按节点 id 记录），其次输入框当前光标，最后退到末尾 */
function currentState(w, node, ta) {
    const fromWidget = widgetText(w);
    const text = (ta && ta.isConnected && typeof ta.value === "string") ? ta.value : fromWidget;
    const id = String(node?.id ?? "");
    const caret = caretByNode.get(id);
    const raw = caret && typeof caret.start === "number" ? caret.start
        : (typeof w._xbSelStart === "number" ? w._xbSelStart : null);
    if (raw !== null) {
        const start = Math.max(0, Math.min(raw, text.length));
        const rawEnd = caret && typeof caret.end === "number"
            ? caret.end
            : (typeof w._xbSelEnd === "number" ? w._xbSelEnd : start);
        const end = Math.max(start, Math.min(rawEnd, text.length));
        return { text, start, end };
    }
    if (ta && document.activeElement === ta && typeof ta.selectionStart === "number") {
        const start = ta.selectionStart;
        const end = typeof ta.selectionEnd === "number" ? ta.selectionEnd : start;
        return { text, start, end };
    }
    return { text, start: text.length, end: text.length };
}

/**
 * 纯插入：和在输入框里粘贴一样 —— 文本落在光标处，光标停在新文本之后。
 * 不聚焦、不派发 input（因此不会重渲染、不会滚到底、不会跳动），
 * 只把新值同步给 widget 本身。
 */
function insertPlain(node, w, snippet) {
    bindCursorTracking(w, node);
    const ta = findTextarea(w, node);
    const { text, start, end } = currentState(w, node, ta);
    const next = text.slice(0, start) + snippet + text.slice(end);
    const caret = start + snippet.length;

    if (ta && ta.isConnected && typeof ta.setRangeText === "function" && ta.value === text) {
        ta.setRangeText(snippet, start, end, "preserve");
        try {
            ta.setSelectionRange(caret, caret);
        } catch (_) { /* ignore */ }
    } else if (ta && ta.isConnected) {
        ta.value = next;
    }

    try {
        if (w) w.value = next;
        if (w && w._state) w._state.value = next;
    } catch (_) { /* ignore */ }

    node.__xbAceCaret = { start: caret, end: caret };
    caretByNode.set(String(node?.id ?? ""), { start: caret, end: caret });
    w._xbSelStart = caret;
    w._xbSelEnd = caret;
    node.graph?.setDirtyCanvas?.(true, true);
}

/** 兼容旧调用：统一走纯插入 */
function insertAtCursor(node, w, snippet) {
    insertPlain(node, w, snippet);
}

function closePicker() {
    document.getElementById(PICKER_ID)?.remove();
    if (closePicker._esc) {
        window.removeEventListener("keydown", closePicker._esc);
        closePicker._esc = null;
    }
}

// ── 偏好记忆 ─────────────────────────────────────────────
function readNum(key, fallback) {
    try {
        const value = parseFloat(localStorage.getItem(key) || "");
        return Number.isFinite(value) ? value : fallback;
    } catch (_) {
        return fallback;
    }
}

function writePref(key, value) {
    try { localStorage.setItem(key, String(value)); } catch (_) { /* ignore */ }
}

function readMode() {
    try {
        const value = localStorage.getItem(LS_MODE);
        return MODES.some((m) => m.id === value) ? value : "tag";
    } catch (_) {
        return "tag";
    }
}

const FONT_MIN = 10, FONT_MAX = 28;
const UI_MIN = 0.6, UI_MAX = 2.0, UI_STEP = 0.05;

const prefs = {
    mode: readMode(),
    font: Math.max(FONT_MIN, Math.min(FONT_MAX, Math.round(readNum(LS_FONT, 13)))),
    ui: Math.max(UI_MIN, Math.min(UI_MAX, readNum(LS_UI, 1))),
};

// ── 面板工具 ─────────────────────────────────────────────
function el(tag, css, text) {
    const node = document.createElement(tag);
    if (css) node.style.cssText = css;
    if (text != null) node.textContent = text;
    return node;
}

const MINI_CSS = "padding:2px 7px;border:1px solid #555;border-radius:5px;background:#2a2a2e;"
    + "color:#ddd;cursor:pointer;font-size:0.92em;line-height:1.3;";

function miniBtn(label, tip, extra) {
    const button = el("button", MINI_CSS + (extra || ""), label);
    button.title = tip || "";
    button.dataset.bg = "#2a2a2e";
    button.addEventListener("mouseenter", () => { button.style.background = "#3a3a40"; });
    button.addEventListener("mouseleave", () => {
        button.style.background = button.dataset.on ? button.dataset.bg : "#2a2a2e";
    });
    return button;
}

/** 内容按钮（标签 / 注记） */
function chip(label, tip, handler, css) {
    const button = el("button", "padding:5px 7px;border:1px solid #3a5a3a;border-radius:6px;"
        + "background:#242428;color:#e2e2e2;cursor:pointer;font-size:0.95em;line-height:1.25;"
        + "text-align:left;white-space:normal;" + (css || ""), label);
    if (tip) button.title = tip;
    button.dataset.bg = "#242428";
    button.addEventListener("mouseenter", () => {
        if (!button.dataset.on) button.style.background = "#34343c";
    });
    button.addEventListener("mouseleave", () => {
        button.style.background = button.dataset.on ? button.dataset.bg : "#242428";
    });
    button.addEventListener("click", handler);
    return button;
}

/** 模式按钮：选中 = 蓝色填充 + 纯白文字 */
function paintModeButtons(refs) {
    for (const [id, btn] of Object.entries(refs.modeButtons)) {
        const on = id === prefs.mode;
        btn.dataset.on = on ? "1" : "";
        btn.dataset.bg = on ? "#2f6fd0" : "#2a2a2e";
        btn.style.background = on ? "#2f6fd0" : "#2a2a2e";
        btn.style.borderColor = on ? "#2f6fd0" : "#555";
        btn.style.color = on ? "#ffffff" : "#ddd";
        btn.style.fontWeight = on ? "600" : "400";
    }
}

function applyPrefs(panel, refs) {
    panel.style.fontSize = prefs.font + "px";
    panel.style.zoom = String(prefs.ui);
    const cap = Math.round((window.innerHeight * 0.9) / prefs.ui);
    panel.style.maxHeight = Math.min(Math.round(window.innerHeight * 0.9), cap) + "px";
    if (refs?.fontVal) refs.fontVal.textContent = String(prefs.font);
    if (refs?.uiVal) refs.uiVal.textContent = Math.round(prefs.ui * 100) + "%";
    if (refs?.modeHint) refs.modeHint.textContent = (MODES.find((m) => m.id === prefs.mode) || MODES[0]).tip;
    if (refs?.modeButtons) paintModeButtons(refs);
}

function buildToolbar(panel, refs, rerender) {
    const row = el("div", "display:flex;flex-wrap:wrap;align-items:center;gap:6px;margin:2px 0 6px;");
    for (const mode of MODES) {
        const btn = miniBtn(mode.label, mode.tip, "padding:5px 12px;border-radius:6px;");
        btn.addEventListener("click", () => {
            prefs.mode = mode.id;
            writePref(LS_MODE, mode.id);
            refs.selectedTag = null;
            applyPrefs(panel, refs);
            rerender();
        });
        refs.modeButtons[mode.id] = btn;
        row.appendChild(btn);
    }

    row.appendChild(el("span", "flex:1 1 12px;"));

    const fontMinus = miniBtn("A−", "缩小面板字号（Ctrl/⌘+滚轮 也可）");
    const fontVal = el("span", "min-width:24px;text-align:center;color:#d9a13b;font-size:0.92em;"
        + "font-variant-numeric:tabular-nums;", String(prefs.font));
    const fontPlus = miniBtn("A+", "放大面板字号（Ctrl/⌘+滚轮 也可）");
    const stepFont = (delta) => {
        prefs.font = Math.max(FONT_MIN, Math.min(FONT_MAX, prefs.font + delta));
        writePref(LS_FONT, prefs.font);
        applyPrefs(panel, refs);
    };
    fontMinus.addEventListener("click", () => stepFont(-1));
    fontPlus.addEventListener("click", () => stepFont(1));

    const uiMinus = miniBtn("−", "缩小界面（Ctrl/⌘+滚轮 也可）");
    const uiVal = el("span", "min-width:38px;text-align:center;color:#f0d79a;font-size:0.92em;"
        + "font-variant-numeric:tabular-nums;", Math.round(prefs.ui * 100) + "%");
    const uiPlus = miniBtn("+", "放大界面（Ctrl/⌘+滚轮 也可）");
    const stepUi = (delta) => {
        prefs.ui = Math.max(UI_MIN, Math.min(UI_MAX, Math.round((prefs.ui + delta) / UI_STEP) * UI_STEP));
        writePref(LS_UI, prefs.ui);
        applyPrefs(panel, refs);
    };
    uiMinus.addEventListener("click", () => stepUi(-UI_STEP));
    uiPlus.addEventListener("click", () => stepUi(UI_STEP));

    row.append(fontMinus, fontVal, fontPlus, el("span", "width:8px;"), uiMinus, uiVal, uiPlus);
    refs.fontVal = fontVal;
    refs.uiVal = uiVal;
    panel.appendChild(row);

    const hint = el("div", "color:#8f8f8f;font-size:0.9em;margin:0 0 8px;", MODES[0].tip);
    refs.modeHint = hint;
    panel.appendChild(hint);

    panel.addEventListener("wheel", (event) => {
        if (!(event.ctrlKey || event.metaKey)) return;
        event.preventDefault();
        event.stopPropagation();
        stepUi(event.deltaY < 0 ? UI_STEP : -UI_STEP);
    }, { passive: false });
}

function showPicker(node, w, data) {
    closePicker();
    const overlay = el("div", "position:fixed;left:0;top:0;right:0;bottom:0;background:rgba(0,0,0,.45);"
        + "z-index:99999;display:flex;align-items:center;justify-content:center;");
    overlay.id = PICKER_ID;
    overlay.addEventListener("mousedown", (event) => { if (event.target === overlay) closePicker(); });

    const panel = el("div", "background:#1b1b1f;border:1px solid var(--xb-border);border-radius:10px;"
        + "padding:14px;max-width:880px;width:92%;overflow:auto;box-shadow:0 10px 40px rgba(0,0,0,.6);");

    panel.appendChild(el("div", "color:var(--xb-text);font-size:1.15em;font-weight:600;margin-bottom:2px;",
        "添加段落标签 / 编曲注记"));
    panel.appendChild(el("div", "color:#888;font-size:0.9em;margin-bottom:4px;",
        "官方语料 85% 的标签都带「 - 人声/编制」注记：注记是控制谁唱、哪里进鼓、独奏放哪最直接的手段。"));
    panel.appendChild(el("div", "color:#d98f8f;font-size:0.9em;margin-bottom:8px;",
        "插入位置 = 歌词框里的光标处（先在歌词框点好光标，再开面板）。按钮显示中文含义，插入的是英文。"));

    const refs = { modeButtons: {}, selectedTag: null };
    const body = el("div", "");

    const render = () => {
        body.textContent = "";

        if (prefs.mode !== "note") {
            const box = el("div", "margin-top:6px;");
            box.appendChild(el("div", "color:#9ad;font-size:0.95em;font-weight:600;margin:6px 0 6px;", "段落标签"));
            const grid = el("div", "display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:6px;");
            for (const item of data.section_tags || []) {
                const label = String(item);
                const tag = label.includes("]") ? label.split("]")[1].trim() : label;
                const on = refs.selectedTag === tag;
                const btn = chip(label, `[${tag}]`, () => {
                    if (prefs.mode === "tag") {
                        insertAtCursor(node, w, `[${tag}]`);
                        closePicker();
                        return;
                    }
                    refs.selectedTag = tag;
                    render();
                }, on ? "background:#2c4a33;border-color:#5aa06a;color:#c9f0d0;" : "");
                if (on) {
                    btn.dataset.on = "1";
                    btn.dataset.bg = "#2c4a33";
                }
                grid.appendChild(btn);
            }
            box.appendChild(grid);
            if (prefs.mode === "tag_note") {
                box.appendChild(el("div", "color:#8f8f8f;font-size:0.9em;margin:6px 0 0;",
                    refs.selectedTag
                        ? `已选 [${refs.selectedTag}] → 点下方注记合成 [${refs.selectedTag} - …]`
                        : "先点一个标签选中，再点下方注记"));
            }
            body.appendChild(box);
        }

        if (prefs.mode !== "tag") {
            const box = el("div", "margin-top:10px;");
            box.appendChild(el("div", "color:#9ad;font-size:0.95em;font-weight:600;margin:6px 0 6px;",
                "常用编曲注记（取自官方语料）"));
            for (const [group, items] of Object.entries(data.section_notes || {})) {
                box.appendChild(el("div", "color:#c9a0dc;font-size:0.9em;margin:6px 0 4px;", group));
                const grid = el("div", "display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:6px;");
                for (const item of items) {
                    const { en, label } = noteEntry(item);
                    grid.appendChild(chip(label, `插入 ${en}`, () => {
                        if (prefs.mode === "tag_note") {
                            const tag = refs.selectedTag;
                            if (!tag) {
                                refs.modeHint.textContent = "还没选标签：先点上面的标签再点注记";
                                refs.modeHint.style.color = "#e0a96d";
                                return;
                            }
                            insertAtCursor(node, w, `[${tag} - ${en}]`);
                        } else {
                            insertAtCursor(node, w, ` - ${en}`);
                        }
                        closePicker();
                    }, "border-color:#4a4a6a;"));
                }
                box.appendChild(grid);
            }
            body.appendChild(box);
        }
    };

    buildToolbar(panel, refs, render);
    panel.appendChild(body);

    render();
    applyPrefs(panel, refs);

    overlay.appendChild(panel);
    document.body.appendChild(overlay);

    closePicker._esc = (event) => { if (event.key === "Escape") closePicker(); };
    window.addEventListener("keydown", closePicker._esc);
}

app.registerExtension({
    name: "XB.AceLyrics",
    async beforeRegisterNodeDef(nodeType, nodeData) {
        if (nodeData?.name !== NODE_TYPE) return;
        const onNodeCreated = nodeType.prototype.onNodeCreated;
        nodeType.prototype.onNodeCreated = function () {
            const result = onNodeCreated?.apply(this, arguments);
            const self = this;
            const widget = getTextWidget(self);
            if (!widget) return result;

            setTimeout(() => bindCursorTracking(widget, self), 300);
            setTimeout(() => bindCursorTracking(widget, self), 1500);

            const origConfigure = self.onConfigure;
            self.onConfigure = function () {
                const value = origConfigure?.apply(this, arguments);
                setTimeout(() => bindCursorTracking(getTextWidget(self), self), 300);
                return value;
            };

            const btn = self.addWidget("button", "➕ 添加段落标签 / 注记",
                "打开面板：只插标签 / 标签+注记 / 只插注记；可调字号与界面大小", () => {
                    bindCursorTracking(widget, self);
                    loadData().then((data) => showPicker(self, widget, data));
                });
            if (btn?.options) btn.options.serialize = false;

            const list = self.widgets;
            const index = list.findIndex((x) => x.name === TEXT_WIDGET);
            const at = list.indexOf(btn);
            if (at > -1) list.splice(at, 1);
            list.splice(index < 0 ? 0 : index, 0, btn);
            self.setDirtyCanvas?.(true, true);

            return result;
        };
    },
});
