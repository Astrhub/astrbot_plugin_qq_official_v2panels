"use strict";

const $ = id => document.getElementById(id);
const bridge = window.AstrBotPluginView;
let boot, current, draft, previewId;
let dirty = false;
let selection;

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
  $("editor").disabled = $("platform").disabled = $("scene").disabled = $("refresh").disabled = true;
  try {
    await action();
  } catch (error) {
    status(error.message || "操作失败，请刷新后重试。", true);
  } finally {
    $("editor").disabled = $("platform").disabled = $("scene").disabled = $("refresh").disabled = false;
  }
}

function csrfExpired(error) {
  const code = error && (error.code || error.response?.data?.code);
  if (code === "csrf_expired") return true;
  const message = error && (error.message || error.response?.data?.message);
  return typeof message === "string" && message.includes("页面已过期");
}

async function call(endpoint, body = {}) {
  const { id, stamp } = boot.instances.find(i => i.id === $("platform").value);
  const post = () => bridge.apiPost(endpoint, {
    platform_id: id, stamp, csrf: boot.csrf, scene: $("scene").value, ...body,
  });
  try {
    return await post();
  } catch (error) {
    if (!csrfExpired(error)) throw error;
    const fresh = await bridge.apiGet("bootstrap");
    const current = fresh.instances.find(i => i.id === id);
    if (!current || current.stamp !== stamp) throw error;
    boot.csrf = fresh.csrf;
    return await post();
  }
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
  $("detach").disabled = !approved || !current.scope.can_detach;
}

function allowDismiss() {
  $("dismissLegacy").disabled = dirty || !current.scope.can_dismiss_legacy || !$("approveDismiss").checked;
}

function allowPublish() {
  $("publish").disabled = dirty || !current.scope.can_publish || !$("approvePublish").checked;
}

const gates = {
  panel_writes_disabled: "适配器尚未启用面板写入（panel_writes），请先在适配器中开启并应用。",
  remote_menu_sync_enabled: "适配器已启用远端菜单同步，请先停用，避免旧同步覆盖手动发布的面板。",
  legacy_panel_present: "适配器的旧托管仍记录着此场景的面板，请先在适配器中停用旧托管并核对。",
  imported_legacy_panel_present: "已导入的旧快照仍记录着此场景的面板，请确认远端已删除后解除本地快照阻断。",
  legacy_scope_enabled: "适配器的旧托管仍启用着某个场景，请先停用。",
  unresolved_state: "适配器的旧托管有状态未决的面板，请先核对。",
  pending_write: "适配器的旧托管有未完成的写入，请先核对。",
  unconfirmed_manual_override: "适配器的旧托管有未确认的手动覆盖，请先确认。",
  foreign_owner: "适配器旧托管的面板属于其他实例，请先核对归属。",
  unresolved_legacy_op: "适配器账本中有未完成的旧面板同步，请先核对。",
  legacy_status_unavailable: "适配器暂时不能提供旧托管状态，请检查适配器版本和服务状态后刷新。",
  legacy_unmigratable: "适配器的旧托管状态尚不可迁移，请先核对。",
};

const publishResults = {
  synced: ["已发布到 QQ，面板与草稿版本一致。", false],
  unknown: ["发布结果未知，已保留操作 ID。请点击“核对状态”，不要重复发布。", true],
  partial: ["发布只完成了一部分，已暂停。请人工核对 QQ 面板，不要重复发布。", true],
  panel_drift: ["QQ 面板与本地记录不一致，已暂停发布。请先核对状态。", true],
  failed: ["发布没有生效。可以重新预留当前草稿后再发布。", true],
};

