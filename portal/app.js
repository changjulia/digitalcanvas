"use strict";

const $ = (selector) => document.querySelector(selector);
const nodes = [
  ["对标原片", "原片接入 Sub Agent"],
  ["原片拆解", "拆解 Sub Agent"],
  ["带货改稿", "改稿 Sub Agent"],
  ["角色与场景", "资产 Sub Agent"],
  ["分镜编排", "分镜 Sub Agent"],
  ["逐镜生成", "Seedance Sub Agent"],
  ["配音与合成", "配音合成 Sub Agent"],
  ["人工验收与导出", "人工"],
];
const elementFields = [
  ["subject","角色／主体"], ["setting","场景"], ["framing","景别／构图"],
  ["camera","运镜"], ["action","动作"], ["audio","台词／声音"], ["lighting","光色"], ["story","叙事作用"],
];
const statusLabels = {
  analyzing:"拆解中", draft:"待编排", producing:"生成中", awaiting_review:"待人工质检",
  accepted:"质检通过", rejected:"已退回", blocked:"需要处理", awaiting_first_shot:"待确认首镜",
};
const stageFor = {
  reference:0, ingest:0, analysis:1, analyze:1, "reference-analysis":1, script:2, draft:2,
  assets:3, character:3, plan:4, seedance:5, production:5, render:6, audio:6, assembly:6, review:7,
};
const shotLabels = {
  queued:"排队中", pending:"等待生成", preparing:"准备中", submitting:"提交中", submitted:"已提交", running:"生成中",
  generating:"生成中", done:"已生成", succeeded:"已生成", complete:"已生成", completed:"已生成", ready:"已生成",
  failed:"失败", blocked:"需要处理", unknown:"等待确认",
};
const visualReferences = [
  {role:"background", label:"纯场景背景", generated:"基于原片重建，移除角色和独立道具"},
  {role:"turnaround", label:"角色三视图 · 正面／侧面／背面", generated:"基于原片造型生成，侧面和背面是推定视角"},
];
const endpoint = "/api/creative";
let selected = null;
let taskId = null;
let current = null;
let upload = null;
let pendingCreate = null;
let poll = null;
let busy = false;
let analysisEdits = [];
let draftShots = [];
let draftDirty = false;
const changedAnalysis = new Set();
let characterBox = null;
let cropDirty = false;

function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (className) node.className = className;
  return node;
}

async function api(path, init) {
  const response = await fetch(path, init);
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(body.message || body.error?.message || `请求未完成（${response.status}）`);
  return body;
}

function post(path, body) {
  return api(path, {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)});
}

function taskPath(suffix = "") {
  return `${endpoint}/${encodeURIComponent(taskId)}${suffix}`;
}

function localMedia(value) {
  if (!value) return "";
  try {
    const parsed = new URL(value, location.origin);
    return parsed.origin === location.origin && parsed.pathname.startsWith("/api/") ? parsed.href : "";
  } catch {
    return "";
  }
}

function setPlayer(player, value) {
  const url = localMedia(value);
  if (player.getAttribute("src") !== (url || null)) {
    if (url) player.setAttribute("src", url);
    else { player.removeAttribute("src"); player.load(); }
  }
  player.hidden = !url;
}

function mediaImage(value, alt) {
  const url = localMedia(value);
  if (!url) return null;
  const image = el("img", null, "asset-image");
  image.alt = alt;
  image.src = url;
  image.loading = "lazy";
  return image;
}

function tell(message = "", failed = false) {
  const display = $("#form-status");
  display.textContent = message;
  display.classList.toggle("error", failed);
}

function isWorking() {
  return current?.status === "analyzing" || current?.status === "producing";
}

function canEdit() {
  return Boolean(taskId && current?.reference?.firstFrameUrl
    && !isWorking() && !["awaiting_first_shot","awaiting_review","accepted"].includes(current.status));
}

function productionShots() {
  return current?.status === "draft" ? [] : (current?.shots || []);
}

function audioDriven() {
  return $("#video-mode").value === "audio_reference";
}

function maxShotSeconds() {
  return audioDriven() ? (current?.audioReferenceMaxSeconds ?? 15) : 5;
}

function navigateNode(direction) {
  const order = audioDriven() ? [0,1,2,3,4,6,5,7] : nodes.map((_, index) => index);
  inspect(order[order.indexOf(selected) + direction]);
}

function syncControls() {
  const blocked = busy || isWorking();
  $("#start-analysis").disabled = blocked;
  $("#reference-form button").disabled = blocked;
  $("#reference-file").disabled = blocked;
  $("#reference-url").disabled = blocked;
  $("#start-production").disabled = blocked;
  $("#create-draft").disabled = busy || !canEdit();
  $("#product-image").disabled = busy || !canEdit();
  for (const input of document.querySelectorAll("[data-visual-reference]")) input.disabled = busy || !canEdit();
  $("#save-analysis").disabled = busy || !canEdit();
  $("#voice-choice").disabled = busy || !canEdit();
  $("#video-mode").disabled = busy || !canEdit();
  if ($("#prepare-audio")) $("#prepare-audio").disabled = busy || !canEdit();
  $("#new-job").disabled = busy;
  $("#accept").disabled = busy;
  $("#reject").disabled = busy;
  $("#production-form button[type=submit]").disabled = busy;
  $("#approve-first-shot").disabled = busy;
}

