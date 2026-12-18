/* 复用现有节点、事件、执行器与保存通道，仅组织新版画布的工作区。 */
(() => {
  const classic = QP.get("classic") === "1";
  const switcher = document.createElement("button");
  switcher.id = "switchCanvas";
  switcher.className = "tbtn";
  switcher.textContent = classic ? "新版画布" : "经典画布";
  switcher.onclick = async () => {
    if (!await readyToLeave()) return;
    const url = new URL(location.href);
    if (classic) url.searchParams.delete("classic");
    else url.searchParams.set("classic","1");
    if (S.task) url.searchParams.set("task",S.task);
    location.assign(url);
  };
  $("topbar").insertBefore(switcher, $("topMore"));
  if (classic) {
    $("btnExit").after(switcher);
    return;
  }

  const paths = {
    logo:"M5 12h5l4-8v16l4-8h2M3 7l2-3h4M4 17l2 3h3",
    left:"M20 12H4m7-7-7 7 7 7", undo:"M9 4 3 10l6 6M4 10h10a6 6 0 0 1 6 6v3",
    redo:"m15 4 6 6-6 6m5-6H10a6 6 0 0 0-6 6v3", save:"M4 3h12l5 5v13H3V3ZM8 3v6h8V3M7 21v-8h10v8",
    check:"M12 2 3 6v5q0 7 9 11 9-4 9-11V6ZM8 12l3 3 5-6",
    start:"M6 4v16l14-8Z", end:"M6 5h12a1 1 0 0 1 1 1v12a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1Z",
    print:"M6 8V3h12v5M5 17H3V8h18v9h-2M7 14h10v7H7ZM17 11h1",
    more:"M5 12h.5m6.25 0h.5m6.25 0h.5", search:"M18 10a7.5 7.5 0 1 1-15 0 7.5 7.5 0 0 1 15 0Zm-2 6 5 5",
    fit:"M4 9V4h5m6 0h5v5M4 15v5h5m6 0h5v-5", action:"m4 4 16 6-7 3-3 7ZM14 14l6 6",
    pane:"M3 4h18v16H3Zm7 0v16", list:"M5 6h.1M9 6h11M5 12h.1M9 12h11M5 18h.1M9 18h11",
    loop:"m16 2 4 4-4 4M4 11V9q0-3 3-3h13M8 22l-4-4 4-4m12-1v2q0 3-3 3H4",
    branch:"m12 2 10 10-10 10L2 12ZM12 8v4m0 3v.1",
    break:"M4 4v8q0 4 4 4h12m-5-5 5 5-5 5", swipe:"M2 12h20M7 7l-5 5 5 5M17 7l5 5-5 5",
    test:"M9 3h6m-5 0v6L4 19q-1 2 2 2h12q3 0 2-2L14 9V3M8 14h8", close:"m6 6 12 12M18 6 6 18",
    add:"M4 12h16M12 4v16", layout:"M2 9h6v6H2ZM16 3h6v6h-6ZM16 15h6v6h-6ZM8 12h4m4-6h-4v12h4",
  };
  function icon(type) {
    const key = type.startsWith("loop_") ? "loop" : type === "maintenance_check" ? "check" : type;
    return `<svg aria-hidden="true" viewBox="0 0 24 24" class="si si-${key}" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><path d="${paths[key] || paths.branch}"/></svg>`;
  }
  const badge = kind => `<span class="type-icon" data-type="${kind}">${icon(kind)}</span>`;
  window.studioHeader = type => badge(type) + esc(TYPE_META[type]?.label || type);
  function button(id, title, symbol, click) {
    const el = document.createElement("button");
    el.id = id;
    el.type = "button";
    el.className = "tool";
    el.title = title;
    el.setAttribute("aria-label", title);
    el.innerHTML = icon(symbol);
    el.onclick = click;
    return el;
  }
  function decorate(id, symbol, text) {
    const el = $(id);
    el.setAttribute("aria-label",text);
    el.title ||= text;
    el.innerHTML = icon(symbol) + `<span>${text}</span>`;
  }
  decorate("btnExit","left","返回控制台");
  decorate("btnValidate","check","校验");
  decorate("btnSave","save","保存");
  decorate("btnMock","test","试运行");
  decorate("btnRun","start","运行");
  decorate("btnMore","more","更多");
  const brand = document.querySelector(".logo");
  brand.innerHTML = icon("logo") + "autofw";
  brand.before($("btnExit"));
  $("taskSwitch").after($("taskLabel"));
  $("vBadge").insertAdjacentHTML("afterend",'<span role="status" id="saveStatus">读取中…</span>');
  const menu = document.querySelector(".tmore-menu");
  menu.prepend($("btnRecord"),$("btnCollapseR"));
  $("btnVersions").textContent = "版本历史";
  $("btnRecord").textContent = "录制操作";
  $("btnMore").title = "更多操作";
  $("btnSave").title = "保存  Ctrl + S";
  document.addEventListener("DOMContentLoaded", () => {
    if ($("btnDslToFlow")) menu.append($("btnDslToFlow"));
  });

  const body = document.body;
  body.classList.remove("taskbar-closed");
  if (localStorage.getItem("autofw_log_closed") === null) {
    body.classList.add("log-closed");
    $("btnLogToggle").textContent = "▴ 展开";
  }
  document.querySelectorAll(".ltab[data-tab]").forEach(tab => tab.addEventListener("click", () => {
    if (body.classList.contains("log-closed")) $("btnLogToggle").click();
  }));
  const lib = document.createElement("aside");
  lib.id = "library";
  lib.append($("taskbar"),$("palette"));
  body.append(lib);
  const taskHead = lib.querySelector(".tb-head");
  taskHead.firstChild.textContent = "应用任务";
  decorate("tbNewTask","add","添加任务");
  taskHead.append($("tbNewTask"));
  lib.querySelector("#palette h4").innerHTML = "节点库 <small>拖入画布</small>";
  lib.querySelectorAll(".pitem").forEach(item => {
    const type = item.dataset.label ? "swipe" : item.dataset.type;
    item.querySelector(".ico").outerHTML = badge(type);
    const label = item.querySelector(".lbl").textContent;
    item.title ||= label + " · " + item.querySelector(".sub").textContent;
    // 键盘、触屏以及不便拖拽时可在可见范围内插入。
    const quick = button("insert-" + type, "添加" + label, "add", () => {
      closeDrawers();
      const stage = $("stage");
      let x = Math.round((stage.clientWidth / 2 - S.view.x) / S.view.scale - 80);
      let y = Math.round((stage.clientHeight / 2 - S.view.y) / S.view.scale - 50);
      const occupied = ctxNodes();
      while (occupied.some(n => Math.abs(x - n.pos.x) < 218 && Math.abs(y - n.pos.y) < 110)) y += 132;
      const node = addNode(item.dataset.type, x, y, {action:item.dataset.action, palLabel:item.dataset.label});
      centerViewOnNode(node.id); refreshView();
    });
    quick.classList.add("insert");
    quick.addEventListener("mousedown",e=>e.stopPropagation());
    item.append(quick);
  });

  function toggle(side) {
    const compact = matchMedia(side === "left" ? "(max-width: 800px)" : "(max-width: 1130px)").matches;
    if (compact) body.classList.remove(side === "left" ? "open-right" : "open-left");
    body.classList.toggle((compact ? "open-" : "hide-") + side);
  }
  function closeDrawers() { body.classList.remove("open-left","open-right"); }
  const surface = $("stage");
  surface.addEventListener("pointerdown",closeDrawers);
  let pan;
  surface.addEventListener("pointerdown",e=>{
    if (e.pointerType !== "touch" || !e.isPrimary || e.target.closest("button,.node,#canvasHud,#zoomCtl,#issueBar")) return;
    pan = {id:e.pointerId, x:e.clientX, y:e.clientY, view:{...S.view}};
    surface.setPointerCapture(e.pointerId);
  });
  surface.addEventListener("pointermove",e=>{
    if (pan?.id !== e.pointerId) return;
    S.view.x = pan.view.x + e.clientX - pan.x;
    S.view.y = pan.view.y + e.clientY - pan.y;
    refreshView();
  });
  surface.addEventListener("lostpointercapture",()=>{pan = null;});
  const bar = document.createElement("div");
  bar.id = "tools";
  bar.append(button("libraryBtn","任务与节点库","pane",() => toggle("left")), $("crumb"),
    $("btnBackUp"),$("btnBackToMain"),button("undoBtn","撤销  Ctrl + Z","undo",()=>UndoSys.undo()),
    button("redoBtn","重做  Ctrl + Shift + Z","redo",()=>UndoSys.redo()),
    button("arrange","自动排版当前层，可撤销","layout",arrange),$("btnCollapseL"),
    button("outlineBtn","流程大纲与属性","list",()=>toggle("right")));
  $("graphPane").prepend(bar);
  const fit = () => { centerViewOnContent(true); refreshView(); };
  $("zoomCtl").append(button("fitView","适应画布  Shift + 1","fit",fit));
  $("zoomCtl").prepend($("zoomOut"),$("zoomPct"));
  $("zoomReset").textContent = "1:1";
  $("zoomCtl").addEventListener("mousedown",e=>e.stopPropagation());
  $("canvasHud").addEventListener("mousedown",e=>e.stopPropagation());
  $("stage").insertAdjacentHTML("beforeend",'<div id="emptyCanvas">从节点库拖入「开始」，创建第一步</div>');

  // 仅在明确点击时改坐标。按最短路径分层，保留分支顺序和孤立节点。
  function arrange() {
    if (S.previewing || S.run?.running) return toast("请先退出预览或运行");
    const nodes = ctxNodes();
    if (!nodes.length) return;
    const index = new Map(nodes.map(n=>[n.id,[]]));
    const inbound = new Set();
    for (const edge of ctxEdges()) {
      index.get(edge.from)?.push(edge.to);
      inbound.add(edge.to);
    }
    const levels = new Map(), queue = [];
    function visit(id, level) {
      if (index.has(id) && !levels.has(id)) { queue.push(id); levels.set(id,level); }
    }
    for (const node of nodes) if (node.type === "start" || !inbound.has(node.id)) visit(node.id,0);
    for (const id of queue) for (const dest of index.get(id)) visit(dest,levels.get(id)+1);
    UndoSys.push("排版前");
    const heights = new Map();
    for (const node of nodes) {
      const level = levels.get(node.id) || 0;
      const y = heights.get(level) || 80;
      Object.assign(node.pos,{x:80 + level * 265, y});
      heights.set(level,y + (nodeEls.get(node.id)?.offsetHeight || 100) + 65);
    }
    UndoSys.push("自动排版");
    markDirty(); render(); fit();
    toast("已排版当前层，可用 Ctrl + Z 撤销","ok");
  }

  const props = $("props");
  const title = props.querySelector("h4");
  title.innerHTML = '<span id="propTitle">流程大纲</span>';
  title.append(button("unselect","返回大纲","close",() => {
    S.sel = null; clearMultiSelect(); renderProps(); render();
  }));
  const outline = document.createElement("div");
  outline.id = "outline";
  outline.innerHTML = `<label>${icon("search")}<input id="findNode" type="search" placeholder="查找节点" aria-label="查找本层节点"><kbd>Ctrl F</kbd></label>
    <div id="totals"></div><div id="outlineItems"></div>
    <div id="tips"><strong>画布操作</strong><div>平移画布 <kbd>拖动空白处</kbd></div><div>多选节点 <kbd>Shift + 拖动</kbd></div><div>缩放画布 <kbd>Ctrl + 滚轮</kbd></div><div>进入循环体 <kbd>双击节点</kbd></div></div>`;
  props.append(outline);
  function list() {
    const q = $("findNode").value.trim().toLowerCase();
    const nodes = ctxNodes();
    $("totals").textContent = `本层 ${nodes.length} 个节点 · ${ctxEdges().length} 条连线`;
    const frag = document.createDocumentFragment();
    nodes.forEach((node, i) => {
      if (q && ![node.name,node.id,TYPE_META[node.type]?.label,cfgSummary(node)].join(" ").toLowerCase().includes(q)) return;
      const row = document.createElement("button");
      row.type = "button";
      row.innerHTML = `<small>${String(i+1).padStart(2,"0")}</small>${badge(node.type)}<span>${esc(node.name || node.id)}</span>`;
      row.title = node.name + " · " + cfgSummary(node);
      row.onclick = () => {
        clearMultiSelect(); S.sel = {kind:"node",id:node.id};
        S.view.scale = Math.max(.9, S.view.scale);
        centerViewOnNode(node.id); renderProps(); render(); renderZoomCtl();
        closeDrawers();
      };
      frag.append(row);
    });
    if (!frag.childElementCount) frag.append(q ? "未找到匹配节点" : "当前画布为空");
    $("outlineItems").replaceChildren(frag);
  }
  $("findNode").oninput = list;
  $("findNode").onkeydown = e=> { if (e.key === "Enter") $("outlineItems").querySelector("button")?.click(); };
  let lastGraph = null;
  function updatePanel() {
    const editing = !!S.sel || !!S.previewing;
    props.classList.toggle("editing",editing);
    $("propTitle").textContent = S.previewing ? "节点预览" : S.sel?.kind === "edge" ? "连线属性" : editing ? "节点属性" : "流程大纲";
    body.classList.toggle("has-selection",S.sel?.kind === "node" || !!S.multiSel?.size);
    body.classList.toggle("has-clip",!!S.clipboard || !!sessionStorage.getItem("autofw_clipboard"));
    if (!editing && lastGraph !== ctxNodes()) { list(); lastGraph = ctxNodes(); }
    if (editing) lastGraph = null;
  }
  new MutationObserver(updatePanel).observe($("propBody"),{childList:true});
  let viewKey;
  window.studioRefresh = () => {
    if (viewKey !== ctxKey() && S._savedSig) {
      viewKey = ctxKey();
      if (!ctxNodes().length) Object.assign(S.view,{x:0,y:0,scale:1});
      else {
        centerViewOnContent(true);
        S.view.scale = Math.max(.78, Math.min(1,S.view.scale));
        centerViewOnContent();
      }
      refreshView();
    }
    body.classList.toggle("empty",!ctxNodes().length);
    if (!S.sel && S.dirty) lastGraph = null;
    updatePanel();
  };
  document.addEventListener("keydown",e=>{
    if (e.key === "Escape") closeDrawers();
    if (e.target.closest("input,textarea,select,[contenteditable=true],.monaco-editor")) return;
    if (e.shiftKey && e.code === "Digit1") { e.preventDefault(); fit(); }
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "f") {
      e.preventDefault();
      $("unselect").click();
      body.classList.remove("hide-right","open-left"); body.classList.add("open-right");
      $("findNode").focus(); $("findNode").select();
    }
  });
  $("btnLogs").addEventListener("click", () => {
    if (body.classList.contains("log-closed")) $("btnLogToggle").click();
  });
  let size;
  new ResizeObserver(() => {
    const st = $("stage");
    if (!st.clientWidth || !st.clientHeight) return;
    if (size) {
      S.view.x += (st.clientWidth - size.w)/2;
      S.view.y += (st.clientHeight - size.h)/2;
      refreshView();
    }
    size = {w:st.clientWidth,h:st.clientHeight};
  }).observe($("stage"));
  if (S._savedSig) { saveStatus("已保存"); renderNodes(); centerViewOnContent(); refreshView(); }
  window.studioRefresh();
})();
