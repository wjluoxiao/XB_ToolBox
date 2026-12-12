/**
 * XB-BOX - 🎵 ACE 预检 — 节点内报告面板
 * ============================================================
 * 节点：XB_AceCheck（后端 nodes_audio/nodes_ace_check.py）
 * 后端通过 ui.text 回传两段报告（歌词 / 设定），这里写进只读面板。
 * 报告只是提醒，不会阻断执行。
 */

import { app } from "../../scripts/app.js";
import { refreshWidgets } from "./xb_compat.js";

const NODE_TYPE = "XB_AceCheck";
const PANEL = "xb_ace_check_view";
const HEIGHT = 220;

function getText(message) {
    if (!message) return "";
    const text = message.text ?? message;
    if (Array.isArray(text)) return text.join("\n");
    return String(text ?? "");
}

function ensurePanel(node) {
    if (node.__xbAceCheckEl) return node.__xbAceCheckEl;
    const el = document.createElement("div");
    el.style.cssText = "box-sizing:border-box;width:100%;height:100%;overflow:auto;padding:8px;"
        + "font:12px/1.55 ui-monospace,Consolas,monospace;white-space:pre-wrap;word-break:break-word;"
        + "color:#d6d6d6;background:#191a1d;border:1px solid #333;border-radius:6px;";
    el.textContent = "（运行后显示预检结果）";
    const widget = node.addDOMWidget?.(PANEL, "text", el, {
        serialize: false,
        hideOnZoom: false,
        getMinHeight: () => HEIGHT,
    });
    node.__xbAceCheckEl = el;
    node.__xbAceCheckWidget = widget;
    return el;
}

function paint(node, text) {
    const el = ensurePanel(node);
    if (!el || !text) return;
    el.textContent = text;
    el.scrollTop = 0;
    try {
        node.properties = node.properties || {};
        node.properties.xb_ace_check_text = text;
    } catch (_) { /* ignore */ }
    refreshWidgets(node);
}

app.registerExtension({
    name: "XB.AceCheck",
    async beforeRegisterNodeDef(nodeType, nodeData) {
        if (nodeData?.name !== NODE_TYPE) return;

        const onNodeCreated = nodeType.prototype.onNodeCreated;
        nodeType.prototype.onNodeCreated = function () {
            const result = onNodeCreated?.apply(this, arguments);
            ensurePanel(this);
            return result;
        };

        const onConfigure = nodeType.prototype.onConfigure;
        nodeType.prototype.onConfigure = function (info) {
            const result = onConfigure?.apply(this, arguments);
            const saved = this.properties?.xb_ace_check_text;
            if (saved) paint(this, saved);
            return result;
        };

        const onExecuted = nodeType.prototype.onExecuted;
        nodeType.prototype.onExecuted = function (message) {
            const result = onExecuted?.apply(this, arguments);
            paint(this, getText(message));
            return result;
        };
    },
});
