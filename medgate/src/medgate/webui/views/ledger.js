/** P2 · 规则台账：生产规则集、属地冲突、迭代看板、疑似误报。 */
import { api, ApiError, getIdentity } from '../api.js';
import { icon } from '../icons.js';
import { esc, el, elAll, state, toast, openModal, refresh } from '../app.js';

function scopeLabel(rule) {
  const rel = rule.release || {};
  const scope = rel.scope_type || 'global';
  if (scope === 'global') return '全量';
  if (scope === 'family') return `按规则族 ${esc(rel.scope_value || '')}`;
  return `按科室 ${esc(rel.scope_value || '')}`;
}

function namespaceChip(ns) {
  if (!ns || ns === 'CN') return '<span class="chip chip-outline">国家</span>';
  return '<span class="chip chip-info">属地增补</span>';
}

export async function renderLedger(main) {
  const [production, conflicts, board, falsePositives, candidates] = await Promise.all([
    api.productionRules().catch(() => ({ rules: [], ambiguous: null })),
    api.ruleConflicts().catch(() => ({ conflicts: [] })),
    api.ruleBoard().catch(() => ({ rules: [] })),
    api.falsePositives().catch(() => ({ rules: [] })),
    api.ruleCandidates().catch(() => ({ candidates: [] })),
  ]);
  state.ledger = { production, conflicts, board, falsePositives, candidates };

  const rules = production.rules || [];
  const boardRows = board.rules || [];
  const totalAppeals = boardRows.reduce((sum, r) => sum + (r.appeals || 0), 0);
  const totalHits = boardRows.reduce((sum, r) => sum + (r.hits || 0), 0);

  main.innerHTML = `<div class="page">
    <div class="page-head">
      <div>
        <h1>规则台账</h1>
        <p class="page-sub">两库批次 → 候选规则 → 三方确认 → 发布 / 灰度 / 回滚。判定层从生产规则集解析正式规则号（属地优先，同级多候选判歧义并排除）。</p>
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap">
        <button type="button" class="btn" id="btn-shadow-run">${icon('activity', 'icon icon-sm')}跑一次影子</button>
        <button type="button" class="btn" id="btn-refresh-ledger">${icon('refresh', 'icon icon-sm')}刷新</button>
      </div>
    </div>

    <div class="metric-grid">
      <div class="stat"><div class="stat-label">生效中的生产规则</div><div class="stat-value">${esc(rules.length)}</div><div class="stat-note">已确认 + 已发布 + 在生效期内</div></div>
      <div class="stat"><div class="stat-label">规则命中</div><div class="stat-value">${esc(totalHits)}</div><div class="stat-note">FR-RULE-06 命中分布</div></div>
      <div class="stat"><div class="stat-label">申诉归集</div><div class="stat-value">${esc(totalAppeals)}</div><div class="stat-note">按规则号归集（S-7）</div></div>
      <div class="stat"><div class="stat-label">疑似误报规则</div><div class="stat-value ${(falsePositives.rules || []).length ? 'is-warn' : 'is-ok'}">${esc((falsePositives.rules || []).length)}</div><div class="stat-note">人工驳回率超阈值</div></div>
    </div>

    ${(conflicts.conflicts || []).length ? `<div class="card">
      <div class="panel-head"><h2>属地规则冲突</h2><span class="sub">FR-RULE-05 · 属地优先但不静默覆盖</span></div>
      <div class="clue-list">
        ${conflicts.conflicts.map((c) => `<div class="conflict">
          <b>${esc(c.type)}</b> — 地方规则 <b class="mono">${esc(c.local_rule)}</b>
          （${esc(c.local_namespace)}）覆盖国家规则 <b class="mono">${esc(c.national_rule)}</b>；
          规则族 ${esc(c.rule_family || '—')}；${esc(c.resolution || '')}
        </div>`).join('')}
      </div>
    </div>` : ''}

    <div class="card">
      <div class="panel-head">
        <h2>候选规则</h2>
        <span class="sub">FR-RULE-02 · 按分类集齐必需角色的确认后才能发布</span>
      </div>
      ${(candidates.candidates || []).length === 0 ? `<div class="empty">${icon('layers')}<div>暂无候选规则</div></div>` : `
      <div class="table-wrap">
        <table class="data">
          <thead><tr>
            <th scope="col">规则号</th><th scope="col">名称</th><th scope="col">分类</th>
            <th scope="col">状态</th><th scope="col">已确认</th><th scope="col">待确认</th><th scope="col">操作</th>
          </tr></thead>
          <tbody>
            ${candidates.candidates.map((c) => `<tr>
              <td class="cell-strong mono">${esc(c.rule_code)}</td>
              <td>${esc(c.rule_name || '—')}<div class="helper mono">${esc(c.namespace || 'CN')}</div></td>
              <td>${esc(c.classification || '—')}</td>
              <td>${candidateStatusChip(c)}</td>
              <td>${(c.agreed_roles || []).map((r) => `<span class="chip chip-ok">${esc(r)}</span>`).join(' ') || '<span class="helper">—</span>'}</td>
              <td>${(c.pending_roles || []).map((r) => `<span class="chip chip-advisory">${esc(r)}</span>`).join(' ') || '<span class="chip chip-ok">齐备</span>'}</td>
              <td>
                <button type="button" class="btn btn-sm" data-confirm="${esc(c.rule_code)}" data-namespace="${esc(c.namespace || 'CN')}" data-required="${esc((c.required_roles || []).join(','))}">确认</button>
                <button type="button" class="btn btn-sm btn-primary" data-release="${esc(c.rule_code)}" data-namespace="${esc(c.namespace || 'CN')}" ${c.confirmed ? '' : 'disabled'} title="${esc(c.confirmed ? '发布这条候选规则' : '确认齐备后才能发布')}">发布</button>
              </td>
            </tr>`).join('')}
          </tbody>
        </table>
      </div>`}
    </div>

    <div class="card">
      <div class="panel-head">
        <h2>生产规则集</h2>
        <span class="sub">${esc(rules.length)} 条生效</span>
      </div>
      ${rules.length === 0 ? `<div class="empty">${icon('layers')}<div>还没有已发布的规则。导入候选规则并经三方确认后发布，判定层才会采用。</div></div>` : `
      <div class="table-wrap">
        <table class="data">
          <thead><tr>
            <th scope="col">规则号</th><th scope="col">命名空间</th><th scope="col">分类</th>
            <th scope="col">灰度范围</th><th scope="col">生效日</th><th scope="col">确认角色</th><th scope="col">操作</th>
          </tr></thead>
          <tbody>
            ${rules.map((r) => `<tr>
              <td class="cell-strong mono">${esc(r.rule_code)}</td>
              <td>${namespaceChip(r.namespace)}<span class="mono helper"> ${esc(r.namespace || 'CN')}</span></td>
              <td>${esc(r.classification || '—')}</td>
              <td>${esc(scopeLabel(r))}</td>
              <td class="mono">${esc(r.release?.effective_from || '—')}</td>
              <td>${esc((r.confirmer_roles || []).join('、') || '—')}</td>
              <td><button type="button" class="btn btn-sm" data-rollback="${esc(r.rule_code)}">回滚</button></td>
            </tr>`).join('')}
          </tbody>
        </table>
      </div>`}
      ${production.ambiguous ? `<div class="clue-list"><div class="conflict">
        <b>同码多义（已排除，不取第一条）</b>：${esc((production.ambiguous.entries || []).join('；'))}
      </div></div>` : ''}
    </div>

    <div class="card">
      <div class="panel-head"><h2>规则迭代看板</h2><span class="sub">FR-APPEAL-05 · 与误报清单共享口径</span></div>
      ${boardRows.length === 0 ? `<div class="empty">${icon('activity')}<div>暂无命中数据（影子运行或签核后产生）</div></div>` : `
      <div class="table-wrap">
        <table class="data">
          <thead><tr>
            <th scope="col">规则号</th><th scope="col" class="num">命中</th><th scope="col" class="num">申诉</th>
            <th scope="col" class="num">撤销</th><th scope="col" class="num">维持</th>
            <th scope="col" class="num">驳回率</th><th scope="col">疑似误报</th>
          </tr></thead>
          <tbody>
            ${boardRows.map((r) => `<tr>
              <td class="cell-strong mono">${esc(r.rule_code)}</td>
              <td class="num">${esc(r.hits || 0)}</td>
              <td class="num">${esc(r.appeals || 0)}</td>
              <td class="num">${esc(r.appeals_withdrawn || 0)}</td>
              <td class="num">${esc(r.appeals_upheld || 0)}</td>
              <td class="num">${esc(r.reject_rate ?? '—')}</td>
              <td>${r.suspected_false_positive ? '<span class="chip chip-advisory">疑似误报</span>' : '<span class="chip chip-ok">正常</span>'}</td>
            </tr>`).join('')}
          </tbody>
        </table>
      </div>`}
    </div>

    <div class="card">
      <div class="panel-head"><h2>疑似误报清单</h2><span class="sub">FR-RULE-06 · 驳回率超阈值</span></div>
      ${(falsePositives.rules || []).length === 0 ? `<div class="empty">${icon('checkCircle')}<div>暂无达到阈值的规则</div></div>` : `
      <div class="table-wrap">
        <table class="data">
          <thead><tr><th scope="col">规则号</th><th scope="col" class="num">驳回率</th>
          <th scope="col" class="num">驳回</th><th scope="col" class="num">认可</th><th scope="col" class="num">样本</th></tr></thead>
          <tbody>
            ${falsePositives.rules.map((r) => `<tr>
              <td class="cell-strong mono">${esc(r.rule_code)}</td>
              <td class="num">${esc(r.reject_rate)}</td>
              <td class="num">${esc(r.reject)}</td><td class="num">${esc(r.agree)}</td><td class="num">${esc(r.total)}</td>
            </tr>`).join('')}
          </tbody>
        </table>
      </div>`}
    </div>
  </div>`;

  document.getElementById('btn-refresh-ledger').addEventListener('click', () => refresh());
  document.getElementById('btn-shadow-run').addEventListener('click', () => runShadowOnce());
  main.querySelectorAll('[data-rollback]').forEach((btn) => {
    btn.addEventListener('click', () => openRollback(btn.dataset.rollback));
  });
  main.querySelectorAll('[data-confirm]').forEach((btn) => {
    btn.addEventListener('click', () => openConfirmRule(btn.dataset.confirm, {
      namespace: btn.dataset.namespace,
      required: (btn.dataset.required || '').split(',').filter(Boolean),
    }));
  });
  main.querySelectorAll('[data-release]').forEach((btn) => {
    btn.addEventListener('click', () => openReleaseRule(btn.dataset.release, btn.dataset.namespace));
  });
}

