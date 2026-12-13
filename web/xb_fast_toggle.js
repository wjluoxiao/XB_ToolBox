/**
 * XB-BOX 快速开关三件套（参考 rgthree-comfy 的 Fast Muter / Fast Groups Muter / Any Switch）
 * =====================================================================================
 *   XB_DisableGroups（禁用分组）· XB_DisableNodes（禁用节点）
 *     —— 不接线：面板/右键菜单里勾选目标，点一行就能「静音 / 绕过 / 恢复」。
 *        状态直接读写画布上节点自己的 mode（随工作流保存，和其他插件互通）。
 *   XB_AnySwitch（切换任意）
 *     —— 动态任意类型输入（默认 any_01 / any_02，连满自动追加）；没有选择控件，
 *        与 rgthree 一致：永远输出第一个非空的输入。
 *   XB_AnyIndexSwitch（切换编号）
 *     —— 动态任意类型输入（默认 value0，连满自动追加，最多 20 路）；
 *        用「编号」控件选择要输出的那一路，未选中的输入不参与执行。
 *
 * 两个「禁用」节点是**纯前端控制节点**（Python 端无输入无输出，不参与执行）：
 *   每个勾选项 = 节点表面上的一个原生 toggle widget（经典画在节点里，Nodes 2.0 是原生开关），
 *   选择结果存 node.properties；开关的 value 只是显示，真实状态直接读写画布节点的 mode。
 *   分组 / 节点都可以是子工作流（子图）里的，跨图定位后直接改它们的 mode。
 */

import { app } from "../../scripts/app.js";

const TYPE_GROUPS = "XB_DisableGroups";
const TYPE_NODES = "XB_DisableNodes";
const TYPE_SWITCH = "XB_AnySwitch";
const TYPE_INDEX_SWITCH = "XB_AnyIndexSwitch";

const MODE_ALWAYS = 0;    // 正常
const MODE_NEVER = 2;     // 静音（mute）
const MODE_BYPASS = 4;    // 绕过（bypass）

const MIN_H = 34;    // 空列表时的最小高度（提示按钮那一行）
const MIN_W = 260;

const PROP_GROUPS = "xb_groups";     // ["分组标题", …]
const PROP_NODES = "xb_nodes";       // [{ id, title }, …]
const PROP_MODE = "xb_off_mode";     // "mute" | "bypass"
const PROP_RESTRICT = "xb_toggle_restrict";   // "multi"（多选可全关全开）| "one"（永远保持一个开启）

/* ── 小工具 ───────────────────────────────────────────────────────────── */
const graphOf = (node) => node?.graph || app.graph;

/** 控件所在图的顶层根图（子图节点内部的 LGraph 有 rootGraph 指回去） */
function rootGraphOf(node) {
  const g = graphOf(node);
  return (g && (g.rootGraph || g)) || app.graph;
}

/**
 * 画布树：根图 + 所有子图（含嵌套）。
 * sg = 子图节点的 id 路径（根图为空串），用于跨子图唯一定位分组 / 节点。
 */
function graphTree(root) {
  const out = [];
  const walk = (g, sg, depth) => {
    if (!g || depth > 8) return;
    out.push({ graph: g, sg });
    for (const n of (g._nodes || [])) {
      if (n && n.subgraph) walk(n.subgraph, sg ? `${sg}/${n.id}` : String(n.id), depth + 1);
    }
  };
  walk(root || app.graph, "", 0);
  return out;
}

/** 子图路径 → 可读名字，如 "New Subgraph › 子子图" */
function sgTitleOf(root, sg) {
  if (!sg) return "";
  const names = [];
  let g = root || app.graph;
  for (const part of String(sg).split("/")) {
    const n = g ? (g._nodes || []).find((x) => String(x.id) === part) : null;
    if (!n) { names.push(`#${part}`); break; }
    names.push(n.title || n.type || `#${part}`);
    g = n.subgraph;
  }
  return names.join(" › ");
}

/** 分组条目 key：子图路径 + 标题 */
const groupKey = (sg, title) => `${sg || ""}\u0001${title}`;
/** 节点条目 key：子图路径 + 节点 id */
const nodeKey = (sg, id) => `${sg || ""}\u0001${id}`;

function allGroupsExt(root) {
  const out = [];
  for (const { graph, sg } of graphTree(root)) {
    for (const g of allGroups(graph)) out.push({ graph, sg, group: g, title: g.title });
  }
  return out;
}

function findGroupExt(root, sg, title) {
  const all = allGroupsExt(root);
  return all.find((x) => x.sg === (sg || "") && x.title === title)
    || all.find((x) => x.title === title)          // 子图改名 / 结构变化后的兜底
    || null;
}

function allNodesExt(root) {
  const out = [];
  for (const { graph, sg } of graphTree(root)) {
    for (const n of (graph?._nodes || [])) if (n) out.push({ graph, sg, node: n });
  }
  return out;
}

function findNodeExt(root, sg, id) {
  const all = allNodesExt(root);
  return all.find((x) => x.sg === (sg || "") && String(x.node.id) === String(id))
    || all.find((x) => String(x.node.id) === String(id))
    || null;
}

function ensureProps(node) {
  if (!node.properties || typeof node.properties !== "object") node.properties = {};
  return node.properties;
}

function markDirty(graph) {
  try { graph?.setDirtyCanvas?.(true, true); } catch (_) { /* ignore */ }
  try { app.canvas?.setDirty?.(true, true); } catch (_) { /* ignore */ }
}

function mkBtn(text, tip, onClick, css) {
  const b = document.createElement("button");
  b.type = "button";
  b.textContent = text;
  if (tip) b.title = tip;
  b.style.cssText = "font-size:11px;line-height:1.2;height:22px;padding:0 8px;border-radius:5px;"
    + "border:1px solid var(--xb-border);background:var(--xb-bg-raise);color:var(--xb-text);cursor:pointer;white-space:nowrap;font-family:inherit;"
    + (css || "");
  b.addEventListener("pointerdown", (e) => e.stopPropagation());
  b.addEventListener("click", (e) => { e.preventDefault(); e.stopPropagation(); onClick?.(e); });
  b.addEventListener("mouseenter", () => { b.style.background = "var(--xb-border)"; });
  b.addEventListener("mouseleave", () => { b.style.background = "var(--xb-bg-raise)"; });
  return b;
}

