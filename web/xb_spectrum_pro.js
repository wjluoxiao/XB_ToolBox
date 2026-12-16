/**
 * XB-BOX - 🎵 音频频谱（多模式）— 前端联动
 * ============================================================
 * 节点：XB_AudioSpectrumPro（后端 nodes/audio/nodes_audio_spectrum.py）
 * 职责：
 *   ① 「频谱类型」→ 过滤「模式」下拉框，仅保留该类型支持的渲染模式
 *   ② 「配色风格」不是 custom 时隐藏自定义颜色参数
 *
 * 模式表必须与后端 TYPE_MODES 保持一致。
 */

import { app } from "../../scripts/app.js";
import { hideWidget, refreshWidgets, setWidgetValue, showWidget } from "./xb_compat.js";

const NODE_TYPE = "XB_AudioSpectrumPro";

// 与 nodes_audio_spectrum.py 的 TYPE_MODES / *_LABELS 逐项一致
const RING_TYPE = "圆环 / Ring";
const BARS_TYPE = "柱状频谱 / Bars";
const TYPE_MODES = {
    [RING_TYPE]: [
        "向外环形 / Ring Outward",
        "向内环形 / Ring Inward",
    ],
    [BARS_TYPE]: [
        "横向柱状 / Horizontal Bars",
        "镜像柱状 / Mirrored Bars",
    ],
};

const RING_MODES = new Set(TYPE_MODES[RING_TYPE]);
// 柱状模式按槽位计算柱宽，线宽参数不起作用
const NO_LINE_WIDTH_MODES = new Set(TYPE_MODES[BARS_TYPE]);

const CUSTOM_COLOR = "自定义 / Custom";
const COLOR_FIELDS = ["color_start", "color_end", "bg_color"];
const RING_ONLY_FIELDS = ["base_radius_ratio", "max_bar_ratio"];

function getWidget(node, name) {
    return (node?.widgets || []).find((w) => w?.name === name) || null;
}

/** 读取后端下发的原始下拉选项（用于过滤，防止前端旧缓存写入已删除选项） */
function backendOptions(node, name) {
    const w = getWidget(node, name);
    const vals = w?.options?.values ?? w?.values;
    return Array.isArray(vals) ? vals.slice() : [];
}

/** 频谱类型 → 可选模式（始终与后端当前允许的选项取交集） */
function syncModes(node, resetIfInvalid) {
    const typeWidget = getWidget(node, "spectrum_type");
    const modeWidget = getWidget(node, "mode");
    if (!typeWidget || !modeWidget) return;

    const allTypes = node.__xbAllTypes || [];
    if (allTypes.length && !allTypes.includes(typeWidget.value)) {
        setWidgetValue(typeWidget, allTypes[0]);
    }

    const wanted = TYPE_MODES[typeWidget.value] || [];
    const allModes = node.__xbAllModes || [];
    const values = allModes.length ? wanted.filter((v) => allModes.includes(v)) : wanted;
    if (!values.length) return;

    modeWidget.options = modeWidget.options || {};
    modeWidget.options.values = values;
    if (resetIfInvalid || !values.includes(modeWidget.value)) {
        setWidgetValue(modeWidget, values.includes(modeWidget.value) ? modeWidget.value : values[0]);
    }
}

/** 配色风格 → 自定义颜色参数可见性 */
function syncColors(node) {
    const style = getWidget(node, "color_style")?.value;
    const show = style === CUSTOM_COLOR;
    for (const name of COLOR_FIELDS) {
        const w = getWidget(node, name);
        if (!w) continue;
        if (show) showWidget(node, w);
        else hideWidget(node, w);
    }
}

/** 按模式隐藏无效果的参数，避免出现“改了没反应”的无效组合 */
function syncVisibility(node) {
    const mode = getWidget(node, "mode")?.value;
    const isRing = RING_MODES.has(mode);
    for (const name of RING_ONLY_FIELDS) {
        const w = getWidget(node, name);
        if (!w) continue;
        if (isRing) showWidget(node, w);
        else hideWidget(node, w);
    }
    const wLine = getWidget(node, "line_width");
    if (wLine) {
        if (NO_LINE_WIDTH_MODES.has(mode)) hideWidget(node, wLine);
        else showWidget(node, wLine);
    }
}

app.registerExtension({
    name: "XB.AudioSpectrumPro",
    async beforeRegisterNodeDef(nodeType, nodeData) {
        if (nodeData?.name !== NODE_TYPE) return;

        const onNodeCreated = nodeType.prototype.onNodeCreated;
        nodeType.prototype.onNodeCreated = function () {
            const result = onNodeCreated?.apply(this, arguments);
            const self = this;
            if (!getWidget(self, "spectrum_type")) return result;

            const wType = getWidget(self, "spectrum_type");
            const wMode = getWidget(self, "mode");
            const wStyle = getWidget(self, "color_style");
            // 记录后端下发的合法选项，后续所有过滤都与它取交集
            self.__xbAllTypes = backendOptions(self, "spectrum_type");
            self.__xbAllModes = backendOptions(self, "mode");
            const wrapCallback = (w, handler) => {
                if (!w) return;
                const orig = w.callback;
                w.callback = function () {
                    const value = orig?.apply(this, arguments);
                    handler();
                    return value;
                };
            };

            wrapCallback(wType, () => {
                syncModes(self, true);
                syncVisibility(self);
                refreshWidgets(self);
            });
            wrapCallback(wMode, () => {
                syncVisibility(self);
                refreshWidgets(self);
            });
            wrapCallback(wStyle, () => {
                syncColors(self);
                refreshWidgets(self);
            });

            syncModes(self, false);
            syncColors(self);
            syncVisibility(self);
            refreshWidgets(self);
            return result;
        };

        // 加载工作流 / 撤销重做后恢复可见性，并修正旧工作流里已删除的模式值
        const onConfigure = nodeType.prototype.onConfigure;
        nodeType.prototype.onConfigure = function () {
            const result = onConfigure?.apply(this, arguments);
            if (!this.__xbAllModes) {
                this.__xbAllTypes = backendOptions(this, "spectrum_type");
                this.__xbAllModes = backendOptions(this, "mode");
            }
            syncModes(this, false);
            syncColors(this);
            syncVisibility(this);
            refreshWidgets(this);
            return result;
        };
    },
});
