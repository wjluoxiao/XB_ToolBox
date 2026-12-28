/**
 * XB-BOX - 🖼️ 遮罩添加（Mask Add）— 前端可视化窗口
 * ============================================================================
 * 参数由后端负责，这里只管「图怎么画遮罩」：
 *   · 预览窗把图片按「像素数量 + 分辨率步数」算出的采样尺寸等比放进面板（长边贴边）；
 *     开启「只重绘遮罩范围」时的裁剪范围只由后端计算，预览里不画框。
 *   · 图片只从「图像」端口的连线读（不做全图嗅探）：「刷新图片」= 手动读取上游图片并
 *     清除所有遮罩，双击预览窗也可以。
 *   · 两种模式（写回隐藏部件 paint，归一化坐标，改像素数量不用重画）：
 *       自由模式 —— 按住左键手绘；悬停滚轮调笔刷大小；按住 Alt 拖动 = 擦除碰到的笔画；
 *                   右键点笔画删那条，点空白清空。
 *       圈选模式 —— 按住左键拖出一个矩形选区（宽高随意，可添加多个）；拖动选区内部 =
 *                   移动、拖四个角 = 缩放；右键点哪个删哪个，点空白清空。
 *   · Ctrl+Z 撤销 / Ctrl+Y（或 Ctrl+Shift+Z）重做（节点选中或鼠标在预览上时生效）。
 *   · 跑过一次之后，后端把最终遮罩（硬边二值，含输入遮罩并集）按「遮罩颜色」推回来叠在图上。
 *   · 遮罩不做任何模糊 / 外扩（模糊过的遮罩会让「移除」类 LoRA 认不出标记区）。
 *
 * ⚠️ 坐标：命中判定、拖拽换算都在「元素布局像素」里做，getBoundingClientRect()
 *    给的是屏幕像素（含画布缩放），必须按 clientWidth / offsetWidth 的比值还原。
 */

import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";
import {
    setWidgetValue,
    setWidgetHidden,
    refreshWidgets,
    sizeDomWidget,
    bindNodes2BoxFill,
    lockNodeComputeSize,
} from "./xb_compat.js";

const NODE_TYPE = "XB_MaskAdd";

const BOARD_BG = "#141419";
const FRAME_LINE = "#5aa9ff";
const HANDLE_FILL = "#ffffff";
const HANDLE_LINE = "#1b1b20";
const TEXT_COLOR = "#c9d1db";
const DEFAULT_MASK_COLOR = "#ff3c3c";

const PREVIEW_MIN = 160;
const PREVIEW_DEFAULT_W = 380;
const CORNER_HIT = 11;             // 四角命中半径（CSS px）
const CORNER_CURSORS = ["nwse-resize", "nesw-resize", "nesw-resize", "nwse-resize"];
const CORNER_SIGNS = [[-1, -1], [1, -1], [-1, 1], [1, 1]];
const THUMB_MAX = 1024;
const BRUSH_MIN = 0.0008, BRUSH_MAX = 0.5;   // 笔刷半径（相对图宽），与后端一致
const MAX_POINTS = 4000;                     // 手绘点上限，防止 JSON 无限长
const MAX_BOXES = 64;                        // 圈选选区数量上限，与后端一致
const MAX_UNDO = 50;                         // 撤销栈深度
const EXPAND_RATIO = 0.4;                    // 裁剪四向各扩「遮罩短边 40%」，与后端一致

const IMAGE_FILE_RE = /\.(png|jpe?g|webp|bmp|gif|tiff?|avif)$/i;
const IMAGE_WIDGET_NAMES = ["image", "图像", "file", "filename", "image_file", "source_image"];
const SKIP_NODE_TYPES = new Set(["Reroute", "PrimitiveNode", "Note", "MarkdownNote"]);

/* ============================================================
 *  小工具（几何算法与后端逐行等价）
 * ============================================================ */
function findWidget(node, name) {
    return (node?.widgets || []).find((w) => w && w.name === name) || null;
}

function readNum(node, name, dflt) {
    const v = Number(findWidget(node, name)?.value);
    return Number.isFinite(v) ? v : dflt;
}

function readInt(node, name, dflt) {
    return Math.round(readNum(node, name, dflt));
}

function readStr(node, name, dflt) {
    const v = findWidget(node, name)?.value;
    return typeof v === "string" ? v : dflt;
}

function readBool(node, name, dflt) {
    const v = findWidget(node, name)?.value;
    return typeof v === "boolean" ? v : dflt;
}

function clampN(v, lo, hi) {
    return Math.min(hi, Math.max(lo, v));
}

/**
 * 旧工作流迁移：早期版本第 4 个部件是「羽化」（现已删除），工作流里多存了一格，
 * 直接按下标套用会把后面所有参数错位一格。这里检测到旧布局就把那一格剔掉再套用。
 */
function migrateOldWidgets(node) {
    const wv = node?.widgets_values;
    if (!Array.isArray(wv) || wv.length < 8) return;
    if (typeof wv[3] !== "number" || typeof wv[4] !== "string" || wv[4].charAt(0) !== "#") return;
    const fixed = wv.slice(0, 3).concat(wv.slice(4));
    node.widgets_values = fixed;
    (node.widgets || []).forEach((w, i) => {
        if (i < fixed.length && w && "value" in w) w.value = fixed[i];
    });
}

function roundN(v, digits = 5) {
    const p = 10 ** digits;
    return Math.round(v * p) / p;
}

function maskColorValue(node) {
    const raw = String(readStr(node, "fill_color", DEFAULT_MASK_COLOR) || "").trim();
    const hex = raw.startsWith("#") ? raw.slice(1) : raw;
    if (/^[0-9a-f]{3}$/i.test(hex)) return "#" + hex.split("").map((c) => c + c).join("");
    return /^[0-9a-f]{6}$/i.test(hex) ? "#" + hex.toLowerCase() : DEFAULT_MASK_COLOR;
}

/** 颜色 → 可读的前景色（亮底用黑字、暗底用白字） */
function contrastText(hex) {
    const h = String(hex || "").replace("#", "");
    if (h.length !== 6) return "#ffffff";
    const r = parseInt(h.slice(0, 2), 16);
    const g = parseInt(h.slice(2, 4), 16);
    const b = parseInt(h.slice(4, 6), 16);
    return (0.299 * r + 0.587 * g + 0.114 * b) > 140 ? "#1b1b20" : "#ffffff";
}

/** 原生取色器默认带内边距 + 色块圆角；用一条样式让 swatch 铺满整个输入框 */
function ensureColorCss() {
    const ID = "xb-ob-color-css";
    try {
        if (document.getElementById?.(ID)) return;
        const style = document.createElement("style");
        style.id = ID;
        style.textContent =
            "input.xb-ob-color{-webkit-appearance:none;appearance:none;padding:0;margin:0;" +
            "border:1px solid #4a4a52;border-radius:6px;background:none;cursor:pointer;display:block;}" +
            "input.xb-ob-color::-webkit-color-swatch-wrapper{padding:0;background:none;}" +
            "input.xb-ob-color::-webkit-color-swatch{border:none;border-radius:5px;}" +
            "input.xb-ob-color::-moz-color-swatch{border:none;border-radius:5px;}";
        const parent = document.head || document.body;
        if (parent) parent.appendChild(style);
    } catch (_) { /* ignore */ }
}