function allGroups(graph) {
  const list = graph?._groups || graph?.groups || [];
  return Array.from(list).filter((g) => g && typeof g.title === "string");
}

/** 分组内的节点（优先用 LiteGraph 的 _children，回退到包围盒命中） */
function groupNodes(group) {
  if (!group) return [];
  const kids = Array.isArray(group._children) ? group._children : null;
  if (kids && kids.length) return kids.filter((c) => c && c.id != null && c.type);
  const graph = group.graph || app.graph;
  const x = group.pos?.[0] ?? 0;
  const y = group.pos?.[1] ?? 0;
  const w = group.size?.[0] ?? 0;
  const h = group.size?.[1] ?? 0;
  if (!(w > 0 && h > 0)) return [];
  return (graph?._nodes || []).filter((n) => {
    const cx = (n.pos?.[0] || 0) + (n.size?.[0] || 0) / 2;
    const cy = (n.pos?.[1] || 0) + (n.size?.[1] || 0) / 2;
    return cx >= x && cx <= x + w && cy >= y && cy <= y + h;
  });
}


/** 节点属于哪个分组（没有则空串） */
function groupTitleOf(graph, target) {
  for (const g of allGroups(graph)) {
    if (groupNodes(g).some((n) => n === target || n.id === target.id)) return g.title;
  }
  return "";
}



function setModes(nodes, mode) {
  let n = 0;
  const graphs = new Set();
  for (const node of nodes) {
    try {
      node.mode = mode;
      n++;
      if (node.graph) graphs.add(node.graph);
    } catch (_) { /* ignore */ }
  }
  // 子图里的节点只会在自己的图上重绘，所以要逐个标脏
  for (const g of graphs) markDirty(g);
  markDirty(app.graph);
  return n;
}

