"use strict";

const $ = (id) => document.getElementById(id);
const state = { route: "workbench", roleModels: {}, meta: null, project: null, busy: false, open: new Set(), dialogAction: null, notesProject: null, notesBase: "", jobs: [], polling: false };

function node(tag, cls, ...children) {
  const el = document.createElement(tag);
  if (cls) el.className = cls;
  el.append(...children.filter((v) => v !== null && v !== undefined));
  return el;
}
function button(text, callback, cls = "secondary") {
  const el = node("button", cls, text);
  el.type = "button";
  el.addEventListener("click", callback);
  return el;
}
function href(text, url) {
  const el = node("a", "", text);
  el.href = url;
  return el;
}
function chip(text, kind = "") { return node("span", "chip " + kind, text); }
function val(id) { return $(id).value.trim(); }

function setOptions(select, entries, placeholder) {
  const old = select.value;
  select.replaceChildren();
  if (placeholder) select.add(new Option(placeholder, ""));
  for (const [value, label] of entries) select.add(new Option(label, value));
  if ([...select.options].some((o) => o.value === old)) select.value = old;
}

async function api(path, body) {
  const options = body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json", "X-Modeling-Client": "local-app" },
    body: JSON.stringify(body)
  };
  const response = await fetch(path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "请求失败");
  return data;
}

function notice(text, error = false) {
  $("notice").hidden = false;
  $("notice").textContent = text;
  $("notice").classList.toggle("error", error);
}
async function guard(text, work, message) {
  if (state.busy) return false;
  state.busy = true;
  document.body.setAttribute("aria-busy", "true");
  notice(text);
  try {
    await work();
    notice(message || "已保存。");
    return true;
  } catch (error) {
    notice(error.message || "操作失败。", true);
    return false;
  } finally {
    state.busy = false;
    document.body.removeAttribute("aria-busy");
  }
}

function currentPreset() { return state.meta.presets.find((p) => p.id === val("provider")); }
function changeProvider(restore) {
  const p = currentPreset();
  $("provider-config").hidden = p.id === "rules";
  $("protocol-row").hidden = p.id !== "custom";
  $("provider-url").value = restore?.url || p.url;
  $("protocol").value = restore?.protocol || (p.protocol === "rules" ? "chat" : p.protocol);
  $("model").value = restore?.model || (p.id === "deepseek" ? "deepseek-flash" : "");
  $("key").value = "";
  $("max-tokens").value = restore?.max_tokens || 8192;
  $("timeout").value = restore?.timeout || 180;
  $("limit-field").value = restore?.limit_field || "max_tokens";
  $("api-version").value = restore?.api_version || "2023-06-01";
  $("api-workspace").value = restore?.workspace || "";
  $("model-list").replaceChildren();
  const env = p.env ? "也可从环境变量 " + p.env + " 读取密钥。" : "";
  $("connection-note").textContent = p.url.startsWith("http://127.0.0.1")
    ? "请选择已下载的本地模型。首次使用前先启动本机推理服务。"
    : "模型会收到项目备注、题面节选、表格统计和相关阶段材料。" + env;
}
function provider() {
  const config = { preset: val("provider"), protocol: val("protocol"), url: val("provider-url"),
    model: val("model"), key: val("key"), max_tokens: Number(val("max-tokens")),
    timeout: Number(val("timeout")), limit_field: val("limit-field"), api_version: val("api-version"), workspace: val("api-workspace") };
  const { key, ...safe } = config;
  try { localStorage.setItem("modeling-provider", JSON.stringify(safe)); } catch (_) {}
  return config;
}

function path(op = "") { return "/api/projects/" + state.project.id + (op ? "/" + op : ""); }
async function operate(op, data = {}) {
  state.project = await api(path(op), { ...data, rev: state.project.rev });
  render();
}
async function refreshProjects() {
  const items = await api("/api/projects");
  setOptions($("projects"), items.map((p) => [p.id, p.name + (p.mode === "contest" ? " · 参赛" : " · 训练")]), "选择已有项目");
  $("projects").value = state.project?.id || "";
}
function rememberProject() {
  try { localStorage.setItem("modeling-project", state.project.id); } catch (_) {}
}
function textFields(row, omit = []) {
  const dl = node("dl");
  for (const [key, value] of Object.entries(row)) {
    if (key === "id" || omit.includes(key) || !value || (Array.isArray(value) && !value.length)) continue;
    dl.append(node("dt", "", state.meta.fields[key] || key),
      node("dd", "", Array.isArray(value) ? value.join("\n") :
        key === "section" ? (state.meta.paper_sections[value]?.[0] || value) : String(value)));
  }
  return dl;
}
function reviewDialog(title, hint, save) {
  editDialog(title, hint, [
    { name: "owner", label: "确认人或核验人" },
    { name: "note", label: "确认依据或核验过程", multiline: true }
  ], save);
}
function editDialog(title, hint, specs, save) {
  if (state.busy) return;
  $("dialog-title").textContent = title;
  $("dialog-hint").textContent = hint;
  const fields = $("dialog-fields");
  fields.replaceChildren();
  for (const f of specs) {
    const control = node(f.choices ? "select" : f.multiline ? "textarea" : "input", f.code ? "code" : "");
    if (f.choices) setOptions(control, f.choices, f.placeholder || "选择实验任务");
    control.name = f.name;
    control.value = f.value || "";
    control.required = !f.optional;
    if (f.maxLength) control.maxLength = f.maxLength;
    fields.append(node("label", "", f.label, control));
  }
  state.dialogAction = save;
  $("dialog").showModal();
}

function stageCard(stage, meta) {
  const p = state.project;
  const item = p.artifacts[stage];
  const expanded = state.open.has(stage) || (!state.open.size && stage === "brief");
  const card = node("details", "stage");
  card.open = expanded;
  card.addEventListener("toggle", () => card.open ? state.open.add(stage) : state.open.delete(stage));
  const status = !item ? chip("未生成", "neutral") : item.stale ? chip("已过期", "warn") :
    item.approved ? chip("已人工核验") : chip("草稿", "warn");
  card.append(node("summary", "", meta.title, status));
  const inner = node("div", "stage-inner");
  const actions = node("div", "actions");
  actions.append(button(item ? "重新生成" : "生成草案", () => {
    state.open.add(stage);
    guard("正在创建生成任务…", () => startJob({ kind: "stage", stage }), "任务已启动，可在进度区查看。");
  }, ""));
  actions.append(button("编辑草案", () => editDialog("编辑 · " + meta.title, "可修正、增补或删除条目。保存会将关联下游标为过期。",
    [{ name: "content", label: "结构化内容", multiline: true, code: true,
      value: JSON.stringify(item?.data || { [meta.key]: [meta.schema] }, null, 2) }],
    ({ content }) => operate("edit", { stage, content: JSON.parse(content) }))));
  if (item && !item.stale) {
    actions.append(button(item.approved ? "更新核验说明" : "人工核验", () =>
      reviewDialog("核验 · " + meta.title, "写明核对过哪些内容，及作出的人工修改。", (info) => operate("approve", { stage, ...info }))));
  }
  inner.append(actions);
  if (item) {
    inner.append(node("p", "hint", item.stale ? item.stale_reason : item.id + " · " + item.origin +
      (item.approved ? " · " + item.reviewer + "：" + item.review_note : "")));
    if (stage === "brief" && item.data.overview) inner.append(node("p", "readable-text", item.data.overview));
    const rows = node("div", "stack");
    for (const row of item.data[meta.key]) {
      const titleField = { brief: "ask", routes: "name", model: "name", experiments: "goal", writing: "heading", draft: "heading", review: "issue" }[stage];
      const head = node("div", "card-head", node("h3", "", row.id + " · " + row[titleField]));
      if (stage === "routes" && !item.stale) {
        if (p.selection?.route_id === row.id) head.append(chip("主路线 V" + p.selection.version));
        head.append(button("选为主路线", () => reviewDialog("采用 " + row.name,
          "请给出数据依据、初步验证或切换条件。选择会创建新版本。",
          (info) => operate("choose", { id: row.id, ...info }))));
      }
      const rowNode = node("article", "rowcard", head, textFields(row, [titleField]));
      if ((stage === "writing" || stage === "draft") && !item.stale && row.evidence_ids.length) {
        const links = node("div", "chips");
        for (const id of row.evidence_ids) links.append(href(id, "/experiments#" + id));
        rowNode.append(links);
      }
      rows.append(rowNode);
    }
    inner.append(rows);
  }
  const history = p.history.filter((entry) => entry.stage === stage).slice(-8).reverse();
  if (history.length) {
    const previous = node("details", "subcard stack", node("summary", "", "查看以往版本"));
    for (const entry of history) {
      const version = node("details", "subcard", node("summary", "", entry.id + " · " + entry.origin));
      const rows = entry.data[meta.key].map((row) => node("article", "rowcard",
        node("h3", "", row.id), textFields(row)));
      version.append(node("div", "stack", ...rows));
      previous.append(version);
    }
    inner.append(previous);
  }
  card.append(inner);
  return card;
}

