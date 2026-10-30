import axios from "axios";

// 统一在请求头带 X-User-ID（后端用）与 X-API-Key（内部接口鉴权）。
// dev 时由 vite proxy 转发到 :8000。
//
// 密钥不再写死在前端源码里 —— 这个包是公开仓库的一部分，打进 bundle 的字符串等于
// 公开。现在它由使用者在登录页输入，存 localStorage（只在本机），axios 每次请求时
// 现取；后台管理接口再叠一层 X-Admin-Token（由 /api/admin/login 用口令换发）。
const KEY_STORE = "qc.api_key";
const TOKEN_STORE = "qc.admin_token";

export function getApiKey() {
  return localStorage.getItem(KEY_STORE) || "";
}

export function setApiKey(v) {
  const val = (v || "").trim();
  if (val) localStorage.setItem(KEY_STORE, val);
  else localStorage.removeItem(KEY_STORE);
}

export function getAdminToken() {
  return localStorage.getItem(TOKEN_STORE) || "";
}

export function setAdminToken(v, expiresAt) {
  const val = (v || "").trim();
  if (!val) {
    localStorage.removeItem(TOKEN_STORE);
    return;
  }
  localStorage.setItem(TOKEN_STORE, val);
  if (expiresAt) localStorage.setItem(TOKEN_STORE + ".exp", String(expiresAt));
}

export function adminTokenExpiresAt() {
  return Number(localStorage.getItem(TOKEN_STORE + ".exp") || 0);
}

export const client = axios.create({ headers: { "X-User-ID": "demo" } });

// 请求现取密钥：改完不需要重建 axios 实例
client.interceptors.request.use((cfg) => {
  const key = getApiKey();
  if (key) cfg.headers["X-API-Key"] = key;
  const token = getAdminToken();
  if (token) cfg.headers["X-Admin-Token"] = token;
  return cfg;
});

// ---------------------------------------------------------------------------
// 业务流程
// ---------------------------------------------------------------------------
export async function listFlows() {
  const { data } = await client.get("/api/flow/list");
  return data.data; // [{ key, name, description }]
}

// 重扫 flows/ 目录：新增的流程目录不用重启服务就能出现在下拉里。
// 返回整个信封，好让前端把「哪个流程没扫进来」的错误信息原样显示。
export async function rescanFlows() {
  const { data } = await client.post("/api/flow/rescan");
  return data; // { ok, data:{ added, kept, skipped, failed, flows } }
}

export async function getDag(type) {
  const { data } = await client.get("/api/flow/dag", { params: { type } });
  return data.data; // { nodes, edges }
}

export async function getTrace(type, flowId) {
  const { data } = await client.get("/api/flow/trace", {
    params: { type, flow_id: flowId || "" },
  });
  return data.data; // { type, flow_id, trace }
}

// SSE 进度订阅地址：前端用 new EventSource(runStreamUrl(...)) 订阅。
// EventSource 不能自定义请求头，所以密钥走查询参数兜底（后端两种都收）。
export function runStreamUrl(type, flowId, fileId, opts = {}) {
  const qs = new URLSearchParams({ type, flow_id: flowId });
  if (fileId) qs.set("file_id", fileId);
  if (opts.text) qs.set("text", opts.text);
  // 本次覆盖的流程预设变量：只带填了的键，空值不填 —— 空字符串是「这次就用空值」，
  // 和「不覆盖、用参数页的预设」是两回事。
  if (opts.params && Object.keys(opts.params).length) {
    qs.set("params", JSON.stringify(opts.params));
  }
  if (opts.resume) qs.set("resume", "1");
  if (opts.decision) qs.set("decision", opts.decision);
  const key = getApiKey();
  if (key) qs.set("api_key", key);
  return `/api/flow/stream?${qs.toString()}`;
}

export async function uploadFile(file) {
  const fd = new FormData();
  fd.append("file", file);
  const { data } = await client.post("/api/upload", fd, {
    headers: { "Content-Type": "multipart/form-data" },
  });
  return data.data; // { file_id, filename, size, ... }
}

// 一个节点相关的全部可编辑方法：步骤本体 + 同文件 helper/常量 + 跨文件依赖 + 装配函数。
// 返回整个信封（含 ok/error），因为「这个节点解析不出源码」是要显示给用户的文案。
export async function getNodeSymbols(type, step) {
  const { data } = await client.get("/api/flow/symbols", {
    params: { type, step },
  });
  return data; // { ok, data: { items: [...] } } 或 { ok: false, error }
}

