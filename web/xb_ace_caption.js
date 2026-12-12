/**
 * XB-BOX - 🎵 ACE 风格描述 — 前端面板
 * ============================================================
 * 节点：XB_AceCaption（后端 nodes_audio/nodes_ace_caption.py）
 * 职责：
 *   ① ✨ 配方联动：20 条配方一键回填（数据来自 /xb_toolbox/ace_music，单一数据源）
 *   ② 手改任一维度 → 配方切回「自定义」
 *   ③ 「细分风格」随「曲风」联动（28 家族 → 88 官方风格）
 *
 * 选项文本带 `[官方]` / `[社区]` 前缀（后端生成），这里只做匹配，不解标签。
 */

import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";
import { refreshWidgets, setWidgetValue } from "./xb_compat.js";

const NODE_TYPE = "XB_AceCaption";
const RECIPE = "配方";
const CUSTOM = "自定义 / Custom";
const FAMILY = "曲风";
const STYLE = "细分风格";
const FOLLOW = "跟随曲风 / Follow Genre";

function getWidget(node, name) {
    return (node?.widgets || []).find((w) => w?.name === name) || null;
}

/** 去掉开头的 [中文] 前缀 */
function plain(text) {
    return String(text || "").replace(/^\[[^\]]*\]\s*/, "");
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

let applying = false;

function setComboValues(node, name, values) {
    const w = getWidget(node, name);
    if (!w) return;
    w.options = w.options || {};
    w.options.values = values;
    if (!values.includes(w.value)) setWidgetValue(w, values[0]);
}

/** 曲风 → 细分风格 */
function applyFamilyStyles(node, forceFollow) {
    const family = plain(getWidget(node, FAMILY)?.value);
    const styles = dataCache?.styles_by_family?.[family] || [];
    const values = [FOLLOW, ...styles];
    const current = getWidget(node, STYLE)?.value;
    setComboValues(node, STYLE, values);
    if (forceFollow || !values.includes(current)) setWidgetValue(getWidget(node, STYLE), FOLLOW);
    refreshWidgets(node);
}

function applyRecipe(node) {
    const label = getWidget(node, RECIPE)?.value;
    if (!label || label === CUSTOM) return;
    const values = dataCache?.recipes?.[label];
    if (!values) return;
    applying = true;
    if (values[FAMILY]) {
        const familyWidget = getWidget(node, FAMILY);
        const target = familyWidget?.options?.values?.find((v) => plain(v) === plain(values[FAMILY]));
        if (familyWidget && target) {
            setWidgetValue(familyWidget, target);
            applyFamilyStyles(node, false);
        }
    }
    for (const name of Object.keys(values)) {
        const w = getWidget(node, name);
        if (w && w.value !== values[name]) setWidgetValue(w, values[name]);
    }
    applying = false;
}

function resetRecipeIfEdited(node, changedWidget) {
    if (applying || changedWidget === RECIPE) return;
    const recipeWidget = getWidget(node, RECIPE);
    if (recipeWidget && recipeWidget.value !== CUSTOM) setWidgetValue(recipeWidget, CUSTOM);
}

app.registerExtension({
    name: "XB.AceCaption",
    async beforeRegisterNodeDef(nodeType, nodeData) {
        if (nodeData?.name !== NODE_TYPE) return;
        const onNodeCreated = nodeType.prototype.onNodeCreated;
        nodeType.prototype.onNodeCreated = function () {
            const result = onNodeCreated?.apply(this, arguments);
            const self = this;
            if (!getWidget(self, RECIPE)) return result;

            loadData().then(() => applyFamilyStyles(self, false));

            const onRecipe = () => loadData().then(() => applyRecipe(self));
            const onFamily = () => {
                applying = true;
                applyFamilyStyles(self, true);
                applying = false;
            };

            for (const w of self.widgets || []) {
                const origCb = w.callback;
                w.callback = function () {
                    const value = origCb?.apply(this, arguments);
                    if (w.name === RECIPE) onRecipe();
                    else if (w.name === FAMILY) onFamily();
                    else resetRecipeIfEdited(self, w.name);
                    return value;
                };
            }

            const origChanged = self.onWidgetChanged;
            self.onWidgetChanged = function (name, ...rest) {
                const value = origChanged?.apply(this, arguments);
                if (name === RECIPE) onRecipe();
                else if (name === FAMILY) onFamily();
                else if (name) resetRecipeIfEdited(self, name);
                return value;
            };

            return result;
        };
    },
});
