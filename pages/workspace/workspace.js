"use strict";

const $ = id => document.getElementById(id);
const bridge = window.AstrBotPluginView;
let boot, current, draft, previewId;
let dirty = false;

function status(message, error = false) {
  $("status").textContent = message;
  $("status").classList.toggle("error", error);
  if (error) $("status").scrollIntoView({ block: "nearest" });
}

async function mayDiscard() {
  if (!dirty) return true;
  const dialog = $("discard");
  dialog.returnValue = "cancel";
  dialog.showModal();
  return new Promise(resolve => {
    dialog.onclose = () => resolve(dialog.returnValue === "discard");
  });
}

async function run(action) {
  if ($("refresh").disabled) return;
  $("editor").disabled = $("refresh").disabled = true;
  try {
    await action();
  } catch (error) {
    status(error.message || "操作失败，请刷新后重试。", true);
  } finally {
    $("editor").disabled = $("refresh").disabled = false;
  }
}

function call(endpoint, body = {}) {
  const { id, stamp } = boot.instances.find(i => i.id === $("platform").value);
  return bridge.apiPost(endpoint, {
    platform_id: id, stamp, csrf: boot.csrf, scene: $("scene").value, ...body,
  });
}

function resetPreview() {
  previewId = null;
  $("confirm").checked = false;
  $("confirm").disabled = $("save").disabled = true;
  $("hint").textContent = "生成预览后，请核对指令名称和来源。";
  $("items").replaceChildren();
}

function changed() {
  dirty = true;
  renderScope(current.scope);
  resetPreview();
  $("targets").removeAttribute("aria-invalid");
  status("有未保存的修改");
}

function element(tag, text) {
  const node = document.createElement(tag);
  node.textContent = text;
  return node;
}

function button(text, action, disabled = false) {
  const node = element("button", text);
  node.disabled = disabled;
  node.onclick = action;
  return node;
}

function row(item, tag = "li") {
  const node = document.createElement(tag);
  const title = document.createElement("div");
  title.append(element("strong", item.name), element("small", item.desc));
  node.append(title);
  return node;
}

function renderChoices() {
  const ids = draft.selection.selected;
  const term = $("search").value.trim().toLowerCase();
  const choices = $("choices");
  choices.replaceChildren();
  for (const item of current.catalog) {
    if (ids.includes(item.id) || !(item.name + " " + item.desc).toLowerCase().includes(term)) continue;
    const node = row(item, "div");
    node.className = "choice";
    node.append(button("添加", () => {
      ids.push(item.id);
      changed();
      renderSelection();
    }, ids.length >= 19));
    choices.append(node);
  }
  if (!choices.childElementCount) choices.append(element("p", "没有匹配的可选指令。"));
}

function renderSelection() {
  const ids = draft.selection.selected;
  $("count").textContent = "已选 " + ids.length + " / 19";
  $("clear").disabled = !ids.length;
  $("selected").replaceChildren();
  ids.forEach((id, i) => {
    const item = current.catalog.find(n => n.id === id) || { name: id, desc: "当前目录不可用" };
    const node = row(item);
    function move(delta) {
      ids.splice(i, 1);
      if (delta) ids.splice(i + delta, 0, id);
      changed();
      renderSelection();
    }
    node.append(button("上移", () => move(-1), i === 0),
      button("下移", () => move(1), i === ids.length - 1), button("移除", () => move(0)));
    $("selected").append(node);
  });
  renderChoices();
}

function allowScopeChange() {
  const approved = !dirty && $("approveScope").checked;
  $("reserve").disabled = !approved || !current.scope.can_reserve;
  $("release").disabled = !approved || !current.scope.can_release;
}

function renderScope(scope) {
  current.scope = scope;
  const labels = {
    free: "尚未预留。请先预览并保存草稿。",
    reserved: "本地预留：草稿版本 " + scope.revision,
    foreign_owner: "同一机器人的其他实例已预留此场景。",
    unknown: "操作结果未知，请核对原操作，不要重发。",
    partial: "操作只完成了一部分，已暂停，请人工核对。",
    panel_drift: "QQ 面板与记录不一致，已暂停。",
    synced: "QQ 面板与版本 " + scope.revision + " 一致。",
    failed: scope.error === "not_sent" ? "操作未发出。" : "QQ 已拒绝操作。",
  };
  if (scope.can_reserve && scope.state === "free") labels.free = "尚未预留，可预留当前草稿。";
  let label = labels[scope.state];
  if (scope.retry_at > Date.now() / 1000) {
    label += " 请在 " + new Date(scope.retry_at * 1000).toLocaleString("zh-CN") + " 后刷新。";
  }
  $("scopeState").textContent = label;
  const observations = {
    inventory: "QQ 在此场景有 " + scope.count + " 个面板，未接管。",
    snapshot_match: "旧面板与导入快照一致，未接管。",
    snapshot_drift: "旧面板与导入快照不一致，未接管。",
  };
  $("observation").hidden = !scope.checked;
  const observation = observations[scope.observation];
  $("observation").textContent = scope.checked ?
    (observation ? observation + "\n" : "") + "上次核对：" + new Date(scope.checked * 1000).toLocaleString("zh-CN") : "";
  $("operation").hidden = !scope.operation_id;
  $("operation").textContent = scope.operation_id ? "操作 ID：" + scope.operation_id : "";
  $("reconcile").disabled = ["foreign_owner", "partial"].includes(scope.state);
  $("controls").hidden = !scope.can_reserve && !scope.can_release;
  $("reserve").hidden = !scope.can_reserve;
  $("release").hidden = !scope.can_release;
  $("approveScope").checked = false;
  $("approveScope").disabled = dirty;
  allowScopeChange();
}

