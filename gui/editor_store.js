/* 新旧画布共用一个保存通道。仅为持久化内容建立快照，不把视口和选择写入脚本。 */
function flowSig(graph, subgraphs, name = S.name) {
  // 完整比较（包括未知扩展字段和边的拐点）。对象键重排最多产生一次额外版本。
  return JSON.stringify({name, graph, subgraphs});
}

let saveTimer = null;
let saving = Promise.resolve();
let conflict = false;

function saveStatus(label, kind = "") {
  const el = $("saveStatus");
  if (el) { el.textContent = label; el.dataset.kind = kind; }
}

function backupLocal() {
  try {
    localStorage.setItem(LSKEY, JSON.stringify({ts: Date.now(), name: S.name,
      version:S.version, graph:S.graph, subgraphs:S.subgraphs}));
  } catch {
    saveStatus("本地空间不足，请及时保存", "error");
  }
}

function markDirty() {
  if (S.previewing) return;
  S.dirty = true;
  UndoSys.push("编辑");
  clearTimeout(saveTimer);
  saveStatus("有未保存的修改", "dirty");
  backupLocal();
  if (!conflict) saveTimer = setTimeout(() => saveFlow(true), 2000);
}

function saveFlow(silent = false) {
  // 后来的保存要等上次完成再读取版本和内容。请求期间有新修改时保留脏状态。
  clearTimeout(saveTimer);
  saving = saving.then(async () => {
    if (S._savedSig == null) throw Error("任务尚未加载，已阻止写入");
    if (conflict) throw Error("其他窗口已更新任务，请先导出本地副本，再重新载入");
    if (!S.graph.nodes.length && !S.dirty && silent) return false;
    const snap = flowSig(S.graph, S.subgraphs);
    if (snap !== S._savedSig) {
      backupLocal();
      saveStatus("正在保存…");
      const payload = JSON.parse(snap);
      payload.expected_version = S.version ?? 0;
      payload.expected_name = S._savedName;
      const result = await api(flowBase(), "POST", payload);
      if (!result?.ok || result.version == null) {
        conflict = !!result?.conflict;
        throw Error(result?.error || "服务未确认保存");
      }
      S.version = result.version;
      S._savedName = payload.name;
      S._savedSig = snap;
      $("vBadge").textContent = "v" + S.version;
      logAuto("已保存 v" + S.version + "（" + new Date().toLocaleTimeString() + "）");
    }
    if (flowSig(S.graph, S.subgraphs) !== snap) {
      markDirty();
      return false;
    }
    S.dirty = false;
    try {
      const draft = JSON.parse(localStorage.getItem(LSKEY));
      if (draft && flowSig(draft.graph, draft.subgraphs, draft.name) === snap) localStorage.removeItem(LSKEY);
    } catch { /* 本地草稿不可读时保留原值 */ }
    saveStatus("已保存");
    if (!silent) toast("已保存 v" + S.version, "ok");
    return true;
  }).catch(error => {
    S.dirty = true;
    backupLocal();
    saveStatus(conflict ? "版本冲突，请导出副本" : "保存失败", "error");
    toast("保存失败：" + error.message, "err");
    return false;
  });
  return saving;
}

async function readyToLeave() {
  if (!S.dirty) return true;
  if (await saveFlow(true)) return true;
  toast("还有未保存的改动，已留在当前画布", "err");
  return false;
}

function editorUrl(task, classic = QP.get("classic") === "1") {
  const params = new URLSearchParams({pkg:S.pkg});
  if (task) params.set("task", task);
  if (classic) params.set("classic","1");
  if (QP.has("from")) params.set("from",QP.get("from"));
  return "flow_editor.html?" + params;
}

window.addEventListener("beforeunload", event => {
  if (S.dirty) { event.preventDefault(); event.returnValue = ""; }
});