function tableView(t) {
  const d = node("details", "subcard",
    node("summary", "", t.sheet + " · " + t.rows_scanned + " 行 / " + t.total_columns + " 列"));
  const table = node("table", "", node("thead", "", node("tr", "", ...["列名", "缺失数", "可转数值", "不同非空值"].map((x) => node("th", "", x)))));
  const body = node("tbody");
  for (const row of t.columns) {
    body.append(node("tr", "", ...[row.name || "（空列名）", row.missing, row.numeric, row.unique].map((x) => node("td", "", String(x)))));
  }
  table.append(body);
  const warnings = [t.truncated ? "行数达到扫描上限。" : "",
    t.total_columns > t.columns.length ? "只展示前 " + t.columns.length + " 列。" : "",
    t.duplicate_headers.length ? "重复列名 " + t.duplicate_headers.join("、") : "",
    t.irregular_rows ? "列数不齐 " + t.irregular_rows + " 行。" : "",
    t.empty_headers ? "空列名 " + t.empty_headers + " 个。" : ""].filter(Boolean);
  if (warnings.length) d.append(node("p", "hint", warnings.join(" ")));
  d.append(node("div", "table-wrap", table));
  return d;
}
function renderSources() {
  $("sources").replaceChildren(...state.project.sources.map((s) => {
    const header = node("div", "card-head",
      node("div", "chips", href(s.name, s.url), chip(s.id, "neutral")),
      node("div","actions",button("预览",()=>previewSource(s)),button("补充文字",()=>sourceText(s)),
      ...([".pdf",".png",".jpg",".jpeg",".webp"].includes(s.ext)?[button("OCR 识别",()=>guard("正在启动 OCR…",()=>startJob({kind:"ocr",source_id:s.id}),"识别任务已启动。"))]:[]),
      button("移除", () => guard("正在移除附件…", () => operate("detach", { id: s.id })), "quiet")));
    return node("div", "subcard", header,
      s.pages.length ? node("p", "hint", "可定位页码：" + s.pages.filter((p) => p.has_text).map((p) => p.page).join("、")) : null,
      ...s.warnings.map((w) => node("p", "hint", w)), ...s.tables.map(t=>node("div","",tableView(t),
        node("div","actions",button("预览 "+t.sheet,()=>previewSource(s,t.sheet)),button("编辑字段与单位",()=>editContract(s,t))))));
  }));
  setOptions($("baseline-source"), state.project.sources.filter((s) => s.tables.length).map((s) => [s.id, s.name]), "选择数据表");
  renderSheets();
}
function renderSheets() {
  const source = state.project?.sources.find((s) => s.id === val("baseline-source"));
  setOptions($("baseline-sheet"), (source?.tables || []).map((t) => [t.sheet, t.sheet]), "选择工作表");
  renderColumns();
}
function renderColumns() {
  const source = state.project?.sources.find((s) => s.id === val("baseline-source"));
  const table = source?.tables.find((t) => t.sheet === val("baseline-sheet"));
  const columns = (table?.columns || []).filter((c) => c.name && c.numeric > 0 && !table.duplicate_headers.includes(c.name))
    .map((c) => [c.name, c.name]);
  for (const id of ["feature", "target"]) setOptions($(id), columns, "选择数值列");
}

function taskChoices() {
  return homeStage("experiments").filter(row => row.question)
    .map(row => [row.id, row.question + " · " + row.id + " · " + row.goal]);
}

function mountResults() {
  const inHome = state.route === "workbench";
  const parent = inHome ? $("home-results") : $("advanced-result-form");
  const listParent = inHome ? $("home-results") : $("advanced-results");
  if ($("evidence-form").parentElement !== parent) parent.append($("evidence-form"));
  if ($("results").parentElement !== listParent) listParent.append($("results"));
}

function evidenceReview(ev) {
  const choices = taskChoices();
  const specs = [
    {name: "owner", label: "核验人"},
    {name: "note", label: "核验说明", multiline: true},
  ];
  if (!ev.verified && choices.length) {
    specs.unshift({name: "task_id", label: "对应题问和实验任务", choices,
      value: ev.task_id || (choices.length === 1 ? choices[0][0] : "")});
  }
  editDialog(ev.verified ? "撤回证据核验" : "核验 " + ev.id,
    "核对结果出处、计算口径和对应题问。", specs,
    info => operate("verify", {...info, id: ev.id, verified: !ev.verified}));
}

function renderEvidence() {
  const p = state.project;
  const choices = taskChoices();
  setOptions($("result-task"), choices, "选择实验任务");
  if (choices.length === 1) $("result-task").value = choices[0][0];
  const task = p.artifacts.experiments;
  $("results").replaceChildren(...p.evidence.map((ev) => {
    const current = p.selection?.version === ev.plan_version && task && !task.stale && task.id === ev.task_artifact_id;
    const head = node("div", "card-head", node("h3", "", ev.id),
      chip(ev.usable && ev.question ? "当前已核验" : current && ev.verified ? "待关联题问" : current ? "待核验" : "历史版本",
        ev.usable && ev.question ? "" : "warn"));
    const files = node("div", "chips", ...ev.files.map((f) => href(f.name, f.url)));
    const card = node("article", "result", head, node("p", "", ev.summary),
      node("p", "hint", "方案 V" + ev.plan_version + " · " + (ev.question || "未关联题问") +
        (ev.task_id ? " / " + ev.task_id : "") + " · 文件内定位 " + ev.location),
      files, ev.review_note ? node("p", "hint", ev.reviewer + "：" + ev.review_note) : null);
    card.id = ev.id;
    const gallery=node("div","evidence-gallery");
    for(const f of ev.files.filter(f=>[".png",".jpg",".jpeg"].includes(f.ext))){const im=node("img");im.src=f.url+"?inline=1";im.alt=f.name;im.loading="lazy";gallery.append(im);}
    if(gallery.children.length)card.append(gallery);
    if (current) {
      card.append(node("p", "", button(ev.verified ? "撤回核验" : "标记已核验", () => evidenceReview(ev))));
      if (ev.verified && !ev.question && choices.length) {
        card.append(button("关联题问", () => editDialog("关联题问与核验", "重新确认对应题问和任务。", [
          {name: "task_id", label: "对应任务", choices},
          {name: "owner", label: "核验人", value: ev.reviewer},
          {name: "note", label: "核验说明", value: ev.review_note, multiline: true},
        ], info => operate("verify", {...info, id: ev.id, verified: true}))));
      }
    }
    return card;
  }));
}
function render() {
  const p = state.project;
  if (!p) return;
  $("workspace").hidden = false;
  $("project-bar").hidden = false;
  $("download").hidden = false;
  $("download").href = path("export");
  $("paper-download").hidden = !p.has_paper;
  $("paper-download").href = path("paper");
  $("current-project").textContent = p.name;
  const work = Object.values(p.question_work || {});
  const decided = work.filter(item => item.decision).length;
  const planLabel = work.length && (decided || !p.selection)
    ? `${decided} / ${work.length} 问已定案`
    : p.selection ? "训练 V" + p.selection.version + " · " + p.selection.name : "待分析题目";
  $("project-tags").replaceChildren(chip(p.mode === "training" ? "训练模式" : "参赛模式"),
    chip(planLabel, "neutral"));
  if (p.selection && !decided) $("project-tags").title = p.selection.owner + "：" + p.selection.rationale;
  else $("project-tags").removeAttribute("title");
  if (state.notesProject !== p.id || $("notes").value === state.notesBase || p.notes !== state.notesBase) {
    $("notes").value = p.notes;
  }
  state.notesProject = p.id;
  state.notesBase = p.notes;
  $("auto").hidden = p.mode !== "training";
  $("auto-baseline-label").hidden = p.mode !== "training";
  $("mode-hint").textContent = p.mode === "training"
    ? "自动研究会沿用有效步骤、评估候选路线并推进模型、实验和论文。计算结果保留待核验状态；任务中断后可继续。规则模式仅提供模板。"
    : "人工核验问题卡后生成路线，确认主方案并核验实验任务后开展实验和写作。";
  renderHome();
  renderQuestionWorkspace();
  renderSources();
  for (const [target,stages] of Object.entries({stages:["brief","routes","model"],"experiment-stages":["experiments"],"paper-stages":["writing","draft"],"review-stages":["review"]})) {
    $(target).replaceChildren(...stages.map(stage => stageCard(stage,state.meta.stages[stage])));
  }
  renderExtras();
  renderPaperComposer();
  renderEvidence();
  renderDiscussion();
  renderPrograms();
  $("logs").replaceChildren(...[...p.logs].reverse().map((log) => node("article", "subcard",
    node("div", "card-head", node("strong", "", log.tool + " / " + log.model), chip(log.status, "neutral")),
    node("p", "hint", log.at + " · " + (state.meta.stages[log.stage]?.title || log.stage)),
    node("p", "hint", log.prompt_excerpt + (log.review_note ? " · " + log.review_note : "")))));
}
function uploadBody(file) {
  if (!file || file.size > 12 * 1024 * 1024) throw new Error("请选择不超过 12 MB 的文件。");
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve({ name: file.name, data: reader.result.split(",", 2)[1] });
    reader.onerror = () => reject(new Error("文件无法读取。"));
    reader.readAsDataURL(file);
  });
}

$("create").addEventListener("submit", (e) => {
  e.preventDefault();
  guard("正在创建项目…", async () => {
    state.project = await api("/api/projects", { name: val("project-name"), mode: val("project-mode") });
    $("project-name").value = "";
    state.jobs = []; renderJobs();
    state.open.clear(); rememberProject(); await refreshProjects(); render();
    routeTo("workbench");
  });
});
$("projects").addEventListener("change", () => {
  if (!val("projects")) return;
  if (state.busy) { $("projects").value = state.project?.id || ""; return; }
  guard("正在打开项目…", async () => {
    state.project = await api("/api/projects/" + val("projects"));
    state.jobs = []; renderJobs();
    state.open.clear(); rememberProject(); render();
    if (state.route === "projects") routeTo("workbench");
  }, "项目已打开。");
});
$("demo").addEventListener("click", () => guard("正在准备合成示例…", async () => {
  state.project = await api("/api/projects", { name: "能耗预测 · 合成示例", mode: "training" });
  state.open.clear(); rememberProject(); await refreshProjects();
  await operate("notes", { notes: "合成练习题。记录了 40 个连续时段的设备负载和能耗。\n问题1：利用可用负载数据预测下一批时段能耗，给出误差指标和预测结果。\n问题2：比较朴素基线与所选模型，分析误差及适用边界。\n约束：按时间顺序切分，避免后段信息进入训练。此数据仅用于演示。" });
  const csv = ["period,load,energy", ...Array.from({ length: 40 }, (_, i) => {
    const load = 20 + i % 11 + Math.floor(i / 8);
    return [i + 1, load, 5 + 1.9 * load + ((i * 7) % 5 - 2) * 1.2].join(",");
  })].join("\n");
  await operate("upload", { name: "synthetic-energy.csv", data: btoa(csv) });
}, "已创建合成示例。可以自动推进草案。"));