/** 候选规则状态标签。 */
function candidateStatusChip(c) {
  if (c.status === 'released') return '<span class="chip chip-ok">已发布</span>';
  if (c.status === 'confirmed') return '<span class="chip chip-ok">已确认</span>';
  if (c.status === 'rejected') return '<span class="chip chip-violation">已退回</span>';
  if (c.boundary_flag) return '<span class="chip chip-advisory">边界项 · 不可直接发布</span>';
  if (!c.binding_ok) return '<span class="chip chip-violation">绑定失败</span>';
  return '<span class="chip chip-info">待确认</span>';
}

/** 跑一次影子：对已受理案件重跑一遍判定，记录命中并与人工处置比对。 */
async function runShadowOnce() {
  try {
    const res = await api.listCases({});
    const cases = res.cases || [];
    if (!cases.length) { toast('还没有案件，先受理一件', 'error'); return; }
    const target = cases.slice().sort((a, b) =>
      ((b.violation_count || 0) + (b.advisory_count || 0))
      - ((a.violation_count || 0) + (a.advisory_count || 0)))[0];
    const out = await api.shadowRunCase(target.case_id);
    const fp = (out.false_positive || []).length;
    const fn = (out.false_negative || []).length;
    toast(`影子运行完成：${esc(out.case_id)} 命中 ${esc(out.hit_count)} 条，疑似误报 ${esc(fp)}，漏报 ${esc(fn)}`, 'ok');
    await refresh();
  } catch (err) {
    toast(err instanceof ApiError ? err.message : String(err), 'error');
  }
}