function syncCanvas() {
  const phase = current?.status;
  const source = current?.reference;
  const shots = productionShots();
  const done = shots.filter((item) => item.previewUrl || ["done","succeeded","complete","completed","ready"].includes(item.status)).length;
  const count = draftShots.length || shots.length;
  const assetCount = visualReferences.filter(({role}) => current?.visualAssets?.[role]).length;
  const states = [
    source?.firstFrameUrl ? "complete" : (upload || $("#reference-url").value.trim() ? "ready" : "idle"),
    analysisEdits.length ? "complete" : "idle",
    current?.draft?.shots?.length ? "complete" : ($("#product").value.trim() ? "ready" : "idle"),
    source?.firstFrameUrl ? (audioDriven() ? (assetCount === visualReferences.length ? "complete" : "ready")
      : (source.characterNeedsConfirmation ? "ready" : "complete")) : "idle",
    count ? "ready" : "idle",
    done && done === count ? "complete" : "idle",
    ((current?.artifact && phase !== "draft") || (audioDriven() && current?.audioPlan)) ? "complete" : "idle",
    phase === "accepted" ? "complete" : (phase === "rejected" ? "rejected" : (phase === "awaiting_review" ? "review" : "idle")),
  ];
  if (phase === "analyzing") states[source?.firstFrameUrl ? 1 : 0] = "current";
  if (phase === "producing") {
    states[4] = "complete";
    states[!audioDriven() && done && done === count ? 6 : 5] = "current";
  }
  if (phase === "awaiting_first_shot") states[5] = "review";
  if (phase === "blocked") states[stageFor[current?.error?.stage] ?? (source?.firstFrameUrl ? 5 : 0)] = "failed";
  const summaries = [
    source?.name || upload?.name,
    analysisEdits.length ? `${analysisEdits.length} 段 · 每段 ≤ 5 秒` : "",
    current?.draft?.product || $("#product").value.trim(),
    source?.firstFrameUrl ? (audioDriven() ? `${assetCount}/${visualReferences.length} 项画面资产`
      : (source.characterNeedsConfirmation ? "待框选角色" : "角色和场景同源")) : "",
    count ? `${count} 个分镜 · ${audioDriven() ? "角色与场景参考" : "首镜锁定"}` : "",
    phase === "awaiting_first_shot" ? "首镜待确认" : count && (shots.length || phase === "producing") ? `${done}/${count} 个镜头` : "",
    current?.artifact && phase !== "draft" ? "按时间轴合成完成"
      : current?.audioPlan ? `完整口播 ${current.audioPlan.durationSeconds.toFixed(2)} 秒` : "",
    current?.artifact && phase !== "draft" ? "成片可预览" : "",
  ];
  window.dispatchEvent(new CustomEvent("sop:status", {detail:{
    selected,
    audioDriven:audioDriven(),
    steps:states.map((state, index) => ({state,summary:summaries[index] || ""})),
  }}));
}

function inspect(index) {
  selected = index;
  const visible = Number.isInteger(index) && index >= 0 && index < nodes.length;
  $("#inspector").hidden = !visible;
  $("#studio").classList.toggle("inspecting", visible);
  if (visible) {
    $("#inspector-title").textContent = nodes[index][0];
    $("#inspector-step").textContent = nodes[index][1];
    for (const panel of document.querySelectorAll("[data-panel]")) {
      panel.hidden = Number(panel.dataset.panel) !== index;
    }
    $("#previous-node").disabled = index === 0;
    $("#next-node").disabled = index === nodes.length - 1;
    if (index === 6) renderAudio();
  }
  syncCanvas();
}

function historyVisible(show) {
  $("#history-toggle").setAttribute("aria-expanded", String(show));
  $("#project-history").classList.toggle("mobile-open", show);
}

async function loadHistory() {
  const history = $("#history-list");
  let response;
  try {
    response = await api(endpoint);
  } catch {
    history.replaceChildren(el("li", "创作记录暂不可用", "empty"));
    return;
  }
  const items = Array.isArray(response) ? response : (response.tasks || []);
  history.replaceChildren();
  if (!items.length) history.append(el("li", "暂无创作记录", "empty"));
  for (const item of items) {
    if (!item.taskId) continue;
    const row = el("li");
    const button = el("button", item.product || item.draft?.product || item.reference?.name || "对标短剧");
    button.type = "button";
    button.append(el("small", statusLabels[item.status] || "查看项目"));
    if (item.taskId === taskId) button.setAttribute("aria-current","true");
    button.addEventListener("click", () => { if (!busy) openTask(item.taskId); });
    row.append(button);
    history.append(row);
  }
}

function writeLocation(id) {
  const address = new URL(location.href);
  if (id) address.searchParams.set("task", id);
  else address.searchParams.delete("task");
  window.history.replaceState({}, "", address);
}

function resetEditors() {
  upload = null;
  pendingCreate = null;
  analysisEdits = [];
  draftShots = [];
  characterBox = null;
  changedAnalysis.clear();
  draftDirty = false;
  cropDirty = false;
  $("#reference-form").reset();
  $("#draft-form").reset();
  $("#voice-choice").value = "volc:zh_female_vv_uranus_bigtts";
  $("#video-mode").value = "audio_reference";
  $("#review-note").value = "";
  showUpload();
}

function resetProject() {
  clearTimeout(poll);
  taskId = current = null;
  historyVisible(false);
  writeLocation(null);
  resetEditors();
  tell();
  renderAll();
  inspect(0);
  loadHistory();
}

function openTask(id, panel = null) {
  clearTimeout(poll);
  historyVisible(false);
  taskId = id;
  current = null;
  resetEditors();
  writeLocation(id);
  tell();
  renderAll();
  if (panel != null) inspect(panel);
  refresh({restore:true, choosePanel:panel == null});
}

function hydrate(state) {
  const source = state.reference;
  if (source?.url) $("#reference-url").value = source.url;
  const draft = state.draft;
  $("#product").value = draft?.product || "";
  $("#selling-points").value = Array.isArray(draft?.sellingPoints) ? draft.sellingPoints.join("\n") : (draft?.sellingPoints || "");
  $("#story-notes").value = draft?.storyNotes || "";
  const voice = draft?.voiceChoice || "volc:zh_female_vv_uranus_bigtts";
  if (voice.startsWith("volc:S_")) setVoiceOption(voice);
  $("#voice-choice").value = voice;
  const mode = draft && !draft.videoMode ? "first_frame" : (draft?.videoMode || "audio_reference");
  $("#video-mode").querySelector('[value="first_frame"]').hidden = mode !== "first_frame";
  $("#video-mode").value = mode;
  const box = state.assetSuggestions?.characterBox ?? draft?.characterBox;
  characterBox = Array.isArray(box)
    ? {x:box[0], y:box[1], width:box[2]-box[0], height:box[3]-box[1]}
    : box ?? null;
  draftShots = structuredClone(draft?.shots || []);
  analysisEdits = structuredClone(state.analysisShots || []);
  changedAnalysis.clear();
  draftDirty = cropDirty = false;
}

function choosePanelFor(phase) {
  if (["awaiting_review","accepted","rejected"].includes(phase)) return 7;
  if (["producing","awaiting_first_shot"].includes(phase)) return 5;
  if (phase === "blocked") return stageFor[current?.error?.stage] ?? (current?.reference?.firstFrameUrl ? 5 : 0);
  return phase === "analyzing" || current?.analysisShots?.length ? 1 : 0;
}