/** 采样尺寸：与后端 target_size() 同一公式（像素数量 + 分辨率步数） */
function sceneSize(node, imgW, imgH) {
    const w = Math.max(1, imgW), h = Math.max(1, imgH);
    const steps = clampN(readInt(node, "resolution_steps", 16), 8, 64);
    const mp = clampN(readNum(node, "megapixels", 1), 0.01, 16);
    const total = mp * 1024 * 1024;
    const scale = Math.sqrt(total / (w * h));
    const W = Math.max(steps, Math.min(8192, Math.round((w * scale) / steps) * steps));
    const H = Math.max(steps, Math.min(8192, Math.round((h * scale) / steps) * steps));
    return [W, H];
}

/** 手绘遮罩在图像像素空间的包围盒；空遮罩返回 null（与后端 paint_bbox_px 等价） */
function paintBBoxPx(paint, imgW, imgH) {
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    for (const b of paint.boxes || []) {
        x0 = Math.min(x0, b[0] * imgW);
        y0 = Math.min(y0, b[1] * imgH);
        x1 = Math.max(x1, (b[0] + b[2]) * imgW);
        y1 = Math.max(y1, (b[1] + b[3]) * imgH);
    }
    for (const s of paint.strokes || []) {
        const r = Math.max(0.5, s.r * imgW);
        for (const pt of s.pts) {
            const px = pt[0] * imgW, py = pt[1] * imgH;
            x0 = Math.min(x0, px - r);
            y0 = Math.min(y0, py - r);
            x1 = Math.max(x1, px + r);
            y1 = Math.max(y1, py + r);
        }
    }
    if (!(x1 > x0) || !(y1 > y0)) return null;
    x0 = clampN(x0, 0, imgW);
    x1 = clampN(x1, 0, imgW);
    y0 = clampN(y0, 0, imgH);
    y1 = clampN(y1, 0, imgH);
    if (!(x1 > x0) || !(y1 > y0)) return null;
    return { x0, y0, x1, y1 };
}

/** 裁剪矩形（图像像素，可越界）；与后端一致：空遮罩或关闭时 = 整图 */
function computeCrop(node, paint, imgW, imgH) {
    const full = { left: 0, top: 0, w: imgW, h: imgH, full: true };
    if (!readBool(node, "crop_to_mask", true)) return full;
    const bbox = paintBBoxPx(paint, imgW, imgH);
    if (!bbox) return full;
    const steps = clampN(readInt(node, "resolution_steps", 16), 8, 64);
    const shortSide = Math.min(bbox.x1 - bbox.x0, bbox.y1 - bbox.y0);
    const pad = Math.round(shortSide * EXPAND_RATIO);
    const left = bbox.x0 - pad, top = bbox.y0 - pad;
    const right = bbox.x1 + pad, bottom = bbox.y1 + pad;
    const w = Math.ceil((right - left) / steps) * steps;
    const h = Math.ceil((bottom - top) / steps) * steps;
    const cx = (left + right) / 2, cy = (top + bottom) / 2;
    return { left: Math.round(cx - w / 2), top: Math.round(cy - h / 2), w, h, full: false };
}

/* ---------------- 遮罩数据（归一化坐标，与后端 parse_paint 等价）---------------- */
function clampBox(raw) {
    if (!Array.isArray(raw) || raw.length < 4) return null;
    const x = clampN(Number(raw[0]) || 0, 0, 1);
    const y = clampN(Number(raw[1]) || 0, 0, 1);
    const bw = Math.min(clampN(Number(raw[2]) || 0, 0, 1), 1 - x);
    const bh = Math.min(clampN(Number(raw[3]) || 0, 0, 1), 1 - y);
    return (bw > 1e-6 && bh > 1e-6) ? [x, y, bw, bh] : null;
}

function parsePaint(text) {
    const blank = { mode: "free", brush: 0.03, strokes: [], boxes: [] };
    if (typeof text !== "string" || !text.trim()) return blank;
    let data;
    try { data = JSON.parse(text); } catch (_) { return blank; }
    if (!data || typeof data !== "object") return blank;
    const mode = String(data.mode || "").toLowerCase() === "box" ? "box" : "free";
    const brush = clampN(Number(data.brush) || 0.03, BRUSH_MIN, BRUSH_MAX);
    const strokes = [];
    for (const item of (data.strokes || [])) {
        if (!item || typeof item !== "object") continue;
        const r = clampN(Number(item.r) || brush, BRUSH_MIN, BRUSH_MAX);
        const pts = [];
        for (const pt of (item.pts || [])) {
            if (!Array.isArray(pt) || pt.length < 2) continue;
            const x = Number(pt[0]), y = Number(pt[1]);
            if (!Number.isFinite(x) || !Number.isFinite(y)) continue;
            pts.push([clampN(x, 0, 1), clampN(y, 0, 1)]);
        }
        if (pts.length) strokes.push({ r, pts });
    }
    const boxes = [];
    const rawList = Array.isArray(data.boxes) ? data.boxes.slice()
        : (Array.isArray(data.box) ? [data.box] : []);   // 旧版单数 box 也照收
    for (const raw of rawList) {
        const b = clampBox(raw);
        if (b) boxes.push(b);
        if (boxes.length >= MAX_BOXES) break;
    }
    return { mode, brush, strokes, boxes };
}

function paintText(p) {
    return JSON.stringify({
        v: 1,
        mode: p.mode === "box" ? "box" : "free",
        brush: roundN(clampN(p.brush, BRUSH_MIN, BRUSH_MAX)),
        strokes: (p.strokes || []).map((s) => ({
            r: roundN(clampN(s.r, BRUSH_MIN, BRUSH_MAX)),
            pts: (s.pts || []).map((pt) => [roundN(pt[0], 4), roundN(pt[1], 4)]),
        })),
        boxes: (p.boxes || []).map((b) => b.map((v) => roundN(v, 5))),
    });
}

/* ---------------- 上游图片（只认「图像」端口上的连线） ---------------- */
function looksLikeImageFile(value) {
    if (typeof value !== "string") return false;
    const text = value.trim();
    if (!text || text === "none" || text.length < 4) return false;
    return IMAGE_FILE_RE.test(text.replace(/\s*\[(input|output|temp)\]\s*$/i, ""));
}

function parseAnnotated(value) {
    let text = String(value || "").trim();
    let type = "input";
    const m = text.match(/^(.*?)\s*\[(input|output|temp)\]\s*$/i);
    if (m) {
        text = m[1];
        type = m[2].toLowerCase();
    }
    const slash = text.lastIndexOf("/");
    return slash >= 0
        ? { subfolder: text.slice(0, slash), filename: text.slice(slash + 1), type }
        : { subfolder: "", filename: text, type };
}

function viewUrl(value, seq) {
    const { subfolder, filename, type } = parseAnnotated(value);
    if (!filename) return "";
    const params = new URLSearchParams({ filename, type, subfolder });
    if (seq) params.set("t", String(seq));
    return api.apiURL("/view?" + params.toString());
}

