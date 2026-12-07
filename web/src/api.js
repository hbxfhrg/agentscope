import axios from "axios";

// 统一在请求头带 X-User-ID（后端用）。dev 时由 vite proxy 转发到 :8000。
//
// 这个文件里不再有「凭证」那一格 —— 除了下面这把**入口密钥**，口径和租户门户那把
// ``qk-`` 完全一致：使用者自己输一次、只存这台浏览器的 localStorage、源码和 bundle
// 里不带明文、换台电脑要重输。为什么非得留这一格：后端设了 ``API_KEY`` 时，浏览器
// 连「输口令」这一步都摸不到（``/api/admin/session`` 和 ``/api/admin/passcode`` 都在
// ``/api/*`` 里，先被入口密钥挡掉），登录页于是永远显示成读不到状态。本机 :8000 没设
// ``API_KEY`` 才一直没暴露这件事 —— 交付环境必然要设，所以这一格是交付必需的。
//
// 登录态本身仍然不进本机：口令换来的会话是服务端 ``flow_admin_sessions`` 里的一行，
// 浏览器拿到的是一枚 HttpOnly cookie（JS 读不到），axios 和 EventSource 都会自动带。
export const client = axios.create({ headers: { "X-User-ID": "demo" } });

const ENTRY_KEY_STORE = "qc.entry_key";

export function getEntryKey() {
  return localStorage.getItem(ENTRY_KEY_STORE) || "";
}

export function setEntryKey(v) {
  const val = (v || "").trim();
  if (val) localStorage.setItem(ENTRY_KEY_STORE, val);
  else localStorage.removeItem(ENTRY_KEY_STORE);
}

// 没填过就不带这个头：后端没设 API_KEY 时匿名放行，多带一个空头反而像配错了钥匙。
client.interceptors.request.use((cfg) => {
  const key = getEntryKey();
  if (key) cfg.headers["X-API-Key"] = key;
  return cfg;
});

// 老那一版在这台浏览器里存过两串东西（一个 token 和它的过期时间）。
// 新代码一处都不读它们，但明文还躺在 localStorage 里 —— 「本机不留凭证」要连这些残留
// 一起清掉才成立。``qc.api_key`` 这一格现在由上面那个有名字的入口密钥位接管，
// 旧键名仍然清掉，免得两把钥匙并存分不清哪把在生效。
["qc.api_key", "qc.admin_token", "qc.admin_token.exp"].forEach((k) => localStorage.removeItem(k));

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

// 语音转写那条流程的厂商清单。前端一个厂商名都不写死：「缺凭证」和「默认档」是环境
// 当下的事实，写死就会出现「key 配好了但页面上还挂着缺凭证」那种漂。
export async function asrProviders() {
  const { data } = await client.get("/api/flow/asr/providers");
  return data; // { ok, data:[{key,label,inline,supports_diarization,credential,note,available,default}] }
}

export async function getTrace(type, flowId) {
  const { data } = await client.get("/api/flow/trace", {
    params: { type, flow_id: flowId || "" },
  });
  return data.data; // { type, flow_id, trace }
}

// SSE 进度订阅地址：前端用 new EventSource(runStreamUrl(...)) 订阅。
// EventSource 不能自定义请求头，但它会自动带上同源 cookie —— 后台会话就在 cookie 里，
// 所以这里既不用拼密钥，也不用拼 token。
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

