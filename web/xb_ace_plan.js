/**
 * XB-BOX - 🎵 ACE 计划 — 摘要显示
 * ============================================================
 * 节点：XB_AcePlan（后端 nodes_audio/nodes_ace_plan.py）
 * 后端把解析后的摘要（BPM / 调性 / 拍号 / 语言 + 校验提醒）通过 ui.text 回传，
 * 这里写进节点内的只读面板，避免只能靠 ShowText 节点看。
 */

import { app } from "../../scripts/app.js";
import { refreshWidgets } from "./xb_compat.js";

const NODE_TYPE = "XB_AcePlan";
const PANEL = "xb_ace_plan_view";
const HEIGHT = 96;

function getText(message) {
    if (!message) return "";
    const text = message.text ?? message;
    if (Array.isArray(text)) return text.join("\n");
    return String(text ?? "");
}

function ensurePanel(node) {
    if (node.__xbAcePlanEl) return node.__xbAcePlanEl;
    const el = document.createElement("div");
    el.style.cssText = "box-sizing:border-box;width:100%;height:100%;overflow:auto;padding:6px 8px;"
        + "font:12px/1.5 ui-monospace,Consolas,monospace;white-space:pre-wrap;word-break:break-word;"
        + "color:#d6d6d6;background:#191a1d;border:1px solid #333;border-radius:6px;";
    el.textContent = "（运行后显示计划摘要）";
    const widget = node.addDOMWidget?.(PANEL, "text", el, {
        serialize: false,
        hideOnZoom: false,
        getMinHeight: () => HEIGHT,
    });
    node.__xbAcePlanEl = el;
    node.__xbAcePlanWidget = widget;
    return el;
}

app.registerExtension({
    name: "XB.AcePlan",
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
            const el = ensurePanel(this);
            const saved = this.properties?.xb_ace_plan_text;
            if (saved && el) el.textContent = saved;
            return result;
        };

        const onExecuted = nodeType.prototype.onExecuted;
        nodeType.prototype.onExecuted = function (message) {
            const result = onExecuted?.apply(this, arguments);
            const text = getText(message);
            if (text) {
                const el = ensurePanel(this);
                if (el) el.textContent = text;
                try {
                    this.properties = this.properties || {};
                    this.properties.xb_ace_plan_text = text;
                } catch (_) { /* ignore */ }
                refreshWidgets(this);
            }
            return result;
        };
    },
});