async function refresh({restore = false, choosePanel = false} = {}) {
  if (!taskId) return;
  clearTimeout(poll);
  const id = taskId;
  try {
    const result = await api(taskPath());
    if (taskId !== id) return;
    const next = result.state || result;
    const previousStatus = current?.status;
    const firstRead = !current;
    current = next;
    if (restore || firstRead || (previousStatus === "analyzing" && current.status !== "analyzing")) {
      hydrate(current);
      renderAll();
    } else {
      renderHeader();
      renderGeneration();
      renderAudio();
      renderReview();
    }
    if (choosePanel || (previousStatus === "producing" && ["awaiting_first_shot","awaiting_review"].includes(current.status))) {
      inspect(choosePanelFor(current.status));
    }
    if (current.status === "blocked" && current.error?.message) tell(current.error.message, true);
    if (current.status !== previousStatus) {
      loadHistory();
      if (current.status !== "blocked" && current.status !== "analyzing" && firstRead) tell();
    }
    if (isWorking()) poll = setTimeout(() => refresh(), 1700);
  } catch (error) {
    if (id !== taskId) return;
    tell(error.message, true);
    if (isWorking()) poll = setTimeout(() => refresh(), 3500);
  }
}

function renderHeader() {
  const badge = $("#status-badge");
  badge.textContent = statusLabels[current?.status] || "未开始";
  badge.className = "badge" + (current?.status ? " " + current.status : "");
  $("#project-context").textContent = current?.draft?.product || current?.reference?.name || "新建创作";
  syncCanvas();
  syncControls();
}

function renderAll() {
  renderHeader();
  renderSource();
  renderAnalysis();
  renderDraft();
  renderAssets();
  renderPlan();
  renderGeneration();
  renderAudio();
  renderReview();
}

function showUpload() {
  $("#reference-name").textContent = upload?.name || "上传本地原片";
  $("#reference-description").textContent = upload ? "已上传至本机" : "可上传 MP4、MOV、WebM 或 MKV";
  syncCanvas();
}

function renderSource() {
  const host = $("#source-media");
  const sections = [];
  const source = current?.reference;
  if (source?.durationSeconds) sections.push(el("p", `原片 ${Number(source.durationSeconds).toFixed(2)} 秒`, "panel-copy"));
  const original = localMedia(source?.sourceVideoUrl);
  if (original) {
    const player = el("video", null, "panel-video");
    player.controls = true;
    player.playsInline = true;
    player.preload = "metadata";
    player.setAttribute("aria-label", "对标原片");
    player.src = original;
    sections.push(player);
  }
  host.replaceChildren(...sections);
}

function timestamp(value) {
  const milliseconds = Math.max(0, Math.round(Number(value || 0) * 1000));
  const minutes = Math.floor(milliseconds / 60000);
  const seconds = Math.floor(milliseconds / 1000) % 60;
  return `${String(minutes).padStart(2,"0")}:${String(seconds).padStart(2,"0")}.${String(milliseconds % 1000).padStart(3,"0")}`;
}

function timeRange(shot) {
  return `${timestamp(shot.startSeconds)} 至 ${timestamp(shot.endSeconds)}`;
}

function paragraphBody(shot) {
  if (shot.paragraph && (shot.manualEdited || Object.keys(shot.elements || {}).length)) {
    return String(shot.paragraph).replace(/^\s*\[?\d{1,3}:\d{2}(?::\d{2})?(?:[.,]\d{1,3})?\s*(?:至|→|–|—|-|~|～)\s*\d{1,3}:\d{2}(?::\d{2})?(?:[.,]\d{1,3})?\]?\s*[：:\s]*/, "");
  }
  return elementFields.map(([id,label]) => `${label} ${shot.elements?.[id] || "待分析"}。`).join("");
}

function editorField(name, value, update, options = {}) {
  const label = el("label", name);
  const field = el(options.rows ? "textarea" : "input");
  field.value = value ?? "";
  if (options.rows) field.rows = options.rows;
  if (options.type) field.type = options.type;
  if (options.min != null) field.min = options.min;
  if (options.max != null) field.max = options.max;
  if (options.step) field.step = options.step;
  if (options.maxLength) field.maxLength = options.maxLength;
  field.disabled = options.disabled === true;
  field.addEventListener("input", () => update(field.value));
  label.append(field);
  return label;
}

function renderAnalysis() {
  const host = $("#analysis-shots");
  const video = $("#analysis-video");
  setPlayer(video, current?.reference?.sourceVideoUrl);
  const mode = current?.analysisMode || "";
  const evidenceOnly = /manual|local|evidence|pending|fallback/.test(mode);
  const hasUnanalyzed = analysisEdits.some((shot) => !shot.manualEdited
    && !elementFields.every(([key]) => shot.elements?.[key]?.trim()));
  const description = !analysisEdits.length
    ? (current?.status === "analyzing" ? "拆解 Sub Agent 正在提取原片时间轴和首帧。" : "原片接入后会按镜头拆解，每段最多 5 秒。")
    : evidenceOnly && hasUnanalyzed ? (current?.analysisWarning
      || "已提取时间码和首帧，语义细节待补齐。可展开每段的八要素编辑后继续改稿。")
      : `已提取 ${analysisEdits.length} 段分镜。点击时间码可跳到原片的位置。`;
  $("#analysis-status").textContent = description;
  $("#continue-draft").hidden = !analysisEdits.length;
  $("#save-analysis").hidden = !analysisEdits.length || !canEdit();
  const cards = analysisEdits.map((shot) => {
    const card = el("article", null, "analysis-paragraph");
    const paragraph = el("p");
    const range = timeRange(shot);
    const text = document.createTextNode(` ${paragraphBody(shot)}`);
    if (!video.hidden) {
      const anchor = el("button", range, "time-jump");
      anchor.type = "button";
      anchor.addEventListener("click", () => {
        video.currentTime = Math.max(0, Number(shot.startSeconds || 0));
        video.focus();
      });
      paragraph.append(anchor, text);
    } else {
      paragraph.append(el("strong", range, "time-jump"), text);
    }
    card.append(paragraph);
    if (!canEdit()) return card;
    const editor = el("details", null, "shot-details");
    editor.append(el("summary", "编辑八要素"));
    const fields = el("div", null, "fields shot-fields");
    for (const [id,label] of elementFields) {
      fields.append(editorField(label, shot.elements?.[id], (value) => {
        shot.elements = {...(shot.elements || {}), [id]:value};
        const body = elementFields.map(([key,name]) => `${name} ${shot.elements[key]?.trim() || "待分析"}。`).join("");
        shot.paragraph = `${timestamp(shot.startSeconds)}–${timestamp(shot.endSeconds)} ${body}`;
        text.textContent = ` ${body}`;
        changedAnalysis.add(shot.id);
      }, {rows:2,maxLength:480}));
    }
    editor.append(fields);
    card.append(editor);
    return card;
  });
  host.replaceChildren(...cards);
}

