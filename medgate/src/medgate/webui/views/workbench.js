/** P1 · 案件工作台：案件列表 → 线索（四要素）→ 双岗签核 → 申诉。 */
import { api, ApiError, getIdentity } from '../api.js';
import { icon } from '../icons.js';
import { esc, el, state, toast, openModal, refresh } from '../app.js';

const GROUP_META = {
  violation: { label: '违规', chip: 'chip-violation', icon: 'alertTriangle' },
  advisory: { label: '提示', chip: 'chip-advisory', icon: 'info' },
  candidate: { label: '候选', chip: 'chip-candidate', icon: 'scale' },
};

const STATUS_META = {
  G1_PENDING: { label: '待签核', chip: 'chip-info' },
  G1_COST_SIGNED: { label: '费用侧已签', chip: 'chip-info' },
  G1_DRUG_SIGNED: { label: '用药侧已签', chip: 'chip-info' },
  G1_BOTH_SIGNED: { label: '双岗齐备', chip: 'chip-ok' },
  G1_REJECTED: { label: '已驳回', chip: 'chip-violation' },
  G1_SIGNED_OVERRIDE: { label: '复议后重签', chip: 'chip-ok' },
  G2_UPHELD: { label: '复议维持', chip: 'chip-ok' },
  G2_PENDING: { label: '复议待处理', chip: 'chip-advisory' },
  RULE_FIX: { label: '待修规则', chip: 'chip-advisory' },
  BLOCKED: { label: '硬阻断', chip: 'chip-violation' },
  REVIEWING: { label: '审核中', chip: 'chip-neutral' },
  ARCHIVING: { label: '归档中', chip: 'chip-info' },
  ARCHIVED: { label: '已归档', chip: 'chip-ok' },
};

function statusChip(status) {
  const meta = STATUS_META[status] || { label: status || '—', chip: 'chip-neutral' };
  return `<span class="chip ${esc(meta.chip)}">${esc(meta.label)}</span>`;
}

/* ------------------------------------------------------------ 数据 */
async function loadCases() {
  const params = {};
  if (state.caseStatus) params.status = state.caseStatus;
  const res = await api.listCases(params);
  state.cases = res.cases || [];
}

async function loadDetail(id) {
  state.detail = await api.caseDetail(id);
  state.selectedId = id;
}