/** 人工确认一条候选规则（FR-RULE-02：按分类集齐必需角色）。 */
function openConfirmRule(ruleCode, { namespace, required }) {
  // 默认选中**当前身份自己能确认的那个角色**：
  // 上一版默认选第一个，导致规则维护岗点"确认"时提交的是医保办角色 → 403。
  const me = getIdentity();
  const mine = required.includes(me.role);
  const ordered = mine
    ? [me.role, ...required.filter((r) => r !== me.role)]
    : required;
  const body = elAll(`<div class="field">
    <label for="cf-role">确认角色（必选）</label>
    <select class="select" id="cf-role">
      ${ordered.map((r) => `<option value="${esc(r)}">${esc(r)}</option>`).join('')}
    </select>
    <span class="helper">本条规则必需：${esc(required.join('、'))}。角色由服务端资格表校验，自称无效。</span>
    ${mine ? '' : `<span class="helper" style="color:var(--st-violation)">当前身份「${esc(me.actor)}」登记的角色是「${esc(me.role || '（无）')}」，不在本条规则的必需角色里 —— 提交会被服务端拒绝。</span>`}
  </div>
  <div class="field">
    <label for="cf-conclusion">确认结论</label>
    <select class="select" id="cf-conclusion">
      <option value="agree">认可</option>
      <option value="reject">退回（不进入生产规则集）</option>
    </select>
  </div>
  <div class="field">
    <label for="cf-note">复核意见</label>
    <textarea class="textarea" id="cf-note" placeholder="例如：核对原条款与审核逻辑一致"></textarea>
  </div>`);
  const roleBox = body.querySelector('#cf-role');
  const conclusionBox = body.querySelector('#cf-conclusion');
  const noteBox = body.querySelector('#cf-note');
  openModal({
    title: `人工确认 · ${esc(ruleCode)}`,
    body,
    actions: [
      { label: '取消' },
      {
        label: '提交确认',
        variant: 'btn-primary',
        onClick: async () => {
          const role = roleBox.value;
          const conclusion = conclusionBox.value;
          const note = noteBox.value.trim();
          try {
            await api.confirmRule(ruleCode, { role, conclusion, note, namespace });
            toast('确认已记录', 'ok');
            await refresh();
          } catch (err) {
            toast(err instanceof ApiError ? err.message : String(err), 'error');
            return true;
          }
          return false;
        },
      },
    ],
  });
}