$("save-notes").addEventListener("click", () => guard("正在保存备注…", () => operate("notes", { notes: val("notes") })));
$("provider").addEventListener("change", () => changeProvider());
$("connect").addEventListener("click", () => {
  let msg = "";
  guard("正在连接所选服务…", async () => {
    msg = (await api("/api/connect", provider())).message;
    $("connection-note").textContent += " " + msg;
  }, "连接检查完成。");
});
$("auto").addEventListener("click", () => guard("正在启动自动研究…", async () => {
  const compute = val("auto-compute");
  const baseline = compute === "baseline" ? baselineConfig() : null;
  if (baseline && Object.values(baseline).some((v) => !v)) throw new Error("请先配置数据表、特征、目标和划分方式。");
  await startJob({ kind: "auto", compute, baseline, repair: $("auto-repair").checked, timeout: Number(val("run-timeout")) });
}, "后台任务已启动。可以查看进度，刷新页面也不会中断后台任务。"));
$("baseline-source").addEventListener("change", renderSheets);
$("baseline-sheet").addEventListener("change", renderColumns);
function baselineConfig() {
  return { id: val("baseline-source"), sheet: val("baseline-sheet"), feature: val("feature"), target: val("target"), split: val("split") };
}
$("baseline").addEventListener("submit", (e) => {
  e.preventDefault();
  guard("正在计算留出集误差…", () => operate("baseline", baselineConfig()),
  "回归实验完成。结果已登记，等待人工核验。");
});
$("evidence-form").addEventListener("submit", (e) => {
  e.preventDefault();
  guard("正在登记证据…", async () => {
    await operate("evidence", { ...await uploadBody($("result-file").files[0]),
      summary: val("result-summary"), location: val("result-location"), task_id: val("result-task") });
    e.target.reset();
  });
});
$("log-form").addEventListener("submit", (e) => {
  e.preventDefault();
  guard("正在保存使用记录…", async () => {
    await operate("log", Object.fromEntries(new FormData(e.target))); e.target.reset();
  });
});
$("dialog-close").addEventListener("click", () => $("dialog").close());
$("dialog-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const data = Object.fromEntries(new FormData(e.target));
  if (await guard("正在保存…", () => state.dialogAction(data))) $("dialog").close();
  else $("dialog-hint").textContent = $("notice").textContent;
});

(async () => {
  try {
    state.meta = await api("/api/meta");
    setOptions($("provider"), state.meta.presets.map((p) => [p.id, p.label]));
    setOptions($("protocol"), state.meta.protocols.map((p) => [p, p]));
    let saved = {}, active = "";
    try { saved = JSON.parse(localStorage.getItem("modeling-provider") || "{}"); active = localStorage.getItem("modeling-project"); } catch (_) {}
    $("provider").value = state.meta.presets.some((p) => p.id === saved.preset) ? saved.preset : "rules";
    changeProvider(saved);
    renderProfiles();
    await refreshProjects();
    if (active && [...$("projects").options].some((o) => o.value === active)) {
      state.project = await api("/api/projects/" + active);
      $("projects").value = active; render();
    }
    routeTo(location.pathname.slice(1) || "workbench",false);
    await loadKnowledge();
    await discoverConnections(true);
    await loadTools();
    if (state.project) await pollJobs();
    setInterval(pollJobs, 1800);
  } catch (error) { notice(error.message || "启动失败。", true); }
})();

async function startJob(options, requireSavedNotes = true) {
  if (!state.project) throw new Error("请先创建或打开项目。");
  if (requireSavedNotes && val("notes") !== state.notesBase.trim()) throw new Error("项目备注尚未保存。请先保存再启动任务。");
  const job = await api(path("jobs"), { ...options, rev: state.project.rev, provider: provider(), role_providers: state.roleModels });
  state.jobs = [job, ...state.jobs.filter((j) => j.pid === job.pid)];
  renderJobs();
  renderHome();
  renderQuestionWorkspace();
  renderPaperComposer();
}
function renderJobs() {
  const labels = { queued: "等待启动", running: "运行中", completed: "已完成", failed: "需要处理", cancelled: "已取消", interrupted: "已中断" };
  $("jobs").replaceChildren(...state.jobs.slice(0, 5).map((job) => {
    const running = ["queued", "running", "cancelling"].includes(job.status);
    const card = node("article", "job-card " + (running ? "running" : ""));
    const top = node("div", "card-head", node("strong", "", job.message), chip(labels[job.status] || job.status, running ? "" : "neutral"));
    card.append(top, node("p", "hint", (job.provider || "") + (job.model ? " / " + job.model : "") + " · " + job.updated));
    if (running) top.append(button("取消任务", () => guard("正在请求取消…", async () => {
      await api(path("cancel-job"), { id: job.id });
    }, "已请求取消。当前模型调用结束后停止。"), "quiet"));
    else if (["failed", "interrupted", "cancelled"].includes(job.status)) top.append(button("继续 / 重试", () => guard("正在继续任务…", () => startJob({ kind: job.kind, ...job.options }), "任务已重新启动。")));
    if (job.events.length) card.append(node("details", "", node("summary", "", "查看执行进度"), ...job.events.map((e) => node("p", "hint", e.at + " · " + e.message))));
    return card;
  }));
}
async function pollJobs() {
  if (!state.project || state.polling || state.busy || $("dialog").open) return;
  state.polling = true;
  const pid = state.project.id;
  try {
    const jobs = await api("/api/projects/" + pid + "/jobs");
    if (state.project?.id !== pid) return;
    const jobChanged = jobs[0]?.status !== state.jobs[0]?.status || jobs[0]?.id !== state.jobs[0]?.id;
    state.jobs = jobs;
    renderJobs();
    if (jobChanged) {
      renderHome();
      renderQuestionWorkspace();
      renderPaperComposer();
    }
    const project = await api("/api/projects/" + pid);
    if (state.project?.id !== pid || state.busy) return;
    if (project.rev !== state.project.rev) { state.project = project; render(); }
  } catch (_) { /* Keep local edits; subsequent polling or explicit actions show connectivity failures. */ }
  finally { state.polling = false; }
}
function renderDiscussion() {
  const messages = state.project.conversations || [];
  $("conversation").replaceChildren(...messages.slice(-30).map((m) => node("article", "message " + m.role,
    node("p", "eyebrow", m.role === "user" ? "团队" : "项目助手"), node("div", "message-text", m.text))));
  if (!messages.length) $("conversation").append(node("p", "empty", "从一个具体问题开始。助手会读取当前项目材料及有效方案。"));
}
function renderPrograms() {
  const p = state.project;
  const programs = p.programs || [];
  $("programs").replaceChildren(...programs.slice(-6).reverse().map((c) => {
    const current = p.selection?.version === c.plan_version && p.artifacts.experiments && !p.artifacts.experiments.stale && p.artifacts.experiments.id === c.task_artifact_id;
    const top = node("div", "card-head", node("h3", "", c.title), chip(current ? "当前任务程序" : "历史版本", current ? "" : "warn"));
    const actions = node("div", "actions", href("下载 Python 源程序", path("programs/" + c.id)));
    actions.append(button("编辑为新版本", () => editDialog("修改实验程序", "代码只做语法检查，运行将在隔离环境中进行。", [
      { name: "title", label: "名称", value: c.title }, { name: "code", label: "完整 Python 程序", value: c.code, multiline: true, code: true }
    ], (data) => operate("save-program", data))));
    if (current) actions.append(button("隔离运行", () => guard("正在启动实验…", () => startJob({ kind: "run", program_id: c.id, timeout: Number(val("run-timeout")) }), "实验任务已启动。"), ""));
    return node("article", "subcard", top, node("p", "hint", c.rationale), actions,
      node("details", "code-preview", node("summary", "", "审阅源代码与边界"), node("p", "hint", (c.limitations || []).join("；")), node("pre", "", c.code)));
  }));
  if (!programs.length) $("programs").append(node("p", "empty", "确认主方案并生成实验任务后，可生成程序；也可直接登记团队实验结果。"));
  $("runs").replaceChildren(...(p.runs || []).slice(-6).reverse().map((r) => node("details", "subcard",
    node("summary", "", r.id + " · " + (r.status === "completed" ? "执行完成 · 待核验" : "执行未完成") + " · " + r.seconds + " 秒"),
    node("p", "hint", r.error || r.result?.summary || ""), node("pre", "run-log", r.console || "无控制台输出"))));
}
function profiles() {
  try { return JSON.parse(localStorage.getItem("modeling-profiles") || "[]"); } catch (_) { return []; }
}
function renderProfiles() { setOptions($("profiles"), profiles().map((p) => [p.id, p.name]), "选择已存配置"); }
$("save-profile").addEventListener("click", () => editDialog("保存模型连接配置", "API Key 不会保存。", [
  { name: "name", label: "配置名称", value: currentPreset().label + " / " + val("model") }
], async ({ name }) => {
  const { key, ...safe } = provider();
  const entries = profiles();
  const entry = { id: String(Date.now()), name, config: safe };
  entries.push(entry); localStorage.setItem("modeling-profiles", JSON.stringify(entries)); renderProfiles(); $("profiles").value = entry.id;
}));
$("delete-profile").addEventListener("click", () => {
  localStorage.setItem("modeling-profiles", JSON.stringify(profiles().filter((p) => p.id !== val("profiles")))); renderProfiles();
});
$("profiles").addEventListener("change", () => {
  const entry = profiles().find((p) => p.id === val("profiles"));
  if (entry) { $("provider").value = entry.config.preset; changeProvider(entry.config); }
});
$("models").addEventListener("click", () => guard("正在读取模型列表…", async () => {
  const result = await api("/api/models", provider());
  $("model-list").replaceChildren(...result.models.map((id) => new Option(id, id)));
  $("connection-note").textContent = "读取到 " + result.models.length + " 个模型（部分服务仅返回首页）。点击模型 ID 输入框查看；仍可手动填写。";
}, "模型列表已读取。"));
$("chat-form").addEventListener("submit", (e) => {
  e.preventDefault();
  guard("正在发送项目问题…", async () => {
    await startJob({ kind: "chat", message: val("chat-message"), role: val("chat-role") });
    $("chat-message").value = "";
  }, "助手正在结合项目内容回答。" );
});
$("generate-code").addEventListener("click", () => guard("正在创建代码生成任务…", () => startJob({ kind: "code" }), "任务已启动，完成后可在此审阅程序。"));
$("runner-status").addEventListener("click", () => guard("正在检查执行环境…", async () => {
  $("runner-message").textContent = (await api("/api/runner")).message;
}, "执行环境检查完成。"));