// 把编辑后的某段源码写回它所在的 .py 并热重载（payload 带 file/symbol 时按符号定位）。
export async function saveCode(payload) {
  const { data } = await client.post("/api/flow/save_code", payload);
  return data; // { ok, data:{file, reloaded, restart_needed} } 或 { ok:false, error }
}

// ---------------------------------------------------------------------------
// 提示词分段配置（/api/flow/config/*）—— 改的是数据，不写回任何 .py
// ---------------------------------------------------------------------------

// 哪些流程开了提示词配置（前端下拉/面板要不要显示这个页签就靠它）
export async function configFlows() {
  const { data } = await client.get("/api/flow/config/flows");
  return data; // { ok, data: { flows: [{ key, name, configurable, nodes }] } }
}

// 一个流程的全部可配节点与段落：带生效文本与来源，但不带默认正文（太大）
export async function configNodes(type) {
  const { data } = await client.get("/api/flow/config/nodes", { params: { type } });
  return data; // { ok, data: { nodes: [...], overrides: {...} } }
}

// 单独取一段：默认正文 + 生效正文 + 来源 + 写法提示，编辑前先看这个
export async function configPrompt(type, node, part) {
  const { data } = await client.get("/api/flow/config/prompt", {
    params: { type, node, part },
  });
  return data; // { ok, data: { default, effective, source, hint, ... } }
}

// 写一段覆盖：服务端先按流程自己的规则校验（值域、占位符、条数），不过就原样返回错误
export async function savePrompt(payload) {
  const { data } = await client.put("/api/flow/config/prompt", payload);
  return data; // { ok, data:{stored, effective_sha1} } 或 { ok:false, error }
}

// 回落：删一段（part 传了就删那一段）
export async function resetPrompt(type, node, part) {
  const { data } = await client.delete("/api/flow/config/prompt", {
    params: { type, node, part },
  });
  return data;
}

// 按当前配置拼出真实 prompt（不打模型、不花钱），改一段立刻看见整体变成什么样
export async function previewPrompt(type, node, text) {
  const { data } = await client.post("/api/flow/config/prompt/preview", {
    type, node, text: text || "",
  });
  return data; // { ok, data:{system,user,system_chars,...,overridden} }
}

// ---------------------------------------------------------------------------
// 整份提示词 → 大模型拆解 → 人确认生效（/api/flow/config/prompt/{parse,docs,…}）
// ---------------------------------------------------------------------------

// 贴一份业务自己写的提示词，让智能体把它拆成「这次要动哪几个格子」。这一跳只登记一条
// 长任务（约一分钟那一段在 worker 里跑），所以回的是 task_id；草稿要等终态之后按
// doc_id 从 promptDoc 取 —— 那份才是能生效的账。
export async function parsePrompt(type, raw, model) {
  const { data } = await client.post("/api/flow/config/prompt/parse", {
    type, raw, model: model || "",
  });
  return data; // { ok, data:{type, task_id, status, reused, stream} }
}

// 解析记录清单（只有元信息：状态、条数、谁点的、什么时候 —— 不背几万字正文）
export async function promptDocs(type, limit = 12) {
  const { data } = await client.get("/api/flow/config/prompt/docs", {
    params: { type, limit },
  });
  return data; // { ok, data:{docs:[{doc_id,state,model,edit_count,...}] } }
}

// 整份草稿：原文 + 回填出来的文档 + 三堆明细
export async function promptDoc(type, docId) {
  const { data } = await client.get("/api/flow/config/prompt/doc", {
    params: { type, doc_id: docId },
  });
  return data; // { ok, data:{state,raw,rendered,edits,...,rollback} }
}

// 「最后一次输出给你的模板」：默认 state=applied，也就是人最后确认生效的那一版
export async function promptDocLatest(type, state = "applied") {
  const { data } = await client.get("/api/flow/config/prompt/doc/latest", {
    params: { type, state },
  });
  return data; // { ok, data:{type,state,doc} }  doc 可能为 null（还没解析过）
}