/* ------------------------------------------------------------ 左栏：列表 */
function renderList() {
  const host = document.getElementById('wb-list');
  const keyword = state.caseFilter.trim().toLowerCase();
  const rows = state.cases.filter((c) => {
    if (!keyword) return true;
    // 用数组拼接而不是模板字面量：这里是**搜索键**不是 HTML，
    // 走模板字面量会让"所有插值都要转义"的口径变模糊。
    const haystack = [c.case_id, c.region, c.catalog_version, c.status]
      .map((v) => String(v ?? '')).join(' ').toLowerCase();
    return haystack.includes(keyword);
  });

  host.innerHTML = `
    <div class="card" style="flex:1; display:flex; flex-direction:column; min-height:0;">
      <div class="panel-head">
        <h2>案件 <span class="sub">${esc(rows.length)} / ${esc(state.cases.length)}</span></h2>
        <button type="button" class="btn btn-sm" id="btn-new-case">${icon('plus', 'icon icon-sm')}受理示例件</button>
      </div>
      <div class="wb-toolbar">
        <input class="input" id="filter-input" type="search" placeholder="搜案件号 / 参保地 / 目录版本" value="${esc(state.caseFilter)}" aria-label="搜索案件">
        <select class="select" id="filter-status" aria-label="按状态筛选">
          <option value="">全部状态</option>
          ${Object.entries(STATUS_META).map(([k, v]) => `<option value="${k}" ${state.caseStatus === k ? 'selected' : ''}>${esc(v.label)}</option>`).join('')}
        </select>
      </div>
      <div class="table-wrap" style="flex:1; min-height:0;">
        ${rows.length === 0 ? `<div class="empty">${icon('inbox')}<div>没有匹配的案件</div></div>` : `
        <table class="data">
          <thead><tr>
            <th scope="col">案件号</th><th scope="col">状态</th>
            <th scope="col" class="num">线索</th><th scope="col" class="num">冲突</th>
          </tr></thead>
          <tbody>
            ${rows.map((c) => `
              <tr data-case="${esc(c.case_id)}" class="${c.case_id === state.selectedId ? 'is-selected' : ''}" tabindex="0">
                <td class="cell-strong">${esc(c.case_id)}</td>
                <td>${statusChip(c.status)}</td>
                <td class="num">
                  <span class="chip chip-violation">${esc(c.violation_count)}</span>
                  <span class="chip chip-advisory">${esc(c.advisory_count)}</span>
                  <span class="chip chip-candidate">${esc(c.candidate_count)}</span>
                </td>
                <td class="num">${esc(c.conflict_count || 0)}</td>
              </tr>`).join('')}
          </tbody>
        </table>`}
      </div>
    </div>`;

  const input = document.getElementById('filter-input');
  input.addEventListener('input', () => {
    state.caseFilter = input.value;
    renderList();
    const again = document.getElementById('filter-input');
    again.focus();
    again.setSelectionRange(again.value.length, again.value.length);
  });
  document.getElementById('filter-status').addEventListener('change', async (ev) => {
    state.caseStatus = ev.target.value;
    await loadCases();
    renderList();
  });
  host.querySelectorAll('tr[data-case]').forEach((tr) => {
    const open = async () => {
      await loadDetail(tr.dataset.case);
      renderList(); renderDetail(); renderSide();
    };
    tr.addEventListener('click', open);
    tr.addEventListener('keydown', (ev) => {
      if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); open(); }
    });
  });
  document.getElementById('btn-new-case').addEventListener('click', openNewCase);
}

/* ------------------------------------------------------------ 中栏：详情 */
function renderDetail() {
  const host = document.getElementById('wb-detail');
  const detail = state.detail;
  if (!detail || !detail.found) {
    host.innerHTML = `<div class="card" style="flex:1; display:grid; place-items:center;">
      <div class="empty">${icon('file')}<div>从左侧选择一件案件查看双闸门线索</div></div></div>`;
    return;
  }
  const c = detail.case;
  const handoff = detail.handoff || {};
  const refs = handoff.evidence_refs || [];
  const coverage = handoff.coverage_report || {};
  // 覆盖率是**嵌套**结构：顶层只有条目总数，"已核完 / 未判定"在 cost / drug 子结构里。
  // 读顶层会恒读到 0 —— 与第 10 轮 B-3 同一个坑，这里按子结构读。
  const costCov = coverage.cost || {};
  const drugCov = coverage.drug || {};
  const conflicts = handoff.cross_gate_flags || [];

  host.innerHTML = `
    <div class="card" style="flex:1; display:flex; flex-direction:column; min-height:0;">
      <div class="case-head">
        <div class="case-head-top">
          <div>
            <h2>${esc(c.case_id)} ${statusChip(c.status)}</h2>
            <div class="case-meta">
              <span>参保地 <b>${esc(c.region || '—')}</b></span>
              <span>就诊日期 <b>${esc(c.service_date || '—')}</b></span>
              <span>目录版本 <b>${esc(c.catalog_version || '—')}</b></span>
              <span>版本三元组 <b class="mono">${esc(c.version_triple || '—')}</b></span>
              <span>轮次 <b>${esc(c.round ?? 1)}</b></span>
            </div>
          </div>
        </div>
      </div>

      <div class="coverage-row">
        <div class="cov"><div class="cov-label">费用明细 已核完</div>
          <div class="cov-value">${costCov.covered_lines ?? 0}<small> / ${costCov.total_lines ?? 0}</small></div></div>
        <div class="cov"><div class="cov-label">处方 已核完</div>
          <div class="cov-value">${drugCov.covered_prescriptions ?? 0}<small> / ${drugCov.total_prescriptions ?? 0}</small></div></div>
        <div class="cov"><div class="cov-label">费用侧 未判定</div>
          <div class="cov-value">${costCov.undetermined_lines ?? 0}</div></div>
        <div class="cov"><div class="cov-label">用药侧 未判定</div>
          <div class="cov-value">${drugCov.undetermined_prescriptions ?? 0}</div></div>
        <div class="cov"><div class="cov-label">线索</div>
          <div class="cov-value">${esc(refs.length)}<small> / ${coverage.total_lines ?? 0} 条明细</small></div></div>
      </div>

      ${conflicts.length ? `<div class="conflict-list">
        ${conflicts.map((f) => `<div class="conflict">
          <b>${esc(f.type || '跨闸门冲突')}</b>${f.subtype ? ` · ${esc(f.subtype)}` : ''}
          — ${esc(f.detail || f.reason || '')}
        </div>`).join('')}
      </div>` : ''}

      ${handoff.degradation_flags?.length ? `<div class="conflict-list">
        ${handoff.degradation_flags.map((f) => `<div class="conflict">
          <b>降级 ${esc(f.code)}</b>（${esc(f.scope || '')}）— ${esc(f.reason || '')}
        </div>`).join('')}
      </div>` : ''}

      <div class="clue-list">
        ${refs.length === 0 ? `<div class="empty">${icon('checkCircle')}<div>本件两条闸门均未产出线索</div></div>`
          : refs.map((ref) => clueCard(ref)).join('')}
      </div>
    </div>`;

  host.querySelectorAll('[data-appeal]').forEach((btn) => {
    btn.addEventListener('click', () => openAppeal(btn.dataset.appeal));
  });
}