// Route-based workspaces share the same project, rather than anchor-scroll panels.
const routeInfo={
 workbench:["数学建模助手","上传题目和数据，梳理整题要求与各问之间的依赖。",""],
 questions:["逐问选型与交接","选择一问，比较路线并记录团队定案，再按需生成三角色交接。",""],
 projects:["项目中心","创建项目，或直接上传题目开始。","WORKSPACE"],
 materials:["题目与数据","阅读原始材料，先确认字段含义与真实配对关系。","MATERIALS"],
 models:["模型与工具","连接已有的 AI 服务，为不同任务配置合适的模型。","CONNECTIONS"],
 modeling:["建模工作室","比较机制不同的解题路线，记录选择依据，再形式化模型。","MODELING"],
 experiments:["实验与编程","把模型变成可执行的任务，把运行结果变成可追溯的证据。","EXPERIMENTS"],
 paper:["论文工作室","围绕题目目标，把方法选择、实际结果与检验组织成清晰论证。","WRITING"],
 knowledge:["知识与文献","检索项目资料，比较方法适用条件，记录真实的参考来源。","KNOWLEDGE"],
 review:["质量检查","定位漏答、过期版本、证据缺口与尚未完成的正文。","REVIEW"],
 settings:["AI 使用记录","回顾模型调用与人工核验，补录团队在外部工具中的使用。","AUDIT"]};
function routeTo(route,push=true){
 if(!routeInfo[route])route="workbench";
 state.route=route;
 mountResults();
 if (!["workbench", "models", "questions"].includes(route)) $("advanced-nav").open = true;
 $("page-kicker").hidden = ["workbench", "questions"].includes(route);
 $("jobs").classList.toggle("quick-jobs", ["workbench", "questions"].includes(route));
 if (route === "workbench") renderHome();
 if (route === "questions") renderQuestionWorkspace();
 if(push && location.pathname!=="/"+route)history.pushState({},"","/"+route);
 document.querySelectorAll("[data-page]").forEach(v=>v.hidden=v.dataset.page!==route);
 document.querySelectorAll("[data-route]").forEach(a=>{a.classList.toggle("active",a.dataset.route===route);if(a.dataset.route===route)a.setAttribute("aria-current","page");else a.removeAttribute("aria-current");});
 $("page-title").textContent=routeInfo[route][0];$("page-subtitle").textContent=routeInfo[route][1];$("page-kicker").textContent=routeInfo[route][2]+" / MODELING AGENT";
 document.title=routeInfo[route][0]+" · 建模工作台";
 if(route==="review")loadChecks();
 if(location.hash)requestAnimationFrame(()=>document.getElementById(location.hash.slice(1))?.scrollIntoView());
 else window.scrollTo(0,0);
}
document.addEventListener("click",e=>{const a=e.target.closest("a");if(!a||e.ctrlKey||e.metaKey||e.shiftKey||e.altKey||e.button)return;
 const url=new URL(a.href,location.href);if(url.origin===location.origin && routeInfo[url.pathname.slice(1)]){e.preventDefault();history.pushState({},"",url.pathname+url.hash);routeTo(url.pathname.slice(1),false);}});
window.addEventListener("popstate",()=>routeTo(location.pathname.slice(1),false));
function requireProject(){if(!state.project)throw new Error("请先创建项目或上传题目。");}
async function ensureProject(name){
 if(state.project)return;
 state.project=await api("/api/projects",{name:name.replace(/\.[^.]+$/,"").slice(0,110)||"新建研究项目",mode:"training"});
 rememberProject();await refreshProjects();render();
}
function binaryUpload(endpoint,file,headers={}){
 if(!file || !file.size || file.size>40*1024*1024)throw new Error("请选择不超过 40 MB 的非空文件。");
 $("upload-progress").hidden=false;$("upload-progress").value=0;
 return new Promise((resolve,reject)=>{
  const xhr=new XMLHttpRequest();xhr.open("POST",endpoint);xhr.setRequestHeader("X-Modeling-Client","local-app");
  xhr.setRequestHeader("Content-Type","application/octet-stream");Object.entries(headers).forEach(([k,v])=>xhr.setRequestHeader(k,v));
  xhr.upload.onprogress=e=>{if(e.lengthComputable){$("upload-progress").value=100*e.loaded/e.total;$("upload-status").textContent=file.name+" · 上传 "+Math.round(100*e.loaded/e.total)+"%";}};
  xhr.onload=()=>{try{const r=JSON.parse(xhr.responseText);if(xhr.status>=400)throw new Error(r.error||"上传失败");resolve(r);}catch(e){reject(e);}finally{$("upload-progress").hidden=true;}};
  xhr.onerror=()=>{ $("upload-progress").hidden=true;reject(new Error("上传中断，请检查本地服务。"));};xhr.send(file);
 });
}
async function uploadFiles(files,kind){
 if(!files.length)return;
 await guard("正在上传和解析文件…",async()=>{
  const fromHome = state.route === "workbench";
  const notes = fromHome ? val("home-notes") : "";
  await ensureProject(files[0].name);
  if (fromHome && notes !== state.project.notes.trim()) await operate("notes", { notes });
  if (!fromHome) routeTo("materials");
  let added=0,duplicates=0;
  for(const file of files){
   const result=await binaryUpload(path("upload-file"),file,{"X-File-Name":encodeURIComponent(file.name),"X-File-Kind":kind,"X-Project-Rev":String(state.project.rev)});
   state.project=result.project;added+=result.added;duplicates+=result.duplicates.length;render();
  }
  $("upload-status").textContent=`已导入 ${added} 个文件，跳过 ${duplicates} 个内容相同的附件。`;
 },"文件处理完成。可在下方预览与核对字段。");
}
for(const [id,kind]of [["home-problem","problem"],["home-data","data"],["quick-upload","problem"],["problem-upload","problem"],["upload","data"],["reference-upload","reference"]]){
 $(id).addEventListener("change",e=>{const files=[...e.target.files];e.target.value="";uploadFiles(files,kind);});
}
document.querySelectorAll("[data-drop-kind]").forEach(el=>{
 el.addEventListener("dragover",e=>{e.preventDefault();el.classList.add("dragover");});
 el.addEventListener("dragleave",()=>el.classList.remove("dragover"));
 el.addEventListener("drop",e=>{e.preventDefault();el.classList.remove("dragover");uploadFiles([...e.dataTransfer.files],el.dataset.dropKind);});
});
$("restore-project").addEventListener("change",e=>{const f=e.target.files[0];e.target.value="";if(!f)return;
 guard("正在恢复并校验项目…",async()=>{state.project=await binaryUpload("/api/restore",f);rememberProject();await refreshProjects();render();routeTo("projects");},"已恢复为新项目。");});
function previewSource(s,sheet){guard("正在读取预览…",async()=>{
 const result=await api(path("preview/"+s.id)+(sheet?"?sheet="+encodeURIComponent(sheet):""));
 $("preview-title").textContent=result.name;const content=$("preview-content");content.replaceChildren();
 if([".png",".jpg",".jpeg",".webp"].includes(s.ext)){const im=node("img","preview-image");im.src=s.url+"?inline=1";im.alt=s.name;content.append(im);}
 if(result.headers){
  const table=node("table","",node("thead","",node("tr","",...result.headers.map(h=>node("th","",h)))));
  table.append(node("tbody","",...result.rows.map(r=>node("tr","",...r.map(v=>node("td","",v))))));
  content.append(node("p","hint","前 15 行预览 · "+result.sheet),node("div","table-wrap",table));
 }
 for(const page of result.pages)content.append(node("h3","","第 "+page.page+" 页"),node("div","readable-text",page.text||"未提取到文字。"));
 for(const warning of result.warnings)content.append(node("p","hint",warning));
 $("preview-dialog").showModal();
},"预览已打开。");}
$("preview-close").addEventListener("click",()=>$("preview-dialog").close());
function sourceText(s){editDialog("补充 / 校订题面文字","原文件会保留。新文字替换当前提取内容，并将下游标记过期。",[
 {name:"text",label:"完整校订文字（含题问、公式说明与单位）",multiline:true}],v=>operate("source-text",{id:s.id,...v}));}