function renderDraft() {
  const host = $("#draft-dialogues");
  const expanded = new Set([...host.querySelectorAll("details[open][data-shot-id]")]
    .map((card) => card.dataset.shotId));
  const historyOpen = host.querySelector("#dialogue-history")?.open;
  const productImage = current?.productAsset;
  const preview = $("#product-image-preview");
  const image = mediaImage(productImage?.url, "商品包装参考图");
  preview.replaceChildren(...(image ? [image] : []));
  $("#manual-draft").hidden = !canEdit() || Boolean(draftShots.length);
  const cards = draftShots.map((shot, index) => {
    const card = el("details", null, "shot-card");
    card.dataset.shotId = shot.id;
    card.open = expanded.has(shot.id);
    card.append(el("summary", `分镜 ${index + 1} · ${shot.dialogue || "无口播"}`));
    const fields = el("div",null,"fields shot-fields");
    const reference = analysisEdits.find((item) => item.id === shot.referenceShotId);
    if (reference) {
      fields.append(el("p", `对标 ${timeRange(reference)}`, "panel-copy"));
      if (reference.dialogue) fields.append(el("blockquote", reference.dialogue, "original-dialogue"));
    }
    fields.append(
      editorField("新口播／对白", shot.dialogue, (value) => { shot.dialogue = value; draftDirty = true; },
        {rows:3, maxLength:160, disabled:!canEdit()}),
      editorField("语气与表演", shot.delivery, (value) => { shot.delivery = value; draftDirty = true; },
        {rows:2, maxLength:180, disabled:!canEdit()}),
    );
    if (shot.voicePerformance) {
      fields.append(el("p", `复刻配音 · ${shot.voicePerformance.style} · 音量设置 ${shot.voicePerformance.loudnessRate}`, "panel-copy"));
    }
    card.append(fields);
    return card;
  });
  if (draftShots.length && canEdit()) {
    cards.unshift(el("p", "保存新口播时，本镜语气会自动更新，并保留修改记录。", "panel-copy"));
    cards.push(saveButton("保存口播修改"));
  }
  const history = current?.draft?.dialogueEdits;
  if (history?.length) cards.push(renderDialogueHistory(history, historyOpen));
  if (draftShots.length) cards.unshift(el("h3", "口播脚本"));
  host.replaceChildren(...cards);
}

function renderDialogueHistory(history, open) {
  const panel = el("details", null, "shot-card");
  panel.id = "dialogue-history";
  panel.open = Boolean(open);
  panel.append(el("summary", `口播修改记录（${history.length} 次）`));
  const entries = el("div", null, "panel-stack");
  const formatter = new Intl.DateTimeFormat("zh-CN", {dateStyle:"medium", timeStyle:"short"});
  for (const revision of [...history].reverse()) {
    const savedAt = formatter.format(new Date(revision.savedAt));
    const item = el("details", null, "shot-details");
    const event = revision.recovered ? "补录已有改动"
      : revision.changes.every((change) => change.kind === "delivery") ? "更新配音语气" : "保存口播";
    item.append(el("summary", `${savedAt} · ${event} · ${revision.changes.length} 镜`));
    for (const change of revision.changes) {
      const detail = el("div", null, "analysis-paragraph");
      detail.append(
        el("strong", `保存时的分镜 ${change.shotNumber}`),
        el("p", `改前口播 · ${change.before.dialogue || "无口播"}`),
        el("p", `改后口播 · ${change.after.dialogue || "无口播"}`),
        el("p", `改前语气 · ${change.before.delivery || "未填写"}`),
        el("p", `更新后语气 · ${change.after.delivery || "无口播"}`),
      );
      if (Object.hasOwn(change, "submittedDelivery")) {
        detail.append(el("p", `提交时的语气 · ${change.submittedDelivery || "未填写"}`));
      }
      item.append(detail);
    }
    entries.append(item);
  }
  panel.append(entries);
  return panel;
}

function saveButton(label) {
  const button = el("button", label, "button secondary compact");
  button.type = "button";
  button.addEventListener("click", () => saveDraft({preserveShots:true}));
  return button;
}

function renderAssets() {
  const host = $("#asset-preview");
  const reference = current?.reference;
  if (audioDriven()) {
    if (!reference) {
      host.replaceChildren(el("p", "接入对标原片后，在这里登记纯背景和角色三视图。", "panel-copy"));
      return;
    }
    const cards = visualReferences.map(({role,label,generated}) => {
      const asset = current?.visualAssets?.[role];
      const card = el("figure", null, "asset-figure primary-frame");
      card.append(el("figcaption", label));
      const image = mediaImage(asset?.url, label);
      if (image) card.append(image);
      const description = asset ? (asset.origin === "generated_reference" ? generated : "手动上传") : "待上传";
      card.append(el("p", description, "panel-copy"));
      if (canEdit()) {
        const picker = el("label", asset ? "更换图片" : "上传图片", "panel-copy");
        const input = el("input");
        input.type = "file";
        input.accept = "image/png,image/jpeg";
        input.dataset.visualReference = role;
        input.disabled = busy;
        input.setAttribute("aria-label", `${asset ? "更换" : "上传"}${label}`);
        input.addEventListener("change", () => saveVisualReference(role, input.files[0]));
        picker.append(input);
        card.append(picker);
      }
      return card;
    });
    host.replaceChildren(el("p", "所有分镜共用纯背景和角色三视图。", "panel-copy"), ...cards);
    return;
  }
  const first = mediaImage(reference?.firstFrameUrl, "未修改的原片首帧");
  if (!first) {
    host.replaceChildren(el("p", "拆解后可查看原片首帧和角色、场景参考。", "panel-copy"));
    return;
  }
  const original = el("figure", null, "asset-figure primary-frame");
  if (canEdit()) original.append(cropSelector(first));
  else original.append(first);
  original.append(el("figcaption",audioDriven() ? "原片首帧 · 角色与场景的素材来源" : "原片首帧 · 首镜输入已锁定"));
  const assets = el("div",null,"asset-reference-grid");
  const referenceItems = [
    ["场景参考", reference.sceneUrl || reference.firstFrameUrl],
    ["角色参考", reference.characterUrl || reference.firstFrameUrl],
  ];
  for (const [label,url] of referenceItems) {
    const image = mediaImage(url, label);
    if (!image) continue;
    const figure = el("figure", null, "asset-figure");
    figure.append(image,el("figcaption",label));
    assets.append(figure);
  }
  host.replaceChildren(original, assets);
  const suggestions = current?.assetSuggestions;
  if (suggestions?.character) host.append(el("p", suggestions.character, "panel-copy"));
  if (suggestions?.scene) host.append(el("p", suggestions.scene, "panel-copy"));
  if (canEdit()) host.append(el("p","可在原片首帧拖框选中角色。场景仍引用完整首帧。","panel-copy"));
  if (canEdit()) {
    const button = el("button","保存角色区域","button secondary compact");
    button.type = "button";
    button.addEventListener("click", () => saveEvidence("角色区域已保存。"));
    host.append(button);
  }
}

