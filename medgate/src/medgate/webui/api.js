/** 接口访问层：统一带凭据、统一错误口径。
 * 身份模型（1.21）：凭据 → 账户 → 资格表 → 角色。
 * 前端只带 X-Token 与 X-Actor，角色由服务端从资格表解析，不接受自报。 */

const identity = { actor: '', role: '', token: '' };

export function setIdentity(next) {
  Object.assign(identity, next);
  try { localStorage.setItem('medgate.identity', JSON.stringify(identity)); } catch { /* 隐私模式忽略 */ }
}

export function getIdentity() { return { ...identity }; }

export function loadIdentity() {
  try {
    const raw = localStorage.getItem('medgate.identity');
    if (raw) Object.assign(identity, JSON.parse(raw));
  } catch { /* 忽略损坏的本地状态 */ }
  return { ...identity };
}

export class ApiError extends Error {
  constructor(status, message, payload) {
    super(message);
    this.status = status;
    this.payload = payload;
  }
}

function headersFor(extra = {}) {
  const headers = { 'Content-Type': 'application/json', ...extra };
  if (identity.token) headers['X-Token'] = identity.token;
  if (identity.actor) headers['X-Actor'] = encodeURIComponent(identity.actor);
  return headers;
}

function messageOf(status, body) {
  const detail = body && body.detail;
  if (typeof detail === 'string') return detail;
  if (detail && typeof detail === 'object') {
    if (detail.reason) return detail.reason;
    if (detail.detail) return detail.detail;
  }
  if (body && body.reason) return body.reason;
  return `请求失败（HTTP ${status}）`;
}

export async function request(path, { method = 'GET', body, headers } = {}) {
  let res;
  try {
    res = await fetch(path, {
      method,
      headers: headersFor(headers),
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch (err) {
    throw new ApiError(0, '无法连接服务（后端未启动？）', null);
  }
  const text = await res.text();
  let parsed = null;
  if (text) {
    try { parsed = JSON.parse(text); } catch { parsed = { detail: text }; }
  }
  if (!res.ok) {
    throw new ApiError(res.status, messageOf(res.status, parsed), parsed);
  }
  return parsed;
}

export const api = {
  listCases: (params = {}) => {
    const q = new URLSearchParams(params).toString();
    return request(`/cases${q ? `?${q}` : ''}`);
  },
  caseDetail: (id) => request(`/cases/${encodeURIComponent(id)}/detail`),
  createCase: (payload) => request('/cases', { method: 'POST', body: payload }),
  sign: (id, payload) => request(`/cases/${encodeURIComponent(id)}/sign`, { method: 'POST', body: payload }),
  waive: (id, payload) => request(`/cases/${encodeURIComponent(id)}/waive`, { method: 'POST', body: payload }),
  confirmClean: (id, payload) => request(`/cases/${encodeURIComponent(id)}/confirm-no-findings`, { method: 'POST', body: payload }),
  appeal: (id, payload) => request(`/cases/${encodeURIComponent(id)}/appeals`, { method: 'POST', body: payload }),
  appealStatus: (id) => request(`/appeals/${id}`),
  decideAppeal: (id, payload) => request(`/appeals/${id}/decision`, { method: 'POST', body: payload }),
  evidencePack: (id) => request(`/appeals/${id}/evidence-pack`, { method: 'POST' }),
  audit: (id) => request(`/cases/${encodeURIComponent(id)}/audit`),
  archiveCase: (id, payload) => request(`/cases/${encodeURIComponent(id)}/archive`, { method: 'POST', body: payload }),
  productionRules: () => request('/rules/production'),
  ruleCandidates: () => request('/rules/candidates'),
  confirmRule: (code, payload) => request(`/rules/${encodeURIComponent(code)}/confirm`, { method: 'POST', body: payload }),
  ruleConflicts: () => request('/rules/conflicts'),
  ruleBoard: () => request('/rules/board'),
  falsePositives: () => request('/rules/false-positives'),
  releaseRule: (code, payload) => request(`/rules/${encodeURIComponent(code)}/release`, { method: 'POST', body: payload }),
  rollbackRule: (id, payload) => request(`/rules/releases/${id}/rollback`, { method: 'POST', body: payload }),
  offlineEvaluation: () => request('/evaluation/offline', { method: 'POST' }),
  shadowSummary: () => request('/shadow/summary'),
  shadowRunCase: (caseId) => request(`/shadow/run/case/${encodeURIComponent(caseId)}`, { method: 'POST' }),
  ready: () => request('/ready'),
};