function editContract(s,t){
 editDialog("字段约定 · "+t.sheet,"主键只用于配对；目标、分组和时间字段要与特征区分。写清单位与特殊值含义。",[],async()=>{
  const fields=[...$("dialog-fields").querySelectorAll("[data-field]")].map(row=>({name:row.dataset.field,role:row.querySelector("select").value,unit:row.querySelector("input").value,note:row.querySelector("textarea").value}));
  await operate("contract",{source_id:s.id,sheet:t.sheet,fields});
 });
 const old=(state.project.contracts||[]).find(c=>c.source_id===s.id&&c.sheet===t.sheet);
 for(const col of t.columns){
  const entry=old?.fields.find(f=>f.name===col.name)||{};const row=node("div","field-row");row.dataset.field=col.name;
  const select=node("select");setOptions(select,[["feature","输入特征"],["target","预测 / 解释目标"],["key","配对主键"],["group","分组字段"],["time","时间字段"],["ignore","不参与模型"]]);select.value=entry.role||"feature";
  const unit=node("input");unit.value=entry.unit||"";unit.placeholder="单位 / 无量纲";unit.maxLength=80;
  const note=node("textarea");note.rows=2;note.value=entry.note||"";note.placeholder="来源、变换或零值 / 缺失含义";note.maxLength=800;
  row.append(node("strong","",col.name),node("label","","字段用途",select),node("label","","单位",unit),node("label","","说明",note));$("dialog-fields").append(row);
 }
}
function joinOptions(side,keep=true){
 const prefix="join-"+side+"-";const source=state.project?.sources.find(s=>s.id===val(prefix+"source"));
 setOptions($(prefix+"sheet"),(source?.tables||[]).map(t=>[t.sheet,t.sheet]),"选择工作表");joinKeys(side);
}
function joinKeys(side){
 const prefix="join-"+side+"-";const source=state.project?.sources.find(s=>s.id===val(prefix+"source"));
 const t=source?.tables.find(t=>t.sheet===val(prefix+"sheet"));setOptions($(prefix+"key"),(t?.columns||[]).filter(c=>c.name).map(c=>[c.name,c.name]),"选择配对键");
}
for(const side of["left","right"]){$("join-"+side+"-source").addEventListener("change",()=>joinOptions(side));$("join-"+side+"-sheet").addEventListener("change",()=>joinKeys(side));}
$("join-form").addEventListener("submit",e=>{e.preventDefault();guard("正在检查配对…",async()=>{
 requireProject();const cfg={};for(const side of["left","right"])for(const k of["source","sheet","key"])cfg[side+"_"+k]=val("join-"+side+"-"+k);
 const r=await api(path("join-audit"),cfg);$("join-result").replaceChildren(node("p","",`共同键 ${r.matched_keys} 个；连接后 ${r.inner_join_rows} 行；左侧独有 ${r.left_only} 个，右侧独有 ${r.right_only} 个。`),
 node("p","hint",`左表重复键 ${r.left.duplicate_keys} 个 / 空键 ${r.left.missing} 行；右表重复键 ${r.right.duplicate_keys} 个 / 空键 ${r.right.missing} 行。`),node("p","hint",r.note),node("pre","",JSON.stringify(r,null,2)));
},"配对检查完成。");});
async function discoverConnections(auto=false){
 const r=await api("/api/discover");state.connections = r.candidates;$("discover-results").replaceChildren(...r.candidates.map(c=>{
  const row=node("div","subcard",node("div","card-head",node("strong","",c.label),chip({available:"发现模型",configured:"发现配置",no_models:"未加载模型",offline:"未启动"}[c.status],c.status==="available"?"":"neutral")),node("p","hint",c.message));
  if(["available","configured"].includes(c.status))row.append(button("使用此连接",()=>{applyCandidate(c);notice("已填入连接信息。选择模型后点击检查连接，以实际回复为准。");}));return row;
 }));
 const available=r.candidates.find(c=>c.status==="available"&&c.model);
 if(auto && available && val("provider")==="rules"){applyCandidate(available);notice("已自动选择发现的本地模型："+available.model+"。尚未发送研究请求。");}
 if(state.route === "workbench") renderHome();
}
function applyCandidate(c){$("provider").value=c.preset;changeProvider(c);$("model-list").replaceChildren(...c.models.map(m=>new Option(m,m)));provider();}
$("discover").addEventListener("click",()=>guard("正在检测模型服务…",()=>discoverConnections(),"检测完成；发现配置不等于连接已验证。"));
$("assign-model").addEventListener("click",()=>{
 try{const cfg=provider();if(cfg.preset==="rules")throw new Error("请先选择云端或本地模型。");if(!cfg.model)throw new Error("请填写模型 ID。");state.roleModels[val("assign-role")]=cfg;renderRoles();notice("已分配模型，当前页面关闭后密钥不保留。");}catch(e){notice(e.message,true);}
});
function renderRoles(){
 const labels={modeler:"建模顾问",programmer:"编程顾问",writer:"论文顾问",reviewer:"独立复核"};
 $("role-models").replaceChildren(...Object.entries(labels).map(([role,label])=>{const c=state.roleModels[role];return node("div","card-head subcard",node("span","",label+" · "+(c?c.preset+" / "+c.model:"沿用当前连接")),c?button("清除分配",()=>{delete state.roleModels[role];renderRoles();},"quiet"):null);}));
}
async function loadTools(){const r=await api("/api/tools");$("tool-status").replaceChildren(...[
 ["附件解析与数据画像","可用 · 在本机读取与统计"],["项目知识检索","可用 · 来源定位与方法卡"],["OCR 文字识别",r.ocr?(r.pdf_ocr?"可用 · 图片与 PDF（检查已装语言包）":"图片可用；PDF 需安装可选依赖") :"未检测到 Tesseract；可手动补充文字"],["隔离实验执行",r.runner.message],["回归基线","可用 · 训练均值与单变量回归，可复现"]
 ].map(([title,status])=>node("div","subcard",node("strong","",title),node("p","hint",status))));}
$("tools-refresh").addEventListener("click",()=>guard("正在检查工具…",loadTools,"工具状态已更新。"));
async function loadKnowledge(){const cards=await api("/api/knowledge");state.methodCards=cards;
 $("method-cards").replaceChildren(...cards.map(c=>node("details","subcard",node("summary","",c.title),node("p","",c.approach),node("p","hint","验证："+c.validation),node("p","hint","创新检查："+c.innovation))));
 $("figure-advice").replaceChildren(...cards.filter(c=>c.id!=="writing").map(c=>node("article","subcard",node("h3","",c.title),node("p","hint",c.figures))));renderRoles();
}
$("knowledge-search").addEventListener("submit",e=>{e.preventDefault();guard("正在检索资料…",async()=>{
 requireProject();const hits=await api(path("search")+"?q="+encodeURIComponent(val("search-query")));
 $("search-results").replaceChildren(...(hits.length?hits.map(h=>node("article","subcard",node("h3","",h.title),chip(h.ref,"neutral"),node("p","readable-text",h.text))):[node("p","empty","没有找到相关片段。请尝试其他关键词或上传参考资料。") ]));
},"检索完成。");});
$("reference-form").addEventListener("submit",e=>{e.preventDefault();guard("正在登记文献…",async()=>{requireProject();await operate("reference",{title:val("ref-title"),url:val("ref-url"),note:val("ref-note"),verified:$("ref-verified").checked});e.target.reset();});});
function deliveryReadinessTable(rows) {
  const linked = rows.filter(row => row.status === "linked").length;
  const headers = ["赛题交付项", "当前结果", "正文引用", "处理"];
  const entries = rows.map(row => {
    const files = row.results.map(file => node("div", "",
      node("strong", "", file.id), " · " + file.file + " · " + file.label));
    const action = row.next_page === "questions" ? href(row.label, questionUrl(row.question)) :
      button(row.next_page === "paper" ? "前往结果小节" : "查看正文",
        () => openQuestionPaper(row.question, "results"), "quiet");
    return node("tr", "",
      node("th", "", row.id, node("div", "", row.text)),
      node("td", "", ...(files.length ? files : ["待登记结果规格"])),
      node("td", "", chip(row.draft_label, row.status === "linked" ? "" : "warn")),
      node("td", "", action));
  });
  return node("section", "subcard",
    node("div", "section-head", node("h3", "", "逐问交付检查"), chip("正文已引用 " + linked + " / " + rows.length)),
    node("div", "table-wrap", node("table", "",
      node("thead", "", node("tr", "", ...headers.map(title => node("th", "", title)))),
      node("tbody", "", ...entries))));
}

async function loadChecks() {
  if (!state.project) {
    $("check-results").replaceChildren(node("p", "empty", "上传题目或创建项目后可运行检查。"));
    return;
  }
  const pid = state.project.id;
  try {
    const report = await api(path("checks"));
    if (state.project?.id !== pid) return;
    $("check-stats").replaceChildren(stat("待补齐项", report.counts.block), stat("需复核项", report.counts.warn));
    const cards = report.items.map(item => node("article", "subcard",
      node("div", "card-head", node("strong", "", item.title), chip(item.level === "block" ? "待补齐" : "需复核", "warn")),
      node("p", "hint", item.detail), href("前往处理 →", "/" + item.page)));
    if (report.delivery_readiness?.length) cards.unshift(deliveryReadinessTable(report.delivery_readiness));
    $("check-results").replaceChildren(...cards);
  } catch (error) {
    notice(error.message, true);
  }
}
$("run-checks").addEventListener("click",()=>guard("正在检查项目…",loadChecks,"完整性检查完成。"));
function stat(label,value){return node("div","stat",node("strong","",String(value)),node("span","",label));}
function renderExtras(){
 const p=state.project;$("handoff-download").href=path("handoff");
 $("word-download").href=path("paper.docx");$("word-download").hidden=!p.has_paper;
 $("overview").replaceChildren(stat("原始附件",p.sources.length),stat("有效阶段",Object.values(p.artifacts).filter(a=>!a.stale).length+" / 7"),stat("已核验证据",p.evidence.filter(e=>e.usable).length),stat("方案版本",p.selection?"V"+p.selection.version:"—"));
 $("next-steps").replaceChildren(...[["materials","整理题目与数据"],["models","检查模型连接"],["modeling","比较解题路线"],["review","查看交付缺口"]].map(([r,title])=>href(title+" →","/"+r)));
 for(const side of["left","right"]){setOptions($("join-"+side+"-source"),p.sources.filter(s=>s.tables.length).map(s=>[s.id,s.name]),"选择数据文件");joinOptions(side);}
 $("reference-list").replaceChildren(...(p.references||[]).map(r=>{
 const url=/^https?:\/\//i.test(r.url)?r.url:"#";const a=href(r.title,url);a.target="_blank";a.rel="noopener noreferrer";
 return node("article","subcard",node("div","card-head",a,chip(r.verified?"团队已核验":"待核验",r.verified?"":"warn")),node("p","hint",r.note),button("移除登记",()=>guard("正在移除文献…",()=>operate("remove-reference",{id:r.id})),"quiet"));
 }));
 if(state.route==="review")loadChecks();
}

function homeStage(stage) {
  const item = state.project?.artifacts[stage];
  return item && !item.stale ? item.data[state.meta.stages[stage].key] : [];
}