async function saveVisualReference(role, file) {
  if (!file || !canEdit()) return;
  await waitUI(async () => {
    current = await api(`${taskPath(`/visual-asset/${role}`)}?name=${encodeURIComponent(file.name)}`, {
      method:"POST", headers:{"Content-Type":"application/octet-stream"}, body:file,
    });
    renderAll();
    tell("画面资产已保存。");
  });
}

function cropSelector(image) {
  const frame = el("div", null, "crop-frame");
  const border = el("span", null, "crop-outline");
  border.setAttribute("aria-hidden","true");
  image.draggable = false;
  const positionFields = el("details",null,"shot-details");
  positionFields.append(el("summary","输入角色区域坐标"));
  const fields = el("div",null,"crop-coordinates");
  const labels = {x:"左边缘", y:"上边缘", width:"宽度", height:"高度"};
  const values = {};
  let from = null;
  let candidate = null;
  const redraw = (box) => {
    border.hidden = !box;
    if (box) {
      for (const [key,property] of [["x","left"],["y","top"],["width","width"],["height","height"]]) {
        border.style[property] = `${box[key] * 100}%`;
      }
    }
  };
  const set = (box) => {
    characterBox = box;
    cropDirty = true;
    for (const [key,field] of Object.entries(values)) field.value = box ? box[key].toFixed(3) : "";
    redraw(box);
  };
  for (const [key,label] of Object.entries(labels)) {
    const field = editorField(label,characterBox?.[key],() => {
      const box = Object.fromEntries(Object.entries(values).map(([name,input]) => [name, input.valueAsNumber]));
      if (Object.values(box).every(Number.isFinite) && box.x >= 0 && box.y >= 0
          && box.width > 0 && box.height > 0 && box.x + box.width <= 1.000001 && box.y + box.height <= 1.000001) {
        characterBox = box;
        cropDirty = true;
        redraw(box);
      }
    },{type:"number",min:0,max:1,step:"0.001"});
    values[key] = field.querySelector("input");
    fields.append(field);
  }
  positionFields.append(fields);
  const clear = el("button","使用完整首帧","button secondary compact");
  clear.type = "button";
  clear.addEventListener("click", () => set(null));
  const locationOf = (event) => {
    const rect = image.getBoundingClientRect();
    return {
      x:Math.min(1,Math.max(0,(event.clientX - rect.left) / rect.width)),
      y:Math.min(1,Math.max(0,(event.clientY - rect.top) / rect.height)),
    };
  };
  frame.addEventListener("pointerdown", (event) => {
    if (event.button !== 0 || !image.complete) return;
    from = locationOf(event);
    frame.setPointerCapture(event.pointerId);
  });
  frame.addEventListener("pointermove", (event) => {
    if (!from) return;
    const to = locationOf(event);
    candidate = {x:Math.min(from.x,to.x),y:Math.min(from.y,to.y),width:Math.abs(to.x-from.x),height:Math.abs(to.y-from.y)};
    redraw(candidate);
  });
  frame.addEventListener("pointerup", () => {
    if (candidate && candidate.width >= .015 && candidate.height >= .015) set(candidate);
    else redraw(characterBox);
    from = candidate = null;
  });
  frame.addEventListener("pointercancel", () => { from = candidate = null; redraw(characterBox); });
  frame.append(image,border);
  redraw(characterBox);
  const wrapper = el("div", null, "crop-wrapper");
  wrapper.append(frame,positionFields,clear);
  return wrapper;
}

function renderPlan() {
  const host = $("#shot-plan");
  const plan = audioDriven() && !draftDirty ? current?.audioPlan : null;
  $("#shot-plan-mode").textContent = plan ? `口播已对齐 · ${plan.timings.length} 镜 · ${plan.durationSeconds.toFixed(2)} 秒`
    : audioDriven() ? "画面跟随实测口播。普通镜头通常在 5 秒内，长句按实际口播时长延长。"
      : "首镜使用原片首帧，其余镜头使用角色与场景参考。";
  if (!draftShots.length) {
    host.replaceChildren(el("p", "生成新稿后可设置每镜时长和提示词。", "panel-copy"));
    return;
  }
  const cards = draftShots.map((shot, index) => {
    const card = el("details", null, "shot-card");
    card.open = index === 0;
    const locked = !index && !audioDriven();
    const refs = audioDriven()
      ? (shot.useProductReference ? "角色三视图＋纯背景＋商品" : "角色三视图＋纯背景")
      : (shot.useProductReference ? "角色＋场景＋商品参考" : "角色＋场景参考");
    const timing = plan?.timings[index];
    const title = timing ? `${timeRange(timing)} · 分镜 ${index + 1}` : `分镜 ${index + 1}`;
    card.append(el("summary", `${title} · ${locked ? "首帧驱动" : refs}`));
    const fields = el("div", null, "fields shot-fields");
    if (shot.dialogue) fields.append(el("p", shot.dialogue, "panel-copy"));
    if (locked) {
      const image = mediaImage(current?.reference?.firstFrameUrl,"锁定的原片首帧");
      if (image) fields.append(image);
    }
    fields.append(
      editorField("时长（秒）",shot.durationSeconds,(value) => { shot.durationSeconds = Number(value); draftDirty = true; },
        {type:"number",min:0.25,max:maxShotSeconds(),step:"0.001",disabled:!canEdit()}),
      editorField("分镜脚本与画面提示词",shot.prompt,(value) => { shot.prompt = value; draftDirty = true; },
        {rows:4,maxLength:3500,disabled:!canEdit()}),
    );
    if ((index || audioDriven()) && canEdit()) {
      if (current?.productAsset) {
        const label = el("label", null, "check");
        const option = el("input");
        option.type = "checkbox";
        option.checked = Boolean(shot.useProductReference);
        option.addEventListener("change", () => { shot.useProductReference = option.checked; draftDirty = true; });
        label.append(option, el("span", "这一镜使用商品参考图"));
        fields.append(label);
      }
      const actions = el("div", null, "panel-toolbar");
      for (const [label,direction] of [["上移",-1],["下移",1],["移除",0]]) {
        const action = el("button",label,"button secondary compact");
        action.type = "button";
        action.disabled = (direction < 0 && index === (audioDriven() ? 0 : 1))
          || (direction > 0 && index === draftShots.length - 1);
        action.addEventListener("click", () => {
          if (!canEdit()) return;
          draftShots.splice(index,1);
          if (direction) draftShots.splice(index + direction,0,shot);
          updateShotEditors();
        });
        actions.append(action);
      }
      fields.append(actions);
    }
    card.append(fields);
    return card;
  });
  if (canEdit()) {
    const actions = el("div", null, "panel-toolbar");
    const add = el("button","添加后续分镜","button secondary compact");
    add.type = "button";
    add.disabled = draftShots.length >= 40;
    add.addEventListener("click", () => {
      draftShots.push(blankShot());
      updateShotEditors();
    });
    actions.append(add,saveButton("保存分镜编排"));
    cards.push(actions);
  }
  host.replaceChildren(...cards);
}