function clueCard(ref) {
  const group = GROUP_META[ref.group] || { label: '线索', chip: 'chip-neutral', icon: 'info' };
  const badges = [];
  if (ref.rule_namespace) badges.push(`<span class="chip chip-outline" title="台账命名空间">${esc(ref.rule_namespace)}</span>`);
  if (ref.rule_official_no) badges.push(`<span class="chip chip-outline">台账 ${esc(ref.rule_official_no)}</span>`);
  if (ref.rule_binding === '台账发布') badges.push('<span class="chip chip-info">台账规则</span>');
  if (ref.rule_dsl_hit === true) badges.push('<span class="chip chip-ok">规则条件命中</span>');
  if (ref.rule_dsl_hit === false) badges.push('<span class="chip chip-advisory">规则条件未命中</span>');
  if (ref.rule_conflict) badges.push('<span class="chip chip-advisory">口径冲突</span>');
  if (ref.undetermined_reason) badges.push('<span class="chip chip-neutral">已降级为未判定</span>');

  return `<article class="clue is-${esc(ref.group || 'neutral')}">
    <header class="clue-head">
      <span class="chip ${esc(group.chip)}">${esc(ref.category || group.label)}</span>
      <span class="chip chip-outline">${esc(ref.subject_type || '')}:${esc(ref.subject_ref || '')}</span>
      <span class="rule-id mono" title="规则编号（HB-4 四要素之一）">${esc(ref.rule_id || '—')}</span>
    </header>
    <div class="clue-body">
      <div class="clue-quote">${esc(ref.quote || '（无依据原文）')}</div>
      <dl class="clue-evidence">
        <dt>规则编号</dt><dd class="mono">${esc(ref.rule_id || '—')}</dd>
        <dt>出处</dt><dd>${esc(ref.source_ref || '—')}</dd>
        <dt>版本三元组</dt><dd class="mono">${esc(ref.version_triple || '—')}</dd>
        <dt>置信度</dt><dd>${ref.confidence ?? '—'}</dd>
      </dl>
      ${ref.undetermined_reason ? `<div class="helper">未判定原因：${esc(ref.undetermined_reason)}</div>` : ''}
      <div class="clue-foot">
        ${badges.join('')}
        <button type="button" class="btn btn-sm" style="margin-left:auto" data-appeal="${esc(ref.subject_type)}:${esc(ref.subject_ref)}">
          ${icon('scale', 'icon icon-sm')}对该线索申诉
        </button>
      </div>
    </div>
  </article>`;
}

