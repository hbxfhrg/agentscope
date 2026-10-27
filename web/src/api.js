import axios from "axios";

// 统一在请求头带 X-User-ID（后端用）与 X-API-Key（内部接口鉴权）。
// dev 时由 vite proxy 转发到 :8000。密钥与后端 .env 的 API_KEY 保持一致。
const API_KEY = "qWU1L5xreCEM7bucos_Hk-PExJ2Tnet1";
const client = axios.create({
  headers: { "X-User-ID": "demo", "X-API-Key": API_KEY },
});

export async function listFlows() {
  const { data } = await client.get("/api/flow/list");
  return data.data; // [{ key, name, description }]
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
// 同源相对 URL（EventSource 不支持自定义请求头，后端无鉴权可直接用）。
// opts.resume=true 时从断点续跑，opts.decision 为人工决策（approve/reject）。
export function runStreamUrl(type, flowId, fileId, opts = {}) {
  const qs = new URLSearchParams({ type, flow_id: flowId });
  if (fileId) qs.set("file_id", fileId);
  if (opts.text) qs.set("text", opts.text);
  if (opts.resume) qs.set("resume", "1");
  if (opts.decision) qs.set("decision", opts.decision);
  // EventSource 无法自定义请求头，API Key 走查询参数兜底
  qs.set("api_key", API_KEY);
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

// 把编辑后的步骤函数源码写回后端并热重载。
export async function saveCode(payload) {
  const { data } = await client.post("/api/flow/save_code", payload);
  return data; // { ok, data:{file} } 或 { ok:false, error }
}