function blankShot(source = null) {
  return {
    id:crypto.randomUUID(), referenceShotId:source?.id || "",
    durationSeconds:source ? Math.max(0.25,Math.min(5,source.endSeconds - source.startSeconds)) : 3,
    dialogue:"", delivery:"", prompt:"",
  };
}

function updateShotEditors() {
  draftDirty = true;
  renderDraft();
  renderPlan();
  renderGeneration();
  renderAudio();
  syncCanvas();
}

function renderGeneration() {
  const host = $("#generation-shots");
  const generated = productionShots();
  const awaitingFirst = current?.status === "awaiting_first_shot";
  $("#first-shot-review").hidden = !awaitingFirst;
  const signature = JSON.stringify([taskId, generated, draftShots.map((item) => item.id), current?.status, audioDriven()]);
  if (host.dataset.signature === signature) return;
  host.dataset.signature = signature;
  const count = Math.max(generated.length,draftShots.length);
  const cards = Array.from({length:count},(_,index) => {
    const planned = draftShots[index];
    const item = generated.find(({id}) => id === planned?.id) || generated[index];
    const card = el("details",null,"shot-card generated-shot");
    const message = item?.error?.message || (typeof item?.error === "string" ? item.error : "");
    const submissionStopped = ["blocked","awaiting_first_shot"].includes(current?.status) && item?.status === "queued";
    const rejected = submissionStopped && Boolean(message);
    const label = rejected ? "提交被拒" : submissionStopped ? "尚未提交"
      : shotLabels[item?.status] || (item?.previewUrl ? "已生成" : "等待生成");
    card.append(el("summary", `分镜 ${index + 1} · ${label}`));
    if (awaitingFirst && index === 0) card.open = true;
    if (message) {
      const detail = message.includes("InputAudioSensitiveContentDetected")
        ? "Seedance 参考音频未通过平台审核（InputAudioSensitiveContentDetected）。" : message;
      card.open = current?.status === "blocked";
      card.append(el("p", detail, "panel-copy error-copy"));
      if (rejected && !item?.providerTaskId) {
        card.append(el("p", "Seedance 未创建任务，也没有返回任务回执。", "panel-copy"));
      }
    }
    const requestId = item?.error?.requestId || item?.providerRequestId;
    if (requestId) card.append(el("p", `方舟 Request ID · ${requestId}`, "panel-copy"));
    const preview = localMedia(item?.previewUrl);
    if (preview) {
      const video = el("video",null,"panel-video");
      video.controls = true;
      video.playsInline = true;
      video.preload = "none";
      video.src = preview;
      video.setAttribute("aria-label", `分镜 ${index + 1} 预览`);
      card.append(video);
    } else if (!message) {
      const references = audioDriven() ? "使用本镜口播、角色与场景参考。"
        : index ? "使用角色与场景参考。" : "使用原片首帧驱动。";
      card.append(el("p", references, "panel-copy"));
    }
    return card;
  });
  host.replaceChildren(...(cards.length ? cards : [el("p","保存新稿后会在这里显示分镜进度。","panel-copy")]));
}

function renderAudio() {
  const host = $("#audio-summary");
  const provider = $("#voice-choice").value;
  const copy = provider.startsWith("volc:S_")
    ? "每镜通过豆包语音 API 使用本项目选择的复刻音色配音，再与视频合成。"
    : provider === "volc:zh_female_vv_uranus_bigtts"
    ? "豆包音色可通过语气提示词调整，需要配置独立的豆包语音 API。"
    : provider === "local" ? "使用本机系统语音，可用于测试合成。"
      : "角色对白随镜头生成，语气和停顿可以在改稿节点单独编辑。";
  host.replaceChildren(el("p", copy, "panel-copy"));
  if (draftShots.length && canEdit()) host.append(saveButton("保存配音方式"));
  if (!audioDriven() || !draftShots.length) return;
  const plan = current?.audioPlan;
  if (plan && !draftDirty) {
    const audio = el("audio", null, "voice-preview");
    audio.controls = true;
    audio.preload = "metadata";
    audio.setAttribute("aria-label", "试听完整口播");
    audio.src = localMedia(plan.audioUrl);
    const download = el("a", "下载完整口播 WAV", "button secondary compact");
    download.href = audio.src;
    download.download = "完整口播.wav";
    const timeline = el("ol", null, "panel-copy");
    plan.timings.forEach((shot) => timeline.append(el("li",
      `${shot.startSeconds.toFixed(2)}–${shot.endSeconds.toFixed(2)} 秒`)));
    host.append(el("strong", `完整口播 · ${plan.durationSeconds.toFixed(2)} 秒`), audio, download, timeline);
  }
  if (canEdit() && (!plan || draftDirty)) {
    const prepare = el("button", "生成口播与时间轴", "button primary compact");
    prepare.id = "prepare-audio";
    prepare.type = "button";
    prepare.disabled = busy;
    prepare.addEventListener("click", prepareAudioPlan);
    host.append(prepare);
  }
}

async function prepareAudioPlan() {
  if (!canEdit()) return;
  await waitUI(async () => {
    if (draftDirty || changedAnalysis.size || cropDirty) await persistDraft(true);
    tell("正在生成口播并测量时间轴…");
    current = await post(taskPath("/audio-plan"), {draftHash:current.draft.hash});
    hydrate(current);
    renderAll();
    tell("完整口播和时间轴已保存，可以试听。");
  });
}

function setVoiceOption(value, name) {
  const picker = $("#voice-choice");
  const option = [...picker.options].find((item) => item.value === value);
  if (option) {
    if (name) option.textContent = `豆包复刻 · ${name}`;
  } else {
    picker.add(new Option(`豆包复刻 · ${name || value.slice(5)}`, value));
  }
}