/* ── 选择对话框（分组 / 节点）──────────────────────────────────────────── */
function openPicker(node, kind) {
  const root = rootGraphOf(node);
  const props = ensureProps(node);
  const isGroups = kind === "groups";

  // 条目：{ key, label, sub, group, sg, title|nodeId }
  const entries = [];
  if (isGroups) {
    for (const { graph, sg, group } of allGroupsExt(root)) {
      const sgName = sgTitleOf(root, sg);
      entries.push({
        key: groupKey(sg, group.title),
        label: group.title || "（未命名分组）",
        sub: `${groupNodes(group).length} 个节点${sgName ? ` · 子图 ${sgName}` : ""}`,
        group: sgName ? `子图 ${sgName}` : "",
        sg,
        title: group.title,
      });
    }
  } else {
    for (const { graph, sg, node: n } of allNodesExt(root)) {
      if (!n || n === node) continue;
      if (n.type === TYPE_GROUPS || n.type === TYPE_NODES) continue;   // 控制节点本身不列
      const sgName = sgTitleOf(root, sg);
      const innerGrp = groupTitleOf(graph, n);
      const isSg = !!n.subgraph;
      const groupParts = [sgName ? `子图 ${sgName}` : "", innerGrp].filter(Boolean);
      entries.push({
        key: nodeKey(sg, n.id),
        label: n.title || n.type || `#${n.id}`,
        sub: [isSg ? "子工作流" : String(n.type || ""), sgName ? `子图 ${sgName}` : ""].filter(Boolean).join(" · "),
        group: groupParts.join(" / ") || "（未分组）",
        sg,
        nodeId: n.id,
      });
    }
  }

  const propGroups = Array.isArray(props[PROP_GROUPS]) ? props[PROP_GROUPS] : [];
  const propNodes = Array.isArray(props[PROP_NODES]) ? props[PROP_NODES] : [];
  const savedGroupKeys = propGroups.map((x) => (typeof x === "string"
    ? groupKey("", x)
    : groupKey(x?.sg || "", x?.title ?? "")));
  const savedNodeKeys = propNodes.map((x) => nodeKey(x?.sg || "", x?.id));

  const selected = new Set(isGroups ? savedGroupKeys : savedNodeKeys);

  // 已选项按上次保存的顺序排在前面，其余保持画布顺序（排序是稳定的）
  const savedOrder = isGroups ? savedGroupKeys : savedNodeKeys;
  if (savedOrder.length) {
    const rank = new Map(savedOrder.map((k, i) => [k, i]));
    entries.sort((a, b) => (rank.has(a.key) ? rank.get(a.key) : Number.MAX_SAFE_INTEGER)
      - (rank.has(b.key) ? rank.get(b.key) : Number.MAX_SAFE_INTEGER));
  }

  const overlay = document.createElement("div");
  overlay.style.cssText = "position:fixed;inset:0;z-index:10300;background:rgba(0,0,0,.72);"
    + "display:flex;overflow:auto;";
  const panel = document.createElement("div");
  panel.style.cssText = "width:660px;max-width:94vw;max-height:86vh;margin:auto;flex:0 0 auto;display:flex;flex-direction:column;"
    + "background:var(--xb-bg);border:1px solid var(--xb-border);border-radius:8px;color:var(--xb-text);font:13px/1.55 system-ui,sans-serif;"
    + "box-shadow:0 20px 40px rgba(0,0,0,.6);overflow:hidden;";

  const head = document.createElement("div");
  head.style.cssText = "padding:12px 16px;background:var(--xb-bg-soft);border-bottom:1px solid var(--xb-border);display:flex;align-items:center;gap:10px;";
  const hTitle = document.createElement("div");
  hTitle.textContent = isGroups ? "⚙️ 选择要控制的分组" : "⚙️ 选择要控制的节点";
  hTitle.style.cssText = "flex:1 1 auto;font-size:15px;font-weight:700;color:var(--xb-text);";
  const hClose = mkBtn("✕", "关闭", () => close());
  head.append(hTitle, hClose);

  const bar = document.createElement("div");
  bar.style.cssText = "padding:10px 16px;display:flex;align-items:center;gap:8px;flex-wrap:wrap;border-bottom:1px solid #2c2c2e;";
  const search = document.createElement("input");
  search.type = "text";
  search.placeholder = isGroups ? "搜索分组…" : "搜索节点名 / 类型…";
  search.style.cssText = "flex:1 1 220px;min-width:160px;height:26px;background:var(--xb-bg);color:var(--xb-text);"
    + "border:1px solid var(--xb-border);border-radius:5px;padding:0 8px;font-size:12px;font-family:inherit;";
  const countEl = document.createElement("span");
  countEl.style.cssText = "color:var(--xb-text-dim);font-size:12px;font-variant-numeric:tabular-nums;";
  const hintEl = document.createElement("span");
  hintEl.textContent = "⠿ 拖拽可调整顺序";
  hintEl.style.cssText = "color:#6f7883;font-size:11px;";
  bar.append(search, hintEl, countEl);

  const list = document.createElement("div");
  list.style.cssText = "flex:1 1 auto;min-height:0;overflow-y:auto;padding:8px 12px;display:flex;flex-direction:column;gap:3px;";

  const foot = document.createElement("div");
  foot.style.cssText = "padding:10px 16px;border-top:1px solid var(--xb-border);display:flex;justify-content:flex-end;gap:8px;flex-wrap:wrap;background:var(--xb-bg-soft);";

  const close = () => { try { overlay.remove(); } catch (_) { /* ignore */ } };

  // 拖拽排序：被拖的行"浮起"跟随指针，落点用虚线占位框提示
  let dragKey = null, dragStartY = 0, dragging = false;
  const moveEntry = (key, targetKey, after) => {
    const from = entries.findIndex((x) => x.key === key);
    if (from < 0 || key === targetKey) return;
    const [it] = entries.splice(from, 1);
    let to = entries.findIndex((x) => x.key === targetKey);
    if (to < 0) { entries.push(it); return; }
    if (after) to += 1;
    entries.splice(to, 0, it);
  };
  const startDrag = (key, ev) => {
    const src = list.querySelector(`[data-xb-row="${CSS.escape(key)}"]`);
    if (!src) return;
    dragKey = key;
    dragStartY = ev.clientY;
    dragging = false;
    const srcRect = src.getBoundingClientRect();
    const grabY = ev.clientY - srcRect.top;
    let ghost = null, ph = null, cursorStyle = null;

    const ensureArtifacts = () => {
      if (ph) return;
      // 面板高度锁死：否则插入占位框会让面板变高、margin:auto 重新居中，
      // 整个列表会整体上移（实测 17px），落点判断就会偏。
      panel.style.height = `${Math.round(panel.getBoundingClientRect().height)}px`;
      // 源行留在原位但淡出 + 虚线框，表示"它被拿起来了"
      src.style.opacity = "0.28";
      src.style.borderStyle = "dashed";
      src.style.borderColor = "#5c5c5c";
      // 浮起的幽灵行
      ghost = src.cloneNode(true);
      ghost.removeAttribute("data-xb-row");
      ghost.setAttribute("data-xb-ghost", "1");
      ghost.style.cssText += `;position:fixed;left:${srcRect.left}px;top:${srcRect.top}px;width:${srcRect.width}px;`
        + "box-sizing:border-box;z-index:10360;pointer-events:none;margin:0;"
        + "background:var(--xb-bg-raise);border:1px solid #f59e0b;border-radius:6px;"
        + "box-shadow:0 14px 30px rgba(0,0,0,.65),0 0 0 1px rgba(245,158,11,.25);"
        + "transform:scale(1.02);opacity:.98;";
      document.body.append(ghost);
      // 落点占位（虚线槽）
      ph = document.createElement("div");
      ph.setAttribute("data-xb-ph", "1");
      ph.style.cssText = `flex:0 0 auto;height:${Math.round(srcRect.height)}px;box-sizing:border-box;`
        + "border-radius:5px;border:2px dashed #f59e0b;background:rgba(245,158,11,.10);pointer-events:none;";
      cursorStyle = document.createElement("style");
      cursorStyle.textContent = "*{cursor:grabbing !important;}";
      document.head.append(cursorStyle);
    };
    const placePh = (e) => {
      // 用"第一个中线在指针下方的行"决定落点，不受占位框插入导致的位移影响
      const rows = Array.from(list.querySelectorAll("[data-xb-row]")).filter((r) => r !== src);
      for (const row of rows) {
        const rect = row.getBoundingClientRect();
        if (e.clientY < rect.top + rect.height / 2) { row.before(ph); return; }
      }
      if (rows.length) rows[rows.length - 1].after(ph);
    };
    const cleanup = () => {
      ghost?.remove();
      ph?.remove();
      cursorStyle?.remove();
      panel.style.height = "";
      src.style.opacity = "1";
      src.style.borderStyle = "solid";
      src.style.borderColor = "var(--xb-border)";
    };
    const onMove = (e) => {
      if (!dragKey) return;
      if (!dragging && Math.abs(e.clientY - dragStartY) < 3) return;
      dragging = true;
      ensureArtifacts();
      ghost.style.top = `${Math.round(e.clientY - grabY)}px`;
      // 靠近列表上下边缘时自动滚动
      const lr = list.getBoundingClientRect();
      if (e.clientY < lr.top + 22) list.scrollTop -= 12;
      else if (e.clientY > lr.bottom - 22) list.scrollTop += 12;
      placePh(e);
    };
    const finish = (commit) => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      window.removeEventListener("pointercancel", onUp);
      const from = dragKey;
      dragKey = null;
      dragging = false;
      // 用虚线槽的位置推算插入点：优先"插到下一行之前"，否则"插到上一行之后"
      let targetKey = null, after = false;
      if (commit && ph) {
        let next = ph.nextElementSibling;
        while (next && !next.hasAttribute("data-xb-row")) next = next.nextElementSibling;
        if (next) {
          targetKey = next.getAttribute("data-xb-row");
        } else {
          let prev = ph.previousElementSibling;
          while (prev && !prev.hasAttribute("data-xb-row")) prev = prev.previousElementSibling;
          if (prev) { targetKey = prev.getAttribute("data-xb-row"); after = true; }
        }
      }
      cleanup();
      if (commit && from && targetKey && targetKey !== from) {
        moveEntry(from, targetKey, after);
        render();
      }
    };
    const onUp = () => finish(true);
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
    window.addEventListener("pointercancel", onUp);
  };

  const render = () => {
    const q = search.value.trim().toLowerCase();
    list.replaceChildren();
    let shown = 0;
    let lastGroup = null;
    for (const it of entries) {
      if (!isGroups && it.group !== lastGroup) {
        lastGroup = it.group;
        const gh = document.createElement("div");
        gh.textContent = `— ${it.group} —`;
        gh.style.cssText = "margin:6px 0 2px;color:#7f8c99;font-size:11px;";
        list.append(gh);
      }
      if (q && !(`${it.label} ${it.sub} ${it.group}`.toLowerCase().includes(q))) continue;
      shown++;
      const row = document.createElement("label");
      row.style.cssText = "display:flex;align-items:center;gap:8px;padding:5px 8px;border-radius:5px;cursor:pointer;"
        + "background:var(--xb-bg-raise);border:1px solid var(--xb-border);";
      row.dataset.xbRow = it.key;
      const grip = document.createElement("span");
      grip.textContent = "⠿";
      grip.title = "拖拽调整顺序";
      grip.style.cssText = "flex:0 0 auto;color:#6b7480;font-size:14px;line-height:1;cursor:grab;user-select:none;"
        + "padding:2px 4px;margin:-2px 0;touch-action:none;";
      grip.addEventListener("pointerdown", (e) => {
        e.preventDefault();
        e.stopPropagation();
        try { grip.setPointerCapture?.(e.pointerId); } catch (_) { /* ignore */ }
        startDrag(it.key, e);
      });
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = selected.has(it.key);
      cb.style.cssText = "width:15px;height:15px;accent-color:#f59e0b;cursor:pointer;flex:0 0 auto;";
      cb.addEventListener("change", () => {
        if (cb.checked) selected.add(it.key); else selected.delete(it.key);
        syncCount();
      });
      const name = document.createElement("span");
      name.textContent = it.label;
      name.style.cssText = "flex:1 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:#e6e6e6;";
      const sub = document.createElement("span");
      sub.textContent = it.sub || "";
      sub.style.cssText = "flex:0 0 auto;color:#7d8792;font-size:11px;";
      row.append(grip, cb, name, sub);
      list.append(row);
    }
    if (!shown) {
      const empty = document.createElement("div");
      empty.textContent = isGroups ? "当前画布上没有分组" : "没有匹配的节点";
      empty.style.cssText = "padding:16px;color:var(--xb-text-dim);text-align:center;";
      list.append(empty);
    }
    syncCount();
  };

  const syncCount = () => { countEl.textContent = `已选 ${selected.size} / ${entries.length}`; };

  const selectAll = (on) => {
    const q = search.value.trim().toLowerCase();
    for (const it of entries) {
      if (q && !(`${it.label} ${it.sub} ${it.group}`.toLowerCase().includes(q))) continue;
      if (on) selected.add(it.key); else selected.delete(it.key);
    }
    render();
  };

  const confirm = () => {
    // 顺序 = 列表里的顺序（可拖拽调整），不是勾选先后
    const chosen = entries.filter((it) => selected.has(it.key));
    if (isGroups) {
      // 根图分组仍写成字符串（兼容旧工作流），子图分组写成 { sg, title }
      props[PROP_GROUPS] = chosen.map((it) => (it.sg ? { sg: it.sg, title: it.title } : it.title));
    } else {
      props[PROP_NODES] = chosen.map((it) => {
        const hit = findNodeExt(root, it.sg, it.nodeId);
        const item = { id: it.nodeId, title: hit?.node?.title || "" };
        if (it.sg) item.sg = it.sg;
        return item;
      });
    }
    markDirty(root);
    syncRowWidgets(node);
    close();
  };

  const cancel = mkBtn("取消", "放弃修改", close);
  const ok = mkBtn("确定", "保存选择", confirm, "border-color:#3f86d0;background:#22456b;color:var(--xb-on-accent);font-weight:600;");
  foot.append(
    mkBtn("全选", "选中当前筛选结果里的全部条目", () => selectAll(true)),
    mkBtn("清空", "取消全部选择", () => selectAll(false)),
    cancel, ok,
  );

  search.addEventListener("input", render);
  overlay.addEventListener("mousedown", (e) => { if (e.target === overlay) close(); });
  panel.append(head, bar, list, foot);
  overlay.append(panel);
  document.body.append(overlay);
  render();
  setTimeout(() => { try { search.focus(); } catch (_) { /* ignore */ } }, 30);
}