function projectRunning() {
  return state.jobs.some(job => job.pid === state.project?.id && ["queued", "running", "cancelling"].includes(job.status));
}

function deliveryTable(rows) {
  const headers = ["交付编号", "题目要求", "任务或结果规格", "论文小节"];
  const table = node("table", "",
    node("thead", "", node("tr", "", ...headers.map(label => node("th", "", label)))),
    node("tbody", "", ...rows.map(row => node("tr", "",
      node("th", "", row.id), node("td", "", row.text),
      node("td", "", row.tasks.join("、") || "待关联"),
      node("td", "", row.sections.join("、") || "待关联")))));
  return node("div", "table-wrap", table);
}

function questionUrl(id) { return "/questions#" + id; }

function questionDecision(row, item, route) {
  const current = item.decision;
  const same = !route || current?.route?.id === route.id && current.options_id === item.options?.id;
  editDialog("确认 " + row.id + " 的团队方案", "保存模型、算法与采用依据。定案变动会使关联交接待更新。", [
    {name: "model", label: "采用的模型或方法", value: same && current?.model || route?.name, maxLength: 800},
    {name: "algorithm", label: "采用的算法或求解步骤", value: same ? current?.algorithm : "", multiline: true, maxLength: 1200},
    {name: "bounds", label: "必须遵守的约束和可调整范围", value: current?.bounds, multiline: true, optional: true, maxLength: 2200},
    {name: "owner", label: "确认人", value: current?.owner, maxLength: 120},
    {name: "rationale", label: "采用依据", value: same ? current?.rationale : "", multiline: true, maxLength: 1600},
  ], fields => operate("question-decision", {question: row.id, ...(route ? {route_id: route.id} : {}), ...fields}));
}

function runQuestion(kind, q) {
  guard(kind === "question-options" ? "正在提交本问选型…" : "正在提交本问交接…",
    () => startJob({kind, question: q}), "已提交 " + q + " 的任务。");
}

function optionCards(row, item, running) {
  const options = item.options;
  const kinds = {baseline: "基准", recommended: "推荐", alternative: "备选"};
  const box = node("section", "question-block", node("h3", "", "候选路线"),
    node("p", "hint", "共同评价口径　" + options.comparison));
  if (options.limits) box.append(node("p", "hint", options.limits));
  const list = node("div", "question-candidates");
  for (const route of options.routes) {
    const use = button("用此路线填写定案", () => questionDecision(row, item, route));
    use.disabled = running;
    const info = node("dl");
    for (const [label, value] of [
      ["思路", route.idea], ["可用算法", route.algorithms.join("\n")], ["数据与成本", route.needs + "\n" + route.cost],
      ["创新机会", route.innovation], ["试验与失败条件", route.trial], ["回退", route.fallback],
    ]) info.append(node("dt", "", label), node("dd", "", value));
    list.append(node("article", "subcard", node("div", "card-head",
      node("h3", "", route.id + " · " + route.name), chip(kinds[route.kind], "neutral")), info, use));
  }
  box.append(list);
  return box;
}

async function copyQuestionDoc(q, role, url) {
  const {text} = await api(url + "&preview=1");
  if (navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      notice("已复制 " + q + " 的编程运行提示词。");
      return;
    } catch (_) { /* The document remains available for manual selection. */ }
  }
  openQuestionDoc(q, role, text);
  notice("请选择提示词文本后复制。");
}

function openQuestionDoc(q, role, text) {
  $("preview-title").textContent = q + " · " + state.meta.question_roles[role];
  const area = node("textarea", "question-doc-preview");
  area.readOnly = true;
  area.value = text;
  area.setAttribute("aria-label", "交接全文");
  $("preview-content").replaceChildren(area);
  $("preview-dialog").showModal();
}

function sheetColumn(index) {
  let name = "";
  for (let column = index + 1; column > 0; column = Math.floor((column - 1) / 26)) {
    name = String.fromCharCode(65 + (column - 1) % 26) + name;
  }
  return name;
}

function previewQuestionResult(result, sheet) {
  guard("正在读取原表…", async () => {
    const query = sheet ? "?sheet=" + encodeURIComponent(sheet) : "";
    const table = await api(path("question-result-preview/" + result.id) + query);
    const header = node("tr", "", node("th", "", "行"),
      ...table.headers.map((name, i) => node("th", "", sheetColumn(i) + " · " + name)));
    const rows = table.rows.map((row, i) => node("tr", "", node("th", "", String(i + 2)),
      ...table.headers.map((_, j) => node("td", "", row[j] || ""))));
    $("preview-title").textContent = table.name;
    $("preview-content").replaceChildren(node("p", "hint", table.sheet + " · 前 12 条数据 · 首行为表头"),
      node("div", "table-wrap", node("table", "", node("thead", "", header), node("tbody", "", ...rows))));
    $("preview-dialog").showModal();
  }, "已打开原表预览。");
}

function reviewQuestionResult(result, current, upstream, sheet) {
  const verified = current !== "verified";
  const specs = [
    {name: "owner", label: "核验人", maxLength: 120},
    {name: "note", label: verified ? "核验说明（工况、单位、比较口径）" : "撤回原因", multiline: true, maxLength: 2000},
  ];
  if (verified) {
    const table = [".csv", ".tsv", ".xlsx"].includes(result.file.ext);
    if (result.file.ext === ".xlsx") specs.push({name: "sheet", label: "工作表名称（留空使用首表）", value: sheet, optional: true});
    if (table) specs.push({name: "cells", label: "引用单元格（例如 C2、C3）", optional: true, maxLength: 300});
    specs.push({name: "location", label: "文件内定位（页码、章节或表格区间）", optional: table, maxLength: 1000});
  }
  const inputs = Object.entries(upstream).map(([ref, basis]) =>
    ref + " " + (basis ? basis.file + " · " + basis.evidence_id : "待核验"));
  let hint = verified ? "核对原文件和验收条件。表格可填写单元格，其他文件请填写具体位置。" :
    "撤回后，这份文件回到待核验状态，已下载的写作指引需更新。";
  if (verified && inputs.length) hint += " 请比对实际使用的前序文件。当前版本为 " + inputs.join("、") + "。";
  const action = current === "inputs_changed" ? "复核 " : verified ? "核验 " : "撤回核验 ";
  editDialog(action + result.result_id, hint,
    specs, fields => operate("question-result-review", {...fields, id: result.id, verified}));
}

function resultUpload(q, ref, packet, running, replace) {
  const file = node("input");
  file.type = "file";
  file.accept = state.meta.result_extensions.join(",");
  file.disabled = running;
  file.setAttribute("aria-label", "上传 " + ref + " 的结果文件");
  file.addEventListener("change", () => {
    const original = file.files[0];
    file.value = "";
    if (!original) return;
    guard("正在登记 " + ref + "…", async () => {
      state.project = await binaryUpload(path("question-result-file/" + q + "/" + ref), original, {
        "X-File-Name": encodeURIComponent(original.name),
        "X-Project-Rev": String(state.project.rev),
        "X-Question-Packet": packet.id,
      });
      render();
    }, "结果文件已登记。");
  });
  return node("label", "button secondary file-label", replace ? "上传新版" : "上传结果", file);
}

function auditQuestionResult(result, report, rows) {
  const config = report?.config || {};
  const specs = [];
  if (result.file.ext === ".xlsx") {
    specs.push({name: "sheet", label: "明细工作表（留空使用首表）", value: config.sheet});
  }
  specs.push(
    {name: "keys", label: "主键列（可填多个，用逗号分隔）", value: config.keys?.join(", ")},
    {name: "actual", label: "真实值列名", value: config.actual},
    {name: "predicted", label: "预测值列名", value: config.predicted},
  );
  const comparisons = rows.filter(row => row.id !== result.result_id &&
    [".csv", ".tsv", ".xlsx"].includes(row.evidence?.file.ext));
  if (comparisons.length) {
    const choices = comparisons.map(row => [row.id, row.id + " · " + row.evidence.file.name]);
    specs.push(
      {name: "comparison_result", label: "核对的汇总表", choices, placeholder: "只复算，不比对汇总表", value: config.comparison_result},
      {name: "comparison_metric", label: "比较指标", choices: [["mae", "MAE"], ["rmse", "RMSE"]],
        placeholder: "选择指标", value: config.comparison_metric},
      {name: "comparison_cell", label: "汇总单元格（如 C2）", value: config.comparison_cell},
      {name: "tolerance", label: "允许差（留空使用 0.000001）", value: config.tolerance?.toString()},
    );
    if (comparisons.some(row => row.evidence.file.ext === ".xlsx")) {
      specs.push({name: "comparison_sheet", label: "汇总工作表（Excel 可填，留空使用首表）", value: config.comparison_sheet});
    }
  }
  editDialog("复算与验收 " + result.result_id,
    "各项选填。填写实际表头列名。填写真实值列与预测值列后，用当前表全部非空数据行计算误差；比对汇总表时选择同一批样本和单位。",
    specs.map(field => ({...field, optional: true})), fields => {
      if (!fields.comparison_result) {
        fields.comparison_metric = fields.comparison_cell = fields.comparison_sheet = "";
      }
      return operate("question-result-audit", {...fields, id: result.id});
    });
}

function renderResultAudit(report) {
  const status = report.status === "pass" && !report.custom ? "structure_pass" : report.status;
  const summary = state.meta.result_audit_statuses[status];
  const details = node("details", "result-spec", node("summary", "",
    summary + (report.sheet ? " · " + report.sheet + " · " + report.rows + " 行" : "")));
  details.open = report.status !== "pass";
  for (const issue of report.issues) {
    const examples = issue.examples.length ? " · " + issue.examples.join("、") : "";
    details.append(node("p", "hint", issue.message + (issue.count > 1 ? " · " + issue.count + " 处" : "") + examples));
  }
  if (report.config.keys.length) details.append(node("p", "hint", "主键 " + report.config.keys.join("、")));
  const metrics = Object.entries(report.metrics).map(([metric, value]) => metric.toUpperCase() + " " + Number(value.toPrecision(10)));
  if (metrics.length) details.append(node("p", "hint", "明细复算 · " + metrics.join(" · ")));
  const comparison = report.comparison;
  if (comparison?.ok) {
    details.append(node("p", "hint", comparison.ref + " · " + comparison.sheet + "!" + comparison.cell + " · " +
      comparison.metric.toUpperCase() + " " + comparison.observed + " · 允许差 " + report.config.tolerance));
  }
  return details;
}