async function loadVoiceAssets() {
  try {
    const assets = await api("/api/voice-assets");
    const cards = assets.flatMap((asset) => {
      const url = localMedia(asset.audioUrl);
      if (!url) return [];
      const card = el("article", null, "shot-card");
      const detail = `${asset.durationSeconds.toFixed(3)} 秒 · 原片片段连续重复 ${asset.repeatCount} 次`;
      const audio = el("audio", null, "voice-preview");
      audio.controls = true;
      audio.preload = "none";
      audio.setAttribute("aria-label", `试听${asset.name}`);
      audio.src = url;
      const download = el("a", "下载 WAV", "button secondary compact");
      download.href = url;
      download.download = `${asset.name}.wav`;
      card.append(el("strong", asset.name), el("p", detail, "panel-copy"));
      if (asset.speakerId) {
        setVoiceOption(`volc:${asset.speakerId}`, asset.name);
        card.append(el("p", `豆包复刻音色 ID · ${asset.speakerId}`, "panel-copy"));
      }
      card.append(audio, download);
      return [card];
    });
    $("#voice-assets").replaceChildren(...cards);
    $("#voice-library").hidden = cards.length === 0;
  } catch {
    $("#voice-library").hidden = true;
  }
}

function renderReview() {
  const artifact = current?.status === "draft" ? null : current?.artifact;
  const status = current?.status;
  setPlayer($("#preview"), artifact?.previewUrl);
  const poster = audioDriven() ? "" : localMedia(current?.reference?.firstFrameUrl);
  if (poster) $("#preview").poster = poster;
  else $("#preview").removeAttribute("poster");
  $("#review-controls").hidden = status !== "awaiting_review";
  $("#revise-rejected").hidden = status !== "rejected";
  $("#review-status").textContent = status === "awaiting_review" ? "成片已合成。预览后可直接通过或退回。"
    : status === "accepted" ? "人工质检已通过，可导出成片。"
    : status === "rejected" ? (current.review?.note || "人工质检已退回。")
    : "成片完成后，在这里预览并给出人工质检结论。";
  if (artifact?.firstFramePixelMatch === true) {
    $("#review-status").textContent += " 成片首帧与原片首帧逐像素一致。";
  }
  const exports = $("#exports");
  exports.hidden = status !== "accepted";
  const links = [["下载成片",artifact?.downloadUrl],["下载字幕",artifact?.captionsUrl],
    ["下载音轨",artifact?.audioUrl]].flatMap(([label,url]) => {
    const address = localMedia(url);
    if (!address || status !== "accepted") return [];
    const link = el("a",label,"button secondary compact");
    link.href = address;
    link.download = "";
    return [link];
  });
  exports.replaceChildren(...links);
}

