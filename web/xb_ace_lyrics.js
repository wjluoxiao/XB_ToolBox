/**
 * XB-BOX - 🎵 ACE 歌词 — 前端面板
 * ============================================================
 * 节点：XB_AceLyrics（后端 nodes_audio/nodes_ace_lyrics.py）
 *
 * 面板功能：
 *   · 三种插入模式：只插标签 / 标签+注记 / 只插注记
 *   · 段落标签（显示「[中文]English」，插入只取 English）
 *   · 常用编曲注记（官方 200 条语料里的破折号写法，分组显示）
 *   · 面板字号 A− / A+ 与界面缩放 − / +（记忆在 localStorage，Ctrl/⌘+滚轮也可）
 *
 * 官方规范（docs/PROMPTING.md）：
 *   `[Chorus - Full Band, Stacked Harmonies]` 破折号后是编曲注记，这就是训练语料的标注方式；
 *   官方 Checklist 要求主段落带短注记；词写一次就唱一次。
 */

import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";
import { setWidgetValue } from "./xb_compat.js";

const NODE_TYPE = "XB_AceLyrics";
const TEXT_WIDGET = "lyrics_text";
const PICKER_ID = "xb-ace-lyrics-picker";

const LS_MODE = "xb_ace_lyrics_mode";
const LS_FONT = "xb_ace_lyrics_font";
const LS_UI = "xb_ace_lyrics_ui";

const MODES = [
    { id: "tag", label: "只插标签", tip: "点标签 → 插入 [Chorus]（光标处，不换行）" },
    { id: "tag_note", label: "标签 + 注记", tip: "先点标签选中，再点注记 → 插入 [Chorus - Full Band, …]" },
    { id: "note", label: "只插注记", tip: "把光标放在已有标签后面（如 [Chorus|]），点注记 → 插入「 - Full Band, …」" },
];

// 最近一次获得焦点的 textarea：点面板按钮时输入框会失焦，靠它把光标位置找回来
let lastTextarea = null;
document.addEventListener("focusin", (event) => {
    const el = event.target;
    if (el && el.tagName === "TEXTAREA") lastTextarea = el;
}, true);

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

// ── 偏好记忆 ─────────────────────────────────────────────
function readNum(key, fallback) {
    try {
        const value = parseFloat(localStorage.getItem(key) || "");
        return Number.isFinite(value) ? value : fallback;
    } catch (_) {
        return fallback;
    }
}