// 候选区域识别：只认本地上传件的 file_id（本地图没有公网地址，发 URL 给模型就是「图片无法获取」）。
// 返回整个信封而不是只取 data —— 这一条失败时照样带着真花掉的 token 账（回灌三遍是三遍真调用），
// 页面要把「为什么没框」和「这次花了多少」一起显示出来。
export async function suggestRegions(fileId, lang) {
  // lang 传了就把块名也换成那一门语言（12-02 接口加的那格）：泰语终端用户在设置页上
  // 不该看到「店门口」这种他读不懂的字，因为那一格名字就是他随后勾的那一块。
  const body = lang ? { file_id: fileId, lang } : { file_id: fileId };
  const { data } = await client.post("/api/ai/regions", body);
  return data;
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
export async function resetPrompt(type, node, part, updatedBy = "编排台") {
  const { data } = await client.delete("/api/flow/config/prompt", {
    params: { type, node, part, updated_by: updatedBy },
  });
  return data;
}

// 这一格最近的改动流水（新的在前）：覆盖表只存现在这一版，改第二次就把第一次冲掉了，
// 「上一版长什么样、谁哪天改的」只能问这张流水表。回参里每行带 revert_to —— 把它原样
// PUT 回去就是一次正常改动，校验、记账走的是同一条路，没有绕过校验的第二个入口。
export async function promptHistory(type, node, part, limit = 8) {
  const { data } = await client.get("/api/flow/config/prompt/history", {
    params: { type, node, part, limit },
  });
  return data; // { ok, data:{history:[{action,by,at,old,new,revert_to,...}]} }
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

// 一条流程的两种调用方式（/api/flow/config/api）：直调接口和任务登记的字段，
// 都由后端从接口自己那份声明（/openapi.json）里现读，前端不写死任何字段名。
export async function configApi(type) {
  const { data } = await client.get("/api/flow/config/api", { params: { type } });
  return data; // { ok, data: { direct, task, read_back, preset_input, input_fields, prompt_vars } }
}

// ---------------------------------------------------------------------------
// 后台管理（/api/admin/*）
// ---------------------------------------------------------------------------
// 登录态是一枚 HttpOnly cookie，前端读不到也不需要读：每个请求浏览器自己带上。
// 所以这一节里没有「取 token / 存 token」这类函数，只有「问服务端我登没登」和
// 「把某台设备踢掉」。
export async function adminSession() {
  const { data } = await client.get("/api/admin/session");
  return data;
}

export async function adminLogin(username, password) {
  // 登录名必填：超管和租户管理员都是 flow_login_accounts 上的一行，名字背后是谁、归哪家，
  // 账号行自己说 —— 界面不再要求人记 tn_xxx，也不再留「留空 = 超管」那种猜法。
  const { data } = await client.post("/api/admin/login", {
    username,
    passcode: password,
  });
  return data;
}

// 一家租户的钥匙：列 / 加一把 / 停一把。明文只在「加一把」那一次返回。
export async function adminTenantKeys(tenantId) {
  const { data } = await client.get(`/api/admin/tenants/${tenantId}/keys`);
  return data;
}

export async function adminAddTenantKey(tenantId, label) {
  const { data } = await client.post(`/api/admin/tenants/${tenantId}/keys`, { label });
  return data;
}

export async function adminRevokeTenantKey(tenantId, keyId) {
  const { data } = await client.post(`/api/admin/tenants/${tenantId}/keys/${keyId}/revoke`);
  return data;
}

export async function adminLogout() {
  const { data } = await client.post("/api/admin/logout");
  return data;
}

export async function adminSetPasscode(old, next, username) {
  // 改的是**自己**这个超管账号的密码；没登录时靠旧密码认一次身份（那时 username 指认改谁）。
  // 重置别人的密码走 adminPatchAccount(id, { password })，在「租户与密钥」那一屏点。
  const { data } = await client.post("/api/admin/passcode", {
    old,
    new: next,
    username: username || null,
  });
  return data;
}

// 登录账号：超管和各家租户管理员都在这一张表上，一家可以有多个登录名。
export async function adminAccounts(tenant = "") {
  const { data } = await client.get("/api/admin/accounts", { params: tenant ? { tenant } : {} });
  return data;
}

export async function adminCreateAccount(body) {
  const { data } = await client.post("/api/admin/accounts", body);
  return data;
}

export async function adminPatchAccount(accountId, body) {
  const { data } = await client.patch(`/api/admin/accounts/${encodeURIComponent(accountId)}`, body);
  return data;
}

export async function adminDeleteAccount(accountId) {
  const { data } = await client.delete(`/api/admin/accounts/${encodeURIComponent(accountId)}`);
  return data;
}

// 现在哪些浏览器/机器登录着后台（要登录态才能读）
export async function adminSessions() {
  const { data } = await client.get("/api/admin/sessions");
  return data;
}

export async function adminRevokeSession(ref) {
  const { data } = await client.delete(`/api/admin/sessions/${encodeURIComponent(ref)}`);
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

// 租户参数：与上面三口同一份 SPEC，只是多一段「哪一家」。号段编码进路径，
// 免得一个带 / 或空格的租户号把请求打到别的口上去。
export async function adminTenantSettings(tenantId) {
  const { data } = await client.get(
    `/api/admin/tenants/${encodeURIComponent(tenantId)}/settings`,
  );
  return data;
}

export async function adminSaveTenantSettings(tenantId, values) {
  const { data } = await client.put(
    `/api/admin/tenants/${encodeURIComponent(tenantId)}/settings`,
    { values },
  );
  return data;
}

// 租户自服务那两口：路径里没有号，「哪一家」由会话决定。所以这一支不需要 encodeURIComponent
// 也就没有「把号拼错打到别人的口上」那种事；超管那一支（上面两个）才有号。
export async function adminSelfTenantSettings() {
  const { data } = await client.get("/api/admin/tenant/self/settings");
  return data;
}

export async function adminSaveSelfTenantSettings(values) {
  const { data } = await client.put("/api/admin/tenant/self/settings", { values });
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

// ---------------------------------------------------------------------------
// 租户与密钥（后台侧写操作在 /api/admin/tenants*，凭的是那一枚会话 cookie）
// ---------------------------------------------------------------------------

// 列表是只读的那一屏（和 /api/admin/tasks 同一口径）：浏览器自动带 cookie，脚本带 X-Admin-Token；
// 它不含密钥明文，只有 key_hint 前缀。
export async function adminTenants(range = {}) {
  const { data } = await client.get("/api/admin/tenants", { params: range });
  return data; // { ok, data:{items,total,unassigned,range,key_shape} }
}

export async function adminCreateTenant(body) {
  const { data } = await client.post("/api/admin/tenants", body);
  return data; // 成功时 data.api_key 是明文，只有这一次
}

export async function adminPatchTenant(tenantId, body) {
  const { data } = await client.patch(`/api/admin/tenants/${tenantId}`, body);
  return data;
}

// 这一家的登录账号不再由「租户」这两个接口管：一家有多个登录名之后，动作的对象是
// 哪个账号，走上面的 adminAccounts / adminCreateAccount / adminPatchAccount。
export async function adminRotateTenantKey(tenantId) {
  const { data } = await client.post(`/api/admin/tenants/${tenantId}/rotate_key`);
  return data;
}

// 大模型清单。读接口只要 API Key（这一屏没有凭证明文）；写接口在浏览器里靠 cookie，在脚本里靠 X-Admin-Token。
export async function adminModels() {
  const { data } = await client.get("/api/admin/models");
  return data; // { ok, data:{items,total,registered,unregistered,purposes,thinking_choices,note} }
}

export async function adminCreateModel(body) {
  const { data } = await client.post("/api/admin/models", body);
  return data;
}

export async function adminPatchModel(name, body) {
  const { data } = await client.patch(`/api/admin/models/${encodeURIComponent(name)}`, body);
  return data;
}

// force 只在人对着「谁正在用」那一列点过确认之后才给：接口自己还会再拦一次，
// 因为确认框弹出之后别人可能刚把某个档位指过来。
export async function adminDeleteModel(name, force = false) {
  const { data } = await client.delete(`/api/admin/models/${encodeURIComponent(name)}`, {
    params: { force },
  });
  return data;
}

// 档位下拉的候选。前端一个模型名都不写死：清单随时加减，写死就会出现
// 「后台登记了新模型、下拉里选不到」。
export async function modelChoices() {
  const { data } = await client.get("/api/flow/config/models");
  return data; // { ok, data:{items:[{name,label,purpose,purpose_label,thinking,thinking_label,status,registered}]} }
}

// 租户自服务那一屏的模型候选：号来自会话，且只回我方登记过的行
// （/api/flow/config/models 是超管只读口，租户打它是 403）。
export async function adminSelfModelChoices() {
  const { data } = await client.get("/api/admin/tenant/self/models");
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

// ---------------------------------------------------------------------------
// 接口示例那一屏的「调试」：把这一屏上的请求体原样发出去
// ---------------------------------------------------------------------------

// 例子来自后端现读的接口声明，所以这里不收字段名，只收 method + path + body。
// 只放开 GET/POST：这一屏上没有该用 PUT/DELETE 的东西，而一个能发任意方法的口子
// 留在前端里，将来谁改一行就能拿它打删库的接口。
//
// 4xx/5xx 不抛出去，而是连响应体一起回 —— 参数校验被拒的那句 reason（422 的 detail、
// 404 的「未知流程」）正是调试要给人看的东西，吞掉就只剩一个红码。
//
// timeoutMs 只有轮询和回填会传：开发库上出现过「SELECT 主键都挂住 7 分钟然后 1236 断连」，
// 那种时候不设超时，2 秒一次的跟随会把几十个悬着的请求叠在同一个连接池上。
// 发送本身故意不设：同步等（wait_secs 最大 300）就是要让它等满。
export async function postRaw(method, path, body, { timeoutMs = 0 } = {}) {
  const m = String(method || "POST").toUpperCase();
  if (m !== "GET" && m !== "POST") {
    return { ok: false, httpStatus: 0, ms: 0, data: null, error: `调试只发 GET/POST，这里是 ${m}` };
  }
  const cfg = timeoutMs ? { timeout: timeoutMs } : {};
  const t0 = Date.now();
  try {
    const resp = m === "GET"
      ? await client.get(path, { ...cfg, params: body })
      : await client.post(path, body, cfg);
    return { ok: true, httpStatus: resp.status, ms: Date.now() - t0, data: resp.data, error: "" };
  } catch (e) {
    const resp = e.response;
    if (!resp) {
      const why = e.code === "ECONNABORTED"
        ? `${Math.round(timeoutMs / 1000)} 秒没回（这一屏不再等它，可能是库那条连接挂了）`
        : `请求没发出去（${e.message}）—— 服务没起还是这个路径不存在？`;
      return { ok: false, httpStatus: 0, ms: Date.now() - t0, data: null, error: why };
    }
    return { ok: false, httpStatus: resp.status, ms: Date.now() - t0, data: resp.data, error: "" };
  }
}

export async function cancelTask(taskId) {
  const { data } = await client.post(`/api/ai/tasks/${taskId}/cancel`);
  return data;
}

// 一条任务的成品结果（和回调体里的 result 同一份算法）。
export async function taskResult(taskId) {
  const { data } = await client.get(`/api/ai/tasks/${taskId}/result`);
  return data;
}

// ---------------------------------------------------------------------------
// AI 值守「模拟实际操作」（/api/ai/sim/*）—— 只读，剧本清单与时间戳都在后端现算
// ---------------------------------------------------------------------------

// 可推的替身剧本 + 场景/事件清单。前端一份事件名都不写死：加一个支持事件，
// 这一屏自动多一张卡，不会出现「前端少了个标签」那种漂。
export async function simScripts(scene) {
  const { data } = await client.get("/api/ai/sim/scripts", {
    params: scene ? { scene } : {},
  });
  return data;
}

// 按当前时间段给出「时段内 / 时段外」两个可点的时间戳（判定规则只在后端那一处）。
export async function simTimes(start, end) {
  // 一段时走 start/end（老写法）；几段时第一参数直接传数组，走 ranges ——
  // 「时段内/时段外」那个探针要按**任一段内**算，只喂第一段会给出错的时刻
  const params = Array.isArray(start)
    ? { ranges: JSON.stringify(start.filter((w) => w && w.start && w.end)) }
    : { start, end };
  const { data } = await client.get("/api/ai/sim/times", { params });
  return data;
}

// ---------------------------------------------------------------------------
// 租户门户（/api/tenant/*）—— 登录名 + 密码，另一套凭证，不复用上面那个 client
// ---------------------------------------------------------------------------
//
// 为什么不搭在 `client` 上：那个实例的请求拦截器会把后台的 API_KEY 和 X-Admin-Token
// 一并带上。门户那一侧要的是「这一家」的身份，后台的钥匙在 /api/tenant 那边直接 403
// （「这一家有多少量」对它没有答案）；两套凭证塞进同一个请求头，读起来就是「到底哪把
// 算数」，而 403 那句原因又会被当成「门户坏了」。
//
// 11-21 起这一屏不再让人粘 ``qk-`` 钥匙：客户用的是后台发的登录名和密码，登录换来的
// 是那枚 HttpOnly cookie（和后台同一个会话层），本机不留任何凭证。所以这一节没有
// 「存钥匙 / 取钥匙」，只有「登进来 / 登出去」。钥匙本身没退役 —— 它回到机器调用那一面，
// 由后台发放、写在对接文档里，只是不再由人往页面上粘。
export const portalClient = axios.create();

// 门户这一侧的读接口都是 GET，所以只写一个读助手。
// 错误把响应体里的原因带回来：403「没有租户身份」、404「任务不存在」、401「没登录」
// 是三种不同的话，各自要让人看见的那句不一样，只回一个状态码等于让人猜。
async function portalGet(path, params) {
  try {
    const { data } = await portalClient.get(path, { params });
    return data; // { ok, data } / { ok:false, error }
  } catch (e) {
    const body = e.response && e.response.data;
    const why = (body && (body.detail || body.error)) || e.message;
    return { ok: false, error: why, httpStatus: (e.response && e.response.status) || 0 };
  }
}

export async function portalLogin(username, password) {
  // 后台的登录接口，走门户这个实例：响应里的 Set-Cookie 由浏览器自己收下，
  // 之后的 /api/tenant/* 每个请求自动带上。密码错时后端回 401 + 那句「登录名或密码不正确」。
  try {
    const { data } = await portalClient.post("/api/admin/login", {
      username,
      passcode: password,
    });
    return data;
  } catch (e) {
    const body = e.response && e.response.data;
    return {
      ok: false,
      error: (body && (body.detail || body.error)) || e.message,
      httpStatus: (e.response && e.response.status) || 0,
    };
  }
}

export async function portalLogout() {
  try {
    const { data } = await portalClient.post("/api/admin/logout");
    return data;
  } catch (e) {
    const body = e.response && e.response.data;
    return { ok: false, error: (body && (body.detail || body.error)) || e.message };
  }
}

export function tenantMe() {
  return portalGet("/api/tenant/me");
}

export function tenantUsage(range = {}) {
  return portalGet("/api/tenant/usage", range);
}

export function tenantTasks(params = {}) {
  return portalGet("/api/tenant/tasks", params);
}

export function tenantTask(taskId) {
  return portalGet(`/api/tenant/tasks/${taskId}`);
}