/** 发布一条已确认的候选规则（发布权仅规则维护岗，服务端校验）。 */
function openReleaseRule(ruleCode, namespace) {
  const body = elAll(`<div class="field">
    <label for="rl-scope">灰度范围</label>
    <select class="select" id="rl-scope">
      <option value="global">全量</option>
      <option value="family">按规则族</option>
      <option value="dept">按科室</option>
    </select>
  </div>
  <div class="field">
    <label for="rl-scope-value">范围值（灰度非全量时必填）</label>
    <input class="input" id="rl-scope-value" type="text" placeholder="规则族编号，如 COST-LIMIT">
  </div>
  <div class="field">
    <label for="rl-date">生效日期</label>
    <input class="input" id="rl-date" type="date">
    <span class="helper">留空则取候选规则自身的生效日（历史案件按就诊日回放时才取得到当时的发布集）。</span>
  </div>`);
  const scopeBox = body.querySelector('#rl-scope');
  const scopeValueBox = body.querySelector('#rl-scope-value');
  const dateBox = body.querySelector('#rl-date');
  openModal({
    title: `发布规则 · ${esc(ruleCode)}`,
    body,
    actions: [
      { label: '取消' },
      {
        label: '确认发布',
        variant: 'btn-primary',
        onClick: async () => {
          const scopeType = scopeBox.value;
          const scopeValue = scopeValueBox.value.trim() || null;
          const effectiveFrom = dateBox.value || null;
          if (scopeType !== 'global' && !scopeValue) {
            toast('灰度非全量时必须填范围值', 'error');
            return true;
          }
          try {
            await api.releaseRule(ruleCode, {
              namespace, scope_type: scopeType, scope_value: scopeValue,
              effective_from: effectiveFrom,
            });
            toast('规则已发布，进入生产规则集', 'ok');
            await refresh();
          } catch (err) {
            toast(err instanceof ApiError ? err.message : String(err), 'error');
            return true;
          }
          return false;
        },
      },
    ],
  });
}

function openRollback(ruleCode) {
  const body = el(`<div class="field">
    <label for="rb-reason">回滚原因（必填）</label>
    <textarea class="textarea" id="rb-reason" placeholder="例如：误报率偏高，先回滚观察"></textarea>
    <span class="helper">回滚会写入留痕（FR-RULE-04），回滚后该规则不再进入生产规则集。</span>
  </div>`);
  openModal({
    title: `回滚规则 · ${esc(ruleCode)}`,
    body,
    actions: [
      { label: '取消' },
      {
        label: '确认回滚',
        variant: 'btn-danger',
        onClick: async () => {
          const reason = body.querySelector('#rb-reason').value.trim();
          if (!reason) { toast('回滚必须写明原因', 'error'); return true; }
          try {
            const prod = await api.productionRules();
            const hit = (prod.rules || []).find((r) => r.rule_code === ruleCode);
            const releaseId = hit?.release?.release_id || hit?.release?.id;
            if (!releaseId) { toast('找不到该规则的发布记录', 'error'); return true; }
            await api.rollbackRule(releaseId, { reason });
            toast('已回滚', 'ok');
            await refresh();
          } catch (err) {
            toast(err instanceof ApiError ? err.message : String(err), 'error');
            return true;
          }
          return false;
        },
      },
    ],
  });
}