$("approveScope").onchange = allowScopeChange;
for (const action of ["reserve", "release", "reconcile"]) {
  $(action).onclick = () => run(async () => {
    const body = {version: current.scope.version, revision: current.revision, confirm: $("approveScope").checked};
    $("approveScope").checked = false;
    allowScopeChange();
    if (action === "reconcile") status("正在核对面板状态…");
    renderScope(await call(action, body));
    status({reserve: "已在本地预留当前草稿。", release: "已释放本地预留，草稿仍保留。",
      reconcile: "核对完成，请查看场景预留状态。"}[action]);
  });
}

async function load() {
  $("editor").hidden = true;
  status("正在读取实例目录…");
  current = await call("load");
  current.platform = $("platform").value;
  current.scene = $("scene").value;
  draft = current.draft;
  draft.selection.selected = draft.selection.selected.filter(id => id !== "qq-v2-panel-menu");
  $("revision").textContent = "草稿版本 " + current.revision;
  $("scope").value = draft.intent.target_type;
  $("scope").disabled = !["group", "c2c"].includes(current.scene);
  $("targets").value = draft.intent.targets.join("\n");
  $("targets").removeAttribute("aria-invalid");
  $("targetRow").hidden = $("scope").value === "all";
  $("mode").value = draft.intent.menu_only ? "menu" : draft.selection.mode;
  $("custom").hidden = $("mode").value !== "custom";
  $("search").value = $("file").value = "";
  $("approve").checked = false;
  $("import").disabled = true;
  renderSelection();
  resetPreview();
  dirty = false;
  renderScope(current.scope);
  $("editor").hidden = false;
  status(current.revision ? "已读取本地草稿" : "此场景还没有草稿，可以先添加指令或导入快照。");
}

async function refresh() {
  if (!await mayDiscard()) return;
  $("editor").hidden = true;
  if (!bridge) throw new Error("请从 AstrBot 插件视图打开工作区。");
  await bridge.ready();
  boot = await bridge.apiGet("bootstrap");
  const old = $("platform").value;
  $("platform").replaceChildren(...boot.instances.map(i => new Option(i.id, i.id)));
  if (!boot.instances.length) return status("请先在 AstrBot 启用 QQ 官方 V2 实例，再刷新。");
  if (boot.instances.some(i => i.id === old)) $("platform").value = old;
  await load();
}

function query() {
  draft.intent.target_type = $("scope").value;
  draft.intent.targets = $("targetRow").hidden ? [] : $("targets").value.split(/\s+/).filter(Boolean);
  return { draft, revision: current.revision };
}

$("platform").onchange = $("scene").onchange = () => run(async () => {
  const platform = $("platform").value;
  const scene = $("scene").value;
  $("platform").value = current.platform;
  $("scene").value = current.scene;
  if (!await mayDiscard()) return;
  $("platform").value = platform;
  $("scene").value = scene;
  await load();
});
$("refresh").onclick = () => run(refresh);
$("mode").onchange = () => {
  draft.intent.menu_only = $("mode").value === "menu";
  if (!draft.intent.menu_only) draft.selection.mode = $("mode").value;
  $("custom").hidden = $("mode").value !== "custom";
  changed();
};
$("scope").onchange = () => {
  $("targetRow").hidden = $("scope").value === "all";
  changed();
};
$("targets").oninput = changed;
$("search").oninput = renderChoices;
$("clear").onclick = () => {
  draft.selection.selected = [];
  changed();
  renderSelection();
};
$("preview").onclick = () => run(async () => {
  resetPreview();
  const body = query();
  if (!$("targetRow").hidden && !draft.intent.targets.length) {
    $("targets").setAttribute("aria-invalid", "true");
    throw new Error("请填写目标 OpenID。");
  }
  const plan = await call("preview", body);
  for (const item of plan.items) {
    const node = row(item);
    const source = item.id === "qq-v2-panel-menu" ? "菜单入口" : item.id;
    node.append(element("code", (plan.changed.includes(item.id) ? "待确认 · " : "") + source));
    $("items").append(node);
  }
  previewId = plan.preview_id;
  $("hint").textContent = plan.items.length + " / 20 项，新增或变更的来源：" + plan.changed.length;
  $("confirm").disabled = false;
  status("预览已生成，请核对后保存。");
});
$("confirm").onchange = () => { $("save").disabled = !previewId || !$("confirm").checked; };
$("save").onclick = () => run(async () => {
  const result = await call("save", { ...query(), preview_id: previewId, confirm: $("confirm").checked });
  current.revision = result.revision;
  $("revision").textContent = "草稿版本 " + result.revision;
  dirty = false;
  renderScope(result.scope);
  $("save").disabled = $("confirm").disabled = true;
  status("草稿已保存到本地，未发布。");
});
$("file").onchange = () => {
  $("approve").checked = false;
  $("import").disabled = true;
};
$("approve").onchange = () => { $("import").disabled = !$("file").files.length || !$("approve").checked; };
$("import").onclick = () => run(async () => {
  const file = $("file").files[0];
  if (!file || file.size > 1048576) throw new Error("请选择不超过 1 MiB 的 JSON 快照。");
  if (!await mayDiscard()) return;
  await call("import", { snapshot: await file.text(), confirm: $("approve").checked });
  dirty = false;
  await load();
  status("已导入四个场景的本地草稿，请重新预览并确认指令来源。");
});
run(refresh);