/* ------------------------------------------------------------ 右栏：签核 / 申诉 */
function renderSide() {
  const host = document.getElementById('wb-side');
  const detail = state.detail;
  if (!detail || !detail.found) {
    host.innerHTML = `<div class="card"><div class="empty">${icon('users')}<div>选择案件后可签核与复议</div></div></div>`;
    return;
  }
  const me = getIdentity();
  const status = detail.status || {};
  const signoffs = status.signoffs || [];
  const required = status.required || {};
  const appeals = detail.appeals || [];

  const gateFor = { '医保办审核员': 'cost', '临床药师': 'pharmacist' };
  const myGate = me.role === '医保办审核员' ? 'cost' : me.role === '临床药师' ? 'drug' : null;
  const canSign = myGate && status.archivable !== true;
  const crossNeeded = (detail.handoff?.cross_gate_flags || []).length > 0;

  host.innerHTML = `
    <div class="card">
      <div class="panel-head"><h2>双岗签核</h2><span class="sub">${status.archivable ? '可归档' : '未齐备'}</span></div>
      ${Object.entries(required).map(([gate, role]) => {
        const done = signoffs.some((s) => s.gate === gate);
        const crossDone = gate === 'cross' && signoffs.filter((s) => s.gate === 'cross').length >= 2;
        return `<div class="signoff-row">
          <span class="signoff-role">${esc(gate === 'cross' ? '跨闸门裁决' : gate === 'cost' ? '费用侧' : '用药侧')}</span>
          <span class="grow">
            <span class="chip ${done || crossDone ? 'chip-ok' : 'chip-neutral'}">${done || crossDone ? '已签' : '待签'}</span>
            <span class="helper">${esc(typeof role === 'string' ? role : (role || []).join(' / '))}</span>
          </span>
        </div>`;
      }).join('')}
      <div class="signoff-actions">
        ${canSign ? `
          <button type="button" class="btn btn-primary" data-sign="${myGate}" data-conclusion="agree">${icon('check', 'icon icon-sm')}认可</button>
          <button type="button" class="btn btn-danger" data-sign="${myGate}" data-conclusion="reject">${icon('xCircle', 'icon icon-sm')}驳回</button>
          <button type="button" class="btn" data-sign="${myGate}" data-conclusion="escalate">${icon('scaleUp', 'icon icon-sm')}升级</button>
        ` : ''}
        ${crossNeeded && myGate ? `
          <button type="button" class="btn" data-sign="cross" data-conclusion="agree">${icon('check', 'icon icon-sm')}裁决跨闸门冲突</button>
        ` : ''}
        ${myGate ? `<button type="button" class="btn btn-ghost btn-sm" data-waive="${myGate === 'cost' ? 'drug' : 'cost'}">${icon('shield', 'icon icon-sm')}声明该侧无判定内容（免除签核）</button>` : ''}
      </div>
      <div class="signoff-note">
        当前身份 <b>${esc(me.actor || '未选择')}</b> · ${esc(me.role || '')}。
        角色由服务端资格表解析，接口不接受自报；代签一律拒绝（HB-9）。
        ${me.role === '规则维护岗' ? '规则维护岗可发布 / 回滚规则，但不参与双岗签核。' : ''}
      </div>
    </div>

    <div class="card">
      <div class="panel-head"><h2>申诉回环</h2><span class="sub">${esc(appeals.length)} 条</span></div>
      ${appeals.length === 0 ? `<div class="empty" style="padding:20px">${icon('scale')}<div>本件暂无申诉</div></div>`
        : appeals.map((a) => `<div class="appeal-item">
            <div class="appeal-head">
              <span class="chip chip-outline">${esc(a.clue_id)}</span>
              <span class="chip ${a.status === 'decided' ? 'chip-ok' : 'chip-advisory'}">${esc(a.status === 'decided' ? (a.decision || '已决') : '处理中')}</span>
              <span class="helper">${esc(a.appellant_role || '')}</span>
            </div>
            <div class="appeal-reason">${esc(a.reason || '')}</div>
            ${a.decision ? `<div class="helper">结论：${esc(a.decision)}${a.decided_by ? ` · ${esc(a.decided_by)}（${esc(a.decided_role || '')}）` : ''}</div>` : ''}
          </div>`).join('')}
    </div>

    <div class="card">
      <div class="panel-head"><h2>留痕与依据</h2></div>
      <div class="clue-body">
        <dl class="clue-evidence">
          <dt>审计引用</dt><dd class="mono">${esc(detail.case.audit_ref || '—')}</dd>
          <dt>证据包层</dt><dd>原始记录 → 编码 → 目录条目 → 规则条款 → 判定链路 → 人工签核轨迹</dd>
          <dt>签核轮次</dt><dd>${esc(detail.case.round ?? 1)}</dd>
          <dt>创建时间</dt><dd>${esc(detail.case.created_at || '—')}</dd>
        </dl>
      </div>
    </div>`;

  host.querySelectorAll('[data-sign]').forEach((btn) => {
    btn.addEventListener('click', () => openSign(btn.dataset.sign, btn.dataset.conclusion));
  });
  const waiveBtn = host.querySelector('[data-waive]');
  if (waiveBtn) waiveBtn.addEventListener('click', () => openWaive(waiveBtn.dataset.waive));
}