function renderQuestionResults(q, item, running) {
  const rows = item.results;
  const count = rows.filter(row => row.status === "verified").length;
  const box = node("section", "question-block",
    node("div", "section-head", node("h3", "", "结果回填"), rows.length ? chip("可引用 " + count + " / " + rows.length) : null));
  for (const row of rows) {
    const spec = item.packet.delivery.results.find(spec => spec.id === row.id);
    const result = row.evidence;
    const details = node("details", "result-spec",
      node("summary", "", "查看字段与验收"),
      node("p", "hint", spec.grain + " · " + spec.fields.join("、") + " · " + spec.units),
      node("p", "hint", spec.acceptance));
    const actions = node("div", "actions", resultUpload(q, row.id, item.packet, running, Boolean(result)));
    const card = node("article", "subcard", node("div", "card-head",
      node("strong", "", row.id + " · " + spec.file),
      chip(state.meta.result_statuses[row.status], row.status === "verified" ? "" : "warn")),
      details, actions);
    if (result) {
      const sheet = result.file.ext === ".xlsx" ? row.audit?.sheet : "";
      actions.append(href(result.file.name, result.file.url));
      if ([".csv", ".tsv", ".xlsx"].includes(result.file.ext)) {
        actions.append(button("预览表格", () => previewQuestionResult(result, sheet), "quiet"));
        const audit = button("复算与验收", () => auditQuestionResult(result, row.audit, rows), "quiet");
        audit.disabled = running;
        actions.append(audit);
      }
      const reviewStatus = row.status === "audit_review" && result.reviews.at(-1)?.verified ? "verified" : row.status;
      const label = reviewStatus === "verified" ? "撤回核验" : reviewStatus === "inputs_changed" ? "复核前序文件" : "核验";
      const verify = button(label, () => reviewQuestionResult(result, reviewStatus, item.upstream_results, sheet));
      verify.disabled = running;
      actions.append(verify);
      if (row.audit) card.append(renderResultAudit(row.audit));
      if (row.related_audits?.length) {
        card.append(node("p", "hint", "关联验收待处理，请在 " + row.related_audits.join("、") + " 上重跑。"));
      }
      if (row.status === "verified") {
        const review = result.reviews.at(-1);
        const content = [result.id + " · " + review.owner + "已核验", review.location, review.note,
          ...review.cells.map(cell => cell.sheet + "!" + cell.cell + " · " + cell.value)].filter(Boolean);
        card.append(node("ul", "result-citations", ...content.map(line => node("li", "", line))));
      }
    }
    box.append(card);
  }
  if (item.result_history.length) {
    const history = node("details", "subcard result-history",
      node("summary", "", "历史结果 · " + item.result_history.length));
    for (const entry of item.result_history) {
      history.append(node("p", "hint", entry.result_id + " · " + state.meta.result_statuses[entry.status] + " · ",
        href(entry.file.name, entry.file.url), " · " + entry.packet_id));
    }
    box.append(history);
  }
  return box;
}

function questionPacket(q, item) {
  const packet = item.packet;
  const box = node("section", "question-block", node("h3", "", "三角色交接"),
    node("p", "hint", "交接 " + packet.id + " · 定案 " + packet.decision_id),
    node("p", "hint output-fingerprint", "本问输出指纹　", node("code", "", item.output_fingerprint)));
  const roles = node("div", "question-roles");
  for (const [role, title] of Object.entries(state.meta.question_roles)) {
    const docPath = path("question-doc/" + q + "/" + role) + "?version=" + item.output_fingerprint;
    const view = button("查看" + title + "交接", () => guard("正在读取交接…", async () => {
      openQuestionDoc(q, role, (await api(docPath + "&preview=1")).text);
    }, "交接已打开。"), "secondary");
    const download = href("下载 Markdown", docPath);
    const actions = node("div", "actions", view, download);
    if (role === "programming") actions.append(button("复制运行提示词",
      () => guard("正在读取编程提示词…", () => copyQuestionDoc(q, role, docPath), "编程提示词已准备。"), "quiet"));
    if (role === "writing") actions.append(button("起草本问论文", () => openQuestionPaper(q), "quiet"));
    roles.append(node("article", "subcard", node("h3", "", title), actions));
  }
  box.append(roles);
  return box;
}

function renderQuestionWorkspace() {
  const host = $("question-content");
  host.replaceChildren();
  const rows = homeStage("brief");
  if (!rows.length) {
    host.append(node("p", "hint", "先上传题面并完成整题分析。"), href("返回解题工作台 →", "/workbench"));
    return;
  }
  const fromLink = location.hash.slice(1);
  const row = rows.find(row => row.id === fromLink) || rows[0];
  const item = state.project.question_work[row.id];
  const running = projectRunning();
  const tabs = node("div", "question-tabs");
  for (const entry of rows) {
    const link = href(entry.id, questionUrl(entry.id));
    link.className = "button " + (entry.id === row.id ? "" : "secondary");
    if (entry.id === row.id) link.setAttribute("aria-current", "page");
    tabs.append(link);
  }
  host.append(tabs, node("h3", "question-title", row.id + " · " + row.ask));
  const brief = node("details", "subcard", node("summary", "", "题面依据、约束与交付"), textFields(row, ["ask"]));
  host.append(brief);
  if (state.project.mode === "contest" && !state.project.artifacts.brief.approved) {
    host.append(node("p", "hint", "参赛项目请先核验问题卡。"), href("前往分步建模 →", "/modeling"));
    return;
  }
  const compare = button(item.options ? "重新比较本问路线" : "比较本问路线",
    () => runQuestion("question-options", row.id), "secondary");
  const own = button(item.decision ? "编辑团队定案" : "录入已定方法", () => questionDecision(row, item), "quiet");
  compare.disabled = own.disabled = running;
  host.append(node("div", "actions question-actions", compare, own));
  if (item.decision) {
    const decision = item.decision;
    const prepare = button(item.packet ? "重新生成本问交接" : "生成本问交接",
      () => runQuestion("question-handoff", row.id), "");
    prepare.disabled = running;
    const awaiting = item.needs.filter(q => !state.project.question_work[q]?.packet);
    host.append(node("article", "subcard question-decision", node("div", "card-head",
      node("h3", "", "团队定案 · " + decision.model), chip(decision.owner)),
      node("p", "", "算法　" + decision.algorithm), node("p", "hint", "依据　" + decision.rationale),
      decision.bounds ? node("p", "hint", "执行约束　" + decision.bounds) : null,
      item.previous && !item.packet ? node("p", "hint", "定案、前序交接或引用图已变动，请更新本问交接。") : null,
      awaiting.length ? node("p", "hint", "前序交接待补　" + awaiting.join("、") + "。相关输出将在交接中标为待补。") : null,
      prepare));
  }
  if (item.packet) host.append(questionPacket(row.id, item));
  if (item.results.length || item.result_history.length) host.append(renderQuestionResults(row.id, item, running));
  if (item.options) host.append(optionCards(row, item, running));
}

function openQuestionPaper(question, section) {
  routeTo("paper");
  $("paper-question").value = question;
  if (section) $("paper-section").value = section;
  renderPaperComposer();
  $("paper-compose").scrollIntoView();
}

function renderPaperComposer() {
  const project = state.project;
  const questions = homeStage("brief");
  const scoped = project?.question_drafts || [];
  const choices = new Map(questions.map(row => [row.id, row.id + " · " + row.ask.slice(0, 72)]));
  for (const row of scoped) {
    if (!choices.has(row.question)) choices.set(row.question, row.question + " · 旧稿待更新");
  }
  setOptions($("paper-question"), [...choices]);
  setOptions($("paper-section"), Object.entries(state.meta.paper_sections).map(([key, [label]]) => [key, label]));
  const question = val("paper-question");
  const section = val("paper-section");
  const item = project?.question_work[question];
  const usesHandoff = Boolean(item?.packet || item?.decision || item?.previous || scoped.some(row => row.question === question));
  const row = (usesHandoff ? scoped : homeStage("draft")).find(row => row.question === question && row.section === section);
  const requiresApproval = project?.mode === "contest" &&
    (usesHandoff ? !project.artifacts.brief?.approved : !homeStage("writing").length || !project.artifacts.writing.approved);
  const ready = !requiresApproval && (usesHandoff ? Boolean(item?.packet) :
    Boolean(question && project?.selection && homeStage("experiments").length));
  const evidenceRequired = ["results", "validation"].includes(section);
  const missingLegacyEvidence = !usesHandoff && evidenceRequired && !project?.evidence.some(ev => ev.usable && ev.question === question);
  $("paper-compose-hint").textContent = !questions.length ? "先在解题工作台分析题目。"
    : requiresApproval ? (usesHandoff ? "参赛项目请先核验问题卡。" : "参赛项目需先核验论文写作指导。")
    : !ready ? (usesHandoff ? "请先生成或更新本问的三角色交接。" : "先确认主方案并生成编程任务。")
    : usesHandoff ? "在本机根据团队定案和已核验结果起草。缺少的结果会列为待补项。"
    : missingLegacyEvidence ? "本问暂无已核验结果。可列出需要编程手补齐的输出。"
    : state.meta.paper_sections[section][1];
  const submit = $("paper-compose-submit");
  submit.disabled = !ready || projectRunning();
  submit.textContent = row?.stale ? "按当前版本重写" : missingLegacyEvidence ? "列出待补结果" : row ? "重写本节" : "起草本节";
  $("paper-stages").hidden = usesHandoff && !project?.artifacts.draft;
  const output = $("paper-section-draft");
  output.replaceChildren();
  if (!row) return;
  const article = node("article", "rowcard", node("h3", "", row.heading));
  if (row.stale) {
    article.append(chip("待更新", "warn"), node("p", "hint", "本问交接或结果已更新。当前导出会提示重写本节。"),
      node("details", "result-spec", node("summary", "", "查看旧稿"), node("p", "readable-text", row.body)));
  } else {
    article.append(node("p", "readable-text", row.body),
      textFields(row, ["id", "question", "section", "heading", "body", "evidence_ids", "stale", "handoff_id",
        "output_fingerprint", "evidence_sources"]));
    if (row.evidence_sources?.length) article.append(node("ul", "result-citations", ...row.evidence_sources.map(source =>
      node("li", "", href(source.result_id, questionUrl(question)), " · " + source.file + " · " + source.locations.join("、")))));
    else if (row.evidence_ids.length) article.append(node("div", "chips",
      ...row.evidence_ids.map(id => href(id, "/experiments#" + id))));
  }
  output.append(article);
}