/* ── 节点表面：每个勾选项就是一个原生开关 widget ──────────────────────── */
// 以前用 DOM 面板：必须量 DOM 高度再反推 node.size，量到的是「当前帧」的值，
// 缩放 / 字体 / Vue 重排一变，中间的开关窗就跟着跳（忽上忽下忽大忽小）。
// 现在直接把开关做成原生 toggle widget，位置和高度全部交给 LiteGraph 排版：
//   · 经典模式画在节点里，Nodes 2.0 渲染成原生开关，和节点自带开关一模一样；
//   · 开关永远贴着节点表面，缩放 / 刷新 / 折叠都不会错位；
//   · 真实状态仍然只存在画布节点的 mode 上，widget 的 value 只是显示（serialize:false）。
function installRowWidgets(node) {
  node.min_width = MIN_W;
  node.minWidth = MIN_W;
  node.__xbRowWidgets = [];
  node.__xbRowKeys = [];
}

function modeOffOf(node) {
  return ensureProps(node)[PROP_MODE] === "bypass" ? MODE_BYPASS : MODE_NEVER;
}

/** 切换模式：multi = 多选（可全关全开）／one = 永远保持一个开启 */
function restrictOf(node) {
  return ensureProps(node)[PROP_RESTRICT] === "one" ? "one" : "multi";
}