function fileUrl(file, seq) {
    if (!file || !file.filename) return "";
    const params = new URLSearchParams({
        filename: file.filename,
        type: file.type || "temp",
        subfolder: file.subfolder || "",
    });
    if (seq) params.set("t", String(seq));
    return api.apiURL("/view?" + params.toString());
}

function candidateFromNode(n) {
    if (!n || SKIP_NODE_TYPES.has(n.type)) return null;
    const widgets = n.widgets || [];
    const pick = (w) => w && looksLikeImageFile(w.value);
    const named = widgets.find((w) => IMAGE_WIDGET_NAMES.includes(w.name) && pick(w));
    if (named) return String(named.value);
    const any = widgets.find(pick);
    return any ? String(any.value) : null;
}

function linkById(graph, id) {
    const links = graph?.links;
    if (!links || id == null) return null;
    if (Array.isArray(links)) return links.find((l) => l && l[0] === id) || null;
    return links[id] || null;
}

function linkedImageValue(node) {
    const graph = node.graph || app.graph;
    const seen = new Set();
    let cur = node;
    for (let hop = 0; hop < 8 && cur; hop += 1) {
        if (seen.has(cur)) break;
        seen.add(cur);
        const input = (cur.inputs || []).find((i) => i && i.name === "image");
        const link = input && linkById(graph, input.link);
        if (!link) break;
        const originId = link.origin_id !== undefined ? link.origin_id : link[1];
        const upstream = graph?.getNodeById?.(originId);
        if (!upstream) break;
        const value = candidateFromNode(upstream);
        if (value) return value;
        cur = upstream;
    }
    return null;
}

function buildThumb(img, maxSide) {
    const iw = img.naturalWidth || img.width || 0;
    const ih = img.naturalHeight || img.height || 0;
    if (!iw || !ih) return img;
    const scale = Math.min(1, maxSide / Math.max(iw, ih));
    if (scale >= 1) return img;
    const c = document.createElement("canvas");
    c.width = Math.max(1, Math.round(iw * scale));
    c.height = Math.max(1, Math.round(ih * scale));
    c.getContext("2d").drawImage(img, 0, 0, c.width, c.height);
    return c;
}

/* ============================================================
 *  节点安装
 * ============================================================ */