/* ------------------------------------------------------------ 动作 */
function reasonModal(title, { hint, confirmLabel = '提交', variant = 'btn-primary', onSubmit }) {
  const body = el(`<div class="field">
    <label for="reason-input">理由（必填）</label>
    <textarea class="textarea" id="reason-input" placeholder="请写明判断依据"></textarea>
    <span class="helper">${esc(hint || '')}</span>
  </div>`);
  const modal = openModal({
    title,
    body,
    actions: [
      { label: '取消' },
      {
        label: confirmLabel,
        variant,
        onClick: async () => {
          const reason = body.querySelector('#reason-input').value.trim();
          if (!reason) { toast('理由不能为空（六要素之一，HB-11）', 'error'); return true; }
          try {
            await onSubmit(reason);
            modal.close();
            toast('已提交', 'ok');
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
  return modal;
}

async function openSign(gate, conclusion) {
  const labels = { agree: '认可', reject: '驳回', escalate: '升级' };
  const hint = conclusion === 'reject'
    ? '驳回将整件挂起，另一方待办失效。'
    : conclusion === 'escalate'
      ? '升级给上级，但**不放行**（DG-9）：另一方签完也不会自动归档。'
      : '认可本闸门线索；双岗齐备且跨闸门冲突已裁决后才能归档。';
  reasonModal(`签核 · ${esc(labels[conclusion])}`, {
    hint,
    variant: conclusion === 'reject' ? 'btn-danger' : 'btn-primary',
    onSubmit: async (reason) => {
      await api.sign(state.selectedId, { gate, conclusion, reason });
    },
  });
}

async function openWaive(gate) {
  reasonModal('声明该侧无判定内容', {
    hint: '仅在该侧确实一条线索都没有时可用；须由对侧岗位或规则维护岗声明，并留痕。降级件不得用免除绕过。',
    onSubmit: async (reason) => {
      await api.waive(state.selectedId, { gate, reason });
    },
  });
}

function openAppeal(clueId) {
  const body = el(`<div class="field">
    <label for="appeal-reason">申诉理由（必填）</label>
    <textarea class="textarea" id="appeal-reason" placeholder="例如：该用药存在临床必要性，属合理用药"></textarea>
  </div>
  <div class="field">
    <label for="appeal-action">期望处置（必填）</label>
    <select class="select" id="appeal-action">
      <option>撤销线索</option><option>维持</option><option>修正规则</option><option>升级人工</option>
    </select>
  </div>`);
  openModal({
    title: `对线索发起申诉 · ${esc(clueId)}`,
    body,
    actions: [
      { label: '取消' },
      {
        label: '提交申诉',
        variant: 'btn-primary',
        onClick: async () => {
          const reason = body.querySelector('#appeal-reason').value.trim();
          const expected = body.querySelector('#appeal-action').value;
          if (!reason) { toast('申诉理由不能为空', 'error'); return true; }
          try {
            await api.appeal(state.selectedId, { clue_id: clueId, reason, expected_action: expected });
            toast('申诉已提交，等待复议', 'ok');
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

/* 受理一件示例案件（数据来自仓库种子文件，演示用） */
/* 演示用示例件（与 medgate/seed/case_sample.json 同源，刻意构造成"四类信号齐发"）：
 *   · 费用侧：二甲双胍单价 0.50 高于支付标准 0.42 → 限价不符
 *   · 用药侧：阿莫西林 + 青霉素过敏史 → 配伍禁忌
 *   · 跨闸门：静脉输液收费但无处方 → 数据冲突（须双岗共同裁决）
 *   · 提示类：二甲双胍说明书提示
 */
const DEMO_CASE = {
  case_id: 'DEMO-' + Date.now().toString().slice(-6),
  region: '江西-南昌',
  service_date: '2026-03-14',
  allergies: ['青霉素'],
  diagnoses: [{ name: '2型糖尿病' }, { name: '上呼吸道感染' }],
  lines: [
    { line_ref: 'L1', local_code: 'XY0002', name: '二甲双胍缓释片', spec: '0.5g', price: 0.50, unit: '片' },
    { line_ref: 'L2', local_code: 'XY0001', name: '阿莫西林胶囊', spec: '0.25g', price: 0.35, unit: '粒' },
    { line_ref: 'L3', local_code: 'FY0001', name: '静脉输液', price: 5.0, unit: '次', mapping_type: 'service_item' },
  ],
  prescriptions: [
    { rx_ref: 'RX1', name: '二甲双胍缓释片', dosage_form: '片剂', spec: '0.5g', dose: 500, dose_unit: 'mg', dose_basis: 'daily' },
    { rx_ref: 'RX2', name: '阿莫西林胶囊', dosage_form: '胶囊', spec: '0.25g', dose: 0.25, dose_unit: 'g', dose_basis: 'single', frequency: 3 },
  ],
};

async function openNewCase() {
  reasonModal('受理示例件', {
    hint: '以仓库示例种子数据受理一件费用 + 用药混合件，走完整双闸门。',
    confirmLabel: '受理并核对',
    onSubmit: async () => {
      await api.createCase(DEMO_CASE);
    },
  });
}

export async function renderWorkbench(main) {
  main.innerHTML = `<div class="workbench">
    <section class="wb-col scroll" id="wb-list"></section>
    <section class="wb-col scroll" id="wb-detail"></section>
    <section class="wb-col side scroll" id="wb-side"></section>
  </div>`;
  await loadCases();
  if (state.selectedId && !state.cases.some((c) => c.case_id === state.selectedId)) {
    state.selectedId = null;
    state.detail = null;
  }
  if (!state.selectedId && state.cases.length) {
    state.selectedId = state.cases[0].case_id;
    await loadDetail(state.selectedId);
  }
  renderList();
  renderDetail();
  renderSide();
}