/** 当前行数据：[{ key, label, nodes, missing }]（分组/节点可能位于子工作流内部） */
function rowsOf(node) {
  const root = rootGraphOf(node);
  const props = ensureProps(node);
  const out = [];
  if (node.type === TYPE_GROUPS) {
    const items = Array.isArray(props[PROP_GROUPS]) ? props[PROP_GROUPS] : [];
    for (const it of items) {
      const title = typeof it === "string" ? it : (it?.title ?? "");
      const sg = typeof it === "string" ? "" : (it?.sg || "");
      const hit = findGroupExt(root, sg, title);
      const sgName = sgTitleOf(root, sg);
      out.push({
        key: groupKey(sg, title),
        label: title || "（未命名分组）",
        tip: sgName ? `子图 ${sgName}` : "",     // 子图信息只放 tooltip，不占显示名
        nodes: hit ? groupNodes(hit.group) : [],
        missing: !hit,
      });
    }
  } else {
    const items = Array.isArray(props[PROP_NODES]) ? props[PROP_NODES] : [];
    for (const it of items) {
      const sg = it?.sg || "";
      const hit = findNodeExt(root, sg, it?.id);
      // 兜底：子图被解开 / 重新打包导致 id 变了，就按标题在整棵树里找
      const n = hit?.node
        || (it?.title ? (allNodesExt(root).find((x) => x.node.title === it.title)?.node || null) : null);
      const sgName = sgTitleOf(root, sg);
      const title = it?.title || n?.title || `#${it?.id ?? "?"}`;
      out.push({
        key: nodeKey(sg, it?.id),
        label: title,                            // 只显示节点名，不加子图前缀
        tip: sgName ? `子图 ${sgName}` : "",
        nodes: n ? [n] : [],
        missing: !n,
      });
    }
  }
  return out;
}

/** 静音（2）与绕过（4）都算关闭，与当前禁用方式无关 */
function isOffMode(mode) {
  return mode === MODE_NEVER || mode === MODE_BYPASS;
}

/** 一行是否处于「开启」状态（读画布上节点的真实 mode） */
function rowEnabled(row) {
  return !!row.nodes.length && row.nodes.some((n) => !isOffMode(n.mode));
}

/** 设置某一行：按 key 找行，再按切换模式（多选 / 永远保持一个开启）改画布上的 mode */
function applyRowEnabled(node, key, want) {
  const off = modeOffOf(node);
  const one = restrictOf(node) === "one";
  const rows = rowsOf(node);
  const index = rows.findIndex((r) => r.key === key);
  const row = rows[index];
  if (!row || !row.nodes.length) return false;
  if (want) {
    if (one) rows.forEach((r, i) => { if (i !== index) setModes(r.nodes, off); });
    setModes(row.nodes, MODE_ALWAYS);
  } else {
    // 永远保持一个开启 → 不许把最后一个开启的行关掉
    if (one && !rows.some((r, i) => i !== index && rowEnabled(r))) return false;
    setModes(row.nodes, off);
  }
  return true;
}

/** 行数对齐：少补多删（每个行对应一个原生 toggle widget） */
function ensureRowWidgets(node, count) {
  const list = node.__xbRowWidgets || (node.__xbRowWidgets = []);
  while (list.length > count) {
    const w = list.pop();
    try { node.removeWidget?.(w); } catch (_) { /* ignore */ }
  }
  while (list.length < count) {
    const idx = list.length;
    const w = node.addWidget?.("toggle", `xb_row_${idx}`, false, (value) => {
      if (node.__xbSyncing) return;
      const key = (node.__xbRowKeys || [])[idx];
      // 被「永远保持一个开启」拒绝时也要回写一次，把开关拨回真实状态
      if (key == null || !applyRowEnabled(node, key, !!value)) syncRowWidgets(node);
    }, { serialize: false });
    if (!w) break;
    try { w.serialize = false; } catch (_) { /* ignore */ }
    try { if (w.options) w.options.serialize = false; } catch (_) { /* ignore */ }
    list.push(w);
  }
  return list;
}

/** 一行都没有时：节点表面放一个原生按钮，点它打开选择对话框 */
function ensureHintWidget(node, show) {
  if (show && !node.__xbHint) {
    const isGroups = node.type === TYPE_GROUPS;
    const w = node.addWidget?.("button", isGroups ? "⚙️ 选择分组…" : "⚙️ 选择节点…", null,
      () => openPicker(node, isGroups ? "groups" : "nodes"), { serialize: false });
    if (w) {
      try { w.serialize = false; } catch (_) { /* ignore */ }
      node.__xbHint = w;
    }
  } else if (!show && node.__xbHint) {
    try { node.removeWidget?.(node.__xbHint); } catch (_) { /* ignore */ }
    node.__xbHint = null;
  }
}

/** 行数变化后按内容重排一次高度（addWidget 只会撑高，这里负责收矮） */
function fitRowHeight(node) {
  try {
    const size = node.computeSize?.();
    if (!size) return;
    const w = Math.max(Math.round(node.size?.[0] || 0), Math.round(size[0] || 0), MIN_W);
    node.setSize?.([w, Math.max(MIN_H, Math.round(size[1] || 0))]);
    markDirty(node.graph);
  } catch (_) { /* ignore */ }
}

/** 已经被删掉的目标：连续两轮刷新都找不到 → 从选择里移除（选项跟着消失） */
function pruneMissingTargets(node) {
  // 载入 / 打包子图等过渡期不做清理，避免把还能找回的选项误删
  if (performance.now() - (node.__xbMountedAt || 0) < 3000) return false;
  const props = ensureProps(node);
  const key = node.type === TYPE_GROUPS ? PROP_GROUPS : PROP_NODES;
  const arr = Array.isArray(props[key]) ? props[key] : null;
  if (!arr || !arr.length) return false;
  const rows = rowsOf(node);
  const seen = node.__xbMissing || (node.__xbMissing = Object.create(null));
  const kept = [];
  let changed = false;
  let anyMissing = false;
  rows.forEach((row, i) => {
    const src = arr[i];
    const id = `${src?.sg || ""}\u0001${typeof src === "string" ? src : (src?.title ?? src?.id ?? i)}`;
    if (!row.missing) { delete seen[id]; kept.push(src); return; }
    anyMissing = true;
    seen[id] = (seen[id] || 0) + 1;
    if (seen[id] >= 2) { changed = true; return; }   // 第二次仍找不到 → 真的被删了
    kept.push(src);
  });
  if (!changed) {
    // 只是第一次没找到（可能是打包 / 撤销的中间状态）→ 稍后再确认一次
    if (anyMissing && !node.__xbPruneTimer) {
      node.__xbPruneTimer = setTimeout(() => { node.__xbPruneTimer = 0; syncRowWidgets(node); }, 450);
    }
    return false;
  }
  props[key] = kept;
  markDirty(node.graph);
  return true;
}