function parseLink(raw) {
  const text = raw.trim();
  if (!text) return "";
  const token = text.match(/https?:\/\/[^\s<>"，。！？]+/i)?.[0];
  try {
    const url = new URL(token);
    if (["https:","http:"].includes(url.protocol) && url.hostname) return url.href;
  } catch {}
  throw new Error("请输入可访问的 HTTP 或 HTTPS 视频链接。");
}

async function waitUI(action) {
  if (busy) return;
  busy = true;
  syncControls();
  try {
    return await action();
  } catch (error) {
    tell(error.message, true);
  } finally {
    busy = false;
    syncControls();
  }
}

async function startAnalysis() {
  if (busy || isWorking()) return;
  inspect(0);
  await waitUI(async () => {
    const referenceUrl = parseLink($("#reference-url").value);
    const referenceFile = upload?.file || "";
    if (!referenceUrl && !referenceFile) {
      $("#reference-url").focus();
      throw new Error("请粘贴原片链接或上传本地视频。");
    }
    const signature = JSON.stringify([referenceUrl,referenceFile]);
    if (pendingCreate?.signature !== signature) pendingCreate = {signature,key:crypto.randomUUID()};
    tell("正在接入原片…");
    const response = await post(endpoint, {referenceUrl,referenceFile,referenceName:upload?.name || "",
      idempotencyKey:pendingCreate.key});
    openTask(response.taskId || response.state?.taskId,1);
  });
}

function draftPayload(preserveShots) {
  const product = $("#product").value.trim();
  const sellingPoints = $("#selling-points").value.split("\n").map((item)=> item.trim()).filter(Boolean);
  if (!product || !sellingPoints.length) {
    inspect(2);
    throw new Error("请填写商品名称和至少一个核心卖点。");
  }
  if (preserveShots) {
    const invalid = draftShots.findIndex((item) => !Number.isFinite(item.durationSeconds)
      || item.durationSeconds < 0.25 || item.durationSeconds > maxShotSeconds() || !item.prompt?.trim());
    if (invalid >= 0) {
      inspect(4);
      $("#shot-plan").querySelectorAll("details")[invalid].open = true;
      throw new Error(`第 ${invalid + 1} 镜需要填写提示词，时长应为 0.25 至 ${maxShotSeconds()} 秒。`);
    }
  }
  return {
    product,sellingPoints,storyNotes:$("#story-notes").value.trim(),
    voiceChoice:$("#voice-choice").value,videoMode:$("#video-mode").value,
    draftHash:current?.draft?.hash ?? null,...evidencePayload(),
    ...(preserveShots ? {shots:draftShots} : {}),
  };
}

function evidencePayload() {
  for (const [index,shot] of analysisEdits.entries()) {
    if (changedAnalysis.has(shot.id) && !elementFields.every(([key]) => shot.elements?.[key]?.trim())) {
      inspect(1);
      $("#analysis-shots").querySelectorAll("details")[index].open = true;
      throw new Error(`请补全第 ${index + 1} 段的八个分析要素。`);
    }
  }
  return {
    ...(changedAnalysis.size ? {analysisShots:analysisEdits} : {}),
    ...(cropDirty ? {characterBox} : {}),
  };
}

async function saveEvidence(message) {
  if (!canEdit()) return;
  await waitUI(async () => {
    const payload = evidencePayload();
    if (!Object.keys(payload).length) return tell("没有待保存的修改。");
    const response = await post(taskPath("/draft"), {analysisOnly:true,...payload});
    current = response.state || response;
    analysisEdits = structuredClone(current.analysisShots || analysisEdits);
    changedAnalysis.clear();
    cropDirty = false;
    renderHeader();
    renderAnalysis();
    renderAssets();
    tell(message);
  });
}

async function persistDraft(preserveShots) {
  const payload = draftPayload(preserveShots);
  const response = await post(taskPath("/draft"),payload);
  current = response.state || response;
  if (!current.draft) current = await api(taskPath());
  hydrate(current);
  renderAll();
  loadHistory();
  return current.draft?.dialogueEdits?.length || 0;
}

async function saveDraft({preserveShots = false} = {}) {
  if (!canEdit()) return tell("请先完成对标拆解。",true);
  await waitUI(async () => {
    tell(preserveShots ? "正在保存修改…" : "正在编排带货新稿…");
    const revisionCount = current?.draft?.dialogueEdits?.length || 0;
    const savedCount = await persistDraft(preserveShots);
    tell(preserveShots
      ? (savedCount > revisionCount ? "口播已保存，语气已同步更新。" : "修改已保存。")
      : "新稿已生成，可以继续编辑口播和分镜。");
  });
}

function requestProduction() {
  if (busy || isWorking()) return;
  if (!taskId || !draftShots.length) {
    const index = taskId ? 2 : 0;
    inspect(index);
    return tell(index ? "请先生成带货新稿。" : "请先接入原片并完成拆解。",true);
  }
  if (["accepted","awaiting_review"].includes(current?.status)) return inspect(7);
  if (current?.status === "awaiting_first_shot") return inspect(5);
  if (current?.status === "rejected" && !draftDirty && !changedAnalysis.size && !cropDirty) {
    inspect(2);
    return tell("请根据人工意见修改新稿后，再发起生成。",true);
  }
  if (audioDriven() && visualReferences.some(({role}) => !current?.visualAssets?.[role])) {
    inspect(3);
    return tell("请先登记纯场景背景和角色三视图。",true);
  }
  if (!audioDriven() && draftShots.length > 1 && (cropDirty ? !characterBox : current?.reference?.characterNeedsConfirmation)) {
    inspect(3);
    return tell("请先在原片首帧框选角色，后续镜头会使用这张角色参考。",true);
  }
  if (audioDriven() && (draftDirty || !current?.audioPlan)) {
    inspect(6);
    renderAudio();
    return tell("请先生成口播与时间轴，然后提交画面生成。",true);
  }
  const dialog = $("#production-dialog");
  if (dialog.open) return;
  $("#production-summary").textContent = `本次有 ${draftShots.length} 个独立分镜。确认后将向 Seedance 提交生成任务，按服务商规则计费。`;
  $("#production-asset-consent").textContent = audioDriven()
    ? "确认可将各镜的口播、角色和场景等资产用于本次生成。"
    : "确认可将原片首帧及角色、场景资产用于本次生成。";
  $("#production-form").reset();
  $("#first-shot-only").checked = current?.firstShotGate === "pending";
  $("#first-shot-only").disabled = $("#first-shot-only").checked;
  dialog.showModal();
}

async function produce(event) {
  event.preventDefault();
  if (!$("#production-authorized").checked || isWorking() || busy) return;
  const firstShotOnly = $("#first-shot-only").checked;
  $("#production-dialog").close();
  await waitUI(async () => {
    if (!current.draft || draftDirty || changedAnalysis.size || cropDirty) await persistDraft(true);
    tell(firstShotOnly ? "正在提交第一镜…" : "正在提交逐镜生成…");
    await post(taskPath("/produce"),{authorized:true,firstShotOnly});
    inspect(5);
    await refresh();
  });
}

async function approveFirstShot() {
  if (current?.status !== "awaiting_first_shot" || busy) return;
  await waitUI(async () => {
    await post(taskPath("/produce"), {authorized:true, approveFirstShot:current.firstShotRevision});
    tell("首镜已确认，开始生成后续分镜。");
    await refresh();
  });
}

async function review(decision) {
  if (current?.status !== "awaiting_review") return;
  const note = $("#review-note").value.trim();
  if (decision === "rejected" && !note) return tell("请填写退回原因。",true);
  await waitUI(async () => {
    await post(taskPath("/review"),{decision,note,artifactSha256:current.artifact?.artifactSha256});
    tell(decision === "accepted" ? "人工质检已通过。" : "已记录退回意见。");
    await refresh();
  });
}

window.addEventListener("sop:canvas-ready", syncCanvas);
window.addEventListener("sop:inspect", (event) => inspect(event.detail));
$("#close-panel").addEventListener("click", () => inspect(null));
$("#previous-node").addEventListener("click", () => navigateNode(-1));
$("#next-node").addEventListener("click", () => navigateNode(1));
$("#history-toggle").addEventListener("click", () => historyVisible($("#history-toggle").getAttribute("aria-expanded") !== "true"));
$("#new-job").addEventListener("click", resetProject);
$("#start-analysis").addEventListener("click", startAnalysis);
$("#reference-form").addEventListener("submit", (event) => { event.preventDefault(); startAnalysis(); });
$("#reference-url").addEventListener("input", () => {
  if ($("#reference-url").value.trim() && upload) { upload = null; showUpload(); }
  else syncCanvas();
});
$("#reference-file").addEventListener("change", (event) => {
  const [file] = event.target.files;
  event.target.value = "";
  if (!file) return;
  waitUI(async () => {
    tell("正在上传原片…");
    upload = await api(`/api/uploads?name=${encodeURIComponent(file.name)}`, {
      method:"POST",headers:{"Content-Type":"application/octet-stream"},body:file,
    });
    $("#reference-url").value = "";
    showUpload();
    tell("原片已上传。");
  });
});
$("#continue-draft").addEventListener("click", () => inspect(2));
$("#save-analysis").addEventListener("click", () => saveEvidence("拆解内容已保存。"));
$("#draft-form").addEventListener("submit", (event) => { event.preventDefault(); saveDraft(); });
$("#product-image").addEventListener("change", (event) => {
  const [file] = event.target.files;
  event.target.value = "";
  if (!file || !canEdit()) return;
  waitUI(async () => {
    current = await api(`${taskPath("/product-image")}?name=${encodeURIComponent(file.name)}`, {
      method:"POST", headers:{"Content-Type":"application/octet-stream"}, body:file,
    });
    renderAll();
    tell("商品图已保存，可在后续分镜中选择使用。");
  });
});
$("#manual-draft").addEventListener("click", () => {
  if (!canEdit() || !analysisEdits.length) return;
  draftShots = analysisEdits.map(blankShot);
  updateShotEditors();
  tell("可在当前节点写新对白，然后在分镜编排里填写提示词。");
});
for (const field of [$("#product"),$("#selling-points"),$("#story-notes")]) {
  field.addEventListener("input", () => { draftDirty = true; syncCanvas(); });
}
$("#voice-choice").addEventListener("change", () => { draftDirty = true; renderAudio(); });
$("#video-mode").addEventListener("change", () => { draftDirty = true; renderAll(); });
$("#start-production").addEventListener("click", requestProduction);
$("#cancel-production").addEventListener("click", () => $("#production-dialog").close());
$("#production-form").addEventListener("submit", produce);
$("#approve-first-shot").addEventListener("click", approveFirstShot);
$("#accept").addEventListener("click", () => review("accepted"));
$("#reject").addEventListener("click", () => review("rejected"));
$("#revise-rejected").addEventListener("click", () => inspect(2));

const requestedTask = new URLSearchParams(location.search).get("task");
loadVoiceAssets();
if (/^[a-z0-9_-]{6,128}$/i.test(requestedTask || "")) openTask(requestedTask);
else {
  renderAll();
  if (window.matchMedia("(min-width: 850px)").matches) inspect(0);
  loadHistory();
}
