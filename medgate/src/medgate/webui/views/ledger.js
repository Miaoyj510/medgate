/** P2 · 规则台账：生产规则集、属地冲突、迭代看板、疑似误报。 */
import { api, ApiError } from '../api.js';
import { icon } from '../icons.js';
import { esc, el, state, toast, openModal, refresh } from '../app.js';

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
  const [production, conflicts, board, falsePositives] = await Promise.all([
    api.productionRules().catch(() => ({ rules: [], ambiguous: null })),
    api.ruleConflicts().catch(() => ({ conflicts: [] })),
    api.ruleBoard().catch(() => ({ rules: [] })),
    api.falsePositives().catch(() => ({ rules: [] })),
  ]);
  state.ledger = { production, conflicts, board, falsePositives };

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
      <button type="button" class="btn" id="btn-refresh-ledger">${icon('refresh', 'icon icon-sm')}刷新</button>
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
              <td class="num">${r.reject_rate ?? '—'}</td>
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
  main.querySelectorAll('[data-rollback]').forEach((btn) => {
    btn.addEventListener('click', () => openRollback(btn.dataset.rollback));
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