/** 把画布上的真实状态同步到节点表面的开关上（开关本身不存状态） */
function syncRowWidgets(node) {
  if (!node || node.__xbDisposed) return;
  pruneMissingTargets(node);
  // 目标已被删除的行不显示
  const shown = rowsOf(node).filter((r) => !r.missing);
  const list = ensureRowWidgets(node, shown.length);
  node.__xbRowKeys = shown.map((r) => r.key);
  const countChanged = node.__xbRowCount !== shown.length;
  node.__xbRowCount = shown.length;

  node.__xbSyncing = true;
  try {
    for (let i = 0; i < shown.length; i++) {
      const row = shown[i];
      const w = list[i];
      if (!w) continue;
      const enabled = rowEnabled(row);
      const partial = enabled && row.nodes.some((n) => isOffMode(n.mode));
      const label = row.label + (partial ? " ◐" : "");     // ◐ = 部分节点已关闭
      if (w.label !== label) w.label = label;
      if (w.options && w.options.label !== label) w.options.label = label;
      if (w.tooltip !== row.tip) w.tooltip = row.tip;
      if (!!w.value !== enabled) w.value = enabled;
    }
  } finally {
    node.__xbSyncing = false;
  }

  ensureHintWidget(node, !shown.length);
  if (countChanged) fitRowHeight(node);   // 只在行数变化时排一次，避免反复改尺寸
  markDirty(node.graph);
}

/* ── 右键菜单（节点表面不再显示任何设置，全部收在这里）───────────────── */
function addMenu(node, options) {
  const isGroups = node.type === TYPE_GROUPS;
  const graph = graphOf(node);
  const off = modeOffOf(node);
  const one = restrictOf(node) === "one";

  const setAll = (mode) => {
    const rows = rowsOf(node);
    rows.forEach((r) => setModes(r.nodes, mode));
    syncRowWidgets(node);
  };

  const setRestrict = (value) => {
    ensureProps(node)[PROP_RESTRICT] = value;
    if (value === "one") {
      // 只保留第一个开启的行（没有开启的就打开第一项）
      const rows = rowsOf(node);
      const keep = rows.findIndex((r) => rowEnabled(r));
      rows.forEach((r, i) => {
        if (i === Math.max(0, keep)) setModes(r.nodes, MODE_ALWAYS);
        else setModes(r.nodes, off);
      });
    }
    syncRowWidgets(node);
  };

  const setOffMode = (value) => {
    const next = value === "bypass" ? MODE_BYPASS : MODE_NEVER;
    ensureProps(node)[PROP_MODE] = value;
    if (next !== off) {
      // 已禁用的行跟随新方式，避免切换后误判为「开启」
      for (const r of rowsOf(node)) {
        if (r.nodes.length && r.nodes.every((n) => n.mode === off)) setModes(r.nodes, next);
      }
    }
    syncRowWidgets(node);
  };

  options.unshift(
    {
      content: isGroups ? "⚙️ 选择分组…" : "⚙️ 选择节点…",
      callback: () => openPicker(node, isGroups ? "groups" : "nodes"),
    },
    {
      content: `${one ? "" : "✓ "}🔀 多选：可全关 / 全开`,
      callback: () => setRestrict("multi"),
    },
    {
      content: `${one ? "✓ " : ""}🔀 单选：永远保持一个开启`,
      callback: () => setRestrict("one"),
    },
    {
      content: `${off === MODE_NEVER ? "✓ " : ""}⛔ 禁用方式：静音（mute）`,
      callback: () => setOffMode("mute"),
    },
    {
      content: `${off === MODE_BYPASS ? "✓ " : ""}⛔ 禁用方式：绕过（bypass）`,
      callback: () => setOffMode("bypass"),
    },
    {
      content: "✓ 全部启用",
      callback: () => setAll(MODE_ALWAYS),
    },
    {
      content: "✗ 全部禁用",
      callback: () => {
        const rows = rowsOf(node);
        // 永远保持一个开启：全关时保留第一项
        if (one && rows.length) {
          rows.forEach((r, i) => setModes(r.nodes, i === 0 ? MODE_ALWAYS : off));
          syncRowWidgets(node);
          return;
        }
        setAll(off);
      },
    },
    {
      content: "⇄ 全部反转",
      callback: () => {
        const rows = rowsOf(node);
        if (one) {
          // 永远保持一个开启：反转后若全关，则打开第一项
          rows.forEach((r) => {
            const on = rowEnabled(r);
            setModes(r.nodes, on ? off : MODE_ALWAYS);
          });
          if (rows.length && !rows.some((r) => rowEnabled(r))) {
            setModes(rows[0].nodes, MODE_ALWAYS);
          }
          syncRowWidgets(node);
          return;
        }
        rows.forEach((r) => {
          const on = rowEnabled(r);
          setModes(r.nodes, on ? off : MODE_ALWAYS);
        });
        syncRowWidgets(node);
      },
    },
    {
      content: "🔄 刷新列表",
      callback: () => syncRowWidgets(node),
    },
    {
      content: "🗑 清空选择",
      callback: () => {
        const props = ensureProps(node);
        if (isGroups) props[PROP_GROUPS] = []; else props[PROP_NODES] = [];
        syncRowWidgets(node);
      },
    },
    null,
  );
}