function gateLabel(scope) {
  if (scope.state === "foreign_owner") return "同一机器人的其他实例已预留此场景，不能在这里发布。";
  const blocked = scope.publish_blockers || [];
  if (blocked.length) return blocked.map(code => gates[code] || "适配器报告了阻断原因：" + code).join("\n");
  if (scope.can_publish) return "发布条件已满足：适配器已启用面板写入，旧托管没有阻断。";
  if (scope.operation_id || scope.state === "panel_drift") {
    return "适配器门禁已通过，但当前场景有未决操作或面板差异。请先核对状态，核对完成前不能发布。";
  }
  return "适配器门禁已通过。预留当前草稿后即可发布。";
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
  let label = labels[scope.state] || scope.state;
  if (scope.retry_at > Date.now() / 1000) {
    label += " 请在 " + new Date(scope.retry_at * 1000).toLocaleString("zh-CN") + " 后刷新。";
  }
  $("scopeState").textContent = label;
  const observations = {
    inventory: "QQ 在此场景有 " + scope.count + " 个面板，未接管。",
    snapshot_match: "旧面板与导入快照一致，未接管。",
    snapshot_drift: "旧面板与导入快照不一致，未接管。",
    panel_missing: "远端已不存在此面板，可勾选确认后解绑本地记录。",
  };
  $("observation").hidden = !scope.checked;
  const observation = observations[scope.observation];
  $("observation").textContent = scope.checked ?
    (observation ? observation + "\n" : "") + "上次核对：" + new Date(scope.checked * 1000).toLocaleString("zh-CN") : "";
  $("operation").hidden = !scope.operation_id;
  $("operation").textContent = scope.operation_id ? "操作 ID：" + scope.operation_id : "";
  $("reconcile").disabled = ["foreign_owner", "partial"].includes(scope.state);
  $("controls").hidden = !scope.can_reserve && !scope.can_release && !scope.can_detach;
  $("reserve").hidden = !scope.can_reserve;
  $("release").hidden = !scope.can_release;
  $("detach").hidden = !scope.can_detach;
  $("approveScope").checked = false;
  $("approveScope").disabled = dirty;
  allowScopeChange();
  $("publishGate").textContent = gateLabel(scope);
  $("publish").textContent = scope.has_panel ? "更新 QQ 面板" : "创建 QQ 面板";
  $("approvePublish").checked = false;
  $("approvePublish").disabled = dirty || !scope.can_publish;
  allowPublish();
  $("legacyDismiss").hidden = !scope.can_dismiss_legacy;
  $("approveDismiss").checked = false;
  $("approveDismiss").disabled = dirty || !scope.can_dismiss_legacy;
  allowDismiss();
}

$("approveScope").onchange = allowScopeChange;
$("approvePublish").onchange = allowPublish;
$("approveDismiss").onchange = allowDismiss;
for (const action of ["reserve", "release", "reconcile", "detach"]) {
  $(action).onclick = () => run(async () => {
    const body = {version: current.scope.version, revision: current.revision, confirm: $("approveScope").checked};
    $("approveScope").checked = false;
    allowScopeChange();
    if (action === "reconcile") status("正在核对面板状态…");
    renderScope(await call(action, body));
    status({reserve: "已在本地预留当前草稿。", release: "已释放本地预留，草稿仍保留。",
      reconcile: "核对完成，请查看场景预留状态。", detach: "已解绑本地记录，草稿仍保留。"}[action]);
  });
}
$("dismissLegacy").onclick = () => run(async () => {
  const body = {version: current.scope.version, revision: current.revision, confirm: $("approveDismiss").checked};
  $("approveDismiss").checked = false;
  allowDismiss();
  renderScope(await call("dismiss_legacy", body));
  status("已解除本地快照阻断。");
});

$("publish").onclick = () => run(async () => {
  const confirmed = $("approvePublish").checked;
  $("approvePublish").checked = false;
  allowPublish();
  status("正在发布到 QQ…");
  const scope = await call("publish", {
    version: current.scope.version, revision: current.revision, fingerprint: current.scope.fingerprint,
    confirm_publish: confirmed,
  });
  renderScope(scope);
  const waiting = scope.state === "failed" && scope.retry_at > Date.now() / 1000;
  const [message, failed] = waiting ?
    ["发布未发出，请按下方提示的时间稍后刷新后再重新预留。", true] :
    publishResults[scope.state] || ["发布已结束，请查看场景预留状态。", true];
  status(message, failed);
});

async function load() {
  $("editor").hidden = true;
  status("正在读取实例目录…");
  current = await call("load");
  current.platform = $("platform").value;
  current.scene = $("scene").value;
  selection = { platform: current.platform, scene: current.scene };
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
  selection = { platform: $("platform").value, scene: $("scene").value };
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
  const previous = selection || { platform: $("platform").value, scene: $("scene").value };
  $("platform").value = previous.platform;
  $("scene").value = previous.scene;
  if (!await mayDiscard()) return;
  $("platform").value = platform;
  $("scene").value = scene;
  try {
    await load();
  } catch (error) {
    $("platform").value = previous.platform;
    $("scene").value = previous.scene;
    throw error;
  }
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
