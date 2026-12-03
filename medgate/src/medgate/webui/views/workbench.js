/** P1 · 案件工作台：案件列表 → 线索（四要素）→ 双岗签核 → 申诉。 */
import { api, ApiError, getIdentity } from '../api.js';
import { icon } from '../icons.js';
import { esc, el, elAll, state, toast, openModal, refresh } from '../app.js';

const GROUP_META = {
  violation: { label: '违规', chip: 'chip-violation', icon: 'alertTriangle' },
  advisory: { label: '提示', chip: 'chip-advisory', icon: 'info' },
  candidate: { label: '候选', chip: 'chip-candidate', icon: 'scale' },
};

const STATUS_META = {
  G1_PENDING: { label: '待签核', chip: 'chip-info' },
  REVIEWING: { label: '审核中', chip: 'chip-neutral' },
  APPEALED: { label: '申诉中', chip: 'chip-advisory' },
  APPEAL_PACKET: { label: '申诉复核中', chip: 'chip-advisory' },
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
          <div class="cov-value">${esc(costCov.covered_lines ?? 0)}<small> / ${esc(costCov.total_lines ?? 0)}</small></div></div>
        <div class="cov"><div class="cov-label">处方 已核完</div>
          <div class="cov-value">${esc(drugCov.covered_prescriptions ?? 0)}<small> / ${esc(drugCov.total_prescriptions ?? 0)}</small></div></div>
        <div class="cov"><div class="cov-label">费用侧 未判定</div>
          <div class="cov-value">${esc(costCov.undetermined_lines ?? 0)}</div></div>
        <div class="cov"><div class="cov-label">用药侧 未判定</div>
          <div class="cov-value">${esc(drugCov.undetermined_prescriptions ?? 0)}</div></div>
        <div class="cov"><div class="cov-label">线索</div>
          <div class="cov-value">${esc(refs.length)}<small> / ${esc(coverage.total_lines ?? 0)} 条明细</small></div></div>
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
        <dt>置信度</dt><dd>${esc(ref.confidence ?? '—')}</dd>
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
        ${status.clean_confirm_needed && myGate ? `<button type="button" class="btn btn-primary" data-confirm-clean="1">${icon('check', 'icon icon-sm')}简化确认（两侧无可判定内容）</button>` : ''}
        ${status.archivable ? `<button type="button" class="btn btn-primary" data-archive="1">${icon('archive', 'icon icon-sm')}归档案件</button>` : ''}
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
        : appeals.map((a) => appealCard(a)).join('')}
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
        <div class="signoff-actions" style="padding:10px 0 0">
          <button type="button" class="btn btn-sm" data-audit="1">${icon('history', 'icon icon-sm')}审计轨迹</button>
        </div>
      </div>
    </div>`;

  host.querySelectorAll('[data-sign]').forEach((btn) => {
    btn.addEventListener('click', () => openSign(btn.dataset.sign, btn.dataset.conclusion));
  });
  const waiveBtn = host.querySelector('[data-waive]');
  if (waiveBtn) waiveBtn.addEventListener('click', () => openWaive(waiveBtn.dataset.waive));
  const archiveBtn = host.querySelector('[data-archive]');
  if (archiveBtn) archiveBtn.addEventListener('click', () => openArchive());
  const confirmCleanBtn = host.querySelector('[data-confirm-clean]');
  if (confirmCleanBtn) confirmCleanBtn.addEventListener('click', () => openConfirmClean());
  const auditBtn = host.querySelector('[data-audit]');
  if (auditBtn) auditBtn.addEventListener('click', () => openAudit());
  host.querySelectorAll('[data-pack]').forEach((btn) => {
    btn.addEventListener('click', () => openEvidencePack(btn.dataset.pack));
  });
  host.querySelectorAll('[data-decide]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const appeal = (detail.appeals || []).find((x) => String(x.id) === btn.dataset.decide);
      if (appeal) openDecide(appeal);
    });
  });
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

/* ------------------------------------------------------------ 复议 / 归档 / 留痕 */

/** 复议结论四类（PRD 8.9 A4/A5）。 */
const DECISION_OPTIONS = [
  { value: '维持', label: '维持原结论' },
  { value: '撤销线索', label: '撤销该线索' },
  { value: '修正规则', label: '修正规则（不自动发布）' },
  { value: '升级人工', label: '升级人工' },
];

/** 证据包六层（PRD 8.7 HB-7）。 */
const LAYER_ORDER = ['原始记录', '编码', '目录条目', '规则条款', '判定链路', '人工签核轨迹'];

/* 一条申诉：能不能「裁定」由**服务端给的合格复议人名单**说了算，
 * 前端不自己推导角色 —— 角色口径在服务端，前端猜就会猜错（HB-9）。 */
function appealCard(a) {
  const decided = a.status === 'decided';
  const reviewers = a.eligible_reviewers || [];
  // 「能不能裁 / 能不能看证据包」由**服务端**按调用者身份判定
  // （can_decide / can_pack）；前端不自己推导角色口径。
  const canDecide = a.can_decide === true;
  const canPack = a.can_pack !== false;
  // 用字符串拼接而不是模板字面量：这段是**纯文本**（不是 HTML），
  // 真正进 innerHTML 时再统一走 esc()，避免双重转义。
  const names = reviewers.map((r) => r.actor).join('、');
  const hint = reviewers.length
    ? '可裁决：' + names + '（' + (a.required_role || '—') + '，已回避本案原签核人）'
    : '当前无人可裁决：该岗只有本案原签核人，须另一名同岗人员复议';
  return `<div class="appeal-item">
    <div class="appeal-head">
      <span class="chip chip-outline">${esc(a.clue_id)}</span>
      <span class="chip ${decided ? 'chip-ok' : 'chip-advisory'}">${esc(decided ? (a.decision || '已决') : '处理中')}</span>
      <span class="helper">${esc(a.appellant_role || '')}</span>
      <span class="helper mono" style="margin-left:auto">#${esc(a.id)}</span>
    </div>
    <div class="appeal-reason">${esc(a.reason || '')}</div>
    ${a.decision ? `<div class="helper">结论：${esc(a.decision)}${a.decided_by ? ` · ${esc(a.decided_by)}（${esc(a.decided_role || '')}）` : ''}</div>` : ''}
    <div class="helper">${esc(hint)}</div>
    <div class="signoff-actions" style="padding:8px 0 0">
      <button type="button" class="btn btn-sm" data-pack="${esc(a.id)}" ${canPack ? '' : 'disabled'}
        title="${esc(canPack ? '查看六层证据包' : '组装该证据包需要「' + (a.required_role || '—') + '」或规则维护岗（当前身份不符）')}">${icon('package', 'icon icon-sm')}证据包</button>
      <button type="button" class="btn btn-sm btn-primary" data-decide="${esc(a.id)}" ${decided || !canDecide ? 'disabled' : ''}
        title="${esc(canDecide ? '填写复议结论并提交' : (decided ? '该申诉已裁定' : '你不是本申诉的合格复议人（角色须对口且回避原签核人）'))}">${icon('scale', 'icon icon-sm')}裁定</button>
    </div>
  </div>`;
}

/** 复议裁定：四类结论 + 理由必填。 */
function openDecide(appeal) {
  const body = elAll(`<div class="field">
    <label for="decide-action">复议结论（必填）</label>
    <select class="select" id="decide-action">
      ${DECISION_OPTIONS.map((o) => `<option value="${esc(o.value)}">${esc(o.label)}</option>`).join('')}
    </select>
  </div>
  <div class="field">
    <label for="decide-reason">裁定理由与依据（必填）</label>
    <textarea class="textarea" id="decide-reason" placeholder="写明复议依据（结论必须附理由，PRD 8.5）"></textarea>
  </div>
  <div class="helper">线索 <b>${esc(appeal.clue_id)}</b> · 复议岗位 <b>${esc(appeal.required_role || '—')}</b>；
    处理人不得是本案原签核人（回避，HB-9）。${appeal.pack_ready ? '' : '证据包尚未就绪，提交时会先组装（HB-7）。'}</div>`);
  const reasonBox = body.querySelector('#decide-reason');
  const actionBox = body.querySelector('#decide-action');
  openModal({
    title: `复议裁定 · ${esc(appeal.clue_id)}`,
    body,
    actions: [
      { label: '取消' },
      {
        label: '提交裁定',
        variant: 'btn-primary',
        onClick: async () => {
          const reason = reasonBox.value.trim();
          const decision = actionBox.value;
          if (!reason) { toast('裁定理由不能为空', 'error'); return true; }
          try {
            if (!appeal.pack_ready) {
              const pack = await api.evidencePack(appeal.id);
              if (!pack.ok) {
                toast(pack.reason || '证据包六层不齐，无法进入复议（HB-7）', 'error');
                return true;
              }
            }
            await api.decideAppeal(appeal.id, { decision, reason });
            toast(`复议结论已提交：${esc(decision)}`, 'ok');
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

/** 证据包六层查看（PRD 8.7）。 */
async function openEvidencePack(appealId) {
  let pack;
  try {
    pack = await api.evidencePack(appealId);
  } catch (err) {
    toast(err instanceof ApiError ? err.message : String(err), 'error');
    return;
  }
  const layers = pack.layers || {};
  const body = elAll(`<div class="helper">申诉 #${esc(appealId)} · 快照 <span class="mono">${esc(pack.snapshot_id ?? '—')}</span> ·
    ${(pack.missing_layers || []).length === 0 ? '六层齐备' : '不齐：' + esc((pack.missing_layers || []).join('、'))}</div>
    <div class="clue-list" style="padding:0">
      ${LAYER_ORDER.map((name) => `<div class="clue">
        <header class="clue-head"><span class="chip chip-outline">${esc(name)}</span></header>
        <div class="clue-body"><pre class="mono" style="white-space:pre-wrap;word-break:break-word;margin:0">${esc(JSON.stringify(layers[name] ?? null, null, 2))}</pre></div>
      </div>`).join('')}
    </div>`);
  openModal({
    title: '证据包 · 六层',
    body,
    actions: [{ label: '关闭', variant: 'btn-primary' }],
  });
}

/** 审计轨迹（PRD 8.11 / FR-GATE-04：按任意时点重建签核轨迹）。 */
async function openAudit() {
  let res;
  try {
    res = await api.audit(state.selectedId);
  } catch (err) {
    toast(err instanceof ApiError ? err.message : String(err), 'error');
    return;
  }
  const events = res.events || [];
  const body = el(`<div class="clue-list" style="padding:0">
    ${events.length === 0 ? `<div class="empty">${icon('inbox')}<div>暂无审计事件</div></div>` : events.map((e) => `
      <div class="clue">
        <header class="clue-head">
          <span class="chip chip-outline">${esc(e.event)}</span>
          <span class="helper mono" style="margin-left:auto">${esc(String(e.at || '').replace('T', ' ').slice(0, 19))}</span>
        </header>
        <div class="clue-body"><pre class="mono" style="white-space:pre-wrap;word-break:break-word;margin:0">${esc(JSON.stringify(e.payload || {}, null, 2))}</pre></div>
      </div>`).join('')}
  </div>`);
  openModal({
    title: `审计轨迹 · ${esc(state.selectedId || '')}`,
    body,
    actions: [{ label: '关闭', variant: 'btn-primary' }],
  });
}

/** 简化确认：两侧都无判定项（双免除）的案件，归档前的人工出口（R14-B1）。 */
function openConfirmClean() {
  reasonModal('简化确认：两侧无可判定内容', {
    hint: '两侧都已声明「无判定内容」时，归档前须有人工确认一次 —— 归档是终态，不能由两条豁免声明自动产生。确认会写进签核流与审计轨迹。',
    confirmLabel: '确认并留痕',
    onSubmit: async (reason) => {
      await api.confirmClean(state.selectedId, { reason });
    },
  });
}

/** 归档：ARCHIVED 是终态，归档后只能走申诉回环。 */
function openArchive() {
  reasonModal('归档案件', {
    hint: '归档前会再校验五道闸门（双岗齐备 / 至少一条人工认可或简化确认 / 跨闸门冲突已裁决 / 降级已确认 / 依据四要素齐备）。归档是终态，此后只能走申诉回环。',
    confirmLabel: '确认归档',
    onSubmit: async (reason) => {
      await api.archiveCase(state.selectedId, { reason });
    },
  });
}

function openAppeal(clueId) {
  const body = elAll(`<div class="field">
    <label for="appeal-reason">申诉理由（必填）</label>
    <textarea class="textarea" id="appeal-reason" placeholder="例如：该用药存在临床必要性，属合理用药"></textarea>
  </div>
  <div class="field">
    <label for="appeal-action">期望处置（必填）</label>
    <select class="select" id="appeal-action">
      <option>撤销线索</option><option>维持</option><option>修正规则</option><option>升级人工</option>
    </select>
  </div>`);
  // append 之前把元素引用抓出来：fragment 一旦被 append 就被清空，
  // 之后再 querySelector 会返回 null。
  const reasonBox = body.querySelector('#appeal-reason');
  const actionBox = body.querySelector('#appeal-action');
  openModal({
    title: `对线索发起申诉 · ${esc(clueId)}`,
    body,
    actions: [
      { label: '取消' },
      {
        label: '提交申诉',
        variant: 'btn-primary',
        onClick: async () => {
          const reason = reasonBox.value.trim();
          const expected = actionBox.value;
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
/* 每次受理都**重新生成案件号**：案件号若在模块加载时只算一次，
 * 同一页面里第二次点「受理示例件」必然撞 POST /cases 的 409 CASE_EXISTS
 * （服务端不允许同 case_id 重提，见 api.py create_case）。 */
function demoCase() {
  return {
    case_id: 'DEMO-' + Date.now().toString().slice(-6)
      + String(Math.floor(Math.random() * 90) + 10),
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
}

async function openNewCase() {
  reasonModal('受理示例件', {
    hint: '以仓库示例种子数据受理一件费用 + 用药混合件，走完整双闸门。',
    confirmLabel: '受理并核对',
    onSubmit: async () => {
      const res = await api.createCase(demoCase());
      // 受理完必须**自动选中刚建的这一件**：`refresh()` → `renderWorkbench` 只在
      // `selectedId` 为空 / 失效时才回落到 `cases[0]`，否则右栏还停在上一个案件 ——
      // 演示时表现为「受理成功了，但看不到自己刚建的件」，自检第 ② 步也正因此超时。
      const newId = res && res.case_id;
      if (newId) {
        // 筛选条件会把新件挡在列表外 → `renderWorkbench` 会把 `selectedId` 判为失效并回落，
        // 所以受理后清掉筛选，保证「刚建的件一定看得见、且就是被选中的那件」。
        state.caseStatus = '';
        state.caseFilter = '';
        state.selectedId = newId;
        state.detail = null;
      }
    },
  });
}

/* 首屏导览：打开工作台时不知道从哪开始。
 * 可关闭，关闭状态记在 localStorage（下次不再打扰）。 */
const GUIDE_KEY = "medgate.guide.dismissed";

function guideHtml() {
  let dismissed = false;
  try { dismissed = localStorage.getItem(GUIDE_KEY) === "1"; } catch { /* 隐私模式忽略 */ }
  if (dismissed) return "";
  return `<div class="wb-guide" id="wb-guide">
    <div class="wb-guide-body">
      <b>5 分钟演示路线</b>（示例案件号，演示库自带）
      <ol>
        <li><span class="mono">DEMO-0005</span>（申诉复核中）→ 右栏「<b>裁定</b>」：四类结论 + 理由必填；「<b>证据包</b>」看六层依据</li>
        <li><span class="mono">DEMO-0003</span>（已归档）→ 完整闭环成品；「<b>审计轨迹</b>」回看完整事件流（受理 → 双签 → 跨闸裁决 → 归档）</li>
        <li><span class="mono">DEMO-0006</span>（硬阻断）→ 版本冲突时系统**不给结论**，只说缺什么</li>
        <li>「<b>台账</b>」页 → 候选规则两岗「确认」→「发布」→ 回到案件页看新规则参与判定</li>
        <li>「<b>评测</b>」页 → 三项零容忍指标与影子命中分布</li>
      </ol>
    </div>
    <button type="button" class="btn btn-sm btn-ghost" id="wb-guide-close">知道了</button>
  </div>`;
}

export async function renderWorkbench(main) {
  main.innerHTML = `<div class="wb-shell">
    ${guideHtml()}
    <div class="workbench">
      <section class="wb-col scroll" id="wb-list"></section>
      <section class="wb-col scroll" id="wb-detail"></section>
      <section class="wb-col side scroll" id="wb-side"></section>
    </div>
  </div>`;
  const guideClose = document.getElementById("wb-guide-close");
  if (guideClose) {
    guideClose.addEventListener("click", () => {
      const guide = document.getElementById("wb-guide");
      if (guide) guide.remove();
      try { localStorage.setItem(GUIDE_KEY, "1"); } catch { /* 忽略 */ }
    });
  }
  await loadCases();
  if (state.selectedId && !state.cases.some((c) => c.case_id === state.selectedId)) {
    state.selectedId = null;
    state.detail = null;
  }
  if (!state.selectedId && state.cases.length) {
    state.selectedId = state.cases[0].case_id;
  }
  // 每次进入工作台都要**重取当前案件的详情**：签核 / 申诉 / 归档之后
  // 状态与线索都变了，沿用上一次的 detail 会让面板显示旧状态 ——
  // 演示时表现为"签完了但签核栏还是待签"。
  if (state.selectedId) {
    await loadDetail(state.selectedId);
  }
  renderList();
  renderDetail();
  renderSide();
}