/* ── 节点安装 ─────────────────────────────────────────────────────────── */
function setupToggleNode(node) {
  if (node.__xbToggleReady) return;
  node.__xbToggleReady = true;
  node.__xbMountedAt = performance.now();
  installRowWidgets(node);
  syncRowWidgets(node);

  // 画布有增删（分组改名 / 节点被删 / 子图内容变化）→ 低频同步开关，不打断交互
  let lastSig = "";
  const sig = () => {
    const props = ensureProps(node);
    const modes = [];
    for (const r of rowsOf(node)) for (const n of r.nodes) modes.push(n.mode);
    const tree = graphTree(rootGraphOf(node));
    const nodes = tree.reduce((a, t) => a + (t.graph?._nodes || []).length, 0);
    const groups = tree.reduce((a, t) => a + (t.graph?._groups || []).length, 0);
    return `${groups}|${nodes}|${tree.length}`
      + `|${JSON.stringify(props[PROP_GROUPS] || null)}|${JSON.stringify(props[PROP_NODES] || null)}`
      + `|${restrictOf(node)}|${modeOffOf(node)}|${modes.join("")}`;
  };
  node.__xbTimer = setInterval(() => {
    if (!node.graph) return;
    const s = sig();
    if (s !== lastSig) { lastSig = s; syncRowWidgets(node); return; }
    // 没有结构变化时也检查一下"已删除的目标"（载入的旧存档里可能带着已删条目）
    if (pruneMissingTargets(node)) { lastSig = sig(); syncRowWidgets(node); }
  }, 400);
  const prevRemoved = node.onRemoved;
  node.onRemoved = function (...args) {
    node.__xbDisposed = true;
    try { clearInterval(node.__xbTimer); } catch (_) { /* ignore */ }
    try { clearTimeout(node.__xbPruneTimer); } catch (_) { /* ignore */ }
    return prevRemoved?.apply(this, args);
  };
  // 载入工作流时 configure 在 onNodeCreated 之后才写入选择 → 补两次同步
  setTimeout(() => { lastSig = sig(); syncRowWidgets(node); }, 120);
  setTimeout(() => { if (node.graph) { lastSig = sig(); syncRowWidgets(node); } }, 1200);
  // 过了清理保护期后再回头看一次：旧存档里已删除的条目在这里被清掉
  setTimeout(() => { if (node.graph) { lastSig = sig(); syncRowWidgets(node); } }, 3400);
}

/* ── 切换任意：动态任意类型输入 ───────────────────────────────────────── */
function inputUpstream(node, input) {
  try {
    const graph = graphOf(node);
    if (input?.link == null) return null;
    const link = graph.links?.[input.link];
    if (!link) return null;
    return graph.getNodeById?.(link.origin_id) || null;
  } catch (_) { return null; }
}

function setupAnySwitch(node) {
  if (node.__xbSwitchReady) return;
  node.__xbSwitchReady = true;
  node.min_width = 200;
  node.minWidth = 200;

  // 默认 2 个输入端口；连满后自动追加，断开后自动收回（至少保留 2 个）
  const MIN_SLOTS = 2;
  const nameOf = (i) => `any_${String(i + 1).padStart(2, "0")}`;
  // ⚠️ Nodes 2.0 里每个 widget 也会在 node.inputs 里占一个「widget 槽位」→ 只处理真正的数据槽位
  const dataInputs = () => (node.inputs || []).filter((i) => i && !i.widget);
  const dataIdx = () => (node.inputs || []).map((inp, i) => (inp && !inp.widget ? i : -1)).filter((i) => i >= 0);

  const stabilize = () => {
    if (node.__xbBusy || !node.inputs) return;
    node.__xbBusy = true;
    let changed = false;
    try {
      // ① 只留末尾一个空槽：中间的空槽收掉（后续端口自动上移，保持紧凑）
      let idxs = dataIdx();
      for (let k = idxs.length - 2; k >= 0; k--) {
        const inp = node.inputs[idxs[k]];
        if (inp && inp.link == null) { node.removeInput(idxs[k]); changed = true; }
      }
      // ② 不足 MIN_SLOTS 时补齐
      idxs = dataIdx();
      for (let i = idxs.length; i < MIN_SLOTS; i++) {
        node.addInput(nameOf(i), "*");
        changed = true;
      }
      // ③ 末尾端口已接线 → 再加一个空端口，保证总有可连的地方
      idxs = dataIdx();
      if (idxs.length && node.inputs[idxs[idxs.length - 1]].link != null) {
        node.addInput(nameOf(idxs.length), "*");
        changed = true;
      }
      // ④ 统一命名（后端按 any_01 / any_02 … 排序）+ 端口显示上游节点名
      dataInputs().forEach((inp, i) => {
        const nm = nameOf(i);
        if (inp.name !== nm) { inp.name = nm; changed = true; }
        const up = inputUpstream(node, inp);
        const label = up ? (up.title || up.type || "") : "";
        if ((inp.label || "") !== label) { inp.label = label; changed = true; }
      });
      // ⑤ 输出端口标签跟随第一个已连接输入的类型（与 rgthree 一致，没连接时保持 *）
      const out = node.outputs?.[0];
      if (out) {
        let t = "*";
        for (const inp of dataInputs()) {
          if (inp.link == null) continue;
          try { t = node.graph?.links?.[inp.link]?.type || "*"; } catch (_) { t = "*"; }
          break;
        }
        if ((out.label || "") !== t) { out.label = t; changed = true; }
      }
    } catch (_) { /* ignore */ } finally {
      node.__xbBusy = false;
    }
    if (changed) {
      markDirty(node.graph);
      try { node.setSize?.([node.size?.[0] || 220, node.computeSize?.()[1] || node.size?.[1] || 100]); } catch (_) { /* ignore */ }
    }
  };
  node.__xbStabilize = stabilize;

  const prevConn = node.onConnectionsChange;
  node.onConnectionsChange = function (...args) {
    const r = prevConn?.apply(this, args);
    setTimeout(stabilize, 0);
    return r;
  };
  const prevConfigure = node.onConfigure;
  node.onConfigure = function (...args) {
    const r = prevConfigure?.apply(this, args);
    setTimeout(stabilize, 60);
    return r;
  };

  // 新节点：先铺 2 个端口；恢复的工作流则按存档里的端口数走
  if (!dataInputs().length) for (let i = 0; i < MIN_SLOTS; i++) node.addInput(nameOf(i), "*");
  setTimeout(stabilize, 0);
  setTimeout(stabilize, 200);

  let lastSig = "";
  const timer = setInterval(() => {
    if (!node.graph) return;
    const sig = dataInputs().map((i) => `${i.name}:${i.link}`).join(",");
    if (sig !== lastSig) { lastSig = sig; stabilize(); }
  }, 700);
  const prevRemoved = node.onRemoved;
  node.onRemoved = function (...args) {
    try { clearInterval(timer); } catch (_) { /* ignore */ }
    return prevRemoved?.apply(this, args);
  };
}