function renderHome() {
  const project = state.project;
  const preset = currentPreset();
  const needsKey = preset.id === "deepseek" && state.connections && !deepseekKeyAvailable();
  $("home-provider").textContent = preset.id === "rules" ? "待配置" : preset.label + " / " + val("model") +
    (needsKey ? " · 请重新填写密钥" : "");
  if ($("home-notes").value !== $("notes").value) $("home-notes").value = $("notes").value;
  const running = projectRunning();
  const files = (project?.sources || []).map(source => {
    const kind = {problem: "题目", data: "数据", reference: "参考"}[source.kind] || "附件";
    const status = source.tables.length ? source.tables.length + " 张表"
      : source.pages.some(page => page.has_text) ? "已提取文字" : "待补充文字";
    const actions = node("div", "actions", button("预览", () => previewSource(source), "quiet"));
    const imageOrPdf = [".pdf", ".png", ".jpg", ".jpeg", ".webp"].includes(source.ext);
    if (!running && source.kind !== "data" && imageOrPdf && !source.pages.some(page => page.has_text)) {
      actions.append(button("识别文字", () => guard("正在启动文字识别…",
        () => startJob({kind: "ocr", source_id: source.id}, false), "已开始识别，请核对识别结果。"), "quiet"),
        button("补录题面", () => sourceText(source), "quiet"));
    }
    return node("div", "home-file",
      node("div", "", chip(kind, "neutral"), " ", source.name, " · ", status), actions);
  });
  $("home-files").replaceChildren(...files);
  const contest = project?.mode === "contest";
  const tasksReady = Boolean(project?.selection && taskChoices().length &&
    (!contest || project.artifacts.experiments.approved));
  $("home-results-panel").hidden = !tasksReady;
  $("home-update-writing").hidden = contest || !tasksReady || homeStage("writing").length > 0 ||
    !project?.evidence.some(ev => ev.usable && ev.question);
  $("home-update-writing").disabled = running;
  $("home-analyze").textContent = homeStage("brief").length ? "重新分析题目" : "只分析题目";
  $("home-analyze").disabled = running;
  const brief = homeStage("brief");
  $("home-question-link").hidden = !brief.length;
  const hasDecision = project?.selection || Object.values(project?.question_work || {}).some(item => item.decision);
  $("home-ready").textContent = running ? "正在处理，进度见上方"
    : hasDecision ? "重新分析若改变问题卡，关联定案和交接将待更新。" : "";
  const out = $("home-output");
  out.replaceChildren();
  if (!project) return;

  if (brief.length) {
    const overview = project.artifacts.brief.data.overview;
    const questions = node("details", "panel", node("summary", "", "题目分析 · " + brief.length + " 问"),
      overview ? node("p", "readable-text", overview) : null,
      ...brief.map(question => node("article", "quick-result",
        node("div", "card-head", node("h3", "", question.id + " · " + question.ask),
          href("选型与交接 →", questionUrl(question.id))),
        textFields(question, ["ask", "deliverables"]))));
    const coverage = project.delivery_coverage;
    if (coverage.length) {
      questions.append(node("h3", "", "交付项与分工"), deliveryTable(coverage));
    }
    questions.open = state.homeBriefOpen ?? !homeStage("routes").length;
    questions.addEventListener("toggle", () => { state.homeBriefOpen = questions.open; });
    out.append(questions);
  }
  const routes = homeStage("routes");
  if (routes.length) {
    const chosen = project.selection?.route_id;
    const candidates = node("details", "panel", node("summary", "", "整题训练路线"));
    for (const route of routes) {
      const card = node("article", "quick-result",
        node("h3", "", route.id + " · " + route.name, chosen === route.id ? chip(" 已选") : null),
        textFields(route, ["name"]));
      if (!contest) {
        const ready = chosen === route.id && homeStage("writing").length;
        const use = button(ready ? "查看交接结果" : chosen === route.id ? "继续生成交接" : "采用此路线并生成交接",
          () => ready ? $("home-handoff").scrollIntoView({block: "start"}) : chooseHomeRoute(route), "primary");
        use.disabled = running;
        card.append(use);
      }
      candidates.append(card);
    }
    out.append(candidates);
  }
  const blocks = [
    ["model", "数学模型"],
    ["experiments", "编程手要运行什么"],
    ["writing", "论文手怎么写"],
  ];
  const handoff = node("section", "panel");
  handoff.id = "home-handoff";
  for (const [stage, title] of blocks) {
    const rows = homeStage(stage);
    if (!rows.length) continue;
    handoff.append(node("h2", "", title), ...rows.map(row => {
      const heading = row.name || row.goal || row.heading;
      return node("article", "quick-result",
        node("h3", "", (row.question ? row.question + " · " : "") + heading),
        textFields(row, ["name", "goal", "heading", "question"]));
    }));
  }
  if (handoff.children.length) {
    handoff.prepend(node("h2", "", "整题训练交接"),
      node("p", "hint", "根据训练方案生成。实验指标和论文结论由实际结果补齐。"));
    const actions = node("div", "actions",
      href("下载交接清单", path("handoff")),
      tasksReady ? button("登记实验结果", () => {
        $("home-results-panel").open = true;
        $("home-results-panel").scrollIntoView({block: "start"});
      }) : href("实验与代码", "/experiments"),
      href("按小节写论文", "/paper#paper-compose"));
    const tasks = project.artifacts.experiments;
    if (tasks && !tasks.stale) {
      const program = (project.programs || []).findLast(item =>
        item.plan_version === project.selection?.version && item.task_artifact_id === tasks.id);
      if (program) actions.append(href("下载 Python 程序", path("programs/" + program.id)));
      if (!contest) {
        const generate = button(program ? "重新生成 Python" : "生成 Python 程序", () =>
          guard("正在提交代码任务…", () => startJob({kind: "code"}), "正在按当前方案生成 Python 程序。"));
        generate.disabled = running;
        actions.append(generate);
      }
    }
    handoff.append(actions);
    out.append(handoff);
  }
}

function deepseekKeyAvailable() {
  return Boolean(val("key") || state.connections?.some(candidate =>
    candidate.preset === "deepseek" && candidate.status === "configured"));
}

function requireHomeModel() {
  const noModel = val("provider") === "rules" && !state.roleModels.modeler;
  const missingKey = val("provider") === "deepseek" && state.connections && !deepseekKeyAvailable();
  if (noModel || missingKey) {
    $("home-connection").open = true;
    $("home-key").focus();
    throw new Error(missingKey ? "页面重新打开后，请在这里填入 DeepSeek 密钥。" : "请先验证 DeepSeek，或在模型连接页选择其他 AI。");
  }
}

async function saveHomeNotes() {
  const notes = val("home-notes");
  if (!state.project && !notes) throw new Error("请先上传题目或粘贴题目文字。");
  await ensureProject(notes.split("\n")[0] || "数学建模项目");
  if (notes !== state.project.notes.trim()) await operate("notes", { notes });
}

$("home-notes").addEventListener("input", () => { $("notes").value = $("home-notes").value; });
$("notes").addEventListener("input", () => { $("home-notes").value = $("notes").value; });
$("home-connect-form").addEventListener("submit", event => {
  event.preventDefault();
  const key = val("home-key");
  guard("正在验证 DeepSeek…", async () => {
    const currentKey = val("provider") === "deepseek" ? val("key") : "";
    const cfg = { preset: "deepseek", model: "deepseek-flash", key: key || currentKey };
    await api("/api/connect", cfg);
    $("provider").value = cfg.preset;
    changeProvider(cfg);
    $("key").value = cfg.key;
    $("home-key").value = "";
    provider();
    $("home-connection").open = false;
    renderHome();
  }, "DeepSeek 已回复连接测试，可以生成解题路线。");
});
$("home-analyze").addEventListener("click", () => guard("正在提交题目分析…", async () => {
  requireHomeModel();
  await saveHomeNotes();
  state.homeBriefOpen = true;
  await startJob({kind: "quick", phase: "analyze"});
}, "正在按题问分析和拆分交付项。"));
for (const id of ["paper-question", "paper-section"]) $(id).addEventListener("change", renderPaperComposer);
$("paper-compose-form").addEventListener("submit", event => {
  event.preventDefault();
  guard("正在提交小节写作任务…", () => startJob({
    kind: "paper", question: val("paper-question"), section: val("paper-section"),
  }), "已启动本节写作。");
});
$("home-update-writing").addEventListener("click", () => guard("正在提交论文写法更新…", async () => {
  requireHomeModel();
  await startJob({kind: "quick", phase: "handoff"});
}, "正在按已核验结果更新论文写法。"));
function chooseHomeRoute(route) {
  return guard("正在提交交接任务…", async () => {
    requireHomeModel();
    if (val("home-notes") !== state.notesBase.trim()) throw new Error("题目或要求已修改，请先重新生成候选路线。");
    if (state.project.selection?.route_id !== route.id) {
      await operate("choose", { id: route.id, owner: "团队", note: "团队在解题工作台选择了该候选路线。" });
    }
    await startJob({ kind: "quick", phase: "handoff" });
  }, "已启动数学模型、编程任务和论文写法生成。");
}