function setup(node) {
    // 前端在「加载文件」收尾会跑一段只增不减的尺寸修正；锁成就地返回当前尺寸即可
    try { lockNodeComputeSize(node); } catch (_) { /* ignore */ }
    // 压掉内置图片预览窗，避免「内置预览 + 可视窗」两张图并存
    try { node.hideOutputImages = true; } catch (_) { /* ignore */ }

    const wPaint = findWidget(node, "paint");
    const wFill = findWidget(node, "fill_color");
    if (wPaint) setWidgetHidden(node, wPaint, true);
    if (wFill) setWidgetHidden(node, wFill, true);

    const initialPaint = parsePaint(readStr(node, "paint", ""));

    const st = {
        node, wPaint, wFill,
        pw: 0, ph: 0, dpr: 1,
        img: null, thumb: null, imgW: 0, imgH: 0,
        note: "",
        paint: initialPaint,
        lastPaintRaw: null,
        scene: [1024, 1024],
        frame: { k: 1, x: 0, y: 0, w: 1, h: 1 },
        resultMask: null,
        drag: null,
        draft: null,               // 正在拖出来的新选区（场景像素，松手才落进 boxes）
        hoverCorner: -1,
        hoverBox: -1,
        cursor: "",
        widgetStamp: "",
        colorInput: null,
        modeButton: null,
        undoStack: [],             // paint 快照（JSON 字符串）
        redoStack: [],
        hoverPreview: false,       // 鼠标是否在预览窗上（决定 Ctrl+Z 是否管这个节点）
        crop: { left: 0, top: 0, w: 0, h: 0, full: true },
        sample: [1024, 1024],      // 采样尺寸（裁剪后的目标尺寸）
        maskEmpty: true,
        raf: 0,
        raf2: 0,
        alive: true,
        loadSeq: 0,
    };

    /* ── 控制行：遮罩选色 / 刷新图片 / 模式切换（三等分）─────────── */
    const CELL_CSS =
        "flex:1 1 0;min-width:0;height:26px;box-sizing:border-box;border-radius:6px;" +
        "border:1px solid #4a4a52;background:#2f2f36;color:#e8e8ea;font-size:12px;line-height:1;" +
        "cursor:pointer;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-family:inherit;";

    const mkButton = (text, title, onClick) => {
        const b = document.createElement("button");
        b.type = "button";
        b.textContent = text;
        b.title = title;
        b.style.cssText = CELL_CSS;
        b.addEventListener("pointerdown", (e) => e.stopPropagation());
        b.addEventListener("mouseenter", () => { b.style.filter = "brightness(1.25)"; });
        b.addEventListener("mouseleave", () => { b.style.filter = ""; });
        b.addEventListener("click", (e) => { e.stopPropagation(); onClick(); });
        return b;
    };

    /** 颜色格子：整块就是 input[type=color]（色块铺满），文字浮在上面 */
    const mkColorCell = (node) => {
        ensureColorCss();
        const cell = document.createElement("div");
        cell.style.cssText = "position:relative;flex:1 1 0;min-width:0;height:26px;";
        const input = document.createElement("input");
        input.type = "color";
        input.className = "xb-ob-color";
        input.value = maskColorValue(node);
        input.title = "遮罩颜色（预览里遮罩区域的叠加色）";
        input.style.cssText =
            "position:absolute;inset:0;width:100%;height:100%;box-sizing:border-box;";
        const label = document.createElement("span");
        label.textContent = "遮罩选色";
        label.style.cssText =
            "position:absolute;inset:0;display:flex;align-items:center;justify-content:center;" +
            "font-size:12px;line-height:1;pointer-events:none;overflow:hidden;white-space:nowrap;" +
            "font-family:inherit;text-shadow:0 0 3px rgba(0,0,0,.55);";
        const syncLook = () => {
            const hex = maskColorValue(node);
            if (input.value !== hex) input.value = hex;
            label.style.color = contrastText(hex);
        };
        syncLook();
        input.addEventListener("pointerdown", (e) => e.stopPropagation());
        input.addEventListener("input", () => {
            setWidgetValue(st.wFill, input.value);
            label.style.color = contrastText(input.value);
            st.resultMask = null;
            requestDraw();
        });
        cell.appendChild(input);
        cell.appendChild(label);
        return { cell, input, syncLook };
    };

    const syncModeButton = () => {
        const b = st.modeButton;
        if (!b) return;
        const box = st.paint.mode === "box";
        b.textContent = box ? "圈选模式" : "自由模式";
        b.title = box
            ? "圈选模式：按住左键拖出矩形选区（可加多个，拖动/拖角缩放）；右键点哪个删哪个；点击切到自由模式"
            : "自由模式：按住左键手绘遮罩，滚轮调笔刷大小，Alt+拖动擦除；右键点笔画删那条；点击切到圈选模式";
        b.style.borderColor = box ? "#5aa9ff" : "#4a4a52";
        b.style.background = box ? "#2b3d52" : "#2f2f36";
    };

    try {
        const row = document.createElement("div");
        row.style.cssText = "display:flex;gap:6px;width:100%;box-sizing:border-box;align-items:center;";
        const colorCell = mkColorCell(node);
        row.appendChild(colorCell.cell);
        row.appendChild(mkButton("刷新图片", "从「图像」端口的连线重新读取图片，并清除所有遮罩；双击预览窗也可以", () => refreshImage(true, true)));
        const modeBtn = mkButton("自由模式", "", () => {
            pushUndo();
            st.paint.mode = st.paint.mode === "box" ? "free" : "box";
            st.resultMask = null;
            st.hoverCorner = -1;
            st.hoverBox = -1;
            syncModeButton();
            writePaint();
            requestDraw();
        });
        st.modeButton = modeBtn;
        row.appendChild(modeBtn);
        syncModeButton();
        const controls = node.addDOMWidget("xb_ma_controls", "xb_ma_controls", row, {
            serialize: false,
            hideOnZoom: false,
            getMinHeight: () => 30,
        });
        sizeDomWidget(node, controls, 30);
        st.colorInput = colorCell.input;
        st.syncColor = colorCell.syncLook;
    } catch (err) {
        console.warn("[XB-BOX 遮罩添加] 控制行不可用（前端不支持 DOM 部件）", err);
    }

    /* ── 预览窗 ─────────────────────────────────────────────────── */
    const wrap = document.createElement("div");
    wrap.style.cssText =
        "position:relative;width:100%;height:100%;display:flex;align-items:stretch;justify-content:stretch;" +
        "background:" + BOARD_BG + ";border:1px solid #33333d;border-radius:8px;overflow:hidden;box-sizing:border-box;";
    const cv = document.createElement("canvas");
    cv.style.cssText = "display:block;width:100%;height:100%;touch-action:none;cursor:default;";
    wrap.appendChild(cv);

    let widget = null;
    try {
        widget = node.addDOMWidget("xb_ma_preview", "preview", wrap, {
            serialize: false,
            hideOnZoom: false,
        });
        // Nodes 2.0：显示窗只能给 computeLayoutSize（弹性行），否则节点拖高会留「大下巴」
        try { delete widget.computeSize; } catch (_) { widget.computeSize = undefined; }
        try { if (widget.options) delete widget.options.getMinHeight; } catch (_) { /* ignore */ }
        try { widget.computeLayoutSize = () => ({ minHeight: PREVIEW_MIN, maxHeight: undefined, minWidth: 0 }); } catch (_) { /* ignore */ }
    } catch (err) {
        console.error("[XB-BOX 遮罩添加] 显示窗不可用：当前前端不支持 DOM 部件（addDOMWidget）", err);
    }
    if (widget) {
        try { bindNodes2BoxFill(node, wrap, { min: PREVIEW_MIN }); } catch (_) { /* ignore */ }
    }
    st.widget = widget;

    /* ── 坐标换算（关键：抵消画布缩放）─────────────────────────── */
    const localPoint = (ev) => {
        const r = cv.getBoundingClientRect();
        const sx = r.width / Math.max(1, cv.offsetWidth || 1);
        const sy = r.height / Math.max(1, cv.offsetHeight || 1);
        return { px: (ev.clientX - r.left) / (sx || 1), py: (ev.clientY - r.top) / (sy || 1) };
    };

    /** 屏幕事件 → 归一化图像坐标（0~1）+ 预览局部坐标 */
    const toNorm = (ev) => {
        const p = localPoint(ev);
        const f = st.frame;
        return {
            nx: (p.px - f.x) / (f.w || 1),
            ny: (p.py - f.y) / (f.h || 1),
            px: p.px,
            py: p.py,
        };
    };

    const insideFrame = (n) => n.nx >= 0 && n.nx <= 1 && n.ny >= 0 && n.ny <= 1;

    const measure = () => {
        const w = Math.max(40, Math.floor(wrap.clientWidth || 0));
        const h = Math.max(40, Math.floor(wrap.clientHeight || 0));
        const dpr = clampN(window.devicePixelRatio || 1, 1, 2);
        if (w !== st.pw || h !== st.ph || dpr !== st.dpr) {
            st.pw = w;
            st.ph = h;
            st.dpr = dpr;
            cv.width = Math.round(w * dpr);
            cv.height = Math.round(h * dpr);
        }
        return { w: st.pw, h: st.ph };
    };

    /* ── 四角调节点（每个圈选矩形各 4 个）──────────────────────── */
    const boxCornerPoints = (b) => {
        const F = st.frame;
        if (!b) return [];
        const raw = [
            [b[0], b[1]],
            [b[0] + b[2], b[1]],
            [b[0], b[1] + b[3]],
            [b[0] + b[2], b[1] + b[3]],
        ];
        return raw.map(([x, y], i) => ({
            x: F.x + x * F.w,
            y: F.y + y * F.h,
            sx: CORNER_SIGNS[i][0],
            sy: CORNER_SIGNS[i][1],
        }));
    };

    /* ── 绘制 ───────────────────────────────────────────────────── */
    const paint = () => {
        const { w: pw, h: ph } = measure();
        const ctx = cv.getContext("2d");
        if (!ctx) return;
        ctx.setTransform(st.dpr, 0, 0, st.dpr, 0, 0);
        ctx.clearRect(0, 0, pw, ph);

        if (!st.thumb || st.imgW <= 0 || st.imgH <= 0) {
            ctx.fillStyle = "rgba(0,0,0,.45)";
            ctx.font = "13px system-ui, sans-serif";
            ctx.textAlign = "center";
            ctx.textBaseline = "middle";
            ctx.fillText(st.note || "点「刷新图片」读取上游图片", pw / 2, ph / 2);
            return;
        }

        const [W, H] = sceneSize(node, st.imgW, st.imgH);
        st.scene = [W, H];
        const k = Math.max(0.0001, Math.min(pw / W, ph / H));
        const fw = W * k, fh = H * k;
        st.frame = { k, x: (pw - fw) / 2, y: (ph - fh) / 2, w: fw, h: fh };
        const F = st.frame;

        ctx.fillStyle = "#0f0f13";
        ctx.fillRect(F.x, F.y, F.w, F.h);
        try {
            ctx.imageSmoothingQuality = "high";
            ctx.drawImage(st.thumb, F.x, F.y, F.w, F.h);
        } catch (_) { /* ignore */ }
        ctx.strokeStyle = FRAME_LINE;
        ctx.lineWidth = 1;
        ctx.strokeRect(F.x + 0.5, F.y + 0.5, Math.max(1, F.w - 1), Math.max(1, F.h - 1));

        // 裁剪范围只在后端用（预览里不画框，避免和遮罩混淆）
        const crop = computeCrop(node, st.paint, st.imgW, st.imgH);
        st.crop = crop;
        st.maskEmpty = !paintBBoxPx(st.paint, st.imgW, st.imgH);
        st.sample = sceneSize(node, crop.w, crop.h);

        const color = maskColorValue(node);
        if (st.resultMask) {
            // 后端推回的最终遮罩（硬边二值，含输入遮罩并集）：自带颜色 + alpha
            ctx.save();
            ctx.globalAlpha = 0.45;
            try { ctx.drawImage(st.resultMask, F.x, F.y, F.w, F.h); } catch (_) { /* ignore */ }
            ctx.restore();
        } else {
            ctx.save();
            ctx.beginPath();
            ctx.rect(F.x, F.y, F.w, F.h);
            ctx.clip();
            ctx.globalAlpha = 0.45;
            ctx.fillStyle = color;
            ctx.strokeStyle = color;
            ctx.lineCap = "round";
            ctx.lineJoin = "round";
            for (const stroke of st.paint.strokes) {
                const r = Math.max(0.5, stroke.r * F.w);
                const pts = stroke.pts.map((pt) => [F.x + pt[0] * F.w, F.y + pt[1] * F.h]);
                if (pts.length === 1) {
                    ctx.beginPath();
                    ctx.arc(pts[0][0], pts[0][1], r, 0, Math.PI * 2);
                    ctx.fill();
                    continue;
                }
                ctx.lineWidth = Math.max(1, r * 2);
                ctx.beginPath();
                ctx.moveTo(pts[0][0], pts[0][1]);
                for (let i = 1; i < pts.length; i += 1) ctx.lineTo(pts[i][0], pts[i][1]);
                ctx.stroke();
            }
            // 圈选选区（可多个）+ 正在拖出来的草稿选区
            const drawBox = (b, draft) => {
                const bx = F.x + b[0] * F.w, by = F.y + b[1] * F.h;
                const bw = Math.max(1, b[2] * F.w), bh = Math.max(1, b[3] * F.h);
                ctx.globalAlpha = 0.45;
                ctx.fillStyle = color;
                ctx.fillRect(bx, by, bw, bh);
                ctx.globalAlpha = 1;
                ctx.strokeStyle = color;
                ctx.lineWidth = 1.5;
                ctx.setLineDash(draft ? [3, 3] : [5, 4]);
                ctx.strokeRect(bx + 1, by + 1, Math.max(1, bw - 2), Math.max(1, bh - 2));
                ctx.setLineDash([]);
            };
            for (const b of st.paint.boxes) drawBox(b, false);
            if (st.draft) {
                const d = st.draft;
                drawBox([d.left / W, d.top / H, d.w / W, d.h / H], true);
            }
            ctx.restore();
        }

        // 圈选模式：每个选区的四角调节点（方块整体画在选区内侧）
        if (st.paint.mode === "box") {
            st.paint.boxes.forEach((b, bi) => {
                const pts = boxCornerPoints(b);
                for (let i = 0; i < pts.length; i += 1) {
                    const p = pts[i];
                    const hot = st.hoverBox === bi && st.hoverCorner === i;
                    const s = hot ? 10 : 8;
                    const x0 = p.sx < 0 ? p.x : p.x - s;
                    const y0 = p.sy < 0 ? p.y : p.y - s;
                    ctx.fillStyle = hot ? FRAME_LINE : HANDLE_FILL;
                    ctx.strokeStyle = HANDLE_LINE;
                    ctx.lineWidth = 1;
                    ctx.beginPath();
                    ctx.rect(x0 + 0.5, y0 + 0.5, s - 1, s - 1);
                    ctx.fill();
                    ctx.stroke();
                }
            });
        }

        // 状态行
        ctx.textAlign = "left";
        ctx.textBaseline = "alphabetic";
        ctx.font = "11px ui-monospace, Consolas, monospace";
        const parts = [`采样 ${st.sample[0]}×${st.sample[1]}`];
        if (!st.crop.full) parts.push(`裁剪 ${st.crop.w}×${st.crop.h}`);
        parts.push(`原图 ${st.imgW}×${st.imgH}`);
        if (st.maskEmpty) {
            parts.push("遮罩为空→整图");
        } else if (st.paint.mode === "box") {
            const n = st.paint.boxes.length;
            parts.push(n ? `圈选 ${n} 个（右键删单个）` : "拖出矩形选区");
        } else {
            parts.push(`笔刷 ${Math.max(1, Math.round(st.paint.brush * W))}px`);
        }
        if (st.note) parts.push(st.note);
        const label = parts.join("  ·  ");
        const textW = ctx.measureText(label).width;
        ctx.fillStyle = "rgba(10,10,14,.72)";
        ctx.fillRect(0, ph - 19, Math.min(pw, textW + 12), 19);
        ctx.fillStyle = TEXT_COLOR;
        ctx.fillText(label, 6, ph - 5);
    };

    const requestDraw = () => {
        if (st.raf) return;
        st.raf = requestAnimationFrame(() => {
            st.raf = 0;
            if (!st.alive) return;
            try { paint(); } catch (err) { console.warn("[XB-BOX 遮罩添加] 绘制失败", err); }
        });
    };

    /* ── paint 写回 ─────────────────────────────────────────────── */
    const writePaint = () => {
        if (!st.alive) return;
        const text = paintText(st.paint);
        if (readStr(node, "paint", "") === text) { st.lastPaintRaw = text; return; }
        st.lastPaintRaw = text;
        setWidgetValue(st.wPaint, text);
    };

    /* ── 撤销 / 重做（快照 paint 的 JSON）──────────────────────────── */
    const applySnapshot = (text) => {
        st.paint = parsePaint(text);
        st.resultMask = null;
        st.draft = null;
        st.hoverBox = -1;
        st.hoverCorner = -1;
        syncModeButton();
        writePaint();
        requestDraw();
    };
    const pushUndo = () => {
        const text = paintText(st.paint);
        if (st.undoStack[st.undoStack.length - 1] === text) return;   // 没变化就不叠
        st.undoStack.push(text);
        if (st.undoStack.length > MAX_UNDO) st.undoStack.shift();
        st.redoStack.length = 0;
    };
    const undo = () => {
        if (!st.undoStack.length) return;
        st.redoStack.push(paintText(st.paint));
        applySnapshot(st.undoStack.pop());
    };
    const redo = () => {
        if (!st.redoStack.length) return;
        st.undoStack.push(paintText(st.paint));
        applySnapshot(st.redoStack.pop());
    };

    /* ── 取图 ───────────────────────────────────────────────────── */
    const applyImage = (img) => {
        st.img = img;
        st.imgW = img.naturalWidth || img.width || 0;
        st.imgH = img.naturalHeight || img.height || 0;
        st.thumb = buildThumb(img, THUMB_MAX);
        st.resultMask = null;
        st.note = "";
        requestDraw();
    };

    /** clearMasks = 用户主动「刷新图片」时连遮罩一起清掉（自动刷新不能清，否则会冲掉工作流里存的遮罩） */
    function refreshImage(announce, clearMasks) {
        if (clearMasks) clearMask();
        const value = linkedImageValue(node);
        if (!value) {
            if (announce) {
                st.img = null; st.thumb = null; st.imgW = st.imgH = 0;
                st.note = "「图像」端口没有可读的图片文件";
                requestDraw();
            }
            return;
        }
        const url = viewUrl(value, ++st.loadSeq);
        if (!url) return;
        const img = new Image();
        img.onload = () => {
            if (!st.alive) return;
            applyImage(img);
        };
        img.onerror = () => {
            if (!st.alive) return;
            st.img = null; st.thumb = null; st.imgW = st.imgH = 0;
            st.note = "图片读不到：" + (parseAnnotated(value).filename || "?");
            requestDraw();
        };
        img.src = url;
    }

    /* ── 交互 ───────────────────────────────────────────────────── */
    const setCursor = (next) => {
        if (st.cursor === next) return;
        st.cursor = next;
        cv.style.cursor = next;
    };

    /** 点到线段的距离（场景像素） */
    const segDist = (px, py, x1, y1, x2, y2) => {
        const dx = x2 - x1, dy = y2 - y1;
        const len2 = dx * dx + dy * dy;
        if (len2 <= 1e-9) return Math.hypot(px - x1, py - y1);
        const t = clampN(((px - x1) * dx + (py - y1) * dy) / len2, 0, 1);
        return Math.hypot(px - (x1 + dx * t), py - (y1 + dy * t));
    };

    /** 命中某个选区的四角：后画的在上面，先命中它 */
    const hitCorner = (n) => {
        for (let bi = st.paint.boxes.length - 1; bi >= 0; bi -= 1) {
            const pts = boxCornerPoints(st.paint.boxes[bi]);
            for (let i = 0; i < pts.length; i += 1) {
                if (Math.abs(n.px - pts[i].x) <= CORNER_HIT && Math.abs(n.py - pts[i].y) <= CORNER_HIT) {
                    return { box: bi, corner: i };
                }
            }
        }
        return null;
    };

    /** 命中某个选区内部（后画的优先） */
    const hitBox = (n) => {
        for (let bi = st.paint.boxes.length - 1; bi >= 0; bi -= 1) {
            const b = st.paint.boxes[bi];
            if (n.nx >= b[0] && n.nx <= b[0] + b[2] && n.ny >= b[1] && n.ny <= b[1] + b[3]) return bi;
        }
        return -1;
    };

    /** 命中某条手绘笔画（容差 = 笔刷半径） */
    const hitStroke = (n) => {
        const [W, H] = st.scene;
        const px = n.nx * W, py = n.ny * H;
        for (let si = st.paint.strokes.length - 1; si >= 0; si -= 1) {
            const s = st.paint.strokes[si];
            const r = Math.max(3, s.r * W);
            const pts = s.pts;
            if (!pts.length) continue;
            if (pts.length === 1) {
                if (Math.hypot(px - pts[0][0] * W, py - pts[0][1] * H) <= r) return si;
                continue;
            }
            for (let i = 1; i < pts.length; i += 1) {
                const d = segDist(px, py, pts[i - 1][0] * W, pts[i - 1][1] * H,
                    pts[i][0] * W, pts[i][1] * H);
                if (d <= r) return si;
            }
        }
        return -1;
    };

    /** 把场景像素空间的矩形写进 boxes[index]（夹在图像内） */
    const writeBoxPx = (index, left, top, w, h) => {
        const [W, H] = st.scene;
        const bw = clampN(w, 0, W);
        const bh = clampN(h, 0, H);
        const l = clampN(left, 0, W - bw);
        const t = clampN(top, 0, H - bh);
        if (index >= 0 && index < st.paint.boxes.length) {
            st.paint.boxes[index] = [l / W, t / H, bw / W, bh / H];
        }
    };

    /** 两个场景像素点 → 夹在图像内的矩形 {left, top, w, h}（拖过头自动翻向） */
    const rectFromDrag = (ax, ay, bx, by) => {
        const [W, H] = st.scene;
        const x0 = clampN(Math.min(ax, bx), 0, W);
        const x1 = clampN(Math.max(ax, bx), 0, W);
        const y0 = clampN(Math.min(ay, by), 0, H);
        const y1 = clampN(Math.max(ay, by), 0, H);
        return { left: x0, top: y0, w: x1 - x0, h: y1 - y0 };
    };

    const updateHover = (ev) => {
        if (!st.imgW) { setCursor("default"); return; }
        const n = toNorm(ev);
        if (st.paint.mode !== "box") {
            if (st.hoverBox !== -1 || st.hoverCorner !== -1) {
                st.hoverBox = -1; st.hoverCorner = -1; requestDraw();
            }
            setCursor(insideFrame(n) ? "crosshair" : "default");
            return;
        }
        const hit = hitCorner(n);
        if (hit) {
            if (st.hoverBox !== hit.box || st.hoverCorner !== hit.corner) {
                st.hoverBox = hit.box; st.hoverCorner = hit.corner; requestDraw();
            }
            setCursor(CORNER_CURSORS[hit.corner]);
            return;
        }
        const had = st.hoverBox !== -1 || st.hoverCorner !== -1;
        st.hoverBox = -1; st.hoverCorner = -1;
        if (hitBox(n) >= 0) setCursor("grab");
        else setCursor(insideFrame(n) ? "crosshair" : "default");
        if (had) requestDraw();
    };

    const onPointerDown = (ev) => {
        if (ev.button !== 0) return;
        ev.preventDefault();
        ev.stopPropagation();
        if (!st.thumb) { refreshImage(true); return; }
        const n = toNorm(ev);
        const [W, H] = st.scene;

        if (st.paint.mode === "free") {
            if (!insideFrame(n)) return;
            // Alt + 拖动 = 擦除：删掉碰到的笔画（谁先被碰到删谁，后续可撤销）
            if (ev.altKey) {
                st.drag = { mode: "erase", pushed: false };
                st.resultMask = null;
                try { cv.setPointerCapture(ev.pointerId); } catch (_) { /* ignore */ }
                const si = hitStroke(n);
                if (si >= 0) {
                    pushUndo();
                    st.drag.pushed = true;
                    st.paint.strokes.splice(si, 1);
                }
                requestDraw();
                return;
            }
            if (st.paint.strokes.length > 900) return;      // 笔画太多就别再加了
            pushUndo();
            const stroke = { r: st.paint.brush, pts: [[clampN(n.nx, 0, 1), clampN(n.ny, 0, 1)]] };
            st.paint.strokes.push(stroke);
            st.drag = { mode: "paint", stroke, pushed: true };
            st.resultMask = null;
        } else {
            const hit = hitCorner(n);
            if (hit) {
                const b = st.paint.boxes[hit.box];
                const ax = (CORNER_SIGNS[hit.corner][0] < 0 ? b[0] + b[2] : b[0]) * W;
                const ay = (CORNER_SIGNS[hit.corner][1] < 0 ? b[1] + b[3] : b[1]) * H;
                st.drag = { mode: "resize", box: hit.box, anchorX: ax, anchorY: ay,
                    pushed: false };
                setCursor(CORNER_CURSORS[hit.corner]);
            } else {
                const bi = hitBox(n);
                if (bi >= 0) {
                    pushUndo();
                    // 抓到的选区提到最上层（重叠时抓的就是最上面那个）
                    if (bi !== st.paint.boxes.length - 1) {
                        st.paint.boxes.push(st.paint.boxes.splice(bi, 1)[0]);
                    }
                    const b = st.paint.boxes[st.paint.boxes.length - 1];
                    st.drag = {
                        mode: "move", box: st.paint.boxes.length - 1,
                        boxW: b[2] * W, boxH: b[3] * H,
                        offX: n.nx * W - b[0] * W, offY: n.ny * H - b[1] * H, pushed: true,
                    };
                    setCursor("grabbing");
                } else if (insideFrame(n)) {
                    const sx = n.nx * W, sy = n.ny * H;
                    st.drag = { mode: "newbox", startX: sx, startY: sy };
                    st.draft = { left: sx, top: sy, w: 0, h: 0 };
                } else {
                    return;
                }
            }
            st.resultMask = null;
        }
        try { cv.setPointerCapture(ev.pointerId); } catch (_) { /* ignore */ }
        requestDraw();
    };

    const onPointerMove = (ev) => {
        if (!st.drag) { updateHover(ev); return; }
        ev.preventDefault();
        ev.stopPropagation();
        const n = toNorm(ev);
        const [W, H] = st.scene;
        const gx = clampN(n.nx, 0, 1) * W;
        const gy = clampN(n.ny, 0, 1) * H;
        const drag = st.drag;

        if (drag.mode === "paint") {
            const stroke = drag.stroke;
            const last = stroke.pts[stroke.pts.length - 1];
            const dx = (gx / W) - last[0], dy = (gy / H) - last[1];
            // 采样阈值：太小会写一堆重复点，太大线会折
            if (dy * dy + dx * dx >= 0.000004 && stroke.pts.length < MAX_POINTS) {
                stroke.pts.push([gx / W, gy / H]);
            }
            requestDraw();
            return;
        }

        if (drag.mode === "erase") {
            const si = hitStroke(n);
            if (si >= 0) {
                if (!drag.pushed) { pushUndo(); drag.pushed = true; }
                st.paint.strokes.splice(si, 1);
                st.resultMask = null;
                requestDraw();
            }
            return;
        }

        if (drag.mode === "newbox") {
            st.draft = rectFromDrag(drag.startX, drag.startY, gx, gy);
            requestDraw();
            return;
        }

        if (drag.mode === "move") {
            if (!drag.pushed) { pushUndo(); drag.pushed = true; }
            writeBoxPx(drag.box, gx - drag.offX, gy - drag.offY, drag.boxW, drag.boxH);
            requestDraw();
            return;
        }

        if (drag.mode === "resize") {
            if (!drag.pushed) { pushUndo(); drag.pushed = true; }
            const r = rectFromDrag(drag.anchorX, drag.anchorY, gx, gy);
            writeBoxPx(drag.box, r.left, r.top, r.w, r.h);
            requestDraw();
        }
    };

    const onPointerUp = (ev) => {
        if (!st.drag) return;
        const drag = st.drag;
        st.drag = null;
        try { cv.releasePointerCapture(ev.pointerId); } catch (_) { /* ignore */ }
        if (drag.mode === "newbox") {
            const d = st.draft;
            st.draft = null;
            if (d && d.w >= 3 && d.h >= 3 && st.paint.boxes.length < MAX_BOXES) {
                pushUndo();
                const [W, H] = st.scene;
                st.paint.boxes.push([d.left / W, d.top / H, d.w / W, d.h / H]);
            }
        }
        writePaint();
        updateHover(ev);
        requestDraw();
    };

    const onWheel = (ev) => {
        ev.preventDefault();
        ev.stopPropagation();
        if (!st.thumb || st.paint.mode !== "free") return;
        const n = toNorm(ev);
        if (!insideFrame(n)) return;
        const factor = ev.deltaY > 0 ? 1 / 1.15 : 1.15;
        const now = Date.now();
        if (now - (st.lastBrushUndo || 0) > 600) {
            pushUndo();
            st.lastBrushUndo = now;
        }
        st.paint.brush = clampN(st.paint.brush * factor, BRUSH_MIN, BRUSH_MAX);
        writePaint();
        requestDraw();
    };

    const clearMask = () => {
        if (!st.paint.strokes.length && !st.paint.boxes.length && !st.draft) return;
        pushUndo();
        st.paint.strokes = [];
        st.paint.boxes = [];
        st.draft = null;
        st.resultMask = null;
        st.hoverBox = -1;
        st.hoverCorner = -1;
        writePaint();
        requestDraw();
    };

    /** 右键：删掉点到的那一个（选区 / 笔画）；点在空白处 = 全部清空 */
    const removeAt = (ev) => {
        const n = toNorm(ev);
        const hit = hitCorner(n);
        if (hit) {
            pushUndo();
            st.paint.boxes.splice(hit.box, 1);
        } else {
            const bi = hitBox(n);
            if (bi >= 0) {
                pushUndo();
                st.paint.boxes.splice(bi, 1);
            } else {
                const si = hitStroke(n);
                if (si >= 0) { pushUndo(); st.paint.strokes.splice(si, 1); }
                else { clearMask(); return; }
            }
        }
        st.resultMask = null;
        st.hoverBox = -1;
        st.hoverCorner = -1;
        writePaint();
        requestDraw();
    };

    cv.addEventListener("pointerdown", onPointerDown);
    cv.addEventListener("pointermove", onPointerMove);
    cv.addEventListener("pointerup", onPointerUp);
    cv.addEventListener("pointercancel", onPointerUp);
    // ⚠️ 滚轮必须挂在 window 的**捕获**阶段：前端在 document 捕获阶段就截断了 wheel（拿来缩放画布），
    //    挂在 canvas 上永远收不到（实测「滚轮调笔刷」完全不生效，反而把画布放大了）。
    const onWheelCapture = (ev) => {
        if (!st.alive) return;
        try { if (!wrap.contains(ev.target)) return; } catch (_) { return; }
        onWheel(ev);
    };
    window.addEventListener("wheel", onWheelCapture, { capture: true, passive: false });
    cv.addEventListener("contextmenu", (ev) => {
        ev.preventDefault();
        ev.stopPropagation();
        removeAt(ev);      // 右键点到哪个删哪个，点空白处清空全部
    });
    cv.addEventListener("pointerleave", () => {
        if (st.drag) return;
        st.hoverCorner = -1;
        st.hoverBox = -1;
        setCursor("default");
        requestDraw();
    });
    cv.addEventListener("dblclick", (ev) => {
        ev.preventDefault();
        ev.stopPropagation();
        refreshImage(true, true);
    });

    // 撤销 / 重做：鼠标在预览上，或节点处于选中状态时生效（Ctrl+Z / Ctrl+Y / Ctrl+Shift+Z）
    wrap.addEventListener("pointerenter", () => { st.hoverPreview = true; });
    wrap.addEventListener("pointerleave", () => { st.hoverPreview = false; });
    // pointerenter 在「刷新后鼠标本来就在预览上」时不会再触发，补一个全局 pointermove 判定
    const onPointerMoveTrack = (ev) => {
      if (!st.alive) return;
      try { st.hoverPreview = wrap.contains(ev.target); } catch (_) { /* ignore */ }
    };
    window.addEventListener("pointermove", onPointerMoveTrack, { capture: true, passive: true });
    const onKeyDown = (ev) => {
        if (!st.alive) return;
        if (!(ev.ctrlKey || ev.metaKey)) return;
        const key = String(ev.key || "").toLowerCase();
        if (key !== "z" && key !== "y") return;
        const sel = app?.canvas?.selected_nodes;
        const selected = !!(sel && (sel[node.id] || Object.values(sel).includes(node)));
        if (!selected && !st.hoverPreview) return;
        ev.preventDefault();
        ev.stopPropagation();
        if (key === "y" || ev.shiftKey) redo();
        else undo();
    };
    window.addEventListener("keydown", onKeyDown, { capture: true });

    /* ── 参数变化 → 重画（只在值真变时刷）───────────────────────── */
    const watchWidgets = () => {
        const raw = readStr(node, "paint", "");
        const stamp = [readStr(node, "upscale_method", ""), readNum(node, "megapixels", 0),
                       readInt(node, "resolution_steps", 0),
                       readBool(node, "crop_to_mask", true) ? 1 : 0,
                       readBool(node, "removal_tint", false) ? 1 : 0,
                       raw, maskColorValue(node)].join("|");
        if (stamp === st.widgetStamp) return;
        st.widgetStamp = stamp;
        if (raw !== st.lastPaintRaw) {
            st.lastPaintRaw = raw;
            st.paint = parsePaint(raw);
            st.resultMask = null;
            syncModeButton();
        }
        if (st.colorInput) {
            try { st.syncColor?.(); } catch (_) { /* ignore */ }
        }
        requestDraw();
    };

    st.repaint = paint;
    st.refresh = () => refreshImage(true);
    st.watch = watchWidgets;
    st.syncMode = syncModeButton;
    node.__xbMaState = st;

    let frameCount = 0;
    const tick = () => {
        if (!st.alive) return;
        frameCount += 1;
        if (frameCount % 3 === 0) {
            try { watchWidgets(); } catch (_) { /* ignore */ }
        }
        st.raf2 = requestAnimationFrame(tick);
    };

    try {
        if (typeof ResizeObserver === "function") {
            st.observer = new ResizeObserver(() => requestDraw());
            st.observer.observe(wrap);
        }
    } catch (_) { /* ignore */ }
    window.addEventListener("resize", requestDraw);

    setTimeout(() => { requestDraw(); try { refreshImage(false); } catch (_) { /* ignore */ } }, 0);
    setTimeout(() => { requestDraw(); }, 400);

    /** 新建节点：按实际内容补一次合理尺寸；加载工作流（走了 onConfigure）绝不插手 */
    const applyDefaultSize = () => {
        try {
            if (node.__xbConfigured) return;
            const el = document.querySelector('.lg-node[data-node-id="' + node.id + '"]');
            if (!el) return;
            const scale = Math.abs(Number(app?.canvas?.ds?.scale)) || 1;
            const needW = Math.ceil((el.offsetWidth || 0) / scale);
            const needH = Math.ceil((el.offsetHeight || 0) / scale);
            const w = Math.max(Number(node.size?.[0]) || 0, Math.min(needW || 0, 900), 420);
            const h = Math.max(Number(node.size?.[1]) || 0, Math.min(needH || 0, 900));
            if (h > (Number(node.size?.[1]) || 0) + 4 || w > (Number(node.size?.[0]) || 0) + 4) {
                node.setSize([w, h]);
            }
        } catch (_) { /* ignore */ }
    };
    setTimeout(applyDefaultSize, 600);

    st.raf2 = requestAnimationFrame(tick);

    const origRemoved = node.onRemoved;
    node.onRemoved = function () {
        st.alive = false;
        try { cancelAnimationFrame(st.raf2); } catch (_) { /* ignore */ }
        try { cancelAnimationFrame(st.raf); } catch (_) { /* ignore */ }
        try { st.observer?.disconnect?.(); } catch (_) { /* ignore */ }
        try { window.removeEventListener("resize", requestDraw); } catch (_) { /* ignore */ }
        try { window.removeEventListener("wheel", onWheelCapture, { capture: true }); } catch (_) { /* ignore */ }
        try { window.removeEventListener("keydown", onKeyDown, { capture: true }); } catch (_) { /* ignore */ }
        try { window.removeEventListener("pointermove", onPointerMoveTrack, { capture: true }); } catch (_) { /* ignore */ }
        return origRemoved?.apply(this, arguments);
    };

    // 后端 ui 预览：跑过一次之后，把最终遮罩（已按遮罩颜色着色）叠在图上
    node.onExecuted = function (message) {
        try {
            const maskFile = message?.xb_maskadd_mask?.[0];
            if (!maskFile) return;
            const mi = new Image();
            mi.onload = () => {
                if (!st.alive) return;
                st.resultMask = mi;
                requestDraw();
            };
            mi.onerror = () => { st.resultMask = null; };
            mi.src = fileUrl(maskFile, ++st.loadSeq);
        } catch (err) {
            console.warn("[XB-BOX 遮罩添加] 处理运行结果预览失败", err);
        }
    };
}