function writeNum(key, value) {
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

// ── 光标与写入 ───────────────────────────────────────────
function findTextarea(w, node) {
    for (const el of [w?.element, w?.inputEl]) {
        if (!el) continue;
        if (el.tagName === "TEXTAREA") return el;
        if (typeof el.querySelector === "function") {
            const found = el.querySelector("textarea") || el.querySelector("input[type='text']");
            if (found) return found;
        }
    }
    const root = node?.htmlElements?.root ?? node?.element ?? null;
    if (root && typeof root.querySelector === "function") {
        const found = root.querySelector("textarea");
        if (found) return found;
    }
    if (lastTextarea && lastTextarea.isConnected
        && (!w || String(lastTextarea.value) === String(w.value ?? ""))) {
        return lastTextarea;
    }
    return null;
}

function bindCursorTracking(w, node) {
    const ta = findTextarea(w, node);
    if (!ta || ta.__xbAceLyricsBound) return;
    ta.__xbAceLyricsBound = true;
    const record = () => {
        w._xbSelStart = ta.selectionStart;
        w._xbSelEnd = ta.selectionEnd;
    };
    for (const event of ["focus", "click", "keyup", "mouseup", "input", "select"]) {
        ta.addEventListener(event, record);
    }
}

function resolveSelection(w, ta, text) {
    if (ta && ta.value === text && typeof ta.selectionStart === "number") {
        const end = typeof ta.selectionEnd === "number" ? ta.selectionEnd : ta.selectionStart;
        return [ta.selectionStart, end];
    }
    if (typeof w._xbSelStart === "number") {
        const end = typeof w._xbSelEnd === "number" ? w._xbSelEnd : w._xbSelStart;
        return [w._xbSelStart, end];
    }
    return [text.length, text.length];
}

function writeText(node, w, text, caret, ta) {
    setWidgetValue(w, text);
    const area = ta || findTextarea(w, node);
    if (area) {
        area.value = text;
        try {
            area.focus();
            area.setSelectionRange(caret, caret);
        } catch (_) { /* ignore */ }
        area.dispatchEvent(new Event("input", { bubbles: true }));
    }
    if (typeof w.callback === "function") {
        try { w.callback(text); } catch (_) { /* ignore */ }
    }
    w._xbSelStart = caret;
    w._xbSelEnd = caret;
    node.graph?.setDirtyCanvas?.(true, true);
}

/** 在光标处原样插入一段文本（不自动换行） */
function insertAtCursor(node, w, snippet) {
    bindCursorTracking(w, node);
    const text = String(w.value ?? "");
    const ta = findTextarea(w, node);
    const [start, end] = resolveSelection(w, ta, text);
    const next = text.slice(0, start) + snippet + text.slice(end);
    writeText(node, w, next, start + snippet.length, ta);
}

function closePicker() {
    document.getElementById(PICKER_ID)?.remove();
    if (closePicker._esc) {
        window.removeEventListener("keydown", closePicker._esc);
        closePicker._esc = null;
    }
}

// ── 面板构建 ─────────────────────────────────────────────
function el(tag, css, text) {
    const node = document.createElement(tag);
    if (css) node.style.cssText = css;
    if (text != null) node.textContent = text;
    return node;
}

function miniBtn(label, tip, css) {
    const button = el("button", "padding:2px 7px;border:1px solid #555;border-radius:5px;"
        + "background:#2a2a2e;color:#ddd;cursor:pointer;font-size:0.92em;line-height:1.3;"
        + (css || ""), label);
    button.title = tip || "";
    button.addEventListener("mouseenter", () => { button.style.background = "#3a3a40"; });
    button.addEventListener("mouseleave", () => { button.style.background = "#2a2a2e"; });
    return button;
}

function chip(label, tip, handler, css) {
    const button = el("button", "padding:5px 7px;border:1px solid #3a5a3a;border-radius:6px;"
        + "background:#242428;color:#e2e2e2;cursor:pointer;font-size:0.95em;line-height:1.25;"
        + "text-align:left;white-space:normal;" + (css || ""), label);
    if (tip) button.title = tip;
    button.addEventListener("mouseenter", () => {
        if (!button.dataset.on) button.style.background = "#34343c";
    });
    button.addEventListener("mouseleave", () => {
        if (!button.dataset.on) button.style.background = "#242428";
    });
    button.addEventListener("click", handler);
    return button;
}

function applyPrefs(panel, refs) {
    panel.style.fontSize = prefs.font + "px";
    panel.style.zoom = String(prefs.ui);
    const cap = Math.round((window.innerHeight * 0.9) / prefs.ui);
    panel.style.maxHeight = Math.min(Math.round(window.innerHeight * 0.9), cap) + "px";
    if (refs?.fontVal) refs.fontVal.textContent = String(prefs.font);
    if (refs?.uiVal) refs.uiVal.textContent = Math.round(prefs.ui * 100) + "%";
    if (refs?.modeHint) refs.modeHint.textContent = (MODES.find((m) => m.id === prefs.mode) || MODES[0]).tip;
    if (refs?.modeButtons) {
        for (const [id, btn] of Object.entries(refs.modeButtons)) {
            const on = id === prefs.mode;
            btn.dataset.on = on ? "1" : "";
            btn.style.background = on ? "#2c4a33" : "#242428";
            btn.style.borderColor = on ? "#5aa06a" : "#555";
            btn.style.color = on ? "#bfe8c6" : "#ddd";
        }
    }
}

function buildToolbar(panel, refs, rerender) {
    const row = el("div", "display:flex;flex-wrap:wrap;align-items:center;gap:6px;margin:2px 0 6px;");
    for (const mode of MODES) {
        const btn = miniBtn(mode.label, mode.tip, "padding:4px 9px;");
        btn.addEventListener("click", () => {
            prefs.mode = mode.id;
            writeNum(LS_MODE, mode.id);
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
        writeNum(LS_FONT, prefs.font);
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
        writeNum(LS_UI, prefs.ui);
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
        + "padding:14px;max-width:860px;width:92%;overflow:auto;box-shadow:0 10px 40px rgba(0,0,0,.6);");

    const title = el("div", "color:var(--xb-text);font-size:1.15em;font-weight:600;margin-bottom:2px;",
        "添加段落标签 / 编曲注记");
    panel.appendChild(title);
    panel.appendChild(el("div", "color:#888;font-size:0.9em;margin-bottom:8px;",
        "官方语料 85% 的标签都带「 - 人声/编制」注记：注记是控制谁唱、哪里进鼓、独奏放哪最直接的手段。"));

    const refs = { modeButtons: {}, selectedTag: null };
    const body = el("div", "");

    const tagSection = el("div", "margin-top:6px;");
    const noteSection = el("div", "margin-top:10px;");

    const render = () => {
        body.textContent = "";
        tagSection.textContent = "";
        noteSection.textContent = "";

        const tagMode = prefs.mode;
        if (tagMode !== "note") {
            tagSection.appendChild(el("div", "color:#9ad;font-size:0.95em;font-weight:600;"
                + "margin:6px 0 6px;", "段落标签"));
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
                if (on) btn.dataset.on = "1";
                grid.appendChild(btn);
            }
            tagSection.appendChild(grid);
        }

        if (prefs.mode === "tag_note") {
            tagSection.appendChild(el("div", "color:#8f8f8f;font-size:0.9em;margin:6px 0 0;",
                refs.selectedTag
                    ? `已选 [${refs.selectedTag}] → 点下方注记合成 [${refs.selectedTag} - …]`
                    : "先点一个标签选中，再点下方注记"));
        }

        if (prefs.mode !== "tag") {
            noteSection.appendChild(el("div", "color:#9ad;font-size:0.95em;font-weight:600;margin:6px 0 6px;",
                "常用编曲注记（取自官方语料）"));
            for (const [group, items] of Object.entries(data.section_notes || {})) {
                noteSection.appendChild(el("div", "color:#c9a0dc;font-size:0.9em;margin:6px 0 4px;", group));
                const grid = el("div", "display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:6px;");
                for (const note of items) {
                    grid.appendChild(chip(note, `插入 ${note}`, () => {
                        if (prefs.mode === "tag_note") {
                            const tag = refs.selectedTag;
                            if (!tag) {
                                refs.modeHint.textContent = "还没选标签：先点上面的标签再点注记";
                                refs.modeHint.style.color = "#e0a96d";
                                return;
                            }
                            insertAtCursor(node, w, `[${tag} - ${note}]`);
                        } else {
                            insertAtCursor(node, w, ` - ${note}`);
                        }
                        closePicker();
                    }, "border-color:#4a4a6a;"));
                }
                noteSection.appendChild(grid);
            }
        }

        body.appendChild(tagSection);
        body.appendChild(noteSection);
    };

    panel.appendChild(body);
    buildToolbar(panel, refs, render);
    // 工具栏在 body 之前：调整顺序，让标题/说明/工具栏在上，内容在下
    const toolbar = panel.children[panel.children.length - 1];
    panel.insertBefore(toolbar, body);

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

            const btn = self.addWidget("button", "➕ 添加段落标签 / 注记",
                "打开面板：只插标签 / 标签+注记 / 只插注记；可调字号与界面大小", () => {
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
