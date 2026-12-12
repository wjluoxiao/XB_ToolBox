/**
 * XB-BOX - 🎵 ACE 歌词 — 前端面板
 * ============================================================
 * 节点：XB_AceLyrics（后端 nodes_audio/nodes_ace_lyrics.py）
 * 职责：➕ 添加段落标签 —— 在**光标处**原样插入 `[Tag]`，不自动换行
 *   · 段落标签来自后端 SECTION_TAGS（显示「[中文]English」）
 *
 * 官方规范：段落标签独占一行（换行由你自己敲）；`[Chorus - Full Band, Stacked Harmonies]`
 * 破折号后是编曲注记；词写一次就唱一次。
 */

import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";
import { setWidgetValue } from "./xb_compat.js";

const NODE_TYPE = "XB_AceLyrics";
const TEXT_WIDGET = "lyrics_text";
const PICKER_ID = "xb-ace-lyrics-picker";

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

/** 找歌词输入框：widget 自带 DOM → 节点 DOM → 最近聚焦的 textarea（值必须与 widget 一致） */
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

/** 光标位置：优先读输入框本身（失焦后 selectionStart 仍保留），再退回记录值 */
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

/** 在光标处插入标签本身（不换行、不加前后缀） */
function insertAtCursor(node, w, tag) {
    bindCursorTracking(w, node);
    const text = String(w.value ?? "");
    const ta = findTextarea(w, node);
    const [start, end] = resolveSelection(w, ta, text);
    const next = text.slice(0, start) + tag + text.slice(end);
    writeText(node, w, next, start + tag.length, ta);
}

function closePicker() {
    document.getElementById(PICKER_ID)?.remove();
    if (closePicker._esc) {
        window.removeEventListener("keydown", closePicker._esc);
        closePicker._esc = null;
    }
}

function makeButton(label, tip, handler) {
    const button = document.createElement("button");
    button.textContent = label;
    if (tip) button.title = tip;
    button.style.cssText = "padding:7px 6px;border:1px solid #3a5a3a;border-radius:6px;"
        + "background:#2a2a2e;color:var(--xb-text);cursor:pointer;"
        + "font-size:12px;line-height:1.25;text-align:left;white-space:normal;";
    button.addEventListener("mouseenter", () => { button.style.background = "#3a3a40"; });
    button.addEventListener("mouseleave", () => { button.style.background = "#2a2a2e"; });
    button.addEventListener("click", handler);
    return button;
}

function addGroup(panel, title, tip, items, onPick) {
    const head = document.createElement("div");
    head.textContent = title;
    head.title = tip || "";
    head.style.cssText = "color:#9ad;font-size:12px;font-weight:600;margin:10px 0 6px;cursor:help;";
    panel.appendChild(head);
    const grid = document.createElement("div");
    grid.style.cssText = "display:grid;grid-template-columns:repeat(3,1fr);gap:6px;";
    for (const [label, payload, tipText] of items) {
        grid.appendChild(makeButton(label, tipText, () => { onPick(payload); closePicker(); }));
    }
    panel.appendChild(grid);
}

function showPicker(node, w, data) {
    closePicker();
    const overlay = document.createElement("div");
    overlay.id = PICKER_ID;
    overlay.style.cssText = "position:fixed;left:0;top:0;right:0;bottom:0;background:rgba(0,0,0,.45);"
        + "z-index:99999;display:flex;align-items:center;justify-content:center;";
    overlay.addEventListener("mousedown", (event) => { if (event.target === overlay) closePicker(); });

    const panel = document.createElement("div");
    panel.style.cssText = "background:#1b1b1f;border:1px solid var(--xb-border);border-radius:10px;"
        + "padding:14px;max-width:760px;width:92%;max-height:86vh;overflow:auto;"
        + "box-shadow:0 10px 40px rgba(0,0,0,.6);";

    const title = document.createElement("div");
    title.textContent = "添加段落标签（插入到光标处）";
    title.style.cssText = "color:var(--xb-text);font-size:14px;font-weight:600;margin-bottom:4px;";
    panel.appendChild(title);

    const legend = document.createElement("div");
    legend.textContent = "按钮显示中文含义，插入的是英文标签（例：[合唱]Chorus → 插入 [Chorus]）。";
    legend.style.cssText = "color:#888;font-size:11px;margin-bottom:8px;";
    panel.appendChild(legend);

    const tags = (data.section_tags || []).map((item) => {
        const label = String(item);
        const tag = label.includes("]") ? label.split("]")[1].trim() : label;
        return [label, `[${tag}]`, `插入 [${tag}]`];
    });
    if (tags.length) {
        addGroup(panel, "段落标签", "插入到光标处；官方建议标签单独一行（换行自己敲）；重复副歌要把词再写一遍", tags,
            (block) => insertAtCursor(node, w, block));
    }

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

            const btn = self.addWidget("button", "➕ 添加段落标签", "打开段落标签面板", () => {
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