/* ============================================================
 *  扩展注册
 * ============================================================ */
app.registerExtension({
    name: "XB_ToolBox.MaskAdd",
    async beforeRegisterNodeDef(nodeType, nodeData) {
        if (nodeData.name !== NODE_TYPE) return;

        const onNodeCreated = nodeType.prototype.onNodeCreated;
        nodeType.prototype.onNodeCreated = function () {
            if (onNodeCreated) onNodeCreated.apply(this, arguments);
            try {
                setup(this);
            } catch (err) {
                console.error("[XB-BOX 遮罩添加] 初始化失败", err);
            }
        };

        const onConfigure = nodeType.prototype.onConfigure;
        nodeType.prototype.onConfigure = function () {
            this.__xbConfigured = true;      // 尺寸来自工作流文件，不要再按内容“纠正”
            const r = onConfigure ? onConfigure.apply(this, arguments) : undefined;
            const node = this;
            try { migrateOldWidgets(node); } catch (_) { /* ignore */ }
            setTimeout(() => {
                try {
                    const wPaint = (node.widgets || []).find((x) => x && x.name === "paint");
                    const wFill = (node.widgets || []).find((x) => x && x.name === "fill_color");
                    if (wPaint) setWidgetHidden(node, wPaint, true);
                    if (wFill) setWidgetHidden(node, wFill, true);
                    refreshWidgets(node);
                    const st = node.__xbMaState;
                    if (st) {
                        st.paint = parsePaint(readStr(node, "paint", ""));
                        st.lastPaintRaw = readStr(node, "paint", "");
                        st.widgetStamp = "";
                        st.drag = null;
                        st.draft = null;
                        st.undoStack = [];
                        st.redoStack = [];
                        st.resultMask = null;
                        try { st.syncMode?.(); } catch (_) { /* ignore */ }
                        try { st.syncColor?.(); } catch (_) { /* ignore */ }
                        try { st.watch?.(); } catch (_) { /* ignore */ }
                        st.refresh?.();
                        try { st.repaint?.(); } catch (_) { /* ignore */ }
                    }
                } catch (err) {
                    console.warn("[XB-BOX 遮罩添加] 载入后刷新失败", err);
                }
            }, 0);
            return r;
        };
    },
});