/* ── 切换编号：动态任意类型输入（value0…value19） ─────────────────────── */
function setupIndexSwitch(node) {
  if (node.__xbIndexReady) return;
  node.__xbIndexReady = true;
  node.min_width = 220;
  node.minWidth = 220;

  const MIN_SLOTS = 1;
  const MAX_SLOTS = 20;
  const nameOf = (i) => `value${i}`;
  const dataInputs = () => (node.inputs || []).filter((i) => i && !i.widget);
  const dataIdx = () => (node.inputs || []).map((inp, i) => (inp && !inp.widget ? i : -1)).filter((i) => i >= 0);

  const stabilize = () => {
    if (node.__xbBusy || !node.inputs) return;
    node.__xbBusy = true;
    let changed = false;
    try {
      // ① 只留末尾一个空槽：中间的空槽收掉
      let idxs = dataIdx();
      for (let k = idxs.length - 2; k >= 0; k--) {
        const inp = node.inputs[idxs[k]];
        if (inp && inp.link == null) { node.removeInput(idxs[k]); changed = true; }
      }
      // ② 不足 MIN_SLOTS 时补齐
      idxs = dataIdx();
      for (let i = idxs.length; i < MIN_SLOTS; i++) {
        node.addInput(nameOf(i), "*");
        changed = true;
      }
      // ③ 末尾端口已接线且未到上限 → 再加一个空端口
      idxs = dataIdx();
      if (idxs.length && idxs.length < MAX_SLOTS && node.inputs[idxs[idxs.length - 1]].link != null) {
        node.addInput(nameOf(idxs.length), "*");
        changed = true;
      }
      // ④ 统一命名为 value0…（后端按编号取值）+ 端口显示上游节点名
      dataInputs().forEach((inp, i) => {
        const nm = nameOf(i);
        if (inp.name !== nm) { inp.name = nm; changed = true; }
        const up = inputUpstream(node, inp);
        const label = up ? (up.title || up.type || "") : "";
        if ((inp.label || "") !== label) { inp.label = label; changed = true; }
      });
      // ⑤ 输出端口标签跟随选中那一路的类型
      const out = node.outputs?.[0];
      if (out) {
        const index = Number(node.widgets?.find((w) => w.name === "index")?.value || 0);
        const inp = dataInputs()[index];
        let t = "*";
        if (inp && inp.link != null) {
          try { t = node.graph?.links?.[inp.link]?.type || "*"; } catch (_) { t = "*"; }
        }
        if ((out.label || "") !== t) { out.label = t; changed = true; }
      }
    } catch (_) { /* ignore */ } finally {
      node.__xbBusy = false;
    }
    if (changed) {
      markDirty(node.graph);
      try { node.setSize?.([node.size?.[0] || 240, node.computeSize?.()[1] || node.size?.[1] || 100]); } catch (_) { /* ignore */ }
    }
  };
  node.__xbStabilize = stabilize;

  const prevConn = node.onConnectionsChange;
  node.onConnectionsChange = function (...args) {
    const r = prevConn?.apply(this, args);
    setTimeout(stabilize, 0);
    return r;
  };
  const prevConfigure = node.onConfigure;
  node.onConfigure = function (...args) {
    const r = prevConfigure?.apply(this, args);
    setTimeout(stabilize, 60);
    return r;
  };

  // 编号控件变动时刷新输出类型标签
  const idxWidget = node.widgets?.find((w) => w.name === "index");
  if (idxWidget) {
    const prevCb = idxWidget.callback;
    idxWidget.callback = function (...args) {
      const r = prevCb?.apply(this, args);
      setTimeout(stabilize, 0);
      return r;
    };
  }

  if (!dataInputs().length) node.addInput(nameOf(0), "*");
  setTimeout(stabilize, 0);
  setTimeout(stabilize, 200);

  let lastSig = "";
  const timer = setInterval(() => {
    if (!node.graph) return;
    const sig = dataInputs().map((i) => `${i.name}:${i.link}`).join(",");
    if (sig !== lastSig) { lastSig = sig; stabilize(); }
  }, 700);
  const prevRemoved = node.onRemoved;
  node.onRemoved = function (...args) {
    try { clearInterval(timer); } catch (_) { /* ignore */ }
    return prevRemoved?.apply(this, args);
  };
}

/* ── 扩展注册 ─────────────────────────────────────────────────────────── */
app.registerExtension({
  name: "XB_ToolBox.FastToggle",

  async beforeRegisterNodeDef(nodeType, nodeData) {
    const name = nodeData?.name;
    if (name !== TYPE_GROUPS && name !== TYPE_NODES && name !== TYPE_SWITCH && name !== TYPE_INDEX_SWITCH) return;

    const prevCreated = nodeType.prototype.onNodeCreated;
    nodeType.prototype.onNodeCreated = function () {
      const r = prevCreated?.apply(this, arguments);
      const self = this;
      setTimeout(() => {
        if (name === TYPE_SWITCH) setupAnySwitch(self);
        else if (name === TYPE_INDEX_SWITCH) setupIndexSwitch(self);
        else setupToggleNode(self);
      }, 0);
      return r;
    };

    if (name === TYPE_GROUPS || name === TYPE_NODES) {
      const prevMenu = nodeType.prototype.getExtraMenuOptions;
      nodeType.prototype.getExtraMenuOptions = function (_, options) {
        prevMenu?.apply(this, arguments);
        try { addMenu(this, options); } catch (_) { /* ignore */ }
      };
    } else if (name === TYPE_SWITCH || name === TYPE_INDEX_SWITCH) {
      const prevMenu = nodeType.prototype.getExtraMenuOptions;
      nodeType.prototype.getExtraMenuOptions = function (_, options) {
        prevMenu?.apply(this, arguments);
        const self = this;
        options.unshift(
          { content: "🔄 刷新端口（整理空槽 / 同步上游名称）", callback: () => { try { self.__xbStabilize?.(); } catch (_) { /* ignore */ } } },
          null,
        );
      };
    }
  },

  async loadedGraphNode(node) {
    if (node?.type === TYPE_SWITCH) setTimeout(() => setupAnySwitch(node), 120);
    else if (node?.type === TYPE_INDEX_SWITCH) setTimeout(() => setupIndexSwitch(node), 120);
    else if (node?.type === TYPE_GROUPS || node?.type === TYPE_NODES) setTimeout(() => setupToggleNode(node), 120);
  },
});

export const XB_FAST_TOGGLE = { version: 1 };