// 把人勾中的行落进生效表；materialize 是「这一段不再跟随公共段」的二次确认名单，
// overrides 是「人改解本」：{格子ref 或 param:名字: 重打的正文}，服务端只拿它换掉喂给
// 校验的那段文字，校验、字面化确认、旧值账都不放水。
export async function applyPromptDoc(payload) {
  const { data } = await client.post("/api/flow/config/prompt/apply", payload);
  return data; // { ok, data:{applied,applied_params,failed,skipped,fingerprints} }
}

export async function revertPromptDoc(type, docId) {
  const { data } = await client.post("/api/flow/config/prompt/revert", {
    type, doc_id: docId,
  });
  return data; // { ok, data:{restored,overwritten} }
}

export async function discardPromptDoc(type, docId) {
  const { data } = await client.delete("/api/flow/config/prompt/doc", {
    params: { type, doc_id: docId },
  });
  return data;
}

// 流程预设参数（/api/flow/config/params）—— 变量值、入参默认值、运行参数别名
export async function configParams(type) {
  const { data } = await client.get("/api/flow/config/params", { params: { type } });
  return data; // { ok, data: { params, vars, dangling, unreferenced, alias_targets, ... } }
}

// 写一个参数：kind 决定 value/binds_to 哪个有用；服务端挡住撞名、超长、指向不存在
export async function saveParam(payload) {
  const { data } = await client.put("/api/flow/config/params", payload);
  return data; // { ok, data:{stored, refs, resolved?} } 或 { ok:false, error }
}

export async function deleteParam(type, name) {
  const { data } = await client.delete("/api/flow/config/params", {
    params: { type, name },
  });
  return data;
}

// ---------------------------------------------------------------------------
// 后台管理（/api/admin/*）
// ---------------------------------------------------------------------------
export async function adminSession() {
  const { data } = await client.get("/api/admin/session");
  return data;
}

export async function adminLogin(passcode) {
  const { data } = await client.post("/api/admin/login", { passcode });
  return data;
}

export async function adminSetPasscode(old, next) {
  const { data } = await client.post("/api/admin/passcode", { old, new: next });
  return data;
}

export async function adminSettings() {
  const { data } = await client.get("/api/admin/settings");
  return data;
}

export async function adminSaveSettings(values) {
  const { data } = await client.put("/api/admin/settings", { values });
  return data;
}

export async function adminResetSettings(keys) {
  const { data } = await client.post("/api/admin/settings/reset", { keys });
  return data;
}

export async function adminOverview() {
  const { data } = await client.get("/api/admin/overview");
  return data;
}

export async function adminHealth() {
  const { data } = await client.get("/api/admin/health");
  return data;
}

export async function adminTasks(params = {}) {
  const { data } = await client.get("/api/admin/tasks", { params });
  return data;
}

export async function adminReplay(taskId) {
  const { data } = await client.post(`/api/admin/tasks/${taskId}/replay_callback`);
  return data;
}

export async function adminCleanupPlan() {
  const { data } = await client.get("/api/admin/cleanup/plan");
  return data;
}

export async function adminCleanup(dryRun) {
  const { data } = await client.post("/api/admin/cleanup", { dry_run: dryRun });
  return data;
}

// 任务详情沿用既有接口：trace 只给预览，全文按步骤单独取
export async function taskDetail(taskId) {
  const { data } = await client.get(`/api/ai/tasks/${taskId}`);
  return data;
}

export async function taskStepFull(taskId, step) {
  const { data } = await client.get(`/api/ai/tasks/${taskId}/steps/${step}`);
  return data;
}

// 任务事件（游标式）。拆解这类一分钟的活把进度一行一行写进这张表，界面按游标增量拉；
// 不用 SSE：这一屏随时可能被关掉，而开发库上挂着不放的长连接是有上限的。
export async function taskEvents(taskId, after = 0) {
  const { data } = await client.get(`/api/ai/tasks/${taskId}/events`, {
    params: { after },
  });
  return data; // { ok, data:{cursor, events:[{step,status,data:{line,mark,secs}}]} }
}

// 按流程类型捞最近几条任务：解析屏用它在刷新/重开之后找回那条还在跑的拆解。
export async function listTasks(type, limit = 5) {
  const { data } = await client.get("/api/ai/tasks", { params: { type, limit } });
  return data; // { ok, data:{items:[{task_id,status,biz_key,...}]} }
}
